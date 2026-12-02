import json
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import func, select

from app.importers.base import ResultadoLeitura, TransacaoBruta
from app.models import Caixinha, Fatura, Lancamento, Meta, Recorrencia, get_config, set_config
from app.services.importacao import propor_importacao
from app.services.mobile_sync import (
    CHAVE_ERRO_MOBILE,
    CHAVE_IDS_IMPORTADOS,
    construir_estado,
    exportar_estado,
    importar_fila,
    sincronizar_mobile,
)
from tests.conftest import HOJE_TESTE
from tests.factories import nova_categoria, nova_conta, novo_cartao, novo_lancamento


def _escrever_pendente(pasta: Path, item: dict, nome: str | None = None) -> Path:
    fila = pasta / "fila"
    fila.mkdir(parents=True, exist_ok=True)
    arq = fila / (nome or f"pendente_{item['id']}.json")
    arq.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    return arq


def test_exportar_estado_contem_saldos_brl_usd_cartoes_categorias_e_ultimos_30(session, tmp_path):
    itau = nova_conta(session, "Itaú", saldo=100_000)
    nova_conta(session, "Reserva", tipo="investimento", saldo=500_000, sl=False)
    nomad = nova_conta(session, "Nomad", saldo=25_000)
    nomad.moeda = "USD"
    cartao = novo_cartao(session, "Cartão Itaú", pagadora=itau, limite=500_000, fechamento=5, vencimento=12)
    cat_d = nova_categoria(session, "Mercado", tipo="despesa")
    cat_r = nova_categoria(session, "Salário", tipo="receita")
    # 35 lançamentos efetivados para testar corte em 30
    for i in range(35):
        novo_lancamento(session, itau, date(2026, 9, 1 + (i % 28)), -100 * (i + 1),
                        descricao=f"Compra {i}", categoria=cat_d, status="efetivado")
    novo_lancamento(session, itau, date(2026, 10, 2), 300_000, descricao="Salario Out",
                    tipo="receita", categoria=cat_r, status="efetivado")
    novo_lancamento(session, nomad, date(2026, 10, 2), -5_000, descricao="Cafe USD", status="efetivado")
    session.flush()

    agora = datetime(2026, 10, 5, 14, 30)
    pasta = tmp_path / "mobile"
    arq = exportar_estado(session, pasta, agora, HOJE_TESTE)
    assert arq == pasta / "estado.json" and arq.exists()
    assert not (pasta / "estado.json.tmp").exists()

    dados = json.loads(arq.read_text(encoding="utf-8"))
    assert dados["versao"] == 1
    assert dados["gerado_em"] == "2026-10-05T14:30:00"
    assert dados["mes"] == "2026-10"
    assert len(dados["ultimos_lancamentos"]) == 30

    por_nome = {c["nome"]: c for c in dados["contas"]}
    assert por_nome["Itaú"]["entra_saldo_liquido"] is True and por_nome["Itaú"]["moeda"] == "BRL"
    assert por_nome["Reserva"]["entra_saldo_liquido"] is False
    # USD sem cotação: saldo_atual em centavos nativos USD (20000) e saldo_atual_brl None (nunca R$ 0,00 falso)
    assert por_nome["Nomad"]["moeda"] == "USD" and por_nome["Nomad"]["saldo_atual"] == 20_000
    assert por_nome["Nomad"]["saldo_atual_brl"] is None

    assert len(dados["cartoes"]) == 1
    c_json = dados["cartoes"][0]
    assert c_json["id"] == cartao.id and c_json["limite"] == 500_000
    assert "fatura_pendente" in c_json and "fatura_mes" in c_json and "fatura_aberta" in c_json and "fatura_fechada" in c_json
    assert c_json["fatura_mes"]["vencimento"].startswith("2026-10")
    assert len(c_json["faturas_opcoes"]) == 4
    assert dados["melhor_cartao"]["id"] == cartao.id
    assert "total_cartoes_pendentes" in dados["resumo_mes"]

    assert any(c["id"] == cat_d.id for c in dados["categorias"]["despesa"])
    assert any(c["id"] == cat_r.id for c in dados["categorias"]["receita"])
    assert "caixinhas" in dados and "objetivos" in dados


