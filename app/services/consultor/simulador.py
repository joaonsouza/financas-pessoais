"""Simulador financeiro determinístico para comparação de estratégias de caixa e crédito."""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from math import ceil
from typing import Any

from app.core.dinheiro import formatar_reais
from app.services.consultor.perfil import PerfilConsultor

UM = Decimal(1)
CEM = Decimal(100)
IOF_FIXO = Decimal("0.0038")
IOF_DIARIO = Decimal("0.000082")
IOF_TETO_DIARIO = Decimal("0.03")
IOF_DIAS_MAX = 365
IR_RESERVA_APROX = Decimal("0.15")


def _arredondar(valor: Decimal) -> int:
    return int(valor.quantize(UM, rounding=ROUND_HALF_UP))


def calcular_iof_credito(principal: int, dias: int) -> int:
    """IOF PF em operações de crédito: 0,38% fixo + 0,0082%/dia (teto diário 3,00% / 365 dias)."""
    if principal <= 0:
        return 0
    dias_efetivos = max(0, min(dias, IOF_DIAS_MAX))
    aliq_diaria = min(IOF_TETO_DIARIO, IOF_DIARIO * Decimal(dias_efetivos))
    return _arredondar(Decimal(principal) * (IOF_FIXO + aliq_diaria))


def calcular_iof_price(principal: int, parcelas: int) -> int:
    """IOF aproximado sobre crédito parcelado (0,38% fixo + diário proporcional a cada amortização mensal)."""
    if principal <= 0 or parcelas <= 0:
        return 0
    fixo = Decimal(principal) * IOF_FIXO
    amort = Decimal(principal) / Decimal(parcelas)
    diario = Decimal(0)
    for k in range(1, parcelas + 1):
        dias_k = min(30 * k, IOF_DIAS_MAX)
        diario += amort * min(IOF_TETO_DIARIO, IOF_DIARIO * Decimal(dias_k))
    return _arredondar(fixo + diario)


def simular_price(principal: int, taxa_am_pct: Decimal, parcelas: int) -> dict[str, int]:
    """Financiamento Tabela Price com IOF embutido no principal financiado."""
    if principal <= 0 or parcelas <= 0:
        return {"principal": 0, "iof": 0, "parcela": 0, "total_pago": 0, "total_juros": 0, "custo_juros_iof": 0}
    iof = calcular_iof_price(principal, parcelas)
    pv = principal + iof
    i = taxa_am_pct / CEM
    if i <= 0:
        parcela = ceil(pv / parcelas)
    else:
        fator = (UM + i) ** parcelas
        pmt = Decimal(pv) * i * fator / (fator - UM)
        parcela = _arredondar(pmt)
    total_pago = parcela * parcelas
    total_juros = max(0, total_pago - pv)
    return {
        "principal": principal,
        "iof": iof,
        "parcela": parcela,
        "total_pago": total_pago,
        "total_juros": total_juros,
        "custo_juros_iof": total_juros + iof,
    }


def simular_cheque_especial(
    principal: int,
    taxa_am_pct: Decimal,
    dias: int,
    *,
    dias_sem_juros: int = 0,
    cobra_retroativo: bool = True,
) -> dict[str, int]:
    """Cheque especial pró-rata por dia, modelando carência sem juros com ou sem cobrança retroativa."""
    if principal <= 0 or dias <= 0:
        return {"principal": 0, "dias": 0, "dias_cobrados": 0, "juros": 0, "iof": 0, "custo_juros_iof": 0}
    if dias <= dias_sem_juros:
        dias_cobrados = 0
    elif cobra_retroativo:
        dias_cobrados = dias
    else:
        dias_cobrados = dias - dias_sem_juros

    if dias_cobrados == 0 or taxa_am_pct <= 0:
        juros = 0
    else:
        i_am = float(taxa_am_pct) / 100.0
        taxa_dia = Decimal(str((1.0 + i_am) ** (1.0 / 30.0) - 1.0))
        juros = _arredondar(Decimal(principal) * ((UM + taxa_dia) ** dias_cobrados - UM))

    iof = calcular_iof_credito(principal, dias)
    return {
        "principal": principal,
        "dias": dias,
        "dias_cobrados": dias_cobrados,
        "juros": juros,
        "iof": iof,
        "custo_juros_iof": juros + iof,
    }


def _custo_oportunidade_cdi(valor_usado: int, cdi_am_pct: Decimal, sobra_mensal: int) -> tuple[int, int | None]:
    """Estimativa de rendimento líquido perdido (85% do CDI mensal) durante reposição linear."""
    if valor_usado <= 0:
        return 0, 0
    taxa_liq_am = (cdi_am_pct / CEM) * (UM - IR_RESERVA_APROX)
    if sobra_mensal > 0:
        meses = ceil(valor_usado / sobra_mensal)
        meses_calc = meses
    else:
        meses = None
        meses_calc = 12  # referência de 12 meses quando não há sobra projetada
    saldo_medio_ausente = Decimal(valor_usado) / Decimal(2)
    custo = _arredondar(saldo_medio_ausente * ((UM + taxa_liq_am) ** meses_calc - UM))
    return custo, meses


