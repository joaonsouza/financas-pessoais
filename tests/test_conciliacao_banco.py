"""Conciliação da conta corrente com os movimentos do Open Finance. Dados fictícios."""
from datetime import date

import pytest
from sqlalchemy import func, select

from app.importers.base import TransacaoBruta
from app.models import Lancamento, MovimentoBanco
from app.services.openfinance.conciliacao_banco import (
    candidatos_do_movimento, conciliar_movimentos, confirmar_movimento, ignorar_movimento, lancar_movimento,
    movimentos_abertos,
)
from tests.factories import nova_categoria, nova_conta, novo_lancamento

DESDE = date(2026, 10, 1)


def _t(dia: int, desc: str, valor: int, id_ext: str, mes: int = 10) -> TransacaoBruta:
    return TransacaoBruta(data=date(2026, mes, dia), descricao=desc, descricao_original=desc, valor=valor,
                          id_externo=id_ext)


def _mov(s, id_ext: str) -> MovimentoBanco:
    return s.scalar(select(MovimentoBanco).where(MovimentoBanco.id_externo == id_ext))


def test_valor_exato_com_um_candidato_concilia_sozinho_e_mantem_nome(session):
    conta = nova_conta(session)
    cat = nova_categoria(session, "Moradia")
    lanc = novo_lancamento(session, conta, date(2026, 10, 12), -80000, status="pendente",
                           descricao="Condomínio", categoria=cat)
    r = conciliar_movimentos(session, conta, [_t(10, "Pix enviado Fulano de Tal", -80000, "m1")], DESDE)
    assert r["conciliados"] == 1
    assert (lanc.status, lanc.data, lanc.valor, lanc.descricao) == ("efetivado", date(2026, 10, 10), -80000, "Condomínio")
    assert lanc.id_externo == "m1" and lanc.descricao_original == "Pix enviado Fulano de Tal"
    assert lanc.categoria_id == cat.id
    mov = _mov(session, "m1")
    assert mov.situacao == "conciliado" and mov.lancamento_id == lanc.id


def test_efetivado_lancado_a_mao_tambem_concilia(session):
    conta = nova_conta(session)
    lanc = novo_lancamento(session, conta, date(2026, 10, 3), -5240, descricao="Fone de ouvido")
    conciliar_movimentos(session, conta, [_t(6, "Débito automático Fatura Cartão X", -5240, "m1")], DESDE)
    assert lanc.data == date(2026, 10, 6) and lanc.id_externo == "m1"


def test_sem_par_vira_sem_lancamento(session):
    conta = nova_conta(session)
    novo_lancamento(session, conta, date(2026, 10, 2), -4737, descricao="Outra coisa")  # valor igual, longe demais
    r = conciliar_movimentos(session, conta, [_t(20, "Pagamento de imposto IOF", -4737, "m1")], DESDE)
    assert r["sem_lancamento"] == 1
    assert _mov(session, "m1").situacao == "sem_lancamento"


def test_dois_candidatos_de_valor_exato_pedem_confirmacao_sugerindo_o_mais_proximo(session):
    conta = nova_conta(session)
    longe = novo_lancamento(session, conta, date(2026, 10, 6), -18500, status="pendente", descricao="Faxina")
    perto = novo_lancamento(session, conta, date(2026, 10, 9), -18500, status="pendente", descricao="Faxina")
    conciliar_movimentos(session, conta, [_t(10, "Pix enviado Diarista", -18500, "m1")], DESDE)
    mov = _mov(session, "m1")
    assert mov.situacao == "confirmar" and mov.sugestao_id == perto.id
    assert longe.status == perto.status == "pendente"


def test_valor_parecido_pede_confirmacao(session):
    conta = nova_conta(session)
    lanc = novo_lancamento(session, conta, date(2026, 10, 12), -80000, status="pendente", descricao="Condomínio")
    conciliar_movimentos(session, conta, [_t(10, "Pix enviado Fulano", -79700, "m1")], DESDE)
    mov = _mov(session, "m1")
    assert mov.situacao == "confirmar" and mov.sugestao_id == lanc.id and lanc.status == "pendente"


