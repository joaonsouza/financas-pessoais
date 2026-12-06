import json
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.importers.pluggy_ import centavos, inferir_fatura_aberta, resultado_de_conta
from app.services.categorizacao import sugerir_categoria
from tests.factories import nova_categoria

FIX = Path(__file__).parent / "fixtures" / "pluggy"


def carregar(nome: str):
    return json.loads((FIX / nome).read_text(encoding="utf-8"), parse_float=Decimal)


def conta(tipo: str) -> dict:
    return next(c for c in carregar("contas.json")["results"] if c["type"] == tipo)


def transacoes_cartao() -> list[dict]:
    return carregar("transacoes_cartao_p1.json")["results"] + carregar("transacoes_cartao_p2.json")["results"]


def test_centavos_sem_float():
    assert centavos("120.5") == 12050 and centavos(0.1 + 0.2) == 30 and centavos(5) == 500


def test_cartao_sinal_pelo_tipo_e_pendente_na_fatura_aberta():
    r = resultado_de_conta(
        conta("CREDIT"), transacoes_cartao(), carregar("faturas.json")["results"],
        fechamento_aberta=date(2026, 10, 8), competencia_aberta="2026-10",
    )
    assert r.origem == "openfinance" and r.tipo_conta == "cartao"
    assert r.identificador_conta == "pluggy:acc-cartao-0001"
    # PENDING dentro do fechamento entra na fatura aberta
    assert [t.id_externo for t in r.transacoes] == ["tx-c-001", "tx-c-002", "tx-c-003", "tx-c-004"]
    assert [t.valor for t in r.transacoes] == [-12050, -9990, 3000, -5000]  # DEBIT neg; CREDIT pos mesmo com amount -30
    assert [t.competencia_fatura for t in r.transacoes] == ["2026-10", "2026-10", "2026-10", "2026-10"]


def test_cartao_pendente_apos_fechamento_e_ignorado():
    txs = transacoes_cartao() + [
        {"id": "tx-futura", "date": "2026-11-30T00:00:00.000Z", "description": "LOJA X 03/03",
         "descriptionRaw": "LOJA X 03/03", "amount": 50, "type": "DEBIT", "status": "PENDING",
         "creditCardMetadata": {"installmentNumber": 3, "totalInstallments": 3, "billId": None}},
    ]
    r = resultado_de_conta(
        conta("CREDIT"), txs, carregar("faturas.json")["results"],
        fechamento_aberta=date(2026, 10, 8), competencia_aberta="2026-10",
    )
    ids = [t.id_externo for t in r.transacoes]
    assert "tx-c-004" in ids and "tx-futura" not in ids

    r_sem_pend = resultado_de_conta(
        conta("CREDIT"), txs, carregar("faturas.json")["results"], incluir_pendentes=False,
    )
    assert [t.id_externo for t in r_sem_pend.transacoes] == ["tx-c-001", "tx-c-002", "tx-c-003"]


def test_cartao_parcelas_sufixo_colado_e_multiplas_faturas():
    faturas = carregar("faturas.json")["results"]
    txs = [
        {"id": "t1", "date": "2026-08-20T00:00:00.000Z", "description": "SHOPEE *DuoEncanto01/03",
         "descriptionRaw": "SHOPEE *DuoEncanto01/03", "amount": 36.05, "type": "DEBIT", "status": "POSTED",
         "creditCardMetadata": {"installmentNumber": 1, "totalInstallments": 3, "billId": "bill-2026-09"}},
        {"id": "t2", "date": "2026-09-20T00:00:00.000Z", "description": "LOJAS RENNER FL 4702/03",
         "descriptionRaw": "LOJAS RENNER FL 4702/03", "amount": 113.28, "type": "DEBIT", "status": "POSTED",
         "creditCardMetadata": {"installmentNumber": 2, "totalInstallments": 3, "billId": "bill-2026-10"}},
        {"id": "t3", "date": "2026-10-12T00:00:00.000Z", "description": "COMPRA ABERTA",
         "descriptionRaw": "COMPRA ABERTA", "amount": 40.0, "type": "DEBIT", "status": "PENDING",
         "creditCardMetadata": None},
    ]
    r = resultado_de_conta(
        conta("CREDIT"), txs, faturas, representa_fatura=False,
        fechamento_aberta=date(2026, 11, 8), competencia_aberta="2026-11",
    )
    assert r.competencia_fatura is None and r.total_informado is None
    assert [(t.descricao, t.parcela_num, t.parcela_total, t.competencia_fatura) for t in r.transacoes] == [
        ("SHOPEE *DuoEncanto", 1, 3, "2026-09"),
        ("LOJAS RENNER FL 47", 2, 3, "2026-10"),
        ("COMPRA ABERTA", None, None, "2026-11"),
    ]


