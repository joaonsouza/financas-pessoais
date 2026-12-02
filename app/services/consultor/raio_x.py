"""Motor de raio-X financeiro completo (somente leitura) para o agente consultor."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.periodo import competencia_de, somar_meses
from app.models import Caixinha, Conta, Fatura, Lancamento, Meta, Recorrencia
from app.services.assinaturas import painel_assinaturas
from app.services.caixinhas import divisao_conta, saldo_caixinha
from app.services.consultor.perfil import PerfilConsultor
from app.services.desempenho.alertas_previstos import central_alertas
from app.services.desempenho.previsao import calcular_previsao
from app.services.faturas import (
    a_detalhar,
    cartoes_ativos,
    limite_disponivel,
    status_exibicao,
    total_fatura,
    total_pago,
)
from app.services.indicadores_curso import _carregar_mes, _natureza
from app.services.invest_carteira import resumo_carteira
from app.services.invest_darf import apuracao as apuracao_darf
from app.services.invest_darf import categoria as categoria_darf
from app.services.invest_resumo import mercado as dados_mercado
from app.services.metas import caixinhas_da_meta, gasto_essencial, reserva as calcular_reserva
from app.services.parcelas import visao_parcelas
from app.services.reserva_plano import projecao_reserva, ritmo_mensal
from app.services.resumo_mes import a_pagar
from app.services.saldos import (
    aportes_a_receber,
    cambio_brl,
    faturas_a_pagar,
    saldos_contas,
)

UM = Decimal(1)
CEM = Decimal(100)


def _em_brl(valor: int, cambio: Decimal | None) -> int:
    if cambio is None:
        return 0
    if cambio == UM:
        return valor
    return int((Decimal(valor) * cambio).quantize(UM, rounding=ROUND_HALF_UP))


def _cdi_mensal(cdi_aa_pct: Decimal) -> Decimal:
    fator_anual = float(UM + cdi_aa_pct / CEM)
    mensal = (fator_anual ** (1.0 / 12.0) - 1.0) * 100.0
    return Decimal(str(mensal)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _tributacao_resumo(ativo) -> str:
    cat = categoria_darf(ativo)
    if cat == "acao":
        return "15% sobre lucro; isento se vendas de ações no mês <= R$ 20.000"
    if cat == "comum":
        return "15% sobre lucro (sem isenção mensal)"
    if cat == "fii":
        return "20% sobre lucro (sem isenção)"
    if cat == "cripto":
        return "15% sobre ganho; isento se vendas de cripto no mês <= R$ 35.000"
    if ativo.classe == "renda_fixa":
        return "IR regressivo (22,5% a 15%) retido na fonte sobre rendimento"
    if ativo.classe == "exterior":
        return "15% no ajuste anual (Lei 14.754)"
    return "verificar tributação específica"


def _coletar_contas_e_reserva(
    s: Session,
    hoje: date,
    competencia: str,
    perfil: PerfilConsultor,
    carteira,
) -> tuple[dict[str, Any], dict[str, Any], dict[int, int], list[dict[str, Any]]]:
    metas_por_id = {m.id: m for m in s.scalars(select(Meta))}
    saldos = saldos_contas(s, hoje, competencia, tipos=("corrente", "investimento"))
    contas_obj = {c.id: c for c in s.scalars(select(Conta).where(Conta.ativa, Conta.tipo != "cartao"))}

    contas_lista: list[dict[str, Any]] = []
    caixinhas_soma_brl_por_conta: dict[int, int] = {}
    caixinhas_disponiveis: list[dict[str, Any]] = []
    alertas_conciliacao: list[dict[str, Any]] = []

    saldo_liquido_atual = 0
    livre_total_liquido = 0
    caixinhas_disponiveis_total = 0
    oportunidade_total = 0

    for sc in saldos:
        conta = contas_obj[sc.conta_id]
        cambio = cambio_brl(s, conta.moeda)
        div = divisao_conta(s, conta)
        livre_brl = _em_brl(div.livre, cambio)
        caixinhas_soma_brl_por_conta[conta.id] = _em_brl(div.em_caixinhas, cambio)

        if sc.entra_saldo_liquido:
            saldo_liquido_atual += sc.atual
            livre_total_liquido += livre_brl

        caixinhas_out: list[dict[str, Any]] = []
        for linha in div.caixinhas:
            c = linha.caixinha
            meta = metas_por_id.get(c.meta_id) if c.meta_id else None
            saldo_brl = _em_brl(linha.saldo, cambio)
            agendado_brl = _em_brl(linha.agendado, cambio)
            posicoes = carteira.por_local.get((conta.id, c.id))
            valor_efetivo = posicoes if posicoes is not None and posicoes > 0 else saldo_brl
            diff = (posicoes - saldo_brl) if (posicoes is not None and posicoes > 0 and posicoes != saldo_brl) else 0

            eh_reserva = meta is not None and meta.tipo == "reserva_emergencia"
            eh_provisao_anual = meta is not None and bool(meta.aporte_como_despesa)
            eh_investimento = (not eh_reserva) and (not c.oportunidade) and (posicoes is not None and posicoes > 0)
            intocavel = eh_reserva or eh_investimento or eh_provisao_anual or perfil.caixinha_eh_intocavel(c.nome)

            if diff != 0:
                alertas_conciliacao.append({
                    "conta": conta.nome,
                    "caixinha": c.nome,
                    "saldo_caixinha": saldo_brl,
                    "valor_posicoes": posicoes,
                    "diferenca": diff,
                })

            item_cx = {
                "id": c.id,
                "conta_id": conta.id,
                "conta_nome": conta.nome,
                "nome": c.nome,
                "saldo_caixinha": saldo_brl,
                "valor_posicoes": posicoes,
                "valor_efetivo": valor_efetivo,
                "diferenca_conciliacao": diff,
                "agendado": agendado_brl,
                "meta_nome": meta.nome if meta else None,
                "meta_tipo": meta.tipo if meta else None,
                "oportunidade": bool(c.oportunidade),
                "eh_reserva": eh_reserva,
                "eh_investimento": eh_investimento,
                "eh_provisao_anual": eh_provisao_anual,
                "intocavel": intocavel,
            }
            caixinhas_out.append(item_cx)

            if c.oportunidade and not eh_reserva:
                oportunidade_total += valor_efetivo
            if not intocavel and valor_efetivo > 0:
                caixinhas_disponiveis_total += valor_efetivo
                caixinhas_disponiveis.append(item_cx)

        contas_lista.append({
            "id": conta.id,
            "nome": conta.nome,
            "tipo": conta.tipo,
            "moeda": conta.moeda,
            "entra_saldo_liquido": conta.entra_saldo_liquido,
            "saldo_atual": sc.atual,
            "previsto_dia": sc.previsto_dia,
            "previsto_mes": sc.previsto_mes,
            "livre": livre_brl,
            "caixinhas": caixinhas_out,
        })

    # Reserva de emergência reconciliada com carteira.por_local (sem dupla contagem)
    meta_reserva = s.scalar(
        select(Meta).where(Meta.tipo == "reserva_emergencia", Meta.ativa).order_by(Meta.id).limit(1)
    )
    ritmo = ritmo_mensal(s, hoje)
    piso = perfil.piso_reserva_centavos

    if meta_reserva is not None:
        r = calcular_reserva(s, meta_reserva, hoje)
        caix_res = caixinhas_da_meta(s, meta_reserva)
        if caix_res:
            atual_reserva = 0
            for c in caix_res:
                conta_c = contas_obj.get(c.conta_id)
                cambio_c = cambio_brl(s, conta_c.moeda) if conta_c else UM
                pos = carteira.por_local.get((c.conta_id, c.id))
                atual_reserva += pos if (pos is not None and pos > 0) else _em_brl(saldo_caixinha(s, c), cambio_c)
        else:
            atual_reserva = carteira.reserva_saldo if (r.atual == 0 and carteira.reserva_saldo > 0) else r.atual

        essencial = r.gasto_essencial
        meses_cob = round(atual_reserva / essencial, 1) if essencial > 0 else None
        proj = projecao_reserva(s, meta_reserva, hoje)
        reserva_dict = {
            "meta_nome": meta_reserva.nome,
            "atual": atual_reserva,
            "alvo": r.alvo,
            "piso": piso,
            "excedente_acima_piso": max(0, atual_reserva - piso),
            "abaixo_do_piso": atual_reserva < piso,
            "meses_cobertura": meses_cob,
            "gasto_essencial_mensal": essencial,
            "ritmo_sobra_mensal": ritmo.sobra,
            "ritmo_base": ritmo.base,
            "projecao_consumo": {
                "deficit_mensal": proj.deficit,
                "meses_ate_acabar": proj.meses_ate_acabar,
                "acaba_em": proj.acaba_em,
            } if proj else None,
            "alerta_conciliacao": [a for a in alertas_conciliacao if any(c.nome == a["caixinha"] for c in caix_res)],
        }
    else:
        essencial, _ = gasto_essencial(s, hoje)
        atual_reserva = carteira.reserva_saldo
        reserva_dict = {
            "meta_nome": None,
            "atual": atual_reserva,
            "alvo": 0,
            "piso": piso,
            "excedente_acima_piso": max(0, atual_reserva - piso),
            "abaixo_do_piso": atual_reserva < piso,
            "meses_cobertura": round(atual_reserva / essencial, 1) if essencial > 0 else None,
            "gasto_essencial_mensal": essencial,
            "ritmo_sobra_mensal": ritmo.sobra,
            "ritmo_base": ritmo.base,
            "projecao_consumo": None,
            "alerta_conciliacao": [],
        }

    contas_dict = {
        "itens": contas_lista,
        "saldo_liquido_atual": saldo_liquido_atual,
        "livre_total_liquido": livre_total_liquido,
        "caixinhas_disponiveis_total": caixinhas_disponiveis_total,
        "caixinhas_disponiveis": caixinhas_disponiveis,
        "oportunidade_total": oportunidade_total,
        "alertas_conciliacao": alertas_conciliacao,
    }
    return contas_dict, reserva_dict, caixinhas_soma_brl_por_conta, caixinhas_disponiveis


def _coletar_cartoes(s: Session, hoje: date, competencia: str) -> list[dict[str, Any]]:
    nomes_conta = {c.id: c.nome for c in s.scalars(select(Conta))}
    limite_comp = somar_meses(competencia, 3)
    saida: list[dict[str, Any]] = []

    for cartao in cartoes_ativos(s):
        faturas = list(s.scalars(
            select(Fatura)
            .where(Fatura.cartao_id == cartao.id, Fatura.status != "paga", Fatura.competencia <= limite_comp)
            .order_by(Fatura.data_vencimento)
        ))
        faturas_out = []
        for fat in faturas:
            tot = total_fatura(s, fat)
            pago = total_pago(s, fat)
            falta = max(0, tot - pago)
            if tot == 0 and falta == 0:
                continue
            faturas_out.append({
                "id": fat.id,
                "competencia": fat.competencia,
                "data_fechamento": fat.data_fechamento.isoformat(),
                "data_vencimento": fat.data_vencimento.isoformat(),
                "status": status_exibicao(fat, hoje, tot),
                "total": tot,
                "pago": pago,
                "falta_pagar": falta,
                "a_detalhar": a_detalhar(s, fat),
            })

        saida.append({
            "id": cartao.id,
            "nome": cartao.nome,
            "limite": cartao.limite or 0,
            "limite_disponivel": limite_disponivel(s, cartao),
            "dia_fechamento": cartao.dia_fechamento,
            "dia_vencimento": cartao.dia_vencimento,
            "conta_pagamento_id": cartao.conta_pagamento_id,
            "conta_pagamento": nomes_conta.get(cartao.conta_pagamento_id),
            "faturas_em_aberto": faturas_out,
        })
    return saida


def _extrair_janelas_negativas(curva: list[tuple[date, int]], conta_nome: str | None = None) -> list[dict[str, Any]]:
    janelas: list[dict[str, Any]] = []
    inicio: date | None = None
    fim: date | None = None
    pico_saldo = 0
    dias = 0
    saldo_final = 0

    for d, saldo in curva:
        if saldo < 0:
            if inicio is None:
                inicio = d
                pico_saldo = saldo
                dias = 1
            else:
                dias += 1
                if saldo < pico_saldo:
                    pico_saldo = saldo
            fim = d
            saldo_final = saldo
        elif inicio is not None:
            item = {
                "inicio": inicio.isoformat(),
                "fim": fim.isoformat(),
                "dias": dias,
                "pico_deficit": -pico_saldo,
                "saldo_ao_final": saldo_final,
                "zera_no_horizonte": True,
            }
            if conta_nome is not None:
                item["conta"] = conta_nome
            janelas.append(item)
            inicio = None

    if inicio is not None:
        item = {
            "inicio": inicio.isoformat(),
            "fim": fim.isoformat(),
            "dias": dias,
            "pico_deficit": -pico_saldo,
            "saldo_ao_final": saldo_final,
            "zera_no_horizonte": False,
        }
        if conta_nome is not None:
            item["conta"] = conta_nome
        janelas.append(item)
    return janelas


def _coletar_fluxo_diario(
    s: Session,
    hoje: date,
    horizonte_dias: int,
    caixinhas_soma_brl_por_conta: dict[int, int],
) -> dict[str, Any]:
    fim = hoje + timedelta(days=horizonte_dias)
    contas_liq = list(s.scalars(
        select(Conta).where(Conta.ativa, Conta.tipo != "cartao", (Conta.entra_saldo_liquido) | (Conta.tipo == "corrente"))
    ))
    por_id = {c.id: c for c in contas_liq}
    cambios = {c.id: cambio_brl(s, c.moeda) for c in contas_liq}
    ids_liquidas = {c.id for c in contas_liq if c.entra_saldo_liquido}
    ids_correntes = {c.id for c in contas_liq if c.tipo == "corrente"}

    # Saldo inicial em `hoje` (efetivado + pendente até hoje + aportes a receber até hoje - faturas vencendo até hoje)
    faturas_hoje = faturas_a_pagar(s, hoje)
    aportes_hoje = aportes_a_receber(s, hoje)

    saldo_total_conta: dict[int, int] = {}
    caixinhas_conta: dict[int, int] = {}
    for c in contas_liq:
        soma_ate_hoje = int(s.scalar(
            select(func.coalesce(func.sum(Lancamento.valor), 0)).where(
                Lancamento.conta_id == c.id,
                Lancamento.data >= c.data_saldo_inicial,
                Lancamento.data <= hoje,
                Lancamento.status != "cancelado",
                Lancamento.ignorar.is_(False),
            )
        ))
        bruto = c.saldo_inicial + soma_ate_hoje + aportes_hoje.get(c.id, 0) - faturas_hoje.get(c.id, 0)
        saldo_total_conta[c.id] = _em_brl(bruto, cambios[c.id])

        # Caixinhas em `hoje` = soma efetivada + lançamentos pendentes de caixinha até hoje + aportes pendentes até hoje
        pend_cx_hoje = int(s.scalar(
            select(func.coalesce(func.sum(Lancamento.valor), 0)).where(
                Lancamento.conta_id == c.id,
                Lancamento.caixinha_id.is_not(None),
                Lancamento.data >= c.data_saldo_inicial,
                Lancamento.data <= hoje,
                Lancamento.status == "pendente",
                Lancamento.ignorar.is_(False),
            )
        ))
        caix_ids = list(s.scalars(select(Caixinha.id).where(Caixinha.conta_id == c.id, Caixinha.ativa)))
        aportes_cx_hoje = 0
        if caix_ids:
            aportes_cx_hoje = -int(s.scalar(
                select(func.coalesce(func.sum(Lancamento.valor), 0))
                .join(Recorrencia, Lancamento.recorrencia_id == Recorrencia.id)
                .where(
                    Recorrencia.caixinha_id.in_(caix_ids),
                    Recorrencia.origem_meta_id.is_not(None),
                    Recorrencia.tipo == "despesa",
                    Recorrencia.conta_destino_id == c.id,
                    Lancamento.tipo == "despesa",
                    Lancamento.status == "pendente",
                    Lancamento.ignorar.is_(False),
                    Lancamento.data <= hoje,
                )
            ))
        caixinhas_conta[c.id] = (
            caixinhas_soma_brl_por_conta.get(c.id, 0)
            + _em_brl(pend_cx_hoje + aportes_cx_hoje, cambios[c.id])
        )

    # Eventos futuros dia a dia (hoje < data <= fim)
    deltas_total: dict[tuple[date, int], int] = defaultdict(int)
    deltas_caixinha: dict[tuple[date, int], int] = defaultdict(int)
    eventos_por_dia: dict[date, list[dict[str, Any]]] = defaultdict(list)

    lancs_futuros = s.scalars(
        select(Lancamento).where(
            Lancamento.conta_id.in_(list(por_id)),
            Lancamento.data > hoje,
            Lancamento.data <= fim,
            Lancamento.status != "cancelado",
            Lancamento.ignorar.is_(False),
        ).order_by(Lancamento.data, Lancamento.id)
    ).all()
    for l in lancs_futuros:
        conta = por_id[l.conta_id]
        if l.data < conta.data_saldo_inicial:
            continue
        val_brl = _em_brl(l.valor, cambios[l.conta_id])
        deltas_total[(l.data, l.conta_id)] += val_brl
        if l.caixinha_id is not None:
            deltas_caixinha[(l.data, l.conta_id)] += val_brl
        eventos_por_dia[l.data].append({
            "tipo": l.tipo,
            "conta": conta.nome,
            "descricao": l.descricao,
            "valor": val_brl,
            "em_caixinha": l.caixinha_id is not None,
        })

    # Aportes "como despesa" pendentes futuros (entram na conta/caixinha de destino)
    aportes_fut = s.execute(
        select(Lancamento.data, Recorrencia.conta_destino_id, Recorrencia.caixinha_id, Lancamento.valor, Lancamento.descricao)
        .join(Recorrencia, Lancamento.recorrencia_id == Recorrencia.id)
        .where(
            Recorrencia.origem_meta_id.is_not(None),
            Recorrencia.tipo == "despesa",
            Recorrencia.conta_destino_id.in_(list(por_id)),
            Lancamento.tipo == "despesa",
            Lancamento.status == "pendente",
            Lancamento.ignorar.is_(False),
            Lancamento.data > hoje,
            Lancamento.data <= fim,
        )
    ).all()
    for dt, dest_id, cx_id, val, desc in aportes_fut:
        val_brl = _em_brl(-int(val), cambios[dest_id])
        deltas_total[(dt, dest_id)] += val_brl
        if cx_id is not None:
            deltas_caixinha[(dt, dest_id)] += val_brl
        eventos_por_dia[dt].append({
            "tipo": "aporte_meta_entrada",
            "conta": por_id[dest_id].nome,
            "descricao": desc,
            "valor": val_brl,
            "em_caixinha": cx_id is not None,
        })

    # Faturas em aberto que vencem até `fim`
    pagadoras = dict(s.execute(select(Conta.id, Conta.conta_pagamento_id).where(Conta.tipo == "cartao")).all())
    nomes_cartao = dict(s.execute(select(Conta.id, Conta.nome).where(Conta.tipo == "cartao")).all())
    faturas_todas_abertas: list[dict[str, Any]] = []

    for fatura in s.scalars(select(Fatura).where(Fatura.status != "paga", Fatura.data_vencimento <= fim)):
        conta_id = pagadoras.get(fatura.cartao_id)
        pagos_nao_canc = int(s.scalar(
            select(func.coalesce(func.sum(Lancamento.valor), 0)).where(
                Lancamento.fatura_id == fatura.id,
                Lancamento.conta_id == fatura.cartao_id,
                Lancamento.tipo == "pagamento_fatura",
                Lancamento.status != "cancelado",
                Lancamento.ignorar.is_(False),
            )
        ))
        falta = total_fatura(s, fatura) - pagos_nao_canc
        if falta <= 0:
            continue

        cartao_nome = nomes_cartao.get(fatura.cartao_id, f"Cartão #{fatura.cartao_id}")
        faturas_todas_abertas.append({
            "fatura_id": fatura.id,
            "cartao": cartao_nome,
            "competencia": fatura.competencia,
            "data_vencimento": fatura.data_vencimento,
            "falta_pagar": falta,
            "conta_pagamento": por_id[conta_id].nome if conta_id in por_id else None,
        })

        if fatura.data_vencimento > hoje and conta_id in por_id:
            val_brl = _em_brl(falta, cambios[conta_id])
            deltas_total[(fatura.data_vencimento, conta_id)] -= val_brl
            eventos_por_dia[fatura.data_vencimento].append({
                "tipo": "fatura_cartao",
                "conta": por_id[conta_id].nome,
                "cartao": cartao_nome,
                "descricao": f"Vencimento fatura {cartao_nome} ({fatura.competencia})",
                "valor": -val_brl,
                "em_caixinha": False,
            })

    curva_livre: list[tuple[date, int]] = []
    curva_total: list[tuple[date, int]] = []
    curvas_por_conta: dict[int, list[tuple[date, int]]] = defaultdict(list)
    curvas_livre_por_conta: dict[int, list[tuple[date, int]]] = defaultdict(list)
    dias_com_eventos: list[dict[str, Any]] = []

    pior_dia_livre = hoje
    pior_saldo_livre: int | None = None
    pior_dia_total = hoje
    pior_saldo_total: int | None = None
    livre_por_conta_no_pior_dia: dict[str, int] = {}

    for i in range(horizonte_dias + 1):
        d = hoje + timedelta(days=i)
        if i > 0:
            for cid in por_id:
                saldo_total_conta[cid] += deltas_total.get((d, cid), 0)
                caixinhas_conta[cid] += deltas_caixinha.get((d, cid), 0)

        tot_liq = sum(saldo_total_conta[cid] for cid in ids_liquidas)
        livre_liq = sum(saldo_total_conta[cid] - caixinhas_conta[cid] for cid in ids_liquidas)
        curva_total.append((d, tot_liq))
        curva_livre.append((d, livre_liq))

        por_conta_dia = {}
        for cid in ids_correntes:
            st = saldo_total_conta[cid]
            sl = st - caixinhas_conta[cid]
            curvas_por_conta[cid].append((d, st))
            curvas_livre_por_conta[cid].append((d, sl))
            por_conta_dia[por_id[cid].nome] = {"saldo_total": st, "saldo_livre": sl}

        if pior_saldo_livre is None or livre_liq < pior_saldo_livre:
            pior_saldo_livre = livre_liq
            pior_dia_livre = d
            livre_por_conta_no_pior_dia = {
                por_id[cid].nome: saldo_total_conta[cid] - caixinhas_conta[cid]
                for cid in ids_correntes
            }

        if pior_saldo_total is None or tot_liq < pior_saldo_total:
            pior_saldo_total = tot_liq
            pior_dia_total = d

        if i == 0 or d in eventos_por_dia or livre_liq < 0:
            if i == 0 or d in eventos_por_dia:
                dias_com_eventos.append({
                    "data": d.isoformat(),
                    "saldo_total_liquido": tot_liq,
                    "saldo_livre_liquido": livre_liq,
                    "contas_correntes": por_conta_dia,
                    "eventos": eventos_por_dia.get(d, []),
                })

    pior_saldo_livre = pior_saldo_livre or 0
    pior_saldo_total = pior_saldo_total or 0
    pico_deficit_livre = max(0, -pior_saldo_livre)

    janelas_livre = _extrair_janelas_negativas(curva_livre)
    janelas_por_conta: list[dict[str, Any]] = []
    for cid in sorted(ids_correntes, key=lambda x: por_id[x].nome):
        janelas_por_conta.extend(_extrair_janelas_negativas(curvas_por_conta[cid], por_id[cid].nome))

    # Faturas na janela até `pior_dia_livre` (se houver déficit) ou até `fim`
    data_corte_fat = pior_dia_livre if pico_deficit_livre > 0 else fim
    faturas_janela = [
        {
            "fatura_id": f["fatura_id"],
            "cartao": f["cartao"],
            "competencia": f["competencia"],
            "data_vencimento": f["data_vencimento"].isoformat(),
            "falta_pagar": f["falta_pagar"],
            "conta_pagamento": f["conta_pagamento"],
        }
        for f in faturas_todas_abertas
        if f["data_vencimento"] <= data_corte_fat
    ]
    total_faturas_janela = sum(f["falta_pagar"] for f in faturas_janela)

    # Sobra Livre em outras contas correntes no pior dia (se alguma conta corrente está negativa enquanto outra tem folga)
    sobra_outras = sum(v for v in livre_por_conta_no_pior_dia.values() if v > 0)
    deficit_contas_correntes = sum(-v for v in livre_por_conta_no_pior_dia.values() if v < 0)
    transferivel_entre_contas = min(sobra_outras, deficit_contas_correntes)

    return {
        "horizonte_dias": horizonte_dias,
        "pior_dia_livre": pior_dia_livre.isoformat(),
        "pior_saldo_livre": pior_saldo_livre,
        "pico_deficit_livre": pico_deficit_livre,
        "pior_dia_total": pior_dia_total.isoformat(),
        "pior_saldo_total": pior_saldo_total,
        "dias_negativos_livre_total": sum(1 for _, v in curva_livre if v < 0),
        "janelas_negativas_livre": janelas_livre,
        "janelas_negativas_por_conta": janelas_por_conta,
        "faturas_na_janela_deficit": {
            "ate_data": data_corte_fat.isoformat(),
            "total": total_faturas_janela,
            "itens": faturas_janela,
        },
        "livre_por_conta_no_pior_dia": livre_por_conta_no_pior_dia,
        "sobra_livre_outras_contas": transferivel_entre_contas,
        "marcos": dias_com_eventos,
    }


def _coletar_projecao_mensal(s: Session, hoje: date, competencia: str, horizonte_meses: int) -> dict[str, Any]:
    prev = calcular_previsao(s, hoje, competencia, horizonte_meses=horizonte_meses)
    futuros = [p for p in prev.pontos_mensais if p.competencia >= competencia]
    proximos = [p for p in futuros if p.competencia > competencia][:3]
    sobras_futuras = [
        p.receitas_agendadas - p.despesas_agendadas - p.variaveis_estimadas
        for p in proximos
    ]
    sobra_media_futura = sum(sobras_futuras) // len(sobras_futuras) if sobras_futuras else 0

    tem_deficit = (
        (prev.pior_saldo_agendado is not None and prev.pior_saldo_agendado < 0)
        or (prev.pior_saldo_estimado is not None and prev.pior_saldo_estimado < 0)
    )
    if not tem_deficit:
        tipo_aperto = "sem_deficit"
    elif sobra_media_futura > 0:
        tipo_aperto = "pontual"
    else:
        tipo_aperto = "estrutural"

    return {
        "horizonte_meses": prev.horizonte_meses,
        "media_variaveis_avulsas": prev.media_variaveis_avulsas,
        "base_media": prev.base_media,
        "pior_mes_agendado": prev.pior_mes_agendado,
        "pior_saldo_agendado": prev.pior_saldo_agendado,
        "pior_mes_estimado": prev.pior_mes_estimado,
        "pior_saldo_estimado": prev.pior_saldo_estimado,
        "sobra_mensal_estrutural_estimada": sobra_media_futura,
        "tipo_aperto": tipo_aperto,
        "pontos_futuros": [
            {
                "competencia": p.competencia,
                "rotulo": p.rotulo,
                "receitas_agendadas": p.receitas_agendadas,
                "despesas_agendadas": p.despesas_agendadas,
                "variaveis_estimadas": p.variaveis_estimadas,
                "sobra_estimada_mes": p.receitas_agendadas - p.despesas_agendadas - p.variaveis_estimadas,
                "saldo_agendado": p.saldo_agendado,
                "saldo_estimado": p.saldo_estimado,
            }
            for p in futuros
        ],
        "liberacao_por_mes": prev.liberacao_por_mes,
        "compromissos_terminando": [
            {
                "competencia": t.competencia,
                "descricao": t.descricao,
                "valor_mensal": t.valor_mensal,
                "tipo": t.tipo,
            }
            for t in prev.compromissos_terminando
        ],
    }


def _coletar_alavancas(
    s: Session,
    hoje: date,
    competencia: str,
    pior_dia_livre: date,
) -> dict[str, Any]:
    metas_por_id = {m.id: m for m in s.scalars(select(Meta))}
    contas_por_id = {c.id: c for c in s.scalars(select(Conta))}
    recs_metas = list(s.scalars(
        select(Recorrencia).where(Recorrencia.ativa, Recorrencia.origem_meta_id.is_not(None))
    ))

    voluntarias: list[dict[str, Any]] = []
    provisoes: list[dict[str, Any]] = []
    total_voluntarias_ate_pior_dia = 0
    total_voluntarias_mensal = 0
    total_provisoes_mensal = 0

    for rec in recs_metas:
        meta = metas_por_id.get(rec.origem_meta_id)
        if meta is None:
            continue
        conta_orig = contas_por_id.get(rec.conta_id)
        conta_dest = contas_por_id.get(rec.conta_destino_id) if rec.conta_destino_id else None

        # Verifica se sair de `conta_orig` (Livre) realmente sai do Livre consolidado:
        # - se é despesa (sem destino ou aporte_como_despesa), sai do Livre;
        # - se é transferência para caixinha ou para conta fora do saldo líquido, sai do Livre consolidado;
        # - se é transferência Livre→Livre entre duas contas líquidas, efeito consolidado é 0.
        orig_liq = bool(conta_orig and conta_orig.entra_saldo_liquido)
        dest_livre_liq = (
            rec.tipo == "transferencia"
            and rec.caixinha_id is None
            and conta_dest is not None
            and conta_dest.entra_saldo_liquido
        )
        afeta_livre_consolidado = orig_liq and not dest_livre_liq

        pendentes_ate_pior = 0
        if afeta_livre_consolidado:
            pendentes_ate_pior = -int(s.scalar(
                select(func.coalesce(func.sum(Lancamento.valor), 0)).where(
                    Lancamento.recorrencia_id == rec.id,
                    Lancamento.conta_id == rec.conta_id,
                    Lancamento.status == "pendente",
                    Lancamento.ignorar.is_(False),
                    Lancamento.valor < 0,
                    Lancamento.data >= hoje,
                    Lancamento.data <= pior_dia_livre,
                )
            ))

        item = {
            "recorrencia_id": rec.id,
            "meta_id": meta.id,
            "meta_nome": meta.nome,
            "meta_tipo": meta.tipo,
            "valor_mensal": rec.valor,
            "dia": rec.dia,
            "conta_origem": conta_orig.nome if conta_orig else None,
            "conta_destino": conta_dest.nome if conta_dest else None,
            "afeta_livre_consolidado": afeta_livre_consolidado,
            "pendente_ate_pior_dia": pendentes_ate_pior,
        }

        if meta.aporte_como_despesa:
            provisoes.append(item)
            total_provisoes_mensal += rec.valor
        else:
            voluntarias.append(item)
            total_voluntarias_mensal += rec.valor
            total_voluntarias_ate_pior_dia += pendentes_ate_pior

    # Categorias de Desejos (mês atual e média 3 meses anteriores)
    mes_atual = _carregar_mes(s, competencia)
    desejos_atual: dict[str, int] = defaultdict(int)
    for cid, val in mes_atual.por_categoria.items():
        raiz = mes_atual.raiz(cid)
        if raiz is not None and _natureza(mes_atual.categoria(cid)) == "desejo" and val > 0:
            desejos_atual[raiz.nome] += val

    desejos_3m: dict[str, list[int]] = defaultdict(list)
    for delta in (-3, -2, -1):
        m = _carregar_mes(s, somar_meses(competencia, delta))
        por_raiz: dict[str, int] = defaultdict(int)
        for cid, val in m.por_categoria.items():
            raiz = m.raiz(cid)
            if raiz is not None and _natureza(m.categoria(cid)) == "desejo" and val > 0:
                por_raiz[raiz.nome] += val
        for nome_cat, val in por_raiz.items():
            desejos_3m[nome_cat].append(val)

    todas_cats_desejo = sorted(
        set(desejos_atual) | set(desejos_3m),
        key=lambda nome: -(sum(desejos_3m[nome]) // 3 if desejos_3m[nome] else desejos_atual[nome]),
    )
    desejos_lista = [
        {
            "categoria": nome,
            "mes_atual": desejos_atual.get(nome, 0),
            "media_3m": sum(desejos_3m[nome]) // 3 if desejos_3m[nome] else 0,
        }
        for nome in todas_cats_desejo[:8]
    ]
    total_desejos_media_3m = sum(sum(v) // 3 for v in desejos_3m.values())
    total_desejos_mes_atual = sum(desejos_atual.values())

    # Assinaturas ativas
    painel_ass = painel_assinaturas(s, hoje)
    assinaturas_out = sorted(
        [
            {
                "nome": it.assinatura.nome,
                "valor": it.assinatura.valor,
                "intervalo_meses": it.assinatura.intervalo_meses,
                "custo_mensal": it.assinatura.valor // it.assinatura.intervalo_meses,
            }
            for it in painel_ass.ativas
        ],
        key=lambda x: -x["custo_mensal"],
    )

    # Parcelas futuras
    vp = visao_parcelas(s, hoje)
    prox_6m = [m for m in vp.meses if not m.passado][:6]
    terminando_3m = [
        {
            "descricao": c.descricao,
            "cartao": c.cartao,
            "valor_parcela": c.valor_parcela,
            "restantes": c.restantes,
            "ultimo_mes": c.ultimo_mes,
        }
        for c in vp.compras
        if c.restantes <= 3
    ]

    return {
        "metas_voluntarias": {
            "total_pendente_ate_pior_dia": total_voluntarias_ate_pior_dia,
            "total_mensal": total_voluntarias_mensal,
            "itens": voluntarias,
        },
        "provisoes_anuais": {
            "total_mensal": total_provisoes_mensal,
            "nota": "Provisões anuais (IPTU/IPVA/seguro) não são pausadas automaticamente no passo 1.",
            "itens": provisoes,
        },
        "desejos": {
            "total_mes_atual": total_desejos_mes_atual,
            "total_media_3m": total_desejos_media_3m,
            "maiores_categorias": desejos_lista,
        },
        "assinaturas": {
            "qtd_ativas": painel_ass.qtd_ativas,
            "custo_mensal": painel_ass.custo_mensal,
            "custo_anual": painel_ass.custo_anual,
            "itens": assinaturas_out[:12],
        },
        "parcelas": {
            "total_a_pagar": vp.total_a_pagar,
            "qtd_compras": vp.qtd_compras,
            "proximos_6_meses": [
                {"competencia": m.competencia, "total": m.total, "ultimas": m.ultimas}
                for m in prox_6m
            ],
            "terminando_em_3_meses": terminando_3m,
        },
    }


def _coletar_investimentos(carteira, perfil: PerfilConsultor) -> dict[str, Any]:
    classes_out = [
        {
            "classe": c.classe,
            "saldo": c.saldo,
            "custo": c.custo,
            "lucro_nao_realizado": c.rent_brl,
            "pct_atual": float(c.pct_atual),
        }
        for c in carteira.classes
        if c.saldo > 0
    ]
    ativos_out = []
    for a in sorted(carteira.ativos, key=lambda x: -x.saldo):
        if a.saldo <= 0:
            continue
        atv = a.ativo
        liquidez = perfil.rf_tem_liquidez_confirmada(atv.codigo, atv.nome) or (
            atv.classe in ("acao", "fii", "etf", "cripto", "exterior")
        )
        ativos_out.append({
            "codigo": atv.codigo,
            "nome": atv.nome,
            "classe": atv.classe,
            "alocacao": atv.alocacao,
            "saldo": a.saldo,
            "custo": a.custo,
            "lucro_nao_realizado": a.rent_brl,
            "vencimento": atv.vencimento.isoformat() if atv.vencimento else None,
            "indexador": atv.indexador,
            "taxa": str(atv.taxa) if atv.taxa is not None else None,
            "liquidez_confirmada": liquidez,
            "tributacao_resumo": _tributacao_resumo(atv),
        })

    return {
        "patrimonio": carteira.patrimonio,
        "aplicado": carteira.aplicado,
        "lucro_nao_realizado": carteira.lucro_nao_realizado,
        "reserva_posicoes_saldo": carteira.reserva_saldo,
        "oportunidade_posicoes_saldo": carteira.oportunidade_saldo,
        "classes": classes_out,
        "ativos": ativos_out,
    }


def gerar_raio_x(
    s: Session,
    hoje: date,
    perfil: PerfilConsultor,
    *,
    horizonte_dias: int = 60,
    horizonte_meses: int = 12,
    perfil_carregado: bool = False,
) -> dict[str, Any]:
    """Consolida todo o estado financeiro do banco em JSON serializável, sem modificar o banco."""
    competencia = competencia_de(hoje)
    merc = dados_mercado(s, hoje)
    cdi_aa = merc.cdi_aa_pct if merc.cdi_aa_pct is not None else perfil.cdi_aa_fallback_pct
    cdi_am = _cdi_mensal(cdi_aa)

    carteira = resumo_carteira(s, hoje, None)
    contas_dict, reserva_dict, caixinhas_soma, _ = _coletar_contas_e_reserva(
        s, hoje, competencia, perfil, carteira
    )
    cartoes_list = _coletar_cartoes(s, hoje, competencia)
    fluxo = _coletar_fluxo_diario(s, hoje, horizonte_dias, caixinhas_soma)
    projecao = _coletar_projecao_mensal(s, hoje, competencia, horizonte_meses)

    pior_dia = date.fromisoformat(fluxo["pior_dia_livre"])
    alavancas = _coletar_alavancas(s, hoje, competencia, pior_dia)

    # Obrigações próximas + DARFs pendentes
    itens_pagar = a_pagar(s, hoje, dias=horizonte_dias)
    darfs_abertos = [
        {
            "competencia": d.competencia,
            "codigo": d.codigo,
            "rotulo": d.rotulo,
            "valor": d.valor,
            "vencimento": d.vencimento.isoformat(),
            "vencido": d.vencido,
        }
        for d in apuracao_darf(s, hoje)
        if d.situacao == "pagar"
    ]

    alertas = central_alertas(s, competencia, hoje)

    return {
        "meta": {
            "hoje": hoje.isoformat(),
            "competencia_atual": competencia,
            "cdi_aa_pct": float(cdi_aa),
            "cdi_am_pct": float(cdi_am),
            "cdi_do_banco": merc.cdi_aa_pct is not None,
            "perfil_carregado": perfil_carregado,
            "piso_reserva": perfil.piso_reserva_centavos,
            "caixinhas_intocaveis": list(perfil.caixinhas_intocaveis),
            "despesas_inegociaveis": list(perfil.despesas_inegociaveis),
        },
        "contas": contas_dict,
        "reserva": reserva_dict,
        "cartoes": cartoes_list,
        "fluxo_diario": fluxo,
        "projecao_mensal": projecao,
        "obrigacoes": {
            "a_pagar": [
                {
                    "data": it.data.isoformat(),
                    "descricao": it.descricao,
                    "valor": it.valor,
                    "conta": it.conta_nome,
                    "atrasado": it.atrasado,
                    "eh_fatura": it.fatura_id is not None,
                }
                for it in itens_pagar
            ],
            "darfs_pendentes": darfs_abertos,
        },
        "alavancas": alavancas,
        "investimentos": _coletar_investimentos(carteira, perfil),
        "alertas": [
            {"nivel": a.nivel, "titulo": a.titulo, "texto": a.texto}
            for a in alertas
        ],
    }
