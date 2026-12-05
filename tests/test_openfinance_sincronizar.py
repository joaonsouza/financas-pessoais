import json
from datetime import date
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.importers.base import ResultadoLeitura, TransacaoBruta
from app.models import Conta, Fatura, Lancamento, get_config
from app.services.importacao import aplicar_importacao, propor_importacao
from app.services.openfinance.pluggy import ClientePluggy, OpenFinanceErro
from app.services.openfinance.sincronizar import (
    adicionar_item, consultar_itens, conta_ignorada, desvincular_conta, ignorar_conta, itens_configurados,
    propor_para_conta, propor_sincronizacao, registrar_sincronizacao, remover_item, status_dos_itens,
    ultima_sincronizacao, vincular_conta, vinculos_pluggy,
)
from tests.conftest import HOJE_TESTE
from tests.factories import nova_conta, novo_cartao

FIX = Path(__file__).parent / "fixtures" / "pluggy"


def carregar(nome):
    return json.loads((FIX / nome).read_text(encoding="utf-8"))


def cliente_fake(item=None, chamadas=None, falha_transacoes=None, contas=None, faturas=None, transacoes_cartao=None):
    def handler(req):
        p = req.url.path
        if chamadas is not None:
            chamadas.append((p, dict(req.url.params)))
        if p == "/auth":
            return httpx.Response(200, json=carregar("auth.json"))
        if p.startswith("/items/"):
            if p.endswith("inexistente"):
                return httpx.Response(404, json={})
            return httpx.Response(200, json=item or carregar("item.json"))
        if p == "/accounts":
            return httpx.Response(200, json=contas or carregar("contas.json"))
        if p == "/bills":
            return httpx.Response(200, json=faturas if faturas is not None else carregar("faturas.json"))
        if p == "/v2/transactions":
            if falha_transacoes:
                return httpx.Response(falha_transacoes, json={})
            if transacoes_cartao is not None:
                return httpx.Response(200, json={"results": transacoes_cartao, "next": None})
            if req.url.params.get("after") is None:
                return httpx.Response(200, json={"results": carregar("transacoes_cartao_p1.json")["results"], "next": "p2"})
            return httpx.Response(200, json={"results": carregar("transacoes_cartao_p2.json")["results"], "next": None})
        return httpx.Response(404)

    return ClientePluggy("i", "s", httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.fixture
def contas(session):
    corrente = nova_conta(session, "Corrente")
    cartao = novo_cartao(session, "Cartão", pagadora=corrente, fechamento=8, vencimento=15)
    return corrente, cartao


def test_filtra_somente_cartoes_e_janela_45_dias_ate_fechamento(session, contas):
    chamadas = []
    props = propor_sincronizacao(session, cliente_fake(chamadas=chamadas), ["it1"], HOJE_TESTE)
    # conta corrente da Pluggy é ignorada; só entra o cartão CREDIT
    assert [(p.account_id, p.tipo) for p in props] == [("acc-cartao-0001", "cartao")]
    assert props[0].conta is None and props[0].proposta is None and props[0].resultado is not None
    assert [c.nome for c in props[0].candidatas] == ["Cartão"]
    assert props[0].desde == date(2026, 8, 21)  # hoje (2026-10-05) - 45 dias
    assert props[0].ate == date(2026, 11, 8)    # fechamento inferido após bill-2026-10 (2026-10-08)
    tx = [c for c in chamadas if c[0] == "/v2/transactions"][0][1]
    assert tx["dateFrom"] == "2026-08-21" and tx["dateTo"] == "2026-11-08"


def test_vinculado_via_config_preserva_identificador_externo_de_arquivo(session, contas):
    _, cartao = contas
    cartao.identificador_externo = "1905"  # final do cartão vindo de PDF/XLSX
    vincular_conta(session, "acc-cartao-0001", cartao.id)
    session.flush()
    props = propor_sincronizacao(session, cliente_fake(), ["it1"], HOJE_TESTE)
    assert props[0].conta is cartao and props[0].proposta is not None
    aplicar_importacao(session, props[0].proposta, hoje=HOJE_TESTE)
    session.commit()
    assert session.get(Conta, cartao.id).identificador_externo == "1905"  # preservado!
    assert vinculos_pluggy(session)["acc-cartao-0001"] == cartao.id


def test_janela_incremental_com_sobreposicao_de_10_dias(session, contas):
    registrar_sincronizacao(session, "acc-cartao-0001", date(2026, 10, 1))
    props = propor_sincronizacao(session, cliente_fake(), ["it1"], HOJE_TESTE)
    assert props[0].desde == date(2026, 9, 21)
    assert ultima_sincronizacao(session) == date(2026, 10, 1)
    props = propor_sincronizacao(session, cliente_fake(), ["it1"], HOJE_TESTE, desde=date(2026, 9, 1))
    assert {p.desde for p in props} == {date(2026, 9, 1)}


def test_ignorar_e_reativar_cartao_nao_busca_transacoes(session, contas):
    ignorar_conta(session, "acc-cartao-0001")
    assert conta_ignorada(session, "acc-cartao-0001")
    chamadas = []
    props = propor_sincronizacao(session, cliente_fake(chamadas=chamadas), ["it1"], HOJE_TESTE)
    assert len(props) == 1 and props[0].ignorada and props[0].resultado is None
    assert not any(c[0] in ("/bills", "/v2/transactions") for c in chamadas)
    desvincular_conta(session, "acc-cartao-0001")
    assert not conta_ignorada(session, "acc-cartao-0001")


def test_cartao_aplicar_e_sincronizar_de_novo_nao_duplica(session, contas):
    _, cartao = contas
    props = propor_sincronizacao(session, cliente_fake(), ["it1"], HOJE_TESTE)
    pc = propor_para_conta(session, props[0], cartao, HOJE_TESTE)
    aplicar_importacao(session, pc.proposta, hoje=HOJE_TESTE)
    registrar_sincronizacao(session, pc.account_id, HOJE_TESTE)
    session.commit()
    assert vinculos_pluggy(session)["acc-cartao-0001"] == cartao.id
    assert cartao.identificador_externo is None  # não polui identificador de arquivos
    lancs = list(session.scalars(select(Lancamento).where(Lancamento.conta_id == cartao.id)
                                 .order_by(Lancamento.data, Lancamento.id)))
    efetivados = [ln for ln in lancs if ln.status == "efetivado"]
    assert [(ln.valor, ln.origem) for ln in efetivados] == [
        (-12050, "openfinance"), (-9990, "openfinance"), (3000, "openfinance"), (-5000, "openfinance"),
    ]
    assert {ln.parcela_num for ln in lancs if ln.valor == -9990} >= {3}
    assert all(ln.fatura_id for ln in efetivados)
    antes = session.scalar(select(func.count(Lancamento.id)))

    props2 = propor_sincronizacao(session, cliente_fake(), ["it1"], HOJE_TESTE, desde=date(2026, 9, 1))
    assert props2[0].conta.id == cartao.id
    assert {ln.status for ln in props2[0].proposta.linhas} == {"duplicada"}
    aplicar_importacao(session, props2[0].proposta, hoje=HOJE_TESTE)
    assert session.scalar(select(func.count(Lancamento.id))) == antes


def test_dedup_cruzada_ofx_vs_openfinance_com_shift_de_1_dia_e_parcela(session, contas):
    _, cartao = contas
    # 1) Importa via OFX: compra avulsa (20/11) + parcela 2/3 (07/10, fatura 2026-11) + pagamento (10/11)
    ofx = ResultadoLeitura(
        origem="ofx", banco="nubank", tipo_conta="cartao", identificador_conta="5cd0",
        competencia_fatura="2026-11",
        transacoes=[
            TransacaoBruta(date(2026, 10, 21), "Microsoft*Microsoft", "Microsoft*Microsoft", -6000, id_externo="ofx-1"),
            TransacaoBruta(date(2026, 10, 7), "RogerioSousa-CT", "RogerioSousa-CT 02/03", -53334,
                           id_externo="ofx-2", parcela_num=2, parcela_total=3),
            TransacaoBruta(date(2026, 11, 10), "Pagamento recebido", "PAGAMENTO RECEBIDO", 864420,
                           id_externo="ofx-3", tipo_sugerido="pagamento_fatura"),
        ],
    )
    aplicar_importacao(session, propor_importacao(session, ofx, cartao, date(2026, 11, 27)), hoje=date(2026, 11, 27))
    session.flush()

    # 2) Open Finance traz: compra com -1 dia (20/10), parcela 2/3 com data da abertura da fatura (04/10),
    #    mesmo pagamento (10/11), e uma compra realmente nova (25/11)
    of_res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:acc1",
        transacoes=[
            TransacaoBruta(date(2026, 10, 20), "Microsoft*Microsoft", "Microsoft*Microsoft", -6000,
                           id_externo="pl-1", competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 10, 4), "RogerioSousa-CT", "RogerioSousa-CT   02/03", -53334,
                           id_externo="pl-2", parcela_num=2, parcela_total=3, competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 10), "Pagamento recebido", "Pagamento recebido", 864420,
                           id_externo="pl-3", tipo_sugerido="pagamento_fatura", competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 25), "Super Adega", "SUPER ADEGA", -11206,
                           id_externo="pl-4", competencia_fatura="2026-12"),
        ],
    )
    prop = propor_importacao(session, of_res, cartao, date(2026, 11, 27))
    assert [ln.status for ln in prop.linhas] == ["duplicada", "duplicada", "duplicada", "nova"]
    assert prop.linhas[3].fatura_competencia == "2026-12"


