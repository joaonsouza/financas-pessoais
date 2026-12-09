"""Página de fixos: recorrências e assinaturas numa conta só. Dados fictícios."""
from datetime import date

from app.models import Assinatura, Recorrencia
from app.services.fixos import painel_fixos
from tests.factories import nova_conta, novo_cartao

HOJE = date(2026, 12, 9)


def _rec(db, conta, desc, valor, tipo="despesa", **kw):
    r = Recorrencia(descricao=desc, tipo=tipo, conta_id=conta.id, valor=valor, dia=kw.pop("dia", 10),
                    inicio="2026-10", **kw)
    db.add(r)
    return r


def _cenario(db):
    corrente = nova_conta(db, "Banco A")
    outra = nova_conta(db, "Banco B")
    cartao = novo_cartao(db, "Cartão X", pagadora=corrente)
    _rec(db, corrente, "Aluguel", 120000, dia=10)
    _rec(db, corrente, "Luz", 30000, dia=3)
    _rec(db, corrente, "Faxina", 18500, frequencia="semanal", dias_semana="3")
    _rec(db, outra, "Internet", 10000, dia=5)
    _rec(db, corrente, "IPVA", 120000, intervalo_meses=12)
    _rec(db, cartao, "Telefone", 9000, dia=13)
    _rec(db, corrente, "Salário", 900000, tipo="receita")
    _rec(db, corrente, "13º", 120000, tipo="receita", intervalo_meses=12)
    _rec(db, corrente, "Poupança", 10000, tipo="transferencia", conta_destino_id=outra.id)
    _rec(db, corrente, "Academia antiga", 9900, ativa=False)
    _rec(db, corrente, "Curso", 5000, fim="2026-11")
    db.add_all([
        Assinatura(nome="Música", padrao="MUSICA", valor=2000, conta_id=cartao.id, dia=15),
        Assinatura(nome="Nuvem", padrao="NUVEM", valor=12000, intervalo_meses=12, conta_id=cartao.id),
        Assinatura(nome="Vídeo", padrao="VIDEO", valor=4000, conta_id=cartao.id, ativa=False,
                   cancelada_em=date(2026, 9, 1)),
    ])
    db.flush()
    return corrente, outra, cartao


def test_custo_fixo_soma_despesas_e_assinaturas_por_mes(db):
    _cenario(db)
    p = painel_fixos(db, HOJE)
    # conta: 1.200 + 300 + 185×52/12 (801,66) + 100 + 1.200/12; cartão: 90 + 20 + 120/12
    assert p.total_conta == 120000 + 30000 + 80166 + 10000 + 10000
    assert p.total_cartao == 9000 + 2000 + 1000
    assert p.custo_mensal == p.total_conta + p.total_cartao
    assert p.custo_anual == p.custo_mensal * 12


def test_detalhe_por_forma_de_pagamento_e_conta(db):
    _cenario(db)
    p = painel_fixos(db, HOJE)
    assert [(g.conta.nome, g.total) for g in p.na_conta] == [("Banco A", 240166), ("Banco B", 10000)]
    # dentro da conta: semanais, mensais pelo dia, depois os de meses em meses e os anuais
    assert [i.nome for i in p.na_conta[0].itens] == ["Faxina", "Luz", "Aluguel", "IPVA"]
    assert [(g.conta.nome, [i.nome for i in g.itens]) for g in p.no_cartao] == [
        ("Cartão X", ["Telefone", "Música", "Nuvem"])]
    musica = p.no_cartao[0].itens[1]
    assert musica.assinatura is not None and musica.recorrencia is None and musica.mensal == 2000


def test_entradas_e_aportes_em_blocos_proprios_fora_do_custo(db):
    _cenario(db)
    p = painel_fixos(db, HOJE)
    assert [i.nome for i in p.entradas] == ["Salário", "13º"] and p.total_entradas == 900000 + 10000
    assert [i.nome for i in p.aportes] == ["Poupança"] and p.total_aportes == 10000
    assert p.pct_da_renda == round(p.custo_mensal * 100 / p.total_entradas)


def test_encerradas_juntam_recorrencias_e_assinaturas_canceladas(db):
    _cenario(db)
    p = painel_fixos(db, HOJE)
    assert [i.nome for i in p.encerradas] == ["Academia antiga", "Curso", "Vídeo"]


def test_sem_entradas_nao_calcula_percentual(db):
    conta = nova_conta(db)
    _rec(db, conta, "Aluguel", 120000)
    db.flush()
    p = painel_fixos(db, HOJE)
    assert p.pct_da_renda is None and p.custo_mensal == 120000


def test_custo_fixo_mensal_dos_atalhos_bate_com_a_pagina(db):
    from app.services.fixos import custo_fixo_mensal
    _cenario(db)
    p = painel_fixos(db, HOJE)
    n = sum(len(g.itens) for g in p.na_conta + p.no_cartao)
    assert custo_fixo_mensal(db, HOJE) == (n, p.custo_mensal)