def test_cartao_parcelas_dica_e_fatura_unica():
    r = resultado_de_conta(conta("CREDIT"), transacoes_cartao(), carregar("faturas.json")["results"],
                           incluir_pendentes=False)
    t1, t2, _ = r.transacoes
    assert (t1.parcela_num, t1.parcela_total) == (None, None)  # 1 de 1 não é parcelado
    assert (t2.parcela_num, t2.parcela_total) == (3, 10)
    assert t2.descricao == "LOJA FICTICIA" and t2.descricao_original == "LOJA FICTICIA 03/10"
    assert t1.dica_categoria == "Groceries" and t1.data == date(2026, 9, 20)
    assert r.competencia_fatura == "2026-10" and r.total_informado == 34910
    assert r.vencimento == date(2026, 10, 15) and r.fechamento == date(2026, 10, 8)


def test_remove_pares_contabeis_zero_sum_do_nubank():
    txs = [
        {"id": "1", "date": "2026-11-06T00:00:00.000Z", "description": "Saldo em atraso",
         "descriptionRaw": "Saldo em atraso", "amount": 2767.72, "type": "DEBIT", "status": "POSTED"},
        {"id": "2", "date": "2026-11-06T00:00:00.000Z", "description": "Crédito de atraso",
         "descriptionRaw": "Crédito de atraso", "amount": -2767.72, "type": "CREDIT", "status": "POSTED"},
        {"id": "3", "date": "2026-11-06T00:00:00.000Z", "description": "Juros de dívida encerrada",
         "descriptionRaw": "Juros de dívida encerrada", "amount": 66.35, "type": "DEBIT", "status": "POSTED"},
        {"id": "4", "date": "2026-11-06T00:00:00.000Z", "description": "Encerramento de dívida",
         "descriptionRaw": "Encerramento de dívida", "amount": -66.35, "type": "CREDIT", "status": "POSTED"},
        {"id": "5", "date": "2026-11-06T00:00:00.000Z", "description": "Multa de atraso",
         "descriptionRaw": "Multa de atraso", "amount": 55.57, "type": "DEBIT", "status": "POSTED"},
    ]
    r = resultado_de_conta(conta("CREDIT"), txs, [])
    assert [t.descricao for t in r.transacoes] == ["Multa de atraso"]


def test_pagamento_recebido_e_debito_automatico_no_cartao():
    tx = [
        {"id": "p1", "date": "2026-10-03T00:00:00.000Z", "description": "Pagamento recebido",
         "descriptionRaw": "PAGAMENTO RECEBIDO", "amount": 100, "type": "CREDIT", "status": "POSTED"},
        {"id": "p2", "date": "2026-10-28T00:00:00.000Z", "description": "PAGAMENTO DEBITO AUTOMATICO",
         "descriptionRaw": "PAGAMENTO DEBITO AUTOMATICO", "amount": -52.4, "type": "CREDIT", "status": "POSTED"},
    ]
    res = resultado_de_conta(conta("CREDIT"), tx, [])
    assert [t.tipo_sugerido for t in res.transacoes] == ["pagamento_fatura", "pagamento_fatura"]


