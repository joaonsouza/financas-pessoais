"""Testes unitários do motor consultor financeiro (perfil, raio-X, simulador e CLI somente leitura)."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.db import Base, criar_engine
from app.models import (
    Ativo,
    Caixinha,
    Categoria,
    Conta,
    Fatura,
    Lancamento,
    Meta,
    MovimentoCaixinha,
    OperacaoInvest,
    Recorrencia,
)
from app.services.consultor import (
    ConfigCreditoConta,
    PerfilConsultor,
    TaxasReferencia,
    abrir_sessao_ro,
    calcular_iof_credito,
    carregar_perfil,
    gerar_raio_x,
    gerar_template_perfil,
    simular_cheque_especial,
    simular_estrategias,
    simular_price,
)

HOJE = date(2026, 11, 10)


def _criar_db_arquivo(tmp_path: Path) -> Path:
    caminho = tmp_path / "teste_ro.db"
    eng = criar_engine(f"sqlite:///{caminho}")
    Base.metadata.create_all(eng)
    fab = sessionmaker(eng, expire_on_commit=False)
    with fab() as s:
        s.add(Conta(nome="Itaú", tipo="corrente", saldo_inicial=500_000, data_saldo_inicial=date(2026, 1, 1)))
        s.add(Conta(nome="Nubank", tipo="cartao", saldo_inicial=0, data_saldo_inicial=date(2026, 1, 1),
                    limite=1_500_000, dia_fechamento=5, dia_vencimento=15))
        s.commit()
    eng.dispose()
    return caminho


# ---------- Task 1: perfil e conexão somente leitura ----------


def test_carregar_perfil_sem_arquivo_usa_defaults(tmp_path):
    perfil, carregado = carregar_perfil(tmp_path / "inexistente.json")
    assert carregado is False
    assert perfil.piso_reserva_centavos == 600_000
    assert perfil.proteger_investimentos is True
    assert perfil.emprestimo_pessoal_disponivel is False
    assert perfil.taxas_referencia.cheque_especial_am_pct == Decimal("8.0")


def test_carregar_perfil_customizado_e_init_perfil(tmp_path):
    db_path = _criar_db_arquivo(tmp_path)
    perfil_path = tmp_path / "perfil.json"

    with abrir_sessao_ro(db_path) as s:
        criado = gerar_template_perfil(s, perfil_path)
        assert criado == perfil_path
        with pytest.raises(FileExistsError):
            gerar_template_perfil(s, perfil_path, forcar=False)
        gerar_template_perfil(s, perfil_path, forcar=True)

    dados = json.loads(perfil_path.read_text(encoding="utf-8"))
    assert "Itaú" in dados["contas_credito"]
    assert "Nubank" in dados["contas_credito"]

    dados["piso_reserva_centavos"] = 750_000
    dados["contas_credito"]["Itaú"]["cheque_especial_dias_sem_juros"] = 10
    dados["contas_credito"]["Itaú"]["limite_cheque_especial_centavos"] = 400_000
    dados["contas_credito"]["Nubank"]["parcelamento_fatura_am_pct"] = 5.9
    perfil_path.write_text(json.dumps(dados), encoding="utf-8")

    perfil, carregado = carregar_perfil(perfil_path)
    assert carregado is True
    assert perfil.piso_reserva_centavos == 750_000
    assert perfil.config_conta("itaú").cheque_especial_dias_sem_juros == 10
    assert perfil.config_conta("itaú").limite_cheque_especial_centavos == 400_000
    assert perfil.config_conta("Nubank").parcelamento_fatura_am_pct == Decimal("5.9")


def test_abrir_sessao_ro_bloqueia_escrita(tmp_path):
    db_path = _criar_db_arquivo(tmp_path)
    mtime_antes = db_path.stat().st_mtime_ns

    with abrir_sessao_ro(db_path) as s:
        s.add(Conta(nome="Invasora", tipo="corrente", saldo_inicial=0, data_saldo_inicial=date(2026, 1, 1)))
        with pytest.raises(OperationalError):
            s.flush()
        s.rollback()

    assert db_path.stat().st_mtime_ns == mtime_antes


# ---------- Task 2: raio-X ----------


def test_raio_x_banco_vazio_nao_falha(session):
    rx = gerar_raio_x(session, HOJE, PerfilConsultor())
    assert rx["meta"]["piso_reserva"] == 600_000
    assert rx["meta"]["cdi_do_banco"] is False
    assert rx["contas"]["saldo_liquido_atual"] == 0
    assert rx["reserva"]["atual"] == 0
    assert rx["reserva"]["excedente_acima_piso"] == 0
    assert rx["fluxo_diario"]["pico_deficit_livre"] == 0


def test_raio_x_detecta_deficit_mascarado_por_caixinha_e_reconcilia_reserva(session):
    # Conta corrente com R$ 12.000 total, sendo R$ 10.000 em caixinha da reserva -> Livre = R$ 2.000
    conta = Conta(nome="Itaú", tipo="corrente", saldo_inicial=1_200_000, data_saldo_inicial=date(2026, 1, 1),
                  entra_saldo_liquido=True)
    cartao = Conta(nome="Nubank", tipo="cartao", saldo_inicial=0, data_saldo_inicial=date(2026, 1, 1),
                   limite=2_000_000, dia_fechamento=5, dia_vencimento=20)
    session.add_all([conta, cartao])
    session.flush()
    cartao.conta_pagamento_id = conta.id

    meta_res = Meta(nome="Reserva", tipo="reserva_emergencia", valor_alvo=1_500_000, conta_id=conta.id)
    session.add(meta_res)
    session.flush()

    cx_res = Caixinha(conta_id=conta.id, nome="Reserva", meta_id=meta_res.id)
    session.add(cx_res)
    session.flush()
    session.add(MovimentoCaixinha(caixinha_id=cx_res.id, data=date(2026, 1, 1), valor=1_000_000, descricao="Inicial"))

    # Ativo RF na caixinha da reserva valendo R$ 10.500 (desconciliado em +R$ 500 vs saldo_caixinha)
    ativo_rf = Ativo(classe="renda_fixa", codigo="CDB-RES", nome="CDB Reserva", preco_manual=1050_000,
                     preco_manual_em=HOJE, indexador="cdi", taxa=Decimal("100"))
    session.add(ativo_rf)
    session.flush()
    # Operação de aplicação com preço_manual usado via renda fixa? Usar ETF/ação ou RF com taxa/rendimento
    # Para testar por_local com valor de mercado > saldo_caixinha, usamos ETF de RF com preco_manual
    ativo_etf = Ativo(classe="etf", codigo="LFTS11", nome="ETF Selic", preco_manual=10_500, preco_manual_em=HOJE)
    session.add(ativo_etf)
    session.flush()
    session.add(OperacaoInvest(
        ativo_id=ativo_etf.id, tipo="compra", data=date(2026, 1, 10),
        quantidade=Decimal("100"), preco_unitario=10_000,
        custodia_conta_id=conta.id, custodia_caixinha_id=cx_res.id,
    ))

    # Fatura de R$ 11.000 vencendo dia 20/11 (com total_parcial acima dos lançamentos)
    fat = Fatura(cartao_id=cartao.id, competencia="2026-11", data_fechamento=date(2026, 11, 5),
                 data_vencimento=date(2026, 11, 20), status="aberta", total_parcial=1_100_000, total_parcial_em=HOJE)
    session.add(fat)
    session.flush()
    session.add(Lancamento(conta_id=cartao.id, data=date(2026, 11, 2), descricao="Compra", valor=-400_000,
                           tipo="despesa", status="efetivado", fatura_id=fat.id))
    session.flush()

    rx = gerar_raio_x(session, HOJE, PerfilConsultor())

    # Saldo total no dia 20/11 fica +R$ 1.000, MAS saldo Livre cai para -R$ 9.000!
    assert rx["fluxo_diario"]["pior_saldo_total"] == 100_000
    assert rx["fluxo_diario"]["pior_saldo_livre"] == -900_000
    assert rx["fluxo_diario"]["pico_deficit_livre"] == 900_000
    assert rx["fluxo_diario"]["faturas_na_janela_deficit"]["total"] == 1_100_000

    # Reserva reconciliada usa por_local (R$ 10.500 = 1_050_000) e avisa desconciliação de +R$ 500
    assert rx["reserva"]["atual"] == 1_050_000
    assert rx["reserva"]["excedente_acima_piso"] == 450_000
    assert len(rx["reserva"]["alerta_conciliacao"]) == 1
    assert rx["reserva"]["alerta_conciliacao"][0]["diferenca"] == 50_000


def test_raio_x_nao_trata_caixinha_de_investimentos_ou_provisao_como_disponivel(session):
    corretora = Conta(nome="NuInvest", tipo="investimento", saldo_inicial=1_500_000,
                      data_saldo_inicial=date(2026, 1, 1), entra_saldo_liquido=False)
    session.add(corretora)
    session.flush()

    meta_pat = Meta(nome="Patrimônio", tipo="objetivo", valor_alvo=5_000_000, conta_id=corretora.id)
    meta_iptu = Meta(nome="IPTU", tipo="objetivo", valor_alvo=200_000, conta_id=corretora.id, aporte_como_despesa=True)
    session.add_all([meta_pat, meta_iptu])
    session.flush()

    cx_bolsa = Caixinha(conta_id=corretora.id, nome="Bolsa de Valores", meta_id=meta_pat.id)
    cx_oport = Caixinha(conta_id=corretora.id, nome="Reserva de Oportunidade", oportunidade=True)
    cx_iptu = Caixinha(conta_id=corretora.id, nome="IPTU", meta_id=meta_iptu.id)
    session.add_all([cx_bolsa, cx_oport, cx_iptu])
    session.flush()

    session.add_all([
        MovimentoCaixinha(caixinha_id=cx_bolsa.id, data=date(2026, 1, 1), valor=1_000_000, descricao="Inicial"),
        MovimentoCaixinha(caixinha_id=cx_oport.id, data=date(2026, 1, 1), valor=300_000, descricao="Inicial"),
        MovimentoCaixinha(caixinha_id=cx_iptu.id, data=date(2026, 1, 1), valor=200_000, descricao="Inicial"),
    ])

    acao = Ativo(classe="acao", codigo="PETR4", nome="Petrobras", preco_manual=10_000, preco_manual_em=HOJE)
    session.add(acao)
    session.flush()
    session.add(OperacaoInvest(
        ativo_id=acao.id, tipo="compra", data=date(2026, 1, 10),
        quantidade=Decimal("100"), preco_unitario=10_000,
        custodia_conta_id=corretora.id, custodia_caixinha_id=cx_bolsa.id,
    ))
    session.flush()

    rx = gerar_raio_x(session, HOJE, PerfilConsultor())
    # Apenas a Reserva de Oportunidade (R$ 3.000) entra em caixinhas_disponiveis; Bolsa e IPTU ficam protegidos!
    assert rx["contas"]["caixinhas_disponiveis_total"] == 300_000
    assert rx["contas"]["oportunidade_total"] == 300_000
    cxs = {c["nome"]: c for c in rx["contas"]["itens"][0]["caixinhas"]}
    assert cxs["Bolsa de Valores"]["eh_investimento"] is True
    assert cxs["Bolsa de Valores"]["intocavel"] is True
    assert cxs["IPTU"]["eh_provisao_anual"] is True
    assert cxs["IPTU"]["intocavel"] is True
    assert cxs["Reserva de Oportunidade"]["intocavel"] is False


def test_raio_x_separa_metas_voluntarias_de_provisoes_anuais_e_respeita_piso(session):
    conta = Conta(nome="Itaú", tipo="corrente", saldo_inicial=300_000, data_saldo_inicial=date(2026, 1, 1),
                  entra_saldo_liquido=True)
    corretora = Conta(nome="Corretora", tipo="investimento", saldo_inicial=400_000, data_saldo_inicial=date(2026, 1, 1),
                      entra_saldo_liquido=False)
    session.add_all([conta, corretora])
    session.flush()

    # Reserva de R$ 4.000 (ABAIXO do piso de R$ 6.000 -> excedente deve ser 0)
    meta_res = Meta(nome="Reserva", tipo="reserva_emergencia", valor_alvo=1_000_000, conta_id=corretora.id)
    meta_viagem = Meta(nome="Viagem", tipo="objetivo", valor_alvo=500_000, conta_id=corretora.id,
                       aporte_como_despesa=False, pagar_primeiro=True)
    meta_iptu = Meta(nome="IPTU", tipo="objetivo", valor_alvo=240_000, conta_id=corretora.id,
                     aporte_como_despesa=True, pagar_primeiro=True)
    session.add_all([meta_res, meta_viagem, meta_iptu])
    session.flush()

    cx_res = Caixinha(conta_id=corretora.id, nome="Reserva", meta_id=meta_res.id)
    session.add(cx_res)
    session.flush()
    session.add(MovimentoCaixinha(caixinha_id=cx_res.id, data=date(2026, 1, 1), valor=400_000, descricao="Inicial"))

    rec_viagem = Recorrencia(descricao="Meta: Viagem", tipo="transferencia", conta_id=conta.id,
                             conta_destino_id=corretora.id, valor=50_000, dia=15, inicio="2026-11",
                             ativa=True, origem_meta_id=meta_viagem.id)
    rec_iptu = Recorrencia(descricao="Meta: IPTU", tipo="despesa", conta_id=conta.id,
                           conta_destino_id=corretora.id, valor=20_000, dia=15, inicio="2026-11",
                           ativa=True, origem_meta_id=meta_iptu.id)
    session.add_all([rec_viagem, rec_iptu])
    session.flush()

    # Pendentes antes do pior dia (dia 20) + grande despesa dia 20
    session.add_all([
        Lancamento(conta_id=conta.id, data=date(2026, 11, 15), descricao="Meta: Viagem", valor=-50_000,
                   tipo="transferencia", status="pendente", recorrencia_id=rec_viagem.id),
        Lancamento(conta_id=conta.id, data=date(2026, 11, 15), descricao="Meta: IPTU", valor=-20_000,
                   tipo="despesa", status="pendente", recorrencia_id=rec_iptu.id),
        Lancamento(conta_id=conta.id, data=date(2026, 11, 20), descricao="Aluguel grande", valor=-500_000,
                   tipo="despesa", status="pendente"),
    ])
    session.flush()

    rx = gerar_raio_x(session, HOJE, PerfilConsultor())
    assert rx["reserva"]["atual"] == 400_000
    assert rx["reserva"]["abaixo_do_piso"] is True
    assert rx["reserva"]["excedente_acima_piso"] == 0

    # Só Viagem (voluntária) entra em metas_voluntarias; IPTU fica isolado em provisoes_anuais
    assert rx["alavancas"]["metas_voluntarias"]["total_pendente_ate_pior_dia"] == 50_000
    assert len(rx["alavancas"]["metas_voluntarias"]["itens"]) == 1
    assert len(rx["alavancas"]["provisoes_anuais"]["itens"]) == 1
    assert rx["alavancas"]["provisoes_anuais"]["itens"][0]["meta_nome"] == "IPTU"


# ---------- Task 3: simulador determinístico ----------


def test_formulas_iof_price_e_cheque_especial():
    # IOF 30 dias sobre R$ 10.000: 0,38% + 30*0,0082% = 0,626% = R$ 62,60 = 6260 centavos
    assert calcular_iof_credito(1_000_000, 30) == 6_260

    # Price 6x a 7% a.m. sobre R$ 10.000
    p = simular_price(1_000_000, Decimal("7.0"), 6)
    assert p["iof"] > 0
    assert p["total_juros"] > 0
    assert p["custo_juros_iof"] == p["total_juros"] + p["iof"]
    assert p["total_pago"] == p["parcela"] * 6

    # Cheque especial dentro da carência (10 dias sem juros) -> juros == 0, só IOF
    ce_carencia = simular_cheque_especial(1_000_000, Decimal("8.0"), 8, dias_sem_juros=10, cobra_retroativo=True)
    assert ce_carencia["juros"] == 0
    assert ce_carencia["dias_cobrados"] == 0
    assert ce_carencia["iof"] > 0

    # Cheque especial passando 1 dia da carência: retroativo cobra 11 dias vs não-retroativo cobra 1 dia
    ce_retro = simular_cheque_especial(1_000_000, Decimal("8.0"), 11, dias_sem_juros=10, cobra_retroativo=True)
    ce_nao_retro = simular_cheque_especial(1_000_000, Decimal("8.0"), 11, dias_sem_juros=10, cobra_retroativo=False)
    assert ce_retro["dias_cobrados"] == 11
    assert ce_nao_retro["dias_cobrados"] == 1
    assert ce_retro["juros"] > ce_nao_retro["juros"] * 8


def _raio_x_sintetico(
    *,
    deficit: int = 1_000_000,
    faturas_janela: int = 1_000_000,
    reserva_atual: int = 1_000_000,
    piso: int = 600_000,
    caixinhas_disp: int = 100_000,
    metas_vol_pendentes: int = 50_000,
    sobra_mensal: int = 250_000,
    dias_neg: int = 20,
    zera: bool = False,
) -> dict:
    return {
        "meta": {"hoje": "2026-11-10", "competencia_atual": "2026-11", "cdi_aa_pct": 14.25, "cdi_am_pct": 1.116,
                 "cdi_do_banco": True, "perfil_carregado": True, "piso_reserva": piso},
        "contas": {"saldo_liquido_atual": 200_000, "livre_total_liquido": 100_000,
                   "caixinhas_disponiveis_total": caixinhas_disp, "caixinhas_disponiveis": [], "oportunidade_total": 0},
        "reserva": {"atual": reserva_atual, "alvo": 2_000_000, "piso": piso,
                    "excedente_acima_piso": max(0, reserva_atual - piso), "abaixo_do_piso": reserva_atual < piso},
        "cartoes": [],
        "fluxo_diario": {
            "pior_dia_livre": "2026-12-10", "pior_saldo_livre": -deficit, "pico_deficit_livre": deficit,
            "janelas_negativas_livre": [{"inicio": "2026-12-10", "fim": "2026-12-30", "dias": dias_neg,
                                         "pico_deficit": deficit, "zera_no_horizonte": zera}],
            "janelas_negativas_por_conta": [{"conta": "Itaú", "inicio": "2026-12-10", "fim": "2026-12-30",
                                             "dias": dias_neg, "pico_deficit": deficit, "zera_no_horizonte": zera}],
            "faturas_na_janela_deficit": {"ate_data": "2026-12-10", "total": faturas_janela,
                                          "itens": [{"cartao": "Nubank", "falta_pagar": faturas_janela}] if faturas_janela else []},
            "livre_por_conta_no_pior_dia": {"Itaú": -deficit},
            "sobra_livre_outras_contas": 0,
        },
        "projecao_mensal": {"sobra_mensal_estrutural_estimada": sobra_mensal, "tipo_aperto": "pontual", "pontos_futuros": []},
        "alavancas": {
            "metas_voluntarias": {"total_pendente_ate_pior_dia": metas_vol_pendentes, "total_mensal": metas_vol_pendentes, "itens": []},
            "provisoes_anuais": {"total_mensal": 0, "itens": []},
            "desejos": {"total_mes_atual": 150_000, "total_media_3m": 150_000, "maiores_categorias": []},
            "assinaturas": {"qtd_ativas": 0, "custo_mensal": 0, "custo_anual": 0, "itens": []},
            "parcelas": {"total_a_pagar": 0, "qtd_compras": 0, "proximos_6_meses": [], "terminando_em_3_meses": []},
        },
        "investimentos": {
            "patrimonio": 2_000_000, "aplicado": 1_800_000, "lucro_nao_realizado": 200_000,
            "ativos": [{"codigo": "PETR4", "nome": "Petrobras", "classe": "acao", "alocacao": "acoes",
                        "saldo": 800_000, "custo": 750_000, "lucro_nao_realizado": 50_000,
                        "liquidez_confirmada": True, "tributacao_resumo": "isento <= 20k"}],
        },
    }


def test_simulador_combinacao_otima_respeita_piso_tetos_e_emprestimo_condicional():
    # Déficit R$ 10.000; metas voluntárias R$ 500; caixinhas R$ 1.000; reserva R$ 10.000 (excedente R$ 4.000 -> piso R$ 6.000)
    # Sobram R$ 4.500 para crédito. Fatura parcelável limitada a R$ 3.000; limite cheque especial R$ 2.000.
    rx = _raio_x_sintetico(deficit=1_000_000, faturas_janela=300_000, reserva_atual=1_000_000,
                           caixinhas_disp=100_000, metas_vol_pendentes=50_000, sobra_mensal=250_000)
    perfil = PerfilConsultor(
        piso_reserva_centavos=600_000,
        emprestimo_pessoal_disponivel=False,
        contas_credito={
            "Itaú": ConfigCreditoConta(cheque_especial_am_pct=Decimal("8.0"), limite_cheque_especial_centavos=200_000),
            "Nubank": ConfigCreditoConta(parcelamento_fatura_am_pct=Decimal("6.5")),
        },
    )

    sim = simular_estrategias(rx, perfil)
    por_id = {c["id"]: c for c in sim["cenarios"]}

    # Parcelamento puro respeita teto de R$ 3.000
    assert por_id["parcelamento_fatura_6x"]["valor_coberto"] == 300_000
    assert por_id["parcelamento_fatura_6x"]["cobre_total"] is False

    # Cheque especial puro respeita limite de R$ 2.000
    assert por_id["cheque_especial"]["valor_coberto"] == 200_000
    assert por_id["cheque_especial"]["cobre_total"] is False

    # Combinação ótima usa R$ 500 metas + R$ 1.000 caixinhas + R$ 4.000 reserva (reserva final == R$ 6.000 exato!)
    # + R$ 3.000 fatura + R$ 1.500 cheque especial (empréstimo NÃO compete porque emprestimo_pessoal_disponivel=False)
    ot = por_id["combinacao_otima_respeitando_piso"]
    assert ot["cobre_total"] is True
    assert ot["uso_reserva"] == 400_000
    assert ot["reserva_final"] == 600_000
    assert ot["respeita_piso"] is True
    assert ot["usa_investimentos"] is False
    tipos_cred = [c["tipo"] for c in ot["detalhes"]["credito_alocado"]]
    assert "emprestimo_pessoal" not in tipos_cred
    assert "parcelamento_fatura" in tipos_cred
    assert "cheque_especial" in tipos_cred

    # Como houve crédito com juros, cenário de último recurso aparece com economia de juros calculada
    ur = por_id["ultimo_recurso_abaixo_piso_ou_investimentos"]
    assert ur["detalhes"]["economia_juros_vs_otima"] == ot["custo_juros_iof"]
    assert ur["respeita_piso"] is False

    # Se o usuário informar taxa de empréstimo disponível, empréstimo compete e vence passo 4
    sim_emp = simular_estrategias(rx, perfil, taxa_emprestimo_am_pct=Decimal("3.5"))
    ot_emp = {c["id"]: c for c in sim_emp["cenarios"]}["combinacao_otima_respeitando_piso"]
    assert [c["tipo"] for c in ot_emp["detalhes"]["credito_alocado"]] == ["emprestimo_pessoal"]
    assert ot_emp["custo_juros_iof"] < ot["custo_juros_iof"]


def test_simulador_detecta_bola_de_neve_e_omite_ultimo_recurso_quando_sem_juros():
    # Déficit pequeno (R$ 2.000) coberto 100% pelo excedente da reserva -> sem juros -> sem cenário de último recurso
    rx_ok = _raio_x_sintetico(deficit=200_000, reserva_atual=1_000_000, caixinhas_disp=0, metas_vol_pendentes=0,
                              sobra_mensal=200_000)
    sim_ok = simular_estrategias(rx_ok, PerfilConsultor())
    ids_ok = {c["id"] for c in sim_ok["cenarios"]}
    assert "ultimo_recurso_abaixo_piso_ou_investimentos" not in ids_ok

    # Sobra mensal muito baixa (R$ 300) frente a déficit de R$ 10.000 -> parcelamento curto dispara risco_bola_de_neve
    rx_aperto = _raio_x_sintetico(deficit=1_000_000, faturas_janela=1_000_000, reserva_atual=600_000,
                                  caixinhas_disp=0, metas_vol_pendentes=0, sobra_mensal=30_000)
    sim_aperto = simular_estrategias(rx_aperto, PerfilConsultor())
    por_id = {c["id"]: c for c in sim_aperto["cenarios"]}
    assert por_id["parcelamento_fatura_3x"]["risco_bola_de_neve"] is True
    assert por_id["combinacao_otima_respeitando_piso"]["uso_reserva"] == 0
    assert por_id["combinacao_otima_respeitando_piso"]["reserva_final"] == 600_000


# ---------- Task 4: CLI smoke test ----------


def test_cli_raio_x_e_simular_somente_leitura(tmp_path):
    db_path = _criar_db_arquivo(tmp_path)
    mtime_antes = db_path.stat().st_mtime_ns
    perfil_inexistente = tmp_path / "sem_perfil.json"

    r_rx = subprocess.run(
        [sys.executable, "-m", "scripts.consultor_financeiro", "raio-x",
         "--db", str(db_path), "--perfil", str(perfil_inexistente), "--hoje", "2026-11-10"],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    dados_rx = json.loads(r_rx.stdout)
    assert dados_rx["meta"]["piso_reserva"] == 600_000
    assert dados_rx["contas"]["saldo_liquido_atual"] == 500_000

    r_sim = subprocess.run(
        [sys.executable, "-m", "scripts.consultor_financeiro", "simular",
         "--db", str(db_path), "--perfil", str(perfil_inexistente), "--hoje", "2026-11-10",
         "--valor", "10000", "--taxa-parcelamento", "6.5"],
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    dados_sim = json.loads(r_sim.stdout)
    assert dados_sim["parametros"]["valor_alvo"] == 1_000_000
    assert dados_sim["parametros"]["taxas_usadas"]["parcelamento_estimada"] is False
    assert db_path.stat().st_mtime_ns == mtime_antes