def test_dedup_cruzada_nutag_e_arredondamento_1_centavo(session, contas):
    _, cartao = contas
    ofx = ResultadoLeitura(
        origem="ofx", banco="nubank", tipo_conta="cartao", identificador_conta="5cd0",
        competencia_fatura="2026-11",
        transacoes=[
            TransacaoBruta(date(2026, 11, 15), "NuTag*ONQ4A88", "NuTag*ONQ4A88", -2800, id_externo="ofx-tag"),
            TransacaoBruta(date(2026, 11, 4), "Multa por fatura atrasada", "Multa por fatura atrasada", -5556,
                           id_externo="ofx-multa"),
        ],
    )
    aplicar_importacao(session, propor_importacao(session, ofx, cartao, date(2026, 11, 27)), hoje=date(2026, 11, 27))
    session.flush()
    of_res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:nu",
        transacoes=[
            TransacaoBruta(date(2026, 11, 15), "Transação de NuTag", "Transação de NuTag", -2800,
                           id_externo="pl-tag", competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 6), "Multa de atraso", "Multa de atraso", -5557,
                           id_externo="pl-multa", competencia_fatura="2026-11"),
        ],
    )
    prop = propor_importacao(session, of_res, cartao, date(2026, 11, 27))
    assert [ln.status for ln in prop.linhas] == ["duplicada", "duplicada"]