def test_importar_fila_cria_despesa_conta_cartao_receita_idempotente_e_concilia_com_openfinance(session, tmp_path):
    itau = nova_conta(session, "Itaú", saldo=100_000)
    cartao = novo_cartao(session, "Cartão Nubank", pagadora=itau, limite=300_000, fechamento=25, vencimento=1)
    cat_d = nova_categoria(session, "Restaurante", tipo="despesa")
    cat_r = nova_categoria(session, "Freelance", tipo="receita")
    session.flush()

    pasta = tmp_path / "mobile"
    u1 = "550e8400-e29b-41d4-a716-446655440001"
    u2 = "550e8400-e29b-41d4-a716-446655440002"
    u3 = "550e8400-e29b-41d4-a716-446655440003"
    f1 = _escrever_pendente(pasta, {
        "id": u1, "criado_em": "2026-10-05T12:00:00", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 4590, "descricao": "Almoço Centro", "categoria_id": cat_d.id,
    })
    f2 = _escrever_pendente(pasta, {
        "id": u2, "criado_em": "2026-10-05T12:05:00", "tipo": "despesa", "conta_id": cartao.id,
        "data": "2026-10-05", "valor": 8990, "descricao": "Farmacia Popular", "categoria_id": cat_d.id,
    })
    f3 = _escrever_pendente(pasta, {
        "id": u3, "criado_em": "2026-10-05T12:10:00", "tipo": "receita", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 150_000, "descricao": "Freela App", "categoria_id": cat_r.id,
    })

    res = importar_fila(session, pasta)
    assert res == {"importados": 3, "duplicados": 0, "erros": 0}
    assert not f1.exists() and not f2.exists() and not f3.exists()
    assert set(get_config(session, CHAVE_IDS_IMPORTADOS, [])) == {u1, u2, u3}

    lancs = list(session.scalars(select(Lancamento).order_by(Lancamento.id)))
    assert len(lancs) == 3
    assert all(l.origem == "manual" and l.status == "efetivado" and l.hash_dedup is None for l in lancs)
    assert [(l.conta_id, l.tipo, l.valor) for l in lancs] == [
        (itau.id, "despesa", -4590),
        (cartao.id, "despesa", -8990),
        (itau.id, "receita", 150_000),
    ]
    assert lancs[1].fatura_id is not None and session.get(Fatura, lancs[1].fatura_id).competencia == "2026-10"

    # Reaparecimento do mesmo UUID (atraso de sync do Drive): não duplica e apaga o arquivo
    f2_dup = _escrever_pendente(pasta, {
        "id": u2, "criado_em": "2026-10-05T12:05:00", "tipo": "despesa", "conta_id": cartao.id,
        "data": "2026-10-05", "valor": 8990, "descricao": "Farmacia Popular", "categoria_id": cat_d.id,
    })
    res_dup = importar_fila(session, pasta)
    assert res_dup == {"importados": 0, "duplicados": 1, "erros": 0}
    assert not f2_dup.exists()
    assert session.scalar(select(func.count(Lancamento.id))) == 3

    # Reconciliação automática quando Open Finance trouxer a mesma compra no cartão depois
    of_res = ResultadoLeitura(
        origem="openfinance", banco=None, tipo_conta="cartao", identificador_conta="pluggy:nu",
        transacoes=[TransacaoBruta(date(2026, 10, 5), "Farmacia Popular", "FARMACIA POPULAR", -8990, id_externo="pl-1")],
    )
    prop = propor_importacao(session, of_res, cartao, HOJE_TESTE)
    assert prop.linhas[0].status == "conciliar" and prop.linhas[0].conciliar_com_id == lancs[1].id


def test_importar_fila_isola_arquivos_invalidos_em_erros_sem_travar_validos(session, tmp_path):
    itau = nova_conta(session, "Itaú")
    cartao = novo_cartao(session, "Cartão", pagadora=itau)
    session.flush()
    pasta = tmp_path / "mobile"
    (pasta / "fila").mkdir(parents=True)

    # 1) JSON quebrado
    (pasta / "fila" / "pendente_quebrado.json").write_text("{json invalido", encoding="utf-8")
    # 2) Receita em cartão (inválido)
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440010", "tipo": "receita", "conta_id": cartao.id,
        "data": "2026-10-05", "valor": 5000, "descricao": "Estorno errado", "categoria_id": None,
    })
    # 3) Valor <= 0
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440011", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 0, "descricao": "Zero", "categoria_id": None,
    })
    # 4) Válido
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440012", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 1200, "descricao": "Cafe", "categoria_id": None,
    })

    res = importar_fila(session, pasta)
    assert res == {"importados": 1, "duplicados": 0, "erros": 3}
    assert len(list((pasta / "erros").glob("*.json"))) == 3
    assert len(list((pasta / "fila").glob("*.json"))) == 0
    assert get_config(session, CHAVE_ERRO_MOBILE) is not None