def _cenario(
    *,
    cid: str,
    titulo: str,
    valor_alvo: int,
    valor_coberto: int,
    custo_juros_iof: int,
    custo_oportunidade: int,
    uso_reserva: int,
    reserva_atual: int,
    piso_reserva: int,
    usa_investimentos: bool,
    parcela_mensal: int,
    meses_para_normalizar: int | None,
    risco_bola_de_neve: bool,
    taxas_estimadas: bool,
    alertas: list[str],
    passos: list[str],
    detalhes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    falta = max(0, valor_alvo - valor_coberto)
    reserva_final = max(0, reserva_atual - uso_reserva)
    item = {
        "id": cid,
        "titulo": titulo,
        "cobre_total": falta == 0,
        "valor_coberto": valor_coberto,
        "falta_cobrir": falta,
        "custo_juros_iof": custo_juros_iof,
        "custo_oportunidade": custo_oportunidade,
        "custo_economico_total": custo_juros_iof + custo_oportunidade,
        "uso_reserva": uso_reserva,
        "reserva_final": reserva_final,
        "respeita_piso": reserva_final >= piso_reserva,
        "usa_investimentos": usa_investimentos,
        "parcela_mensal": parcela_mensal,
        "meses_para_normalizar": meses_para_normalizar,
        "risco_bola_de_neve": risco_bola_de_neve,
        "taxas_estimadas": taxas_estimadas,
        "alertas": alertas,
        "passos": passos,
    }
    if detalhes:
        item["detalhes"] = detalhes
    return item


def _resolver_contexto_credito(
    raio_x: dict[str, Any],
    perfil: PerfilConsultor,
    *,
    conta_cheque: str | None,
    cartao_fatura: str | None,
    taxa_parcelamento_am_pct: Decimal | None,
    taxa_cheque_especial_am_pct: Decimal | None,
    dias_sem_juros_cheque: int | None,
    taxa_rotativo_am_pct: Decimal | None,
    taxa_emprestimo_am_pct: Decimal | None,
) -> dict[str, Any]:
    fluxo = raio_x["fluxo_diario"]
    janelas_conta = fluxo.get("janelas_negativas_por_conta") or []

    if conta_cheque is None:
        if janelas_conta:
            pior_j = max(janelas_conta, key=lambda j: j["pico_deficit"])
            conta_cheque = pior_j.get("conta")
        else:
            livres = fluxo.get("livre_por_conta_no_pior_dia") or {}
            negativas = [(nome, val) for nome, val in livres.items() if val < 0]
            if negativas:
                conta_cheque = min(negativas, key=lambda x: x[1])[0]

    faturas_janela = (fluxo.get("faturas_na_janela_deficit") or {}).get("itens") or []
    if cartao_fatura is None and faturas_janela:
        maior_fat = max(faturas_janela, key=lambda f: f["falta_pagar"])
        cartao_fatura = maior_fat.get("cartao")

    cfg_cheque = perfil.config_conta(conta_cheque)
    cfg_cartao = perfil.config_conta(cartao_fatura)
    ref = perfil.taxas_referencia

    if taxa_cheque_especial_am_pct is not None:
        tx_cheque, est_cheque = taxa_cheque_especial_am_pct, False
    elif cfg_cheque and cfg_cheque.cheque_especial_am_pct is not None:
        tx_cheque, est_cheque = cfg_cheque.cheque_especial_am_pct, False
    else:
        tx_cheque, est_cheque = ref.cheque_especial_am_pct, True

    if dias_sem_juros_cheque is not None:
        dias_sj = dias_sem_juros_cheque
    elif cfg_cheque and cfg_cheque.cheque_especial_dias_sem_juros is not None:
        dias_sj = cfg_cheque.cheque_especial_dias_sem_juros
    else:
        dias_sj = ref.cheque_especial_dias_sem_juros

    cobra_retro = (
        cfg_cheque.cheque_especial_cobra_retroativo
        if (cfg_cheque and cfg_cheque.cheque_especial_cobra_retroativo is not None)
        else ref.cheque_especial_cobra_retroativo
    )
    limite_cheque = cfg_cheque.limite_cheque_especial_centavos if cfg_cheque else None

    if taxa_parcelamento_am_pct is not None:
        tx_parc, est_parc = taxa_parcelamento_am_pct, False
    elif cfg_cartao and cfg_cartao.parcelamento_fatura_am_pct is not None:
        tx_parc, est_parc = cfg_cartao.parcelamento_fatura_am_pct, False
    else:
        tx_parc, est_parc = ref.parcelamento_fatura_am_pct, True

    if taxa_rotativo_am_pct is not None:
        tx_rot, est_rot = taxa_rotativo_am_pct, False
    elif cfg_cartao and cfg_cartao.rotativo_am_pct is not None:
        tx_rot, est_rot = cfg_cartao.rotativo_am_pct, False
    else:
        tx_rot, est_rot = ref.rotativo_am_pct, True

    if taxa_emprestimo_am_pct is not None:
        tx_emp, est_emp, emp_elegivel = taxa_emprestimo_am_pct, False, True
    else:
        tx_emp = ref.emprestimo_pessoal_am_pct
        est_emp = not perfil.emprestimo_pessoal_disponivel
        emp_elegivel = perfil.emprestimo_pessoal_disponivel

    return {
        "conta_cheque": conta_cheque,
        "cartao_fatura": cartao_fatura,
        "tx_cheque": tx_cheque,
        "est_cheque": est_cheque,
        "dias_sem_juros": dias_sj,
        "cobra_retroativo": cobra_retro,
        "limite_cheque": limite_cheque,
        "tx_parcelamento": tx_parc,
        "est_parcelamento": est_parc,
        "tx_rotativo": tx_rot,
        "est_rotativo": est_rot,
        "tx_emprestimo": tx_emp,
        "est_emprestimo": est_emp,
        "emprestimo_elegivel": emp_elegivel,
    }


def _escolher_melhor_price(
    valor: int,
    taxa_am: Decimal,
    prazos: tuple[int, ...],
    sobra_mensal: int,
) -> tuple[int, dict[str, int], bool]:
    """Escolhe o menor prazo cuja parcela caiba na sobra mensal; se nenhum couber, retorna o maior prazo com alerta."""
    ordenados = sorted(set(p for p in prazos if p > 0)) or [6]
    melhor_sem_bola = None
    ultimo = None
    for n in ordenados:
        res = simular_price(valor, taxa_am, n)
        cabe = sobra_mensal > 0 and res["parcela"] <= sobra_mensal
        ultimo = (n, res, not cabe)
        if cabe and melhor_sem_bola is None:
            melhor_sem_bola = (n, res, False)
    return melhor_sem_bola if melhor_sem_bola is not None else ultimo


def simular_estrategias(
    raio_x: dict[str, Any],
    perfil: PerfilConsultor,
    *,
    valor_cobertura: int | None = None,
    dias_negativo: int | None = None,
    conta_cheque: str | None = None,
    cartao_fatura: str | None = None,
    parcelas_fatura: tuple[int, ...] = (2, 3, 6, 10, 12),
    taxa_parcelamento_am_pct: Decimal | None = None,
    taxa_cheque_especial_am_pct: Decimal | None = None,
    dias_sem_juros_cheque: int | None = None,
    taxa_rotativo_am_pct: Decimal | None = None,
    taxa_emprestimo_am_pct: Decimal | None = None,
    incluir_pausa_metas: bool = True,
    corte_desejos_pct: int = 0,
) -> dict[str, Any]:
    """Compara deterministicamente estratégias para cobrir um déficit de caixa."""
    fluxo = raio_x["fluxo_diario"]
    proj = raio_x["projecao_mensal"]
    reserva = raio_x["reserva"]
    contas = raio_x["contas"]
    alavancas = raio_x["alavancas"]
    investimentos = raio_x["investimentos"]
    cdi_am = Decimal(str(raio_x["meta"]["cdi_am_pct"]))

    # 1. Valor alvo de cobertura (sempre medido sobre saldo Livre consolidado, sem dupla contagem com caixinhas)
    modo_manual = valor_cobertura is not None
    if valor_cobertura is None:
        valor_alvo = int(fluxo.get("pico_deficit_livre", 0))
        if valor_alvo == 0:
            pontos_2m = (proj.get("pontos_futuros") or [])[:2]
            piores = [p["saldo_estimado"] for p in pontos_2m if p.get("saldo_estimado") is not None]
            if piores and min(piores) < 0:
                valor_alvo = -min(piores)
    else:
        valor_alvo = max(0, int(valor_cobertura))

    # 2. Dias de cheque especial e se o saldo zera no horizonte
    janelas_conta = fluxo.get("janelas_negativas_por_conta") or []
    janelas_livre = fluxo.get("janelas_negativas_livre") or []
    if dias_negativo is not None:
        dias_ce = max(1, int(dias_negativo))
        ce_zera = dias_ce <= 15
    elif janelas_conta:
        pior_j = max(janelas_conta, key=lambda j: j["pico_deficit"])
        dias_ce = max(1, int(pior_j["dias"]))
        ce_zera = bool(pior_j.get("zera_no_horizonte", False))
    elif janelas_livre:
        pior_j = max(janelas_livre, key=lambda j: j["pico_deficit"])
        dias_ce = max(1, int(pior_j["dias"]))
        ce_zera = bool(pior_j.get("zera_no_horizonte", False))
    else:
        dias_ce = 30
        ce_zera = False

    ctx = _resolver_contexto_credito(
        raio_x,
        perfil,
        conta_cheque=conta_cheque,
        cartao_fatura=cartao_fatura,
        taxa_parcelamento_am_pct=taxa_parcelamento_am_pct,
        taxa_cheque_especial_am_pct=taxa_cheque_especial_am_pct,
        dias_sem_juros_cheque=dias_sem_juros_cheque,
        taxa_rotativo_am_pct=taxa_rotativo_am_pct,
        taxa_emprestimo_am_pct=taxa_emprestimo_am_pct,
    )

    # Sobra mensal disponível para amortização/reposição nos meses seguintes
    sobra_base = max(0, int(proj.get("sobra_mensal_estrutural_estimada", 0)))
    pausa_metas_mensal = int(alavancas["metas_voluntarias"]["total_mensal"]) if incluir_pausa_metas else 0
    base_desejos = int(alavancas["desejos"]["total_media_3m"]) or int(alavancas["desejos"]["total_mes_atual"])
    economia_desejos_mensal = (base_desejos * max(0, min(100, corte_desejos_pct))) // 100
    sobra_mensal = sobra_base + pausa_metas_mensal + economia_desejos_mensal

    pausa_metas_imediata = (
        int(alavancas["metas_voluntarias"]["total_pendente_ate_pior_dia"]) if incluir_pausa_metas else 0
    )
    caixinhas_disp = int(contas.get("caixinhas_disponiveis_total", 0))
    reserva_atual = int(reserva["atual"])
    piso_reserva = int(reserva["piso"])
    excedente_reserva = int(reserva["excedente_acima_piso"])
    transferivel_entre_contas = int(fluxo.get("sobra_livre_outras_contas", 0))

    faturas_janela_total = int((fluxo.get("faturas_na_janela_deficit") or {}).get("total", 0))
    if faturas_janela_total > 0:
        teto_fatura = faturas_janela_total
        fatura_hipotetica = False
    else:
        teto_fatura = valor_alvo
        fatura_hipotetica = True

    limite_cheque = ctx["limite_cheque"]

    cenarios: list[dict[str, Any]] = []

    # Cenário 1: Alavancas custo zero
    coberto_c1 = min(valor_alvo, pausa_metas_imediata)
    passos_c1: list[str] = []
    if transferivel_entre_contas > 0:
        passos_c1.append(
            f"Transferir R$ {transferivel_entre_contas / 100:,.2f} de saldo Livre sobrando em outra conta corrente (sem custo)."
        )
    if coberto_c1 > 0:
        passos_c1.append(
            f"Pausar aportes voluntários de metas agendados antes do pior dia (libera R$ {coberto_c1 / 100:,.2f})."
        )
    if economia_desejos_mensal > 0:
        passos_c1.append(
            f"Reduzir Desejos em {corte_desejos_pct}% nos próximos meses (+R$ {economia_desejos_mensal / 100:,.2f}/mês na sobra)."
        )
    if not passos_c1:
        passos_c1.append("Sem metas voluntárias pendentes antes do pico de déficit para pausar.")

    cenarios.append(_cenario(
        cid="alavancas_custo_zero",
        titulo="Só alavancas de custo zero (pausar metas voluntárias)",
        valor_alvo=valor_alvo,
        valor_coberto=coberto_c1,
        custo_juros_iof=0,
        custo_oportunidade=0,
        uso_reserva=0,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=0,
        meses_para_normalizar=0 if coberto_c1 >= valor_alvo else None,
        risco_bola_de_neve=False,
        taxas_estimadas=False,
        alertas=[] if coberto_c1 >= valor_alvo else ["Não cobre o déficit sozinho; combine com outros recursos."],
        passos=passos_c1,
    ))

    # Cenário 2: Caixinhas não-reserva / reserva de oportunidade
    coberto_c2 = min(valor_alvo, caixinhas_disp)
    custo_op_c2, meses_c2 = _custo_oportunidade_cdi(coberto_c2, cdi_am, sobra_mensal)
    cenarios.append(_cenario(
        cid="caixinhas_e_oportunidade",
        titulo="Usar caixinhas disponíveis / reserva de oportunidade",
        valor_alvo=valor_alvo,
        valor_coberto=coberto_c2,
        custo_juros_iof=0,
        custo_oportunidade=custo_op_c2,
        uso_reserva=0,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=0,
        meses_para_normalizar=meses_c2,
        risco_bola_de_neve=False,
        taxas_estimadas=False,
        alertas=[] if coberto_c2 >= valor_alvo else ["Saldo em caixinhas disponíveis/oportunidade não cobre 100%."],
        passos=[f"Resgatar R$ {coberto_c2 / 100:,.2f} de caixinhas não-intocáveis / oportunidade (sem mexer na reserva)."]
        if coberto_c2 > 0 else ["Sem saldo disponível em caixinhas fora da reserva."],
    ))

    # Cenário 3: Excedente da reserva de emergência (respeitando piso)
    coberto_c3 = min(valor_alvo, excedente_reserva)
    custo_op_c3, meses_c3 = _custo_oportunidade_cdi(coberto_c3, cdi_am, sobra_mensal)
    alertas_c3: list[str] = []
    if excedente_reserva == 0:
        alertas_c3.append(f"Reserva atual já está no piso ou abaixo de R$ {piso_reserva / 100:,.2f}.")
    elif coberto_c3 < valor_alvo:
        alertas_c3.append("Excedente acima do piso não cobre todo o déficit.")
    if meses_c3 is None and coberto_c3 > 0:
        alertas_c3.append("Sem sobra mensal estrutural projetada para repor a reserva automaticamente.")
    cenarios.append(_cenario(
        cid="reserva_ate_piso",
        titulo=f"Usar excedente da reserva (piso {formatar_reais(piso_reserva)})",
        valor_alvo=valor_alvo,
        valor_coberto=coberto_c3,
        custo_juros_iof=0,
        custo_oportunidade=custo_op_c3,
        uso_reserva=coberto_c3,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=0,
        meses_para_normalizar=meses_c3,
        risco_bola_de_neve=False,
        taxas_estimadas=False,
        alertas=alertas_c3,
        passos=[
            f"Usar R$ {coberto_c3 / 100:,.2f} da reserva mantendo piso de R$ {piso_reserva / 100:,.2f}.",
            (f"Repor em ~{meses_c3} meses com sobra mensal de R$ {sobra_mensal / 100:,.2f}."
             if meses_c3 else "Definir cortes mensais para recompor a reserva."),
        ] if coberto_c3 > 0 else ["Nenhum valor sacado para não cruzar o piso da reserva."],
    ))

    # Cenário 4: Parcelamento de fatura (para cada prazo N)
    principal_fatura_puro = min(valor_alvo, teto_fatura)
    for n in sorted(set(p for p in parcelas_fatura if p > 0)):
        res_p = simular_price(principal_fatura_puro, ctx["tx_parcelamento"], n)
        bola = res_p["parcela"] > sobra_mensal if principal_fatura_puro > 0 else False
        alertas_p: list[str] = []
        if ctx["est_parcelamento"]:
            alertas_p.append(f"Taxa estimada ({ctx['tx_parcelamento']}% a.m.); confirme no app do cartão.")
        if fatura_hipotetica and principal_fatura_puro > 0:
            alertas_p.append("Sem faturas abertas na janela: simulação hipotética sobre o valor informado.")
        elif principal_fatura_puro < valor_alvo:
            alertas_p.append(
                f"Limitado ao total de faturas na janela (R$ {teto_fatura / 100:,.2f}); gastos fora do cartão não parcelam na fatura."
            )
        if bola:
            alertas_p.append(
                f"Parcela de R$ {res_p['parcela'] / 100:,.2f} supera a sobra mensal estimada (R$ {sobra_mensal / 100:,.2f}): risco de bola de neve."
            )
        cenarios.append(_cenario(
            cid=f"parcelamento_fatura_{n}x",
            titulo=f"Parcelar fatura em {n}x ({ctx['tx_parcelamento']}% a.m.)",
            valor_alvo=valor_alvo,
            valor_coberto=principal_fatura_puro,
            custo_juros_iof=res_p["custo_juros_iof"],
            custo_oportunidade=0,
            uso_reserva=0,
            reserva_atual=reserva_atual,
            piso_reserva=piso_reserva,
            usa_investimentos=False,
            parcela_mensal=res_p["parcela"],
            meses_para_normalizar=n if principal_fatura_puro > 0 else 0,
            risco_bola_de_neve=bola,
            taxas_estimadas=ctx["est_parcelamento"],
            alertas=alertas_p,
            passos=[
                f"Parcelar R$ {principal_fatura_puro / 100:,.2f} da fatura em {n}x de R$ {res_p['parcela'] / 100:,.2f} "
                f"(juros R$ {res_p['total_juros'] / 100:,.2f} + IOF R$ {res_p['iof'] / 100:,.2f})."
            ],
            detalhes={"taxa_am_pct": float(ctx["tx_parcelamento"]), **res_p},
        ))

    # Cenário 5: Cheque especial
    principal_ce = min(valor_alvo, limite_cheque) if limite_cheque is not None else valor_alvo
    res_ce = simular_cheque_especial(
        principal_ce,
        ctx["tx_cheque"],
        dias_ce,
        dias_sem_juros=ctx["dias_sem_juros"],
        cobra_retroativo=ctx["cobra_retroativo"],
    )
    bola_ce = (not ce_zera) or (principal_ce > sobra_mensal and dias_ce >= 25)
    alertas_ce: list[str] = []
    if ctx["est_cheque"]:
        alertas_ce.append(f"Taxa estimada ({ctx['tx_cheque']}% a.m.); confirme a taxa do seu banco.")
    if limite_cheque is None:
        alertas_ce.append("Limite de cheque especial não configurado em data/perfil_consultor.json.")
    elif principal_ce < valor_alvo:
        alertas_ce.append(f"Excede o limite de cheque especial configurado (R$ {limite_cheque / 100:,.2f}).")
    if ctx["dias_sem_juros"] > 0 and dias_ce <= ctx["dias_sem_juros"]:
        alertas_ce.append(
            f"Dentro da carência de {ctx['dias_sem_juros']} dias sem juros (IOF ainda pode incidir); se passar 1 dia, pode cobrar juros retroativos."
        )
    elif ctx["dias_sem_juros"] > 0 and dias_ce > ctx["dias_sem_juros"] and ctx["cobra_retroativo"]:
        alertas_ce.append(
            f"Passou dos {ctx['dias_sem_juros']} dias sem juros: cobrança retroativa sobre todos os {dias_ce} dias."
        )
    if bola_ce:
        alertas_ce.append("Risco de rolagem no cheque especial (~8% a.m.) se a próxima receita não zerar o negativo.")

    cenarios.append(_cenario(
        cid="cheque_especial",
        titulo=f"Cheque especial por {dias_ce} dias ({ctx['tx_cheque']}% a.m.)",
        valor_alvo=valor_alvo,
        valor_coberto=principal_ce,
        custo_juros_iof=res_ce["custo_juros_iof"],
        custo_oportunidade=0,
        uso_reserva=0,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=0,
        meses_para_normalizar=1 if ce_zera else None,
        risco_bola_de_neve=bola_ce,
        taxas_estimadas=ctx["est_cheque"],
        alertas=alertas_ce,
        passos=[
            f"Usar cheque especial de R$ {principal_ce / 100:,.2f} por {dias_ce} dias "
            f"(juros R$ {res_ce['juros'] / 100:,.2f} + IOF R$ {res_ce['iof'] / 100:,.2f})."
        ],
        detalhes={"taxa_am_pct": float(ctx["tx_cheque"]), **res_ce},
    ))

    # Cenário 6: Empréstimo pessoal (referência sempre; compete no passo 4 só se elegível)
    n_emp, res_emp, bola_emp = _escolher_melhor_price(valor_alvo, ctx["tx_emprestimo"], parcelas_fatura, sobra_mensal)
    alertas_emp: list[str] = []
    if not ctx["emprestimo_elegivel"]:
        alertas_emp.append(
            f"Referência comparativa ({ctx['tx_emprestimo']}% a.m.): só entra na recomendação automática se você confirmar crédito disponível."
        )
    if bola_emp and valor_alvo > 0:
        alertas_emp.append("Parcela supera a sobra mensal projetada.")
    cenarios.append(_cenario(
        cid=f"emprestimo_pessoal_{n_emp}x",
        titulo=f"Empréstimo pessoal {n_emp}x ({ctx['tx_emprestimo']}% a.m. — {'disponível' if ctx['emprestimo_elegivel'] else 'referência'})",
        valor_alvo=valor_alvo,
        valor_coberto=valor_alvo,
        custo_juros_iof=res_emp["custo_juros_iof"],
        custo_oportunidade=0,
        uso_reserva=0,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=res_emp["parcela"],
        meses_para_normalizar=n_emp if valor_alvo > 0 else 0,
        risco_bola_de_neve=bola_emp,
        taxas_estimadas=ctx["est_emprestimo"],
        alertas=alertas_emp,
        passos=[
            f"Empréstimo pessoal de R$ {valor_alvo / 100:,.2f} em {n_emp}x de R$ {res_emp['parcela'] / 100:,.2f}."
        ] if valor_alvo > 0 else ["Sem déficit para financiar."],
        detalhes={"taxa_am_pct": float(ctx["tx_emprestimo"]), "elegivel_passo_4": ctx["emprestimo_elegivel"], **res_emp},
    ))

    # Cenário 7: Rotativo do cartão (30 dias — âncora de pior caso)
    res_rot = simular_cheque_especial(principal_fatura_puro, ctx["tx_rotativo"], 30, dias_sem_juros=0)
    cenarios.append(_cenario(
        cid="rotativo_referencia",
        titulo=f"Rotativo do cartão por 30 dias ({ctx['tx_rotativo']}% a.m. — evitar)",
        valor_alvo=valor_alvo,
        valor_coberto=principal_fatura_puro,
        custo_juros_iof=res_rot["custo_juros_iof"],
        custo_oportunidade=0,
        uso_reserva=0,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=0,
        meses_para_normalizar=None,
        risco_bola_de_neve=True if principal_fatura_puro > 0 else False,
        taxas_estimadas=ctx["est_rotativo"],
        alertas=["Pior opção: juros compostos altíssimos; use apenas como referência do que evitar."],
        passos=["Não entrar no rotativo do cartão."],
        detalhes={"taxa_am_pct": float(ctx["tx_rotativo"]), **res_rot},
    ))

    # Cenário 8: Combinação ótima respeitando piso R$ 6.000 e protegendo investimentos
    restante = valor_alvo
    passos_ot: list[str] = []
    alertas_ot: list[str] = []
    taxas_est_ot = False

    if transferivel_entre_contas > 0:
        passos_ot.append(
            f"Passo 0: Transferir R$ {transferivel_entre_contas / 100:,.2f} de saldo Livre entre contas próprias antes dos vencimentos."
        )

    # Passo 1: Metas voluntárias até pior dia
    uso_metas = min(restante, pausa_metas_imediata)
    if uso_metas > 0:
        restante -= uso_metas
        passos_ot.append(f"Passo 1 (custo zero): Pausar metas voluntárias pendentes até o pico (libera R$ {uso_metas / 100:,.2f}).")

    # Passo 2: Caixinhas não-intocáveis / oportunidade
    uso_caixinhas = min(restante, caixinhas_disp)
    if uso_caixinhas > 0:
        restante -= uso_caixinhas
        passos_ot.append(f"Passo 2 (~CDI): Usar R$ {uso_caixinhas / 100:,.2f} de caixinhas disponíveis / oportunidade.")

    # Passo 3: Excedente da reserva acima do piso
    uso_reserva_ot = min(restante, excedente_reserva)
    if uso_reserva_ot > 0:
        restante -= uso_reserva_ot
        passos_ot.append(
            f"Passo 3 (~CDI): Usar R$ {uso_reserva_ot / 100:,.2f} do excedente da reserva "
            f"(mantendo R$ {(reserva_atual - uso_reserva_ot) / 100:,.2f} >= piso de R$ {piso_reserva / 100:,.2f})."
        )

    custo_op_ot, meses_reposicao_ot = _custo_oportunidade_cdi(uso_caixinhas + uso_reserva_ot, cdi_am, sobra_mensal)

    # Passo 4: Crédito apenas para o saldo remanescente (respeitando tetos reais e combinando se necessário)
    custo_credito_ot = 0
    parcela_ot = 0
    meses_credito_ot = 0
    bola_ot = False
    detalhes_credito_ot: list[dict[str, Any]] = []

    if restante > 0:
        # Avalia candidatos elegíveis para alocar `restante`
        candidatos: list[dict[str, Any]] = []

        if ctx["emprestimo_elegivel"]:
            n_e, r_e, b_e = _escolher_melhor_price(restante, ctx["tx_emprestimo"], parcelas_fatura, sobra_mensal)
            candidatos.append({
                "tipo": "emprestimo_pessoal",
                "teto": restante,
                "taxa": ctx["tx_emprestimo"],
                "estimada": ctx["est_emprestimo"],
                "bola": b_e,
                "custo_unitario": r_e["custo_juros_iof"] / max(1, restante),
                "prazo": n_e,
            })

        if teto_fatura > 0:
            amostra_f = min(restante, teto_fatura)
            n_f, r_f, b_f = _escolher_melhor_price(amostra_f, ctx["tx_parcelamento"], parcelas_fatura, sobra_mensal)
            candidatos.append({
                "tipo": "parcelamento_fatura",
                "teto": teto_fatura,
                "taxa": ctx["tx_parcelamento"],
                "estimada": ctx["est_parcelamento"],
                "bola": b_f,
                "custo_unitario": r_f["custo_juros_iof"] / max(1, amostra_f),
                "prazo": n_f,
            })

        teto_ce_real = limite_cheque if limite_cheque is not None else restante
        if teto_ce_real > 0:
            amostra_ce = min(restante, teto_ce_real)
            r_ce = simular_cheque_especial(
                amostra_ce, ctx["tx_cheque"], dias_ce,
                dias_sem_juros=ctx["dias_sem_juros"], cobra_retroativo=ctx["cobra_retroativo"],
            )
            b_ce = (not ce_zera) or (amostra_ce > sobra_mensal and dias_ce >= 25)
            candidatos.append({
                "tipo": "cheque_especial",
                "teto": teto_ce_real,
                "taxa": ctx["tx_cheque"],
                "estimada": ctx["est_cheque"],
                "bola": b_ce,
                "custo_unitario": r_ce["custo_juros_iof"] / max(1, amostra_ce),
                "prazo": 1 if ce_zera else None,
            })

        # Prioriza sem bola de neve primeiro, depois menor custo unitário
        candidatos.sort(key=lambda c: (c["bola"], c["custo_unitario"]))

        sobra_restante_parcela = sobra_mensal
        for cand in candidatos:
            if restante <= 0:
                break
            alocado = min(restante, cand["teto"])
            if alocado <= 0:
                continue

            if cand["tipo"] == "parcelamento_fatura":
                n_sel, r_sel, b_sel = _escolher_melhor_price(alocado, cand["taxa"], parcelas_fatura, sobra_restante_parcela)
                custo_credito_ot += r_sel["custo_juros_iof"]
                parcela_ot += r_sel["parcela"]
                sobra_restante_parcela = max(0, sobra_restante_parcela - r_sel["parcela"])
                meses_credito_ot = max(meses_credito_ot, n_sel)
                bola_ot = bola_ot or b_sel
                taxas_est_ot = taxas_est_ot or cand["estimada"]
                passos_ot.append(
                    f"Passo 4 (crédito): Parcelar R$ {alocado / 100:,.2f} na fatura em {n_sel}x de "
                    f"R$ {r_sel['parcela'] / 100:,.2f} (juros+IOF R$ {r_sel['custo_juros_iof'] / 100:,.2f})."
                )
                detalhes_credito_ot.append({"tipo": "parcelamento_fatura", "valor": alocado, "prazo": n_sel, **r_sel})
            elif cand["tipo"] == "emprestimo_pessoal":
                n_sel, r_sel, b_sel = _escolher_melhor_price(alocado, cand["taxa"], parcelas_fatura, sobra_restante_parcela)
                custo_credito_ot += r_sel["custo_juros_iof"]
                parcela_ot += r_sel["parcela"]
                sobra_restante_parcela = max(0, sobra_restante_parcela - r_sel["parcela"])
                meses_credito_ot = max(meses_credito_ot, n_sel)
                bola_ot = bola_ot or b_sel
                taxas_est_ot = taxas_est_ot or cand["estimada"]
                passos_ot.append(
                    f"Passo 4 (crédito): Empréstimo pessoal de R$ {alocado / 100:,.2f} em {n_sel}x de "
                    f"R$ {r_sel['parcela'] / 100:,.2f} (juros+IOF R$ {r_sel['custo_juros_iof'] / 100:,.2f})."
                )
                detalhes_credito_ot.append({"tipo": "emprestimo_pessoal", "valor": alocado, "prazo": n_sel, **r_sel})
            elif cand["tipo"] == "cheque_especial":
                r_sel = simular_cheque_especial(
                    alocado, cand["taxa"], dias_ce,
                    dias_sem_juros=ctx["dias_sem_juros"], cobra_retroativo=ctx["cobra_retroativo"],
                )
                b_sel = (not ce_zera) or (alocado > sobra_restante_parcela and dias_ce >= 25)
                custo_credito_ot += r_sel["custo_juros_iof"]
                meses_credito_ot = max(meses_credito_ot, 1)
                bola_ot = bola_ot or b_sel
                taxas_est_ot = taxas_est_ot or cand["estimada"]
                passos_ot.append(
                    f"Passo 4 (crédito): Usar cheque especial de R$ {alocado / 100:,.2f} por {dias_ce} dias "
                    f"(juros+IOF R$ {r_sel['custo_juros_iof'] / 100:,.2f})."
                )
                detalhes_credito_ot.append({"tipo": "cheque_especial", "valor": alocado, **r_sel})

            restante -= alocado

    if restante > 0:
        alertas_ot.append(
            f"Ainda faltam R$ {restante / 100:,.2f} mesmo após esgotar excedente da reserva e tetos de crédito."
        )
    if taxas_est_ot:
        alertas_ot.append("Parte do crédito usou taxas de referência estimadas; informe a taxa real do seu banco para refinar.")
    if bola_ot:
        alertas_ot.append("Mesmo combinando recursos, o crédito restante pressiona a sobra mensal (risco de bola de neve).")
    if not passos_ot:
        passos_ot.append("Caixa cobre o horizonte sem necessidade de crédito nem saque da reserva.")

    if meses_reposicao_ot is None and (uso_caixinhas + uso_reserva_ot) > 0:
        meses_norm_ot = None
    else:
        meses_norm_ot = max(meses_reposicao_ot or 0, meses_credito_ot)

    cenario_otimo = _cenario(
        cid="combinacao_otima_respeitando_piso",
        titulo=f"Combinação ótima (piso {formatar_reais(piso_reserva)}, sem investimentos)",
        valor_alvo=valor_alvo,
        valor_coberto=valor_alvo - restante,
        custo_juros_iof=custo_credito_ot,
        custo_oportunidade=custo_op_ot,
        uso_reserva=uso_reserva_ot,
        reserva_atual=reserva_atual,
        piso_reserva=piso_reserva,
        usa_investimentos=False,
        parcela_mensal=parcela_ot,
        meses_para_normalizar=meses_norm_ot,
        risco_bola_de_neve=bola_ot,
        taxas_estimadas=taxas_est_ot,
        alertas=alertas_ot,
        passos=passos_ot,
        detalhes={
            "uso_metas_voluntarias": uso_metas,
            "uso_caixinhas": uso_caixinhas,
            "uso_reserva": uso_reserva_ot,
            "credito_alocado": detalhes_credito_ot,
        },
    )
    cenarios.append(cenario_otimo)

    # Cenário 9 (condicional): Último recurso (abaixo do piso ou resgate de investimentos)
    if restante > 0 or custo_credito_ot > 0 or bola_ot:
        necessidade_extra = valor_alvo - uso_metas - uso_caixinhas - uso_reserva_ot
        reserva_abaixo_piso_disp = max(0, reserva_atual - uso_reserva_ot)
        saque_abaixo_piso = min(necessidade_extra, reserva_abaixo_piso_disp)
        falta_para_invest = max(0, necessidade_extra - saque_abaixo_piso)

        # Seleciona investimentos líquidos em ordem de menor atrito (RF liquidez confirmada → ações ≤ 20k → outros)
        ativos_ord = sorted(
            investimentos.get("ativos") or [],
            key=lambda a: (
                0 if (a["classe"] == "renda_fixa" and a["liquidez_confirmada"]) else
                1 if a["classe"] == "acao" else
                2 if a["liquidez_confirmada"] else 3,
                a["lucro_nao_realizado"],  # menor lucro = menor IR
            ),
        )
        resgate_invest = 0
        ativos_usados: list[str] = []
        for a in ativos_ord:
            if resgate_invest >= falta_para_invest:
                break
            pegar = min(falta_para_invest - resgate_invest, int(a["saldo"]))
            if pegar > 0:
                resgate_invest += pegar
                ativos_usados.append(f"{a['codigo']} (R$ {pegar / 100:,.2f} — {a['tributacao_resumo']})")

        uso_res_total_ur = uso_reserva_ot + saque_abaixo_piso
        coberto_ur = uso_metas + uso_caixinhas + uso_res_total_ur + resgate_invest
        custo_op_ur, meses_ur = _custo_oportunidade_cdi(
            uso_caixinhas + uso_res_total_ur + resgate_invest, cdi_am, sobra_mensal
        )
        economia_juros = custo_credito_ot
        passos_ur: list[str] = []
        if uso_metas > 0:
            passos_ur.append(f"Pausar metas voluntárias (R$ {uso_metas / 100:,.2f}).")
        if uso_caixinhas > 0:
            passos_ur.append(f"Usar caixinhas disponíveis (R$ {uso_caixinhas / 100:,.2f}).")
        if saque_abaixo_piso > 0:
            passos_ur.append(
                f"Romper piso de R$ {piso_reserva / 100:,.2f} sacando mais R$ {saque_abaixo_piso / 100:,.2f} da reserva "
                f"(reserva cai para R$ {(reserva_atual - uso_res_total_ur) / 100:,.2f})."
            )
        if resgate_invest > 0:
            passos_ur.append(
                f"Resgatar R$ {resgate_invest / 100:,.2f} em investimentos: " + "; ".join(ativos_usados) + "."
            )

        alertas_ur = [
            f"Último recurso: economiza R$ {economia_juros / 100:,.2f} em juros/IOF vs combinação ótima, "
            "mas viola o piso da reserva e/ou exige resgate de investimentos."
        ]
        cenarios.append(_cenario(
            cid="ultimo_recurso_abaixo_piso_ou_investimentos",
            titulo="Último recurso (romper piso da reserva e/ou resgatar investimentos)",
            valor_alvo=valor_alvo,
            valor_coberto=min(valor_alvo, coberto_ur),
            custo_juros_iof=0,
            custo_oportunidade=custo_op_ur,
            uso_reserva=uso_res_total_ur,
            reserva_atual=reserva_atual,
            piso_reserva=piso_reserva,
            usa_investimentos=resgate_invest > 0,
            parcela_mensal=0,
            meses_para_normalizar=meses_ur,
            risco_bola_de_neve=False,
            taxas_estimadas=False,
            alertas=alertas_ur,
            passos=passos_ur,
            detalhes={
                "economia_juros_vs_otima": economia_juros,
                "saque_abaixo_piso": saque_abaixo_piso,
                "resgate_investimentos": resgate_invest,
                "ativos_sugeridos": ativos_usados,
            },
        ))

    return {
        "parametros": {
            "valor_alvo": valor_alvo,
            "valor_manual": modo_manual,
            "dias_negativo": dias_ce,
            "cheque_zera_no_horizonte": ce_zera,
            "conta_cheque": ctx["conta_cheque"],
            "cartao_fatura": ctx["cartao_fatura"],
            "teto_fatura_janela": faturas_janela_total,
            "limite_cheque_especial": limite_cheque,
            "sobra_mensal_disponivel": sobra_mensal,
            "piso_reserva": piso_reserva,
            "taxas_usadas": {
                "cheque_especial_am_pct": float(ctx["tx_cheque"]),
                "cheque_estimada": ctx["est_cheque"],
                "cheque_dias_sem_juros": ctx["dias_sem_juros"],
                "cheque_cobra_retroativo": ctx["cobra_retroativo"],
                "parcelamento_fatura_am_pct": float(ctx["tx_parcelamento"]),
                "parcelamento_estimada": ctx["est_parcelamento"],
                "rotativo_am_pct": float(ctx["tx_rotativo"]),
                "rotativo_estimada": ctx["est_rotativo"],
                "emprestimo_pessoal_am_pct": float(ctx["tx_emprestimo"]),
                "emprestimo_elegivel": ctx["emprestimo_elegivel"],
            },
        },
        "recomendado_id": cenario_otimo["id"],
        "cenarios": cenarios,
    }