def test_concilia_parcelas_com_nome_colado_do_pdf_e_prefixo_pix_do_nubank(session, contas):
    _, cartao = contas
    # Pendentes vindas de PDF (sem espaço) e OFX Nubank (prefixo "Pix no Crédito - ")
    pdf = ResultadoLeitura(
        origem="pdf", banco="itau", tipo_conta="cartao", identificador_conta="1905",
        competencia_fatura="2026-11",
        transacoes=[
            TransacaoBruta(date(2026, 10, 22), "LATAMAIR*HPYWIJ", "LATAMAIR*HPYWIJ 02/10", -25005,
                           id_externo="pdf-1", parcela_num=2, parcela_total=10),
            TransacaoBruta(date(2026, 10, 25), "Pix no Crédito - NOMAD FINTECH INC",
                           "Pix no Crédito - NOMAD FINTECH INC 3/4", -13777,
                           id_externo="ofx-1", parcela_num=3, parcela_total=4),
        ],
    )
    aplicar_importacao(session, propor_importacao(session, pdf, cartao, date(2026, 11, 1)), hoje=date(2026, 11, 1))
    session.flush()

    of_res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:acc",
        transacoes=[
            TransacaoBruta(date(2026, 11, 30), "LATAM AIR*HPYWIJ", "LATAM AIR*HPYWIJ 03/10", -25005,
                           id_externo="pl-latam", parcela_num=3, parcela_total=10, competencia_fatura="2026-12"),
            TransacaoBruta(date(2026, 11, 24), "NOMAD FINTECH INC", "NOMAD FINTECH INC 4/4", -13778,
                           id_externo="pl-nomad", parcela_num=4, parcela_total=4, competencia_fatura="2026-12"),
        ],
    )
    prop = propor_importacao(session, of_res, cartao, date(2026, 11, 27))
    assert [ln.status for ln in prop.linhas] == ["conciliar", "conciliar"]