def test_inferir_fatura_aberta_itau_e_nubank():
    bills_itau = [{"id": "b1", "billClosingDate": "2026-11-03T00:00:00.000Z"}]
    assert inferir_fatura_aberta(bills_itau, dia_fechamento=3, hoje=date(2026, 11, 27)) == ("2026-12", date(2026, 12, 3))
    assert inferir_fatura_aberta(bills_itau) == ("2026-12", date(2026, 12, 3))

    bills_nu = [{"id": "b2", "billClosingDate": "2026-11-24T00:00:00.000Z"}]
    assert inferir_fatura_aberta(bills_nu, dia_fechamento=25, hoje=date(2026, 11, 27)) == ("2026-12", date(2026, 12, 25))
    # mesmo se o banco fechou 1 dia antes do dia_fechamento cadastrado
    assert inferir_fatura_aberta(bills_nu, dia_fechamento=25, hoje=date(2026, 11, 25)) == ("2026-12", date(2026, 12, 25))


def test_conta_corrente_saldo_e_sinais():
    r = resultado_de_conta(conta("BANK"), carregar("transacoes_corrente.json")["results"], [])
    assert r.tipo_conta == "corrente" and r.identificador_conta == "pluggy:acc-corrente-0001"
    assert [t.valor for t in r.transacoes] == [-4500, 500000, -85090]
    assert r.saldo_final_informado == 15432055 and r.total_informado is None


def test_transacao_ilegivel_vira_aviso():
    r = resultado_de_conta(conta("BANK"), [{"id": "x", "date": None, "amount": 1, "type": "DEBIT", "status": "POSTED"}], [])
    assert r.transacoes == [] and "x" in r.avisos[0]


def test_dicas_de_categoria_da_pluggy(session):
    ids = {n: nova_categoria(session, n).id for n in ("Mercado", "Farmácia", "Combustível/Apps")}
    for dica, desc, esperado in [("Groceries", "SUPERMERCADO EXEMPLO", "Mercado"),
                                 ("Mantimentos", "ATACADAO FICTICIO", "Mercado"),
                                 ("Pharmacy", "DROGARIA X", "Farmácia"),
                                 ("Gas stations", "POSTO Y", "Combustível/Apps")]:
        sug = sugerir_categoria(session, desc, dica)
        assert (sug.origem, sug.categoria_id) == ("dica", ids[esperado]), dica
    assert sugerir_categoria(session, "COMPRA QUALQUER", "Shopping").categoria_id is None


def test_compra_internacional_usa_valor_em_reais():
    # a Pluggy manda `amount` na moeda da compra; o valor que vai para a fatura é `amountInAccountCurrency`
    txs = [{"id": "tx-usd", "date": "2026-10-05T00:00:00.000Z", "description": "Software Exterior Inc",
            "amount": Decimal("10.00"), "amountInAccountCurrency": Decimal("55.40"), "currencyCode": "USD",
            "type": "DEBIT", "status": "POSTED"}]
    r = resultado_de_conta(conta("CREDIT"), txs, carregar("faturas.json")["results"])
    assert [t.valor for t in r.transacoes] == [-5540]


def test_inclusao_de_pagamento_e_pagamento_de_fatura():
    # o C6 manda o pagamento da fatura como "Inclusao de Pagamento Ciclo Corrente"
    txs = [{"id": "tx-pag", "date": "2026-10-05T00:00:00.000Z", "description": "Inclusao de Pagamento Ciclo Corrente",
            "amount": Decimal("-100.00"), "type": "CREDIT", "status": "POSTED"}]
    r = resultado_de_conta(conta("CREDIT"), txs, carregar("faturas.json")["results"])
    assert [(t.valor, t.tipo_sugerido) for t in r.transacoes] == [(10000, "pagamento_fatura")]