def test_par_pix_com_cartao_e_credito_liberado_e_ignorado(session):
    conta = nova_conta(session)
    r = conciliar_movimentos(session, conta, [
        _t(7, "Pix enviado com cartão Empresa de Energia", -43590, "d1"),
        _t(7, "Crédito liberado para Pix CARTAO X", 43590, "c1"),
    ], DESDE)
    assert r["ignorados"] == 2
    assert {_mov(session, "d1").situacao, _mov(session, "c1").situacao} == {"ignorado"}


def test_antes_da_data_de_corte_fica_de_fora(session):
    conta = nova_conta(session)
    conciliar_movimentos(session, conta, [_t(30, "Juros", -100, "m1", mes=9)], DESDE)
    assert session.scalar(select(MovimentoBanco)) is None


def test_segunda_rodada_nao_repete_nem_volta_ignorado(session):
    conta = nova_conta(session)
    txs = [_t(20, "Pagamento de imposto IOF", -4737, "m1")]
    conciliar_movimentos(session, conta, txs, DESDE)
    ignorar_movimento(session, _mov(session, "m1"))
    r = conciliar_movimentos(session, conta, txs, DESDE)
    assert sum(r.values()) == 0
    assert len(list(session.scalars(select(MovimentoBanco)))) == 1
    assert _mov(session, "m1").situacao == "ignorado"


def test_sem_lancamento_tenta_de_novo_quando_o_lancamento_aparece_depois(session):
    conta = nova_conta(session)
    txs = [_t(20, "Pix enviado Fulano", -12630, "m1")]
    conciliar_movimentos(session, conta, txs, DESDE)
    assert _mov(session, "m1").situacao == "sem_lancamento"
    lanc = novo_lancamento(session, conta, date(2026, 10, 17), -12630, status="pendente", descricao="Presente")
    r = conciliar_movimentos(session, conta, txs, DESDE)
    assert r["conciliados"] == 1
    assert _mov(session, "m1").lancamento_id == lanc.id and lanc.status == "efetivado"
    assert len(list(session.scalars(select(MovimentoBanco)))) == 1


def test_lancamento_usado_por_um_movimento_nao_serve_para_outro(session):
    conta = nova_conta(session)
    lanc = novo_lancamento(session, conta, date(2026, 10, 10), -1552, status="pendente", descricao="Gás")
    conciliar_movimentos(session, conta, [_t(10, "Saída Gás A", -1552, "m1"), _t(11, "Saída Gás B", -1552, "m2")],
                         DESDE)
    assert _mov(session, "m1").lancamento_id == lanc.id
    assert _mov(session, "m2").situacao == "sem_lancamento"


def test_ajuste_cancelado_e_ja_conciliado_nao_sao_candidatos(session):
    conta = nova_conta(session)
    novo_lancamento(session, conta, date(2026, 10, 10), -500, tipo="ajuste", descricao="Ajuste de saldo")
    novo_lancamento(session, conta, date(2026, 10, 10), -500, status="cancelado", descricao="Cancelado")
    ja = novo_lancamento(session, conta, date(2026, 10, 10), -500, descricao="Já conciliado")
    ja.id_externo = "outro"
    session.flush()
    conciliar_movimentos(session, conta, [_t(10, "Tarifa", -500, "m1")], DESDE)
    assert _mov(session, "m1").situacao == "sem_lancamento"


def test_lancar_cria_efetivado_com_categoria(session):
    conta = nova_conta(session)
    cat = nova_categoria(session, "Juros e multas")
    conciliar_movimentos(session, conta, [_t(20, "Pagamento de imposto IOF", -4737, "m1")], DESDE)
    mov = _mov(session, "m1")
    lanc = lancar_movimento(session, mov, cat.id)
    assert (lanc.status, lanc.tipo, lanc.valor, lanc.data, lanc.origem) == (
        "efetivado", "despesa", -4737, date(2026, 10, 20), "openfinance")
    assert lanc.categoria_id == cat.id and lanc.id_externo == "m1"
    assert mov.situacao == "lancado" and mov.lancamento_id == lanc.id
    assert movimentos_abertos(session) == {}