def test_dedup_mesma_fatura_com_deslocamento_maior_e_protege_fatura_paga(session, contas):
    corrente, cartao = contas
    from app.services.faturas import fatura_existente, pagar_fatura

    ofx = ResultadoLeitura(
        origem="ofx", banco="nubank", tipo_conta="cartao", identificador_conta="5cd0",
        competencia_fatura="2026-11",
        transacoes=[
            TransacaoBruta(date(2026, 11, 1), "Pix no Crédito - Maria de Lourdes", "Pix Maria", -20122, id_externo="o1"),
            TransacaoBruta(date(2026, 11, 7), "Google One", "Google One", -3599, id_externo="o2"),
        ],
    )
    aplicar_importacao(session, propor_importacao(session, ofx, cartao, date(2026, 11, 10)), hoje=date(2026, 11, 10))
    fatura_11 = fatura_existente(session, cartao, "2026-11")
    pagar_fatura(session, fatura_11, 23721, date(2026, 11, 15), conta_origem=corrente, efetivado=True)
    session.flush()
    assert fatura_11.status == "paga"

    of_res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:nu",
        transacoes=[
            TransacaoBruta(date(2026, 10, 22), "Maria de Lourdes", "Maria de Lourdes", -20122,
                           id_externo="p-m", competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 4), "Google One", "Google One", -3599,
                           id_externo="p-g", competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 5), "Ajuste extra em fatura paga", "Ajuste", -4146,
                           id_externo="p-extra", competencia_fatura="2026-11"),
        ],
    )
    prop = propor_importacao(session, of_res, cartao, date(2026, 11, 27))
    assert [ln.status for ln in prop.linhas] == ["duplicada", "duplicada", "nova"]
    assert prop.linhas[2].marcada is False and "fatura já paga" in prop.linhas[2].rotulo
    aplicar_importacao(session, prop, hoje=date(2026, 11, 27))
    session.flush()
    assert fatura_11.status == "paga"  # intacta!


def test_sincronizacao_automatica_aplica_sem_critico_e_nao_spamma_historico(session, contas):
    from datetime import datetime
    from app.models import Importacao
    from app.services.openfinance.sincronizar import (
        auto_sync_ativo, definir_auto_sync, pendencias_auto, precisa_auto_sync, sincronizar_automatico,
    )

    _, cartao = contas
    adicionar_item(session, "it1")
    vincular_conta(session, "acc-cartao-0001", cartao.id)
    session.flush()

    agora = datetime(2026, 10, 5, 10, 0)
    assert auto_sync_ativo(session) and precisa_auto_sync(session, agora)
    res = sincronizar_automatico(session, cliente_fake(), agora, HOJE_TESTE)
    assert res["novas"] == 4 and res["pendencias"] == []
    assert pendencias_auto(session) == []
    assert not precisa_auto_sync(session, datetime(2026, 10, 5, 12, 0))
    assert precisa_auto_sync(session, datetime(2026, 10, 5, 16, 0))
    assert session.scalar(select(func.count(Importacao.id))) == 1

    # 2a execucao (tudo duplicado): nao cria Importacao vazia no historico
    res2 = sincronizar_automatico(session, cliente_fake(), datetime(2026, 10, 5, 17, 0), HOJE_TESTE)
    assert res2["novas"] == 0 and res2["conciliadas"] == 0 and res2["pendencias"] == []
    assert session.scalar(select(func.count(Importacao.id))) == 1

    definir_auto_sync(session, False)
    assert not auto_sync_ativo(session)


