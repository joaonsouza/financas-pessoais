"""Contas correntes no Open Finance: descoberta, vínculo com data de corte e sincronização para a conciliação.

Os cartões passam pela proposta de importação (`sincronizar.py`); a conta corrente só concilia com o que já está
lançado e guarda o resto em `movimento_banco` (`conciliacao_banco.py`).
"""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.importers.pluggy_ import resultado_de_conta
from app.models import Conta, Lancamento, get_config, set_config
from app.services.openfinance.conciliacao_banco import conciliar_movimentos
from app.services.openfinance.pluggy import ClientePluggy, OpenFinanceErro
from app.services.openfinance.sincronizar import (
    IGNORADO, SOBREPOSICAO_DIAS, _data_iso, _salvar_nome_conta, registrar_sincronizacao, ultima_sync_da_conta,
    vinculos_pluggy, vincular_conta,
)

CHAVE_CONTAS_BANCO = "pluggy_contas_banco"        # {account_id: {"nome", "item_id"}}: contas correntes vistas
CHAVE_CONCILIAR_DESDE = "pluggy_conciliar_desde"  # {account_id: "AAAA-MM-DD"}: data de corte da conciliação
CHAVE_SALDOS_BANCO = "pluggy_saldos_banco"        # {account_id: {"saldo": centavos, "em": "AAAA-MM-DD"}}


def contas_banco_vistas(s: Session) -> dict[str, dict]:
    return dict(get_config(s, CHAVE_CONTAS_BANCO, {}) or {})


def _registrar_vista(s: Session, account_id: str, nome: str, item_id: str) -> None:
    mapa = contas_banco_vistas(s)
    if mapa.get(account_id) != {"nome": nome, "item_id": item_id}:
        mapa[account_id] = {"nome": nome, "item_id": item_id}
        set_config(s, CHAVE_CONTAS_BANCO, mapa)


def conciliar_desde(s: Session, account_id: str) -> date | None:
    return _data_iso((get_config(s, CHAVE_CONCILIAR_DESDE, {}) or {}).get(account_id))


def vincular_conta_corrente(s: Session, account_id: str, conta_id: int, desde: date) -> None:
    conta = s.get(Conta, conta_id)
    if conta is None or not conta.ativa or conta.tipo != "corrente":
        raise ValueError("escolha uma conta corrente ativa do app")
    vincular_conta(s, account_id, conta.id)
    mapa = dict(get_config(s, CHAVE_CONCILIAR_DESDE, {}) or {})
    mapa[account_id] = desde.isoformat()
    set_config(s, CHAVE_CONCILIAR_DESDE, mapa)


def conta_corrente_vinculada(s: Session, account_id: str) -> Conta | None:
    valor = vinculos_pluggy(s).get(account_id)
    if valor is None or valor == IGNORADO:
        return None
    conta = s.get(Conta, int(valor))
    return conta if conta is not None and conta.ativa and conta.tipo == "corrente" else None


def saldos_banco(s: Session) -> dict[int, dict]:
    """Saldo informado pelo banco, por conta do app vinculada: {conta_id: {"saldo", "em"}}."""
    saida = {}
    for account_id, dados in (get_config(s, CHAVE_SALDOS_BANCO, {}) or {}).items():
        conta = conta_corrente_vinculada(s, account_id)
        if conta is not None:
            saida[conta.id] = {"saldo": dados["saldo"], "em": _data_iso(dados["em"])}
    return saida


def _guardar_saldo(s: Session, account_id: str, saldo: int, hoje: date) -> None:
    mapa = dict(get_config(s, CHAVE_SALDOS_BANCO, {}) or {})
    mapa[account_id] = {"saldo": saldo, "em": hoje.isoformat()}
    set_config(s, CHAVE_SALDOS_BANCO, mapa)


def contas_banco_para_vincular(s: Session) -> list[dict]:
    """Contas correntes vistas na Pluggy que ainda não têm vínculo nem foram ignoradas (para Configurações)."""
    vinculos = vinculos_pluggy(s)
    return sorted(({"account_id": a, "nome": d.get("nome") or a} for a, d in contas_banco_vistas(s).items()
                   if a not in vinculos), key=lambda x: x["nome"].casefold())