def test_erro_mobile_sync_so_limpa_em_lote_nao_vazio_sem_erros(session, tmp_path):
    itau = nova_conta(session, "Itaú")
    session.flush()
    pasta = tmp_path / "mobile"
    set_config(session, CHAVE_ERRO_MOBILE, "erro anterior")

    # Fila vazia: não apaga o erro registrado
    assert importar_fila(session, pasta) == {"importados": 0, "duplicados": 0, "erros": 0}
    assert get_config(session, CHAVE_ERRO_MOBILE) == "erro anterior"

    # Lote válido não vazio sem erros: limpa o erro
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440020", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 2500, "descricao": "Padaria", "categoria_id": None,
    })
    assert importar_fila(session, pasta) == {"importados": 1, "duplicados": 0, "erros": 0}
    assert get_config(session, CHAVE_ERRO_MOBILE) is None


def test_sincronizar_mobile_ignora_pasta_pai_inexistente(session, tmp_path):
    nova_conta(session, "Itaú")
    session.flush()
    pasta_inexistente = tmp_path / "nao-existe" / "mobile"
    res = sincronizar_mobile(session, pasta_inexistente, datetime(2026, 10, 5, 10, 0), HOJE_TESTE)
    assert res == {"ativo": False, "importados": 0, "duplicados": 0, "erros": 0}
    assert not pasta_inexistente.exists()
    assert construir_estado(session, datetime(2026, 10, 5, 10, 0), HOJE_TESTE)["ids_processados"] == []


def test_rotina_segundo_plano_sincroniza_pula_demo_e_nao_levanta(app_teste, db, tmp_path, monkeypatch):
    from app import main

    itau = nova_conta(db, "Itaú", saldo=50_000)
    db.commit()
    pasta = tmp_path / "mobile"
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440099", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 1990, "descricao": "Lanche Mobile", "categoria_id": None,
    })

    # Modo demo: não toca no Drive
    monkeypatch.setattr(main, "modo_demo", lambda: True)
    assert main.sincronizar_mobile_em_segundo_plano(
        app_teste.state.fabrica_sessao, datetime(2026, 10, 5, 15, 0), HOJE_TESTE, pasta=pasta,
    ) is None
    assert not (pasta / "estado.json").exists()

    # Modo normal: importa a fila e exporta estado.json
    monkeypatch.setattr(main, "modo_demo", lambda: False)
    res = main.sincronizar_mobile_em_segundo_plano(
        app_teste.state.fabrica_sessao, datetime(2026, 10, 5, 15, 0), HOJE_TESTE, pasta=pasta,
    )
    assert res == {"ativo": True, "importados": 1, "duplicados": 0, "erros": 0}
    assert (pasta / "estado.json").exists()

    # Erro inesperado de I/O nunca levanta
    def explode(*args, **kwargs):
        raise OSError("disco indisponível")

    monkeypatch.setattr(main, "sincronizar_mobile", explode)
    assert main.sincronizar_mobile_em_segundo_plano(
        app_teste.state.fabrica_sessao, datetime(2026, 10, 5, 15, 5), HOJE_TESTE, pasta=pasta,
    ) is None