def test_sincronizacao_automatica_bloqueia_cartao_nao_vinculado_ou_pagamento_ambiguo(session, contas):
    from datetime import datetime
    from app.services.faturas import obter_ou_criar_fatura
    from app.services.openfinance.sincronizar import pendencias_auto, sincronizar_automatico

    _, cartao = contas
    adicionar_item(session, "it1")
    session.flush()

    # Cartao ainda nao vinculado -> nao grava e registra pendencia
    res = sincronizar_automatico(session, cliente_fake(), datetime(2026, 10, 5, 10, 0), HOJE_TESTE)
    assert res["novas"] == 0 and len(res["pendencias"]) == 1 and "não vinculado" in res["pendencias"][0]
    assert pendencias_auto(session) == res["pendencias"]

    # Cartao vinculado, mas com pagamento ambiguo (duas faturas abertas sem valor igual) -> bloqueia auto-apply
    vincular_conta(session, "acc-cartao-0001", cartao.id)
    assert pendencias_auto(session) == []  # vincular tira o alerta sem esperar a proxima sincronizacao
    obter_ou_criar_fatura(session, cartao, "2026-09")
    obter_ou_criar_fatura(session, cartao, "2026-10")
    session.flush()
    pag_ambiguo = [
        {"id": "p1", "date": "2026-10-03T00:00:00.000Z", "description": "Pagamento recebido",
         "descriptionRaw": "PAGAMENTO RECEBIDO", "amount": -999.0, "type": "CREDIT", "status": "POSTED"},
    ]
    res2 = sincronizar_automatico(
        session, cliente_fake(transacoes_cartao=pag_ambiguo), datetime(2026, 10, 5, 17, 0), HOJE_TESTE,
    )
    assert res2["novas"] == 0 and len(res2["pendencias"]) == 1 and "pagamento" in res2["pendencias"][0]


def test_rotina_segundo_plano_aplica_e_nao_levanta_em_erro(app_teste, db, keyring_falso):
    from datetime import datetime
    from app import main
    from app.services.openfinance.pluggy import KEYRING_ID, KEYRING_SEGREDO, KEYRING_SERVICO

    corrente = nova_conta(db, "Corrente")
    cartao = novo_cartao(db, "Cartão", pagadora=corrente, fechamento=8, vencimento=15)
    adicionar_item(db, "it1")
    vincular_conta(db, "acc-cartao-0001", cartao.id)
    keyring_falso[(KEYRING_SERVICO, KEYRING_ID)] = "00000000-0000-4000-8000-000000008ea9"
    keyring_falso[(KEYRING_SERVICO, KEYRING_SEGREDO)] = "segredo"
    db.commit()

    res = main.sincronizar_openfinance_em_segundo_plano(
        app_teste.state.fabrica_sessao, datetime(2026, 10, 5, 10, 0), HOJE_TESTE, cliente_fake(),
    )
    assert res is not None and res["novas"] == 4

    # Erro de rede nunca derruba o app
    def cai(req):
        raise httpx.ConnectError("sem rede")

    cl_erro = ClientePluggy("i", "s", httpx.Client(transport=httpx.MockTransport(cai)))
    assert main.sincronizar_openfinance_em_segundo_plano(
        app_teste.state.fabrica_sessao, datetime(2026, 10, 5, 18, 0), HOJE_TESTE, cl_erro, forcar=True,
    ) is None