def test_lancar_credito_vira_receita(session):
    conta = nova_conta(session)
    conciliar_movimentos(session, conta, [_t(5, "Rendimentos", 1, "m1")], DESDE)
    assert lancar_movimento(session, _mov(session, "m1"), None).tipo == "receita"


def test_confirmar_sugestao_concilia(session):
    conta = nova_conta(session)
    lanc = novo_lancamento(session, conta, date(2026, 10, 12), -80000, status="pendente", descricao="Condomínio")
    conciliar_movimentos(session, conta, [_t(10, "Pix enviado Fulano", -79700, "m1")], DESDE)
    mov = _mov(session, "m1")
    assert [c.id for c in candidatos_do_movimento(session, mov)] == [lanc.id]
    confirmar_movimento(session, mov, lanc.id)
    assert (lanc.status, lanc.valor, lanc.data) == ("efetivado", -79700, date(2026, 10, 10))
    assert mov.situacao == "conciliado" and mov.lancamento_id == lanc.id


def test_confirmar_lancamento_de_outra_conta_e_recusado(session):
    conta, outra = nova_conta(session), nova_conta(session, "Outra")
    alheio = novo_lancamento(session, outra, date(2026, 10, 10), -100, status="pendente")
    conciliar_movimentos(session, conta, [_t(10, "Tarifa", -100, "m1")], DESDE)
    with pytest.raises(ValueError):
        confirmar_movimento(session, _mov(session, "m1"), alheio.id)


def test_conciliar_perna_de_transferencia_acompanha_a_outra(session):
    conta, destino = nova_conta(session), nova_conta(session, "Corretora")
    saida = novo_lancamento(session, conta, date(2026, 10, 3), -250000, tipo="transferencia", status="pendente")
    entrada = novo_lancamento(session, destino, date(2026, 10, 3), 250000, tipo="transferencia", status="pendente")
    saida.transferencia_par_id, entrada.transferencia_par_id = entrada.id, saida.id
    session.flush()
    conciliar_movimentos(session, conta, [_t(4, "Pix enviado Corretora", -250000, "m1")], DESDE)
    assert (saida.status, entrada.status, entrada.data) == ("efetivado", "efetivado", date(2026, 10, 4))


def test_movimentos_abertos_agrupa_por_conta(session):
    conta = nova_conta(session)
    conciliar_movimentos(session, conta, [_t(20, "IOF", -4737, "m1"), _t(21, "Juros", -50000, "m2")], DESDE)
    abertos = movimentos_abertos(session)
    assert list(abertos) == [conta.id] and [m.id_externo for m in abertos[conta.id]] == ["m1", "m2"]
    assert session.scalar(select(Lancamento).where(Lancamento.id_externo == "m1")) is None


# ---------- sincronização das contas correntes ----------

def _cliente(transacoes_corrente, saldo=1234.56, chamadas=None):
    import httpx

    from app.services.openfinance.pluggy import ClientePluggy

    contas = {"results": [
        {"id": "acc-cc", "type": "BANK", "subtype": "CHECKING_ACCOUNT", "name": "Corrente Ficticia", "balance": saldo},
        {"id": "acc-cartao", "type": "CREDIT", "subtype": "CREDIT_CARD", "name": "Cartao Ficticio", "balance": 0},
    ]}

    def handler(req):
        p = req.url.path
        if chamadas is not None:
            chamadas.append((p, dict(req.url.params)))
        if p == "/auth":
            return httpx.Response(200, json={"apiKey": "k"})
        if p.startswith("/items/"):
            return httpx.Response(200, json={"id": "it1", "status": "UPDATED", "connector": {"name": "Banco"}})
        if p == "/accounts":
            return httpx.Response(200, json=contas)
        if p == "/bills":
            return httpx.Response(200, json={"results": []})
        if p == "/v2/transactions":
            txs = transacoes_corrente if req.url.params.get("accountId") == "acc-cc" else []
            return httpx.Response(200, json={"results": txs, "next": None})
        return httpx.Response(404)

    return ClientePluggy("i", "s", httpx.Client(transport=httpx.MockTransport(handler)))


def _tx(id_, dia, desc, valor, tipo="DEBIT"):
    return {"id": id_, "date": f"2026-10-{dia:02d}T00:00:00.000Z", "description": desc, "amount": valor,
            "type": tipo, "status": "POSTED"}