def test_importar_fila_suporta_parcelamento_repeticao_recorrencia_e_transferencia(session, tmp_path):
    itau = nova_conta(session, "Itaú", saldo=200_000)
    nubank = nova_conta(session, "Nubank", saldo=50_000)
    cartao = novo_cartao(session, "Cartão Itaú", pagadora=itau, limite=500_000, fechamento=10, vencimento=18)
    cat_d = nova_categoria(session, "Eletrônicos", tipo="despesa")
    cat_r = nova_categoria(session, "Aluguel", tipo="receita")
    cx = Caixinha(conta_id=nubank.id, nome="Viagem", ativa=True)
    meta = Meta(nome="Notebook", tipo="objetivo", valor_alvo=300_000, ativa=True)
    session.add_all([cx, meta])
    session.flush()

    estado = construir_estado(session, datetime(2026, 10, 5, 10, 0), HOJE_TESTE)
    assert any(c["id"] == cx.id for c in estado["caixinhas"])
    assert any(m["id"] == meta.id for m in estado["objetivos"])

    pasta = tmp_path / "mobile"
    # 1) Compra parcelada 3x no cartão com fatura explícita, tags e observação
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440101", "tipo": "despesa", "conta_id": cartao.id,
        "data": "2026-10-05", "valor": 100_000, "descricao": "Monitor 4K", "categoria_id": cat_d.id,
        "repetir": "parcelada", "parcelas": 3, "fatura_competencia": "2026-11",
        "tags": ["escritorio", "tech"], "observacao": "Loja X",
    })
    # 2) Receita repetida 2x a cada 2 meses
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440102", "tipo": "receita", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 80_000, "descricao": "Consultoria", "categoria_id": cat_r.id,
        "repetir": "repetida", "parcelas": 2, "intervalo": 2, "efetivado": True,
    })
    # 3) Despesa fixa mensal com fim_vezes=3
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440103", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 12_000, "descricao": "Academia", "categoria_id": cat_d.id,
        "repetir": "fixa", "unidade": "mes", "intervalo": 1, "fim_vezes": 3, "efetivado": False,
    })
    # 4) Transferência entre contas com caixinha e objetivo
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440104", "tipo": "transferencia", "conta_id": itau.id,
        "conta_destino_id": nubank.id, "data": "2026-10-05", "valor": 30_000,
        "descricao": "Aporte Viagem", "caixinha_id": cx.id, "meta_id": meta.id, "efetivado": True,
    })
    # 5) Inválido: receita parcelada
    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440105", "tipo": "receita", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 50_000, "descricao": "Erro",
        "repetir": "parcelada", "parcelas": 3,
    })

    res = importar_fila(session, pasta, hoje=HOJE_TESTE)
    assert res == {"importados": 4, "duplicados": 0, "erros": 1}

    # Verifica compra parcelada (33334, 33333, 33333) nas faturas 2026-11, 2026-12, 2027-01
    parcelas = list(session.scalars(
        select(Lancamento).where(Lancamento.descricao == "Monitor 4K").order_by(Lancamento.parcela_num)
    ))
    assert len(parcelas) == 3
    assert [p.valor for p in parcelas] == [-33334, -33333, -33333]
    assert [session.get(Fatura, p.fatura_id).competencia for p in parcelas] == ["2026-11", "2026-12", "2027-01"]
    assert parcelas[0].observacao == "Loja X" and {t.nome for t in parcelas[0].tags} == {"escritorio", "tech"}

    # Verifica repetida 2x a cada 2 meses
    reps = list(session.scalars(
        select(Lancamento).where(Lancamento.descricao == "Consultoria").order_by(Lancamento.parcela_num)
    ))
    assert [(r.data, r.valor, r.status) for r in reps] == [
        (date(2026, 10, 5), 80_000, "efetivado"),
        (date(2026, 12, 5), 80_000, "pendente"),
    ]

    # Verifica recorrência fixa criada
    recs = list(session.scalars(select(Recorrencia).where(Recorrencia.descricao == "Academia")))
    assert len(recs) == 1 and recs[0].max_ocorrencias == 3 and recs[0].intervalo_meses == 1
    acad_lancs = list(session.scalars(select(Lancamento).where(Lancamento.recorrencia_id == recs[0].id)))
    assert len(acad_lancs) >= 1 and acad_lancs[0].status == "pendente"

    # Verifica transferência com caixinha e meta
    trfs = list(session.scalars(
        select(Lancamento).where(Lancamento.descricao == "Aporte Viagem").order_by(Lancamento.valor)
    ))
    assert len(trfs) == 2
    assert (trfs[0].conta_id, trfs[0].valor) == (itau.id, -30_000)
    assert (trfs[1].conta_id, trfs[1].valor, trfs[1].caixinha_id, trfs[1].meta_id) == (nubank.id, 30_000, cx.id, meta.id)


def test_rota_configuracoes_sincroniza_mobile_e_mostra_status(client, db, tmp_path):
    from app.services.mobile_sync import CHAVE_PASTA_MOBILE

    itau = nova_conta(db, "Itaú", saldo=50_000)
    pasta = tmp_path / "mobile"
    set_config(db, CHAVE_PASTA_MOBILE, str(pasta))
    db.commit()

    _escrever_pendente(pasta, {
        "id": "550e8400-e29b-41d4-a716-446655440201", "tipo": "despesa", "conta_id": itau.id,
        "data": "2026-10-05", "valor": 1500, "descricao": "Café Forçado", "categoria_id": None,
    })

    pagina_antes = client.get("/configuracoes?aba=backup")
    assert pagina_antes.status_code == 200
    assert "App mobile (Google Drive)" in pagina_antes.text
    assert "Sincronizar celular agora" in pagina_antes.text

    resp = client.post("/configuracoes/mobile/sincronizar")
    assert resp.status_code == 200 and "aba=backup" in str(resp.url)
    assert "estado.json atualizado no Drive" in resp.text
    assert "1 lançamento(s) importado(s)" in resp.text
    assert (pasta / "estado.json").exists()
    db.expire_all()
    assert db.scalar(select(Lancamento).where(Lancamento.descricao == "Café Forçado")) is not None