def painel_contas_correntes(s: Session) -> dict:
    """Contas correntes vistas na Pluggy para a tela de sincronização: vinculadas, a vincular e ignoradas."""
    from app.services.openfinance.conciliacao_banco import movimentos_abertos
    from app.services.saldos import saldo_atual

    vinculos = vinculos_pluggy(s)
    saldos = get_config(s, CHAVE_SALDOS_BANCO, {}) or {}
    abertos = movimentos_abertos(s)
    painel: dict[str, list] = {"vinculadas": [], "para_vincular": [], "ignoradas": []}
    for account_id, dados in sorted(contas_banco_vistas(s).items(), key=lambda x: (x[1].get("nome") or x[0]).casefold()):
        item = {"account_id": account_id, "nome": dados.get("nome") or account_id}
        if vinculos.get(account_id) == IGNORADO:
            painel["ignoradas"].append(item)
            continue
        conta = conta_corrente_vinculada(s, account_id)
        if conta is None:
            painel["para_vincular"].append(item)
            continue
        banco = saldos.get(account_id)
        painel["vinculadas"].append({
            **item, "conta": conta, "desde": conciliar_desde(s, account_id), "ultima": ultima_sync_da_conta(s, account_id),
            "saldo_banco": banco["saldo"] if banco else None, "saldo_banco_em": _data_iso(banco["em"]) if banco else None,
            "saldo_app": saldo_atual(s, conta), "abertos": len(abertos.get(conta.id, [])),
        })
    painel["candidatas"] = list(s.scalars(select(Conta).where(Conta.ativa, Conta.tipo == "corrente").order_by(Conta.nome)))
    return painel


def sincronizar_contas_correntes(s: Session, cliente: ClientePluggy, item_ids: list[str], hoje: date) -> dict:
    """Busca os movimentos das contas correntes vinculadas e concilia. Erro de uma conta não para as outras."""
    total = {"conciliados": 0, "confirmar": 0, "sem_lancamento": 0, "ignorados": 0}
    pendencias: list[str] = []
    for item_id in item_ids:
        try:
            contas_pluggy = cliente.contas(item_id)
        except OpenFinanceErro as exc:
            pendencias.append(f"{item_id}: {exc}")
            continue
        for cj in contas_pluggy:
            if cj.get("type") != "BANK":
                continue
            account_id = str(cj["id"])
            nome = cj.get("name") or account_id
            _salvar_nome_conta(s, account_id, nome)
            _registrar_vista(s, account_id, nome, item_id)
            conta = conta_corrente_vinculada(s, account_id)
            if conta is None:
                continue
            desde = conciliar_desde(s, account_id) or hoje
            ultima = ultima_sync_da_conta(s, account_id)
            inicio = max(desde, ultima - timedelta(days=SOBREPOSICAO_DIAS)) if ultima else desde
            try:
                transacoes = cliente.transacoes(account_id, inicio, hoje)
            except OpenFinanceErro as exc:
                pendencias.append(f"{nome}: {exc}")
                continue
            res = resultado_de_conta(cj, transacoes, [])
            if res.saldo_final_informado is not None:
                _guardar_saldo(s, account_id, res.saldo_final_informado, hoje)
            for chave, n in conciliar_movimentos(s, conta, res.transacoes, desde).items():
                total[chave] += n
            registrar_sincronizacao(s, account_id, hoje)
    return {**total, "pendencias": pendencias}


def caixa_conciliacao(s: Session) -> list[dict]:
    """O que a caixa de Lançamentos mostra: por conta, os movimentos à espera e a comparação de saldo."""
    from app.services.categorizacao import sugerir_categoria
    from app.services.openfinance.conciliacao_banco import candidatos_do_movimento, movimentos_abertos
    from app.services.saldos import saldo_atual

    saldos = saldos_banco(s)
    caixa = []
    for conta_id, movs in movimentos_abertos(s).items():
        conta = s.get(Conta, conta_id)
        itens = []
        for mov in movs:
            tipo = "receita" if mov.valor > 0 else "despesa"
            itens.append({
                "mov": mov, "tipo": tipo,
                "sugestao": s.get(Lancamento, mov.sugestao_id) if mov.sugestao_id else None,
                "candidatos": candidatos_do_movimento(s, mov) if mov.situacao == "confirmar" else [],
                "categoria_id": sugerir_categoria(s, mov.descricao, mov.dica_categoria, tipo).categoria_id,
            })
        banco = saldos.get(conta_id)
        caixa.append({"conta": conta, "itens": itens, "saldo_banco": banco["saldo"] if banco else None,
                      "saldo_banco_em": banco["em"] if banco else None, "saldo_app": saldo_atual(s, conta)})
    return sorted(caixa, key=lambda c: c["conta"].nome.casefold())