def test_sincronizacao_descobre_conta_e_so_concilia_depois_de_vincular(session):
    from app.services.openfinance.contas_correntes import (
        contas_banco_para_vincular, saldos_banco, sincronizar_contas_correntes, vincular_conta_corrente,
    )

    conta = nova_conta(session, "Corrente")
    lanc = novo_lancamento(session, conta, date(2026, 10, 3), -4500, status="pendente", descricao="Farmácia")
    txs = [_tx("t1", 3, "Compra Farmacia Exemplo", 45.0), _tx("t2", 4, "Tarifa pacote", 30.0),
           _tx("t0", 1, "Antes do corte", 10.0)]

    r = sincronizar_contas_correntes(session, _cliente(txs), ["it1"], date(2026, 10, 5))
    assert r["conciliados"] == 0 and contas_banco_para_vincular(session) == [
        {"account_id": "acc-cc", "nome": "Corrente Ficticia"}]

    vincular_conta_corrente(session, "acc-cc", conta.id, date(2026, 10, 2))
    chamadas = []
    r = sincronizar_contas_correntes(session, _cliente(txs, chamadas=chamadas), ["it1"], date(2026, 10, 5))
    assert (r["conciliados"], r["sem_lancamento"], r["pendencias"]) == (1, 1, [])
    assert lanc.status == "efetivado" and lanc.id_externo == "t1"
    assert contas_banco_para_vincular(session) == []
    assert saldos_banco(session) == {conta.id: {"saldo": 123456, "em": date(2026, 10, 5)}}
    tx = [c for c in chamadas if c[0] == "/v2/transactions"][0][1]
    assert tx["dateFrom"] == "2026-10-02"


def test_vincular_exige_conta_corrente(session):
    from app.services.openfinance.contas_correntes import vincular_conta_corrente
    from tests.factories import novo_cartao

    cartao = novo_cartao(session, pagadora=nova_conta(session))
    with pytest.raises(ValueError):
        vincular_conta_corrente(session, "acc-cc", cartao.id, date(2026, 10, 1))


def test_sincronizacao_automatica_inclui_conta_corrente(session):
    from datetime import datetime

    from app.services.openfinance.contas_correntes import vincular_conta_corrente
    from app.services.openfinance.sincronizar import adicionar_item, ignorar_conta, sincronizar_automatico

    conta = nova_conta(session, "Corrente")
    adicionar_item(session, "it1")
    ignorar_conta(session, "acc-cartao")
    vincular_conta_corrente(session, "acc-cc", conta.id, date(2026, 10, 1))
    res = sincronizar_automatico(session, _cliente([_tx("t1", 3, "IOF", 1.5)]), datetime(2026, 10, 5, 10), date(2026, 10, 5))
    assert res["conta_corrente"]["sem_lancamento"] == 1 and res["pendencias"] == []


def test_movimento_ja_importado_antes_so_e_registrado(session):
    conta = nova_conta(session)
    ja = novo_lancamento(session, conta, date(2026, 10, 2), -4737, descricao="IOF")
    ja.id_externo = "m1"
    session.flush()
    r = conciliar_movimentos(session, conta, [_t(2, "Pagamento de imposto IOF", -4737, "m1")], DESDE)
    assert sum(r.values()) == 0
    mov = _mov(session, "m1")
    assert mov.situacao == "conciliado" and mov.lancamento_id == ja.id


def test_sincronizar_cartoes_tambem_descobre_a_conta_corrente(session):
    """Sem esperar a sincronização automática: a tela de Importar já deixa a conta corrente pronta para vincular."""
    from app.services.openfinance.contas_correntes import contas_banco_para_vincular
    from app.services.openfinance.sincronizar import propor_sincronizacao

    propor_sincronizacao(session, _cliente([]), ["it1"], date(2026, 10, 5))
    assert contas_banco_para_vincular(session) == [{"account_id": "acc-cc", "nome": "Corrente Ficticia"}]


def _tp(dia: int, desc: str, valor: int, id_ext: str, dica: str | None = "Same person transfer") -> TransacaoBruta:
    t = _t(dia, desc, valor, id_ext)
    t.dica_categoria = dica
    return t


