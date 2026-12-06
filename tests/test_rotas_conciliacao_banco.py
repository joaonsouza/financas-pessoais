"""Telas da conciliação da conta corrente: caixa em Lançamentos e vínculo em Configurações. Dados fictícios."""
from datetime import date

import pytest
from sqlalchemy import select

from app.importers.base import TransacaoBruta
from app.models import Lancamento, MovimentoBanco, set_config
from app.services.openfinance.conciliacao_banco import conciliar_movimentos
from app.services.openfinance.contas_correntes import CHAVE_CONTAS_BANCO, conciliar_desde
from app.services.openfinance.sincronizar import conta_ignorada, vinculos_pluggy
from tests.conftest import HOJE_TESTE
from tests.factories import nova_categoria, nova_conta, novo_lancamento


@pytest.fixture
def conta(db):
    c = nova_conta(db, "Corrente Teste")
    db.commit()
    return c


def _movs(db, conta, *txs):
    conciliar_movimentos(db, conta, [TransacaoBruta(data=d, descricao=desc, descricao_original=desc, valor=v,
                                                    id_externo=i) for i, d, desc, v in txs], date(2026, 9, 1))
    db.commit()


def test_caixa_aparece_so_com_movimento_aberto(client, db, conta):
    assert 'id="conciliacao-banco"' not in client.get("/lancamentos").text
    _movs(db, conta, ("m1", date(2026, 10, 2), "Pagamento de imposto IOF", -4737))
    html = client.get("/lancamentos").text
    assert 'id="conciliacao-banco"' in html and "Pagamento de imposto IOF" in html
    assert "1 movimento do banco sem lançamento" in html


def test_lancar_pela_caixa(client, db, conta):
    cat = nova_categoria(db, "Juros e multas")
    db.commit()
    _movs(db, conta, ("m1", date(2026, 10, 2), "Pagamento de imposto IOF", -4737))
    mov = db.scalar(select(MovimentoBanco))
    r = client.post(f"/lancamentos/banco/{mov.id}/lancar", data={"categoria_id": str(cat.id)})
    assert r.status_code == 204 and r.headers["HX-Refresh"] == "true"
    db.expire_all()
    lanc = db.scalar(select(Lancamento).where(Lancamento.id_externo == "m1"))
    assert lanc.categoria_id == cat.id and lanc.status == "efetivado"
    assert 'id="conciliacao-banco"' not in client.get("/lancamentos").text


def test_confirmar_e_ignorar_pela_caixa(client, db, conta):
    lanc = novo_lancamento(db, conta, date(2026, 10, 12), -80000, status="pendente", descricao="Aluguel Teste")
    db.commit()
    _movs(db, conta, ("m1", date(2026, 10, 10), "Pix enviado Fulano", -79700),
          ("m2", date(2026, 10, 11), "Tarifa avulsa", -990))
    html = client.get("/lancamentos").text
    assert "Aluguel Teste" in html and "para confirmar" in html
    m1, m2 = db.scalars(select(MovimentoBanco).order_by(MovimentoBanco.id_externo))
    assert client.post(f"/lancamentos/banco/{m1.id}/confirmar", data={"lancamento_id": str(lanc.id)}).status_code == 204
    assert client.post(f"/lancamentos/banco/{m2.id}/ignorar").status_code == 204
    db.expire_all()
    assert db.get(Lancamento, lanc.id).status == "efetivado"
    assert db.get(MovimentoBanco, m2.id).situacao == "ignorado"
    # o lançamento confirmado pelo banco ganha o selo na lista
    assert db.get(Lancamento, lanc.id).confirmado_openfinance
    assert "Confirmado pelo Open Finance" in client.get("/lancamentos").text
    # resolvido não volta a ser resolvido
    assert client.post(f"/lancamentos/banco/{m2.id}/ignorar").status_code == 400


def test_vincular_e_ignorar_conta_corrente_em_configuracoes(client, db, conta):
    set_config(db, CHAVE_CONTAS_BANCO, {"acc-1": {"nome": "Conta Ficticia A", "item_id": "it"},
                                        "acc-2": {"nome": "Conta Ficticia B", "item_id": "it"}})
    db.commit()
    html = client.get("/configuracoes?aba=openfinance").text
    assert "Contas correntes para conciliar" in html and "Conta Ficticia A" in html
    r = client.post("/configuracoes/openfinance/contas-correntes/vincular",
                    data={"account_id": "acc-1", "conta_id": str(conta.id), "desde": "2026-10-01"},
                    follow_redirects=False)
    assert r.status_code == 303
    client.post("/configuracoes/openfinance/contas-correntes/ignorar", data={"account_id": "acc-2"})
    db.expire_all()
    assert vinculos_pluggy(db)["acc-1"] == conta.id and conciliar_desde(db, "acc-1") == date(2026, 10, 1)
    assert conta_ignorada(db, "acc-2")
    html = client.get("/configuracoes?aba=openfinance").text
    assert "Contas correntes para conciliar" not in html and "conciliando a partir de 01/10/2026" in html
