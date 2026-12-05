"""Conversão de contas/transações da Pluggy (Open Finance) em `ResultadoLeitura`: mais uma fonte do pipeline."""
from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.core.periodo import competencia_de, dia_no_mes, somar_meses
from app.importers.base import ResultadoLeitura, TransacaoBruta
from app.importers.normalizacao import extrair_parcela, normalizar_descricao

_PAGAMENTO = (
    "PAGAMENTO RECEBIDO",
    "PAGAMENTO DE FATURA",
    "PAGAMENTO FATURA",
    "PAGAMENTO EFETUADO",
    "PAGAMENTO DEBITO AUTOMATICO",
    "INCLUSAO DE PAGAMENTO",  # C6
)

# Pares contábeis internos de rolagem/atraso (Nubank) que somam R$ 0,00 no mesmo dia e não existem no OFX.
_PARES_CONTABEIS = {
    ("SALDO EM ATRASO", "CREDITO DE ATRASO"),
    ("JUROS DE DIVIDA ENCERRADA", "ENCERRAMENTO DE DIVIDA"),
}


def identificador_da_conta(account_id: str) -> str:
    return f"pluggy:{account_id}"


def centavos(valor) -> int:
    """Reais (Decimal, int, float ou texto) em centavos, sem passar por float binário."""
    return int((Decimal(str(valor)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _data(texto) -> date | None:
    if not texto:
        return None
    try:
        return date.fromisoformat(str(texto)[:10])
    except ValueError:
        return None


def _colapsar(texto: str) -> str:
    return re.sub(r"\s+", " ", texto).strip()


def inferir_fatura_aberta(faturas_json: list[dict] | None, *,
                          dia_fechamento: int | None = None,
                          hoje: date | None = None) -> tuple[str | None, date | None]:
    """Calcula `(competencia_aberta, fechamento_aberta)` combinando o último fechamento real de `/bills`
    com o `dia_fechamento` cadastrado no cartão. Evita importar parcelas PENDING de faturas futuras."""
    fechamentos = sorted(d for f in (faturas_json or []) if (d := _data(f.get("billClosingDate"))) is not None)
    ultimo = fechamentos[-1] if fechamentos else None
    if dia_fechamento and hoje:
        comp = competencia_de(hoje)
        fech = dia_no_mes(comp, dia_fechamento)
        if hoje > fech:
            comp = somar_meses(comp, 1)
            fech = dia_no_mes(comp, dia_fechamento)
        if ultimo is not None and competencia_de(ultimo) >= comp:
            comp = somar_meses(competencia_de(ultimo), 1)
            fech = dia_no_mes(comp, dia_fechamento)
        return comp, fech
    if ultimo is not None:
        comp = somar_meses(competencia_de(ultimo), 1)
        return comp, dia_no_mes(comp, ultimo.day)
    if dia_fechamento and hoje:
        comp = competencia_de(hoje)
        fech = dia_no_mes(comp, dia_fechamento)
        if hoje > fech:
            comp = somar_meses(comp, 1)
            fech = dia_no_mes(comp, dia_fechamento)
        return comp, fech
    return None, None


def _fatura_unica(bruto: list[dict], faturas: list[dict]) -> dict | None:
    """A fatura da Pluggy, quando todas as transações do cartão pertencem a uma só."""
    ids = {(t.get("creditCardMetadata") or {}).get("billId") for t in bruto}
    if len(ids) != 1 or None in ids:
        return None
    return next((f for f in faturas if f.get("id") in ids), None)


def _remover_pares_contabeis(transacoes: list[TransacaoBruta],
                             brutas: list[dict]) -> tuple[list[TransacaoBruta], list[dict]]:
    """Remove pares contábeis zero-sum no mesmo dia (mesmo valor absoluto, sinais opostos)."""
    ignorados: set[int] = set()
    norms = [normalizar_descricao(t.descricao) for t in transacoes]
    for i, ti in enumerate(transacoes):
        if i in ignorados:
            continue
        for j in range(i + 1, len(transacoes)):
            if j in ignorados:
                continue
            tj = transacoes[j]
            if ti.data != tj.data or ti.valor != -tj.valor:
                continue
            par = (norms[i], norms[j])
            if par in _PARES_CONTABEIS or (par[1], par[0]) in _PARES_CONTABEIS:
                ignorados.add(i)
                ignorados.add(j)
                break
    if not ignorados:
        return transacoes, brutas
    return (
        [t for i, t in enumerate(transacoes) if i not in ignorados],
        [b for i, b in enumerate(brutas) if i not in ignorados],
    )


def resultado_de_conta(conta_json: dict, transacoes_json: list[dict],
                       faturas_json: list[dict] | None = None, *,
                       representa_fatura: bool = True,
                       fechamento_aberta: date | None = None,
                       competencia_aberta: str | None = None,
                       incluir_pendentes: bool = True) -> ResultadoLeitura:
    """Converte o JSON da Pluggy em `ResultadoLeitura`.

    - `representa_fatura=False` quando as transações são uma janela de datas (múltiplas faturas): o total da fatura
      não vale como validação da soma (nem é gravado na fatura).
    - Em cartões, cada transação carrega sua `competencia_fatura` (`billId` → `billClosingDate` para `POSTED`;
      `competencia_aberta` para `PENDING` com `data <= fechamento_aberta`). `PENDING` após `fechamento_aberta` são
      parcelas de faturas futuras e ficam de fora (o app já projeta parcelas futuras).
    """
    cartao = conta_json.get("type") == "CREDIT"
    faturas = faturas_json or []
    faturas_por_id = {f.get("id"): f for f in faturas if f.get("id")}
    avisos: list[str] = []
    brutas: list[dict] = []
    transacoes: list[TransacaoBruta] = []

    for t in transacoes_json:
        status = t.get("status")
        if status == "PENDING":
            if not (cartao and incluir_pendentes):
                continue
        elif status != "POSTED":
            continue

        data = _data(t.get("date"))
        if data is None or t.get("amount") is None or t.get("type") not in ("DEBIT", "CREDIT"):
            avisos.append(f"Transação {t.get('id', '?')} ignorada: data, valor ou tipo ilegível.")
            continue

        if status == "PENDING" and fechamento_aberta is not None and data > fechamento_aberta:
            continue  # parcela de fatura futura: o app já projeta as parcelas pendentes

        # compra em outra moeda: `amount` vem em USD etc.; o valor da fatura em reais é `amountInAccountCurrency`
        em_reais = t.get("amountInAccountCurrency")
        valor = abs(centavos(em_reais if em_reais is not None else t["amount"]))
        if t["type"] == "DEBIT":  # o sinal vem do tipo, nunca do sinal cru do amount
            valor = -valor

        meta = t.get("creditCardMetadata") or {}
        descricao_bruta = t.get("description") or t.get("descriptionRaw") or ""
        original = t.get("descriptionRaw") or descricao_bruta

        num_meta, total_meta = meta.get("installmentNumber"), meta.get("totalInstallments")
        tem_parcela_meta = bool(
            num_meta and total_meta and int(total_meta) > 1 and 1 <= int(num_meta) <= int(total_meta)
        )
        desc_limpa, num_txt, total_txt = extrair_parcela(descricao_bruta)
        if tem_parcela_meta:
            num, total = int(num_meta), int(total_meta)
            descricao = desc_limpa if (num_txt == num and total_txt == total) else _colapsar(descricao_bruta)
        elif total_meta == 1:
            num = total = None
            descricao = _colapsar(descricao_bruta)
        else:
            descricao, num, total = desc_limpa, num_txt, total_txt

        tipo = None
        if cartao and valor > 0 and any(normalizar_descricao(original).startswith(p) for p in _PAGAMENTO):
            tipo = "pagamento_fatura"

        comp_tx: str | None = None
        if cartao:
            bill_id = meta.get("billId")
            fatura_tx = faturas_por_id.get(bill_id) if bill_id else None
            if fatura_tx is not None:
                fech_tx = _data(fatura_tx.get("billClosingDate"))
                if fech_tx is not None:
                    comp_tx = competencia_de(fech_tx)
            elif status == "PENDING" and competencia_aberta:
                comp_tx = competencia_aberta

        brutas.append(t)
        transacoes.append(TransacaoBruta(
            data=data, descricao=descricao or original, descricao_original=original, valor=valor,
            id_externo=t.get("id"), parcela_num=int(num) if num else None,
            parcela_total=int(total) if total else None,
            dica_categoria=t.get("category") or None, tipo_sugerido=tipo,
            competencia_fatura=comp_tx))

    if cartao:
        transacoes, brutas = _remover_pares_contabeis(transacoes, brutas)

    res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao" if cartao else "corrente",
        identificador_conta=identificador_da_conta(str(conta_json["id"])), transacoes=transacoes, avisos=avisos)
    if cartao:
        fatura = _fatura_unica(brutas, faturas)
        if fatura:
            res.vencimento, res.fechamento = _data(fatura.get("dueDate")), _data(fatura.get("billClosingDate"))
            if res.fechamento:  # competência = mês de fechamento (regra do app)
                res.competencia_fatura = competencia_de(res.fechamento)
            if representa_fatura and fatura.get("totalAmount") is not None:
                res.total_informado = centavos(fatura["totalAmount"])
    elif conta_json.get("balance") is not None:
        res.saldo_final_informado = centavos(conta_json["balance"])
    return res