def test_duas_compras_iguais_dias_consecutivos_na_mesma_fonte_nao_duplicam(session, contas):
    _, cartao = contas
    dia1 = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:acc1",
        transacoes=[TransacaoBruta(date(2026, 11, 10), "Padaria", "PADARIA", -1200, id_externo="pl-d1")],
    )
    aplicar_importacao(session, propor_importacao(session, dia1, cartao, date(2026, 11, 10)), hoje=date(2026, 11, 10))
    session.flush()
    dia2 = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:acc1",
        transacoes=[TransacaoBruta(date(2026, 11, 11), "Padaria", "PADARIA", -1200, id_externo="pl-d2")],
    )
    prop = propor_importacao(session, dia2, cartao, date(2026, 11, 11))
    assert prop.linhas[0].status == "nova"


def test_lote_multifatura_com_parcelas_1_e_2_nao_duplica_parcela_3(session, contas):
    _, cartao = contas
    res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:acc1",
        transacoes=[
            TransacaoBruta(date(2026, 10, 15), "Loja Teste", "LOJA TESTE 01/03", -10000,
                           id_externo="p1", parcela_num=1, parcela_total=3, competencia_fatura="2026-11"),
            TransacaoBruta(date(2026, 11, 15), "Loja Teste", "LOJA TESTE 02/03", -10000,
                           id_externo="p2", parcela_num=2, parcela_total=3, competencia_fatura="2026-12"),
        ],
    )
    prop = propor_importacao(session, res, cartao, date(2026, 11, 20))
    assert prop.linhas[0].parcelas_futuras == []
    assert prop.linhas[1].parcelas_futuras == [3]
    aplicar_importacao(session, prop, hoje=date(2026, 11, 20))
    session.flush()
    parcelas = list(session.scalars(select(Lancamento).where(Lancamento.conta_id == cartao.id)
                                    .order_by(Lancamento.parcela_num)))
    assert [(l.parcela_num, l.status, session.get(Fatura, l.fatura_id).competencia) for l in parcelas] == [
        (1, "efetivado", "2026-11"),
        (2, "efetivado", "2026-12"),
        (3, "pendente", "2027-01"),
    ]


def test_status_dos_itens_e_alertas(session):
    item = carregar("item.json") | {"status": "LOGIN_ERROR", "lastUpdatedAt": "2026-09-20T00:00:00.000Z",
                                    "consentExpiresAt": "2026-10-20T00:00:00.000Z"}
    st = consultar_itens(session, cliente_fake(item=item), ["ok", "it-inexistente"], HOJE_TESTE)
    assert st[0].nome == "Banco Ficticio" and not st[0].ok
    assert any("login" in a for a in st[0].alertas) and any("há 15 dias" in a for a in st[0].alertas)
    assert any("expira em 20/10/2026" in a for a in st[0].alertas)
    assert st[1].erro and "não encontrado" in st[1].erro
    guardado = status_dos_itens(session)
    assert guardado["ok"].alertas == st[0].alertas and guardado["it-inexistente"].erro == st[1].erro


def test_item_saudavel_sem_alertas(session):
    assert consultar_itens(session, cliente_fake(), ["it1"], date(2026, 10, 5))[0].ok


def test_erro_de_transacoes_fica_na_conta(session, contas):
    props = propor_sincronizacao(session, cliente_fake(falha_transacoes=429), ["it1"], HOJE_TESTE)
    assert all(p.erro and "Tente mais tarde" in p.erro and p.proposta is None for p in props)


def test_chaves_invalidas_propagam(session):
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    with pytest.raises(OpenFinanceErro, match="chaves"):
        propor_sincronizacao(session, ClientePluggy("i", "s", http), ["it1"], HOJE_TESTE)


def test_itens_configurados(session):
    adicionar_item(session, " abc ")
    adicionar_item(session, "abc")
    adicionar_item(session, "def")
    assert itens_configurados(session) == ["abc", "def"]
    assert get_config(session, "pluggy_itens") == ["abc", "def"]
    remover_item(session, "abc")
    assert itens_configurados(session) == ["def"]
    with pytest.raises(ValueError):
        adicionar_item(session, " ")