def test_saida_e_entrada_entre_contas_proprias_viram_transferencia(session):
    """Pix de uma conta para outra, as duas no Open Finance: as duas pontas sem lançamento formam uma transferência."""
    nubank, c6 = nova_conta(session, "Nubank"), nova_conta(session, "C6")
    conciliar_movimentos(session, nubank, [_tp(7, "Transferência enviada pelo Pix|Fulano", -25000, "s1")], DESDE)
    assert _mov(session, "s1").situacao == "sem_lancamento"
    r = conciliar_movimentos(session, c6, [_tp(7, "Pix recebido de Fulano", 25000, "e1")], DESDE)
    assert r["conciliados"] == 1 and r["sem_lancamento"] == 0
    saida, entrada = _mov(session, "s1"), _mov(session, "e1")
    assert saida.situacao == entrada.situacao == "lancado"
    ls, le = session.get(Lancamento, saida.lancamento_id), session.get(Lancamento, entrada.lancamento_id)
    assert (ls.conta_id, ls.valor, ls.tipo, ls.status) == (nubank.id, -25000, "transferencia", "efetivado")
    assert (le.conta_id, le.valor, le.tipo, le.status) == (c6.id, 25000, "transferencia", "efetivado")
    assert ls.transferencia_par_id == le.id and le.transferencia_par_id == ls.id
    assert (ls.id_externo, le.id_externo) == ("s1", "e1")
    assert movimentos_abertos(session) == {}


def test_transferencia_aceita_um_dia_de_diferenca_entre_as_pontas(session):
    nubank, c6 = nova_conta(session, "Nubank"), nova_conta(session, "C6")
    conciliar_movimentos(session, nubank, [_tp(7, "Pix enviado", -25000, "s1")], DESDE)
    conciliar_movimentos(session, c6, [_tp(8, "Pix recebido", 25000, "e1")], DESDE)
    ls = session.get(Lancamento, _mov(session, "s1").lancamento_id)
    le = session.get(Lancamento, _mov(session, "e1").lancamento_id)
    assert (ls.data, le.data) == (date(2026, 10, 7), date(2026, 10, 8))


def test_pix_de_terceiros_de_mesmo_valor_nao_vira_transferencia(session):
    nubank, c6 = nova_conta(session, "Nubank"), nova_conta(session, "C6")
    conciliar_movimentos(session, nubank, [_tp(7, "Pix enviado Diarista", -25000, "s1", "Transfers")], DESDE)
    conciliar_movimentos(session, c6, [_tp(7, "Pix recebido Cliente", 25000, "e1", "Transfers")], DESDE)
    assert _mov(session, "s1").situacao == _mov(session, "e1").situacao == "sem_lancamento"


def test_transferencia_longe_demais_nao_pareia(session):
    nubank, c6 = nova_conta(session, "Nubank"), nova_conta(session, "C6")
    conciliar_movimentos(session, nubank, [_tp(7, "Pix enviado", -25000, "s1")], DESDE)
    conciliar_movimentos(session, c6, [_tp(12, "Pix recebido", 25000, "e1")], DESDE)
    assert _mov(session, "e1").situacao == "sem_lancamento"


def test_ponta_com_lancamento_previsto_concilia_e_nao_duplica_transferencia(session):
    """Com a transferência já lançada à mão, cada ponta casa com a sua perna, como antes."""
    from app.services.lancamentos import criar_transferencia
    nubank, c6 = nova_conta(session, "Nubank"), nova_conta(session, "C6")
    saida, entrada = criar_transferencia(session, origem=nubank, destino=c6, data=date(2026, 10, 7), valor_abs=25000)
    conciliar_movimentos(session, nubank, [_tp(7, "Pix enviado", -25000, "s1")], DESDE)
    conciliar_movimentos(session, c6, [_tp(7, "Pix recebido", 25000, "e1")], DESDE)
    assert _mov(session, "s1").lancamento_id == saida.id and _mov(session, "e1").lancamento_id == entrada.id
    assert session.scalar(select(func.count()).select_from(Lancamento)) == 2
