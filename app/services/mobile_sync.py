"""Ponte bidirecional sem conflitos no Google Drive para o app mobile (Google Apps Script).

Regra de escritor único:
- `estado.json` é escrito apenas pelo PC (atômico via `.tmp` + `os.replace`).
- `fila/pendente_<uuid>.json` é criado pelo celular (1 arquivo imutável por lançamento);
  o PC importa via `registrar_entrada`, guarda o UUID em `config["mobile_ids_importados"]`,
  apaga o arquivo e reexporta `estado.json`.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import relogio
from app.core.periodo import competencia_de, somar_meses
from app.models import Caixinha, Categoria, Conta, Lancamento, Meta, get_config, set_config
from app.services.backup import PASTA_BACKUP_PADRAO
from app.services.caixinhas import marcar_caixinha
from app.services.categorizar_ia import categorias_usaveis, rotulo_categoria
from app.services.entrada_rapida import NovaEntrada, REPETICOES, registrar_entrada
from app.services.faturas import cartoes_ativos, datas_fatura, fatura_do_mes, melhor_cartao_hoje, resumo_cartao
from app.services.resumo_mes import totais_mes
from app.services.saldos import saldo_liquido, saldos_contas

log = logging.getLogger(__name__)

PASTA_MOBILE_PADRAO = PASTA_BACKUP_PADRAO.parent / "mobile"
CHAVE_PASTA_MOBILE = "pasta_mobile"
CHAVE_IDS_IMPORTADOS = "mobile_ids_importados"
CHAVE_ERRO_MOBILE = "erro_mobile_sync"

VERSAO_ESTADO = 1
MAX_ULTIMOS_LANCAMENTOS = 30
MAX_IDS_BANCO = 1000
MAX_IDS_ESTADO = 500
MAX_PARCELAS = 120

_RE_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RE_COMPETENCIA = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def pasta_mobile(s: Session) -> Path:
    return Path(get_config(s, CHAVE_PASTA_MOBILE) or str(PASTA_MOBILE_PADRAO))


def _ids_importados(s: Session) -> list[str]:
    return list(get_config(s, CHAVE_IDS_IMPORTADOS, []) or [])


def _registrar_id_importado(s: Session, uid: str) -> None:
    ids = _ids_importados(s)
    if uid not in ids:
        ids.append(uid)
        set_config(s, CHAVE_IDS_IMPORTADOS, ids[-MAX_IDS_BANCO:])


def _opcoes_fatura_cartao(cartao: Conta, hoje: date) -> list[dict]:
    if not (cartao.dia_fechamento and cartao.dia_vencimento):
        return []
    base = competencia_de(hoje)
    return [
        {"competencia": comp, "rotulo": f"Vence {datas_fatura(cartao, comp)[1]:%d/%m/%Y}"}
        for comp in (somar_meses(base, i) for i in range(4))
    ]


def _fatura_pendente_cartao(fm: dict, r: dict) -> dict:
    """Próxima fatura ainda não paga do cartão (priorizando a de vencimento mais próximo com valor > 0)."""
    candidatas: dict[str, dict] = {}
    for item in (
        {
            "competencia": fm["competencia"],
            "total": fm["total"],
            "vencimento": fm["vencimento"].isoformat(),
            "fechamento": fm["fechamento"].isoformat(),
            "status": fm["status"],
            "status_chave": fm["status_chave"],
        },
        {
            "competencia": r["fechada"]["competencia"],
            "total": r["fechada"]["total"],
            "vencimento": r["fechada"]["vencimento"].isoformat(),
            "fechamento": "",
            "status": r["fechada"]["status"],
            "status_chave": r["fechada"]["status_chave"],
        },
        {
            "competencia": r["competencia"],
            "total": r["total"],
            "vencimento": r["vencimento"].isoformat(),
            "fechamento": r["fechamento"].isoformat(),
            "status": r["status"],
            "status_chave": r["status_chave"],
        },
    ):
        comp = item["competencia"]
        if comp not in candidatas or not candidatas[comp]["fechamento"]:
            candidatas[comp] = item
    ordenadas = sorted(candidatas.values(), key=lambda x: x["vencimento"])
    nao_pagas = [f for f in ordenadas if f["status_chave"] != "paga"]
    for f in nao_pagas:
        if f["total"] > 0:
            return f
    return nao_pagas[0] if nao_pagas else ordenadas[-1]


def construir_estado(s: Session, agora: datetime, hoje: date) -> dict:
    """Snapshot leve (somente leitura) para o Web App mobile: sem chaves, CPF ou dados sensíveis."""
    mes = competencia_de(hoje)
    saldos = saldos_contas(s, hoje, mes, tipos=("corrente", "investimento"))
    cartoes = cartoes_ativos(s)
    totais = totais_mes(s, mes)
    faturas_mes = [fatura_do_mes(s, c, mes, hoje) for c in cartoes]

    contas_json = [
        {
            "id": sc.conta_id,
            "nome": sc.nome,
            "tipo": sc.tipo,
            "cor": sc.cor,
            "moeda": sc.moeda,
            "entra_saldo_liquido": sc.entra_saldo_liquido,
            "saldo_atual": sc.atual_moeda if sc.moeda != "BRL" else sc.atual,
            "saldo_atual_brl": None if sc.sem_cotacao else sc.atual,
            "saldo_previsto": sc.previsto_mes,
        }
        for sc in saldos
    ]

    cartoes_json = []
    total_cartoes_pendentes = 0
    for c, fm in zip(cartoes, faturas_mes):
        r = resumo_cartao(s, c, hoje)
        fp = _fatura_pendente_cartao(fm, r)
        if c.moeda == "BRL" and fp["status_chave"] != "paga" and fp["total"] > 0:
            total_cartoes_pendentes += fp["total"]
        cartoes_json.append({
            "id": c.id,
            "nome": c.nome,
            "cor": c.cor,
            "moeda": c.moeda,
            "limite": r["limite"],
            "disponivel": r["disponivel"],
            "fatura_pendente": fp,
            "fatura_mes": {
                "competencia": fm["competencia"],
                "total": fm["total"],
                "vencimento": fm["vencimento"].isoformat(),
                "fechamento": fm["fechamento"].isoformat(),
                "status": fm["status"],
                "status_chave": fm["status_chave"],
            },
            "fatura_aberta": {
                "competencia": r["competencia"],
                "total": r["total"],
                "vencimento": r["vencimento"].isoformat(),
                "fechamento": r["fechamento"].isoformat(),
                "status": r["status"],
                "status_chave": r["status_chave"],
            },
            "fatura_fechada": {
                "competencia": r["fechada"]["competencia"],
                "total": r["fechada"]["total"],
                "vencimento": r["fechada"]["vencimento"].isoformat(),
                "status": r["fechada"]["status"],
                "status_chave": r["fechada"]["status_chave"],
            },
            "faturas_opcoes": _opcoes_fatura_cartao(c, hoje),
        })

    mc = melhor_cartao_hoje(s, hoje)
    melhor_cartao_json = (
        {
            "id": mc["cartao"].id,
            "nome": mc["cartao"].nome,
            "cor": mc["cartao"].cor,
            "moeda": mc["cartao"].moeda,
            "vencimento": mc["vencimento"].isoformat(),
            "dias": mc["dias"],
            "disponivel": mc["disponivel"],
        }
        if mc is not None
        else None
    )

    todas_cats = {c.id: c for c in s.scalars(select(Categoria))}
    cats_json = {
        tipo: [
            {"id": c.id, "nome": rotulo_categoria(c, todas_cats)}
            for c in categorias_usaveis(s, tipo)
        ]
        for tipo in ("despesa", "receita")
    }

    caixinhas_json = [
        {"id": cx.id, "nome": cx.nome, "conta_id": cx.conta_id, "conta_nome": conta_nome}
        for cx, conta_nome in s.execute(
            select(Caixinha, Conta.nome)
            .join(Conta, Conta.id == Caixinha.conta_id)
            .where(Caixinha.ativa)
            .order_by(Conta.nome, Caixinha.nome)
        )
    ]

    objetivos_json = [
        {"id": m.id, "nome": m.nome}
        for m in s.scalars(
            select(Meta)
            .where(Meta.ativa, Meta.tipo != "economia_mensal")
            .order_by(Meta.nome)
        )
    ]

    contas_map = {c.id: c for c in s.scalars(select(Conta))}
    ultimos_rows = list(s.scalars(
        select(Lancamento)
        .where(
            Lancamento.status == "efetivado",
            Lancamento.ignorar.is_(False),
            Lancamento.tipo.in_(("despesa", "receita")),
        )
        .order_by(Lancamento.data.desc(), Lancamento.id.desc())
        .limit(MAX_ULTIMOS_LANCAMENTOS)
    ))
    ultimos_json = []
    for l in ultimos_rows:
        conta = contas_map.get(l.conta_id)
        cat = todas_cats.get(l.categoria_id) if l.categoria_id else None
        ultimos_json.append({
            "id": l.id,
            "data": l.data.isoformat(),
            "descricao": l.descricao,
            "valor": l.valor,
            "tipo": l.tipo,
            "moeda": conta.moeda if conta else "BRL",
            "conta_nome": conta.nome if conta else "",
            "categoria_nome": cat.nome if cat else "",
        })

    return {
        "versao": VERSAO_ESTADO,
        "gerado_em": agora.replace(tzinfo=None).isoformat(timespec="seconds"),
        "mes": mes,
        "resumo_mes": {
            "saldo_liquido_atual": saldo_liquido(saldos),
            "saldo_liquido_previsto": saldo_liquido(saldos, "previsto_mes"),
            "receitas_efetivado": totais.receitas_efetivado,
            "despesas_efetivado": totais.despesas_efetivado,
            "total_cartoes_mes": sum(f["total"] for f in faturas_mes),
            "total_cartoes_pendentes": total_cartoes_pendentes,
        },
        "contas": contas_json,
        "cartoes": cartoes_json,
        "melhor_cartao": melhor_cartao_json,
        "categorias": cats_json,
        "caixinhas": caixinhas_json,
        "objetivos": objetivos_json,
        "ultimos_lancamentos": ultimos_json,
        "ids_processados": _ids_importados(s)[-MAX_IDS_ESTADO:],
    }


def exportar_estado(s: Session, pasta: Path, agora: datetime, hoje: date) -> Path:
    """Escreve `estado.json` atomicamente (`.tmp` + `os.replace`) para evitar leitura parcial no Drive."""
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / "fila").mkdir(exist_ok=True)
    alvo = pasta / "estado.json"
    temporario = pasta / "estado.json.tmp"
    conteudo = json.dumps(construir_estado(s, agora, hoje), ensure_ascii=False, indent=2)
    try:
        temporario.write_text(conteudo, encoding="utf-8")
        os.replace(temporario, alvo)
    except BaseException:
        temporario.unlink(missing_ok=True)
        raise
    return alvo


def _mover_para_erros(arquivo: Path, pasta: Path) -> None:
    erros = pasta / "erros"
    erros.mkdir(parents=True, exist_ok=True)
    destino = erros / arquivo.name
    if destino.exists():
        destino = erros / f"{arquivo.stem}-{datetime.now():%Y%m%d%H%M%S}{arquivo.suffix}"
    shutil.move(str(arquivo), str(destino))


def _parse_data_iso(raw: object, nome: str) -> date:
    texto = str(raw or "").strip()
    if not _RE_DATA.fullmatch(texto):
        raise ValueError(f"{nome} inválida")
    try:
        return date.fromisoformat(texto)
    except ValueError as exc:
        raise ValueError(f"{nome} inválida") from exc


def _validar_payload(s: Session, dados: object) -> tuple[str, NovaEntrada, int | None]:
    if not isinstance(dados, dict):
        raise ValueError("payload não é um objeto JSON")
    uid = str(dados.get("id") or "").strip()
    if not uid:
        raise ValueError("id ausente")

    tipo_raw = dados.get("tipo")
    if tipo_raw not in ("despesa", "receita", "transferencia", "cartao"):
        raise ValueError(f"tipo inválido: {tipo_raw!r}")

    conta_id = dados.get("conta_id")
    if type(conta_id) is not int:
        raise ValueError("conta_id inválido")
    conta = s.get(Conta, conta_id)
    if conta is None or not conta.ativa:
        raise ValueError(f"conta {conta_id} inexistente ou inativa")

    if conta.tipo == "cartao":
        if tipo_raw not in ("despesa", "cartao"):
            raise ValueError("no cartão só é possível lançar despesa")
        tipo_entrada = "cartao"
    else:
        if tipo_raw == "cartao":
            raise ValueError("conta escolhida não é cartão de crédito")
        tipo_entrada = tipo_raw

    conta_destino_id: int | None = None
    if tipo_entrada == "transferencia":
        dest_raw = dados.get("conta_destino_id")
        if type(dest_raw) is not int:
            raise ValueError("conta_destino_id inválido")
        destino = s.get(Conta, dest_raw)
        if destino is None or not destino.ativa or destino.tipo == "cartao":
            raise ValueError("conta de destino inexistente ou inválida")
        conta_destino_id = destino.id

    valor = dados.get("valor")
    if type(valor) is not int or valor <= 0:
        raise ValueError("valor deve ser inteiro positivo em centavos")

    descricao = str(dados.get("descricao") or "").strip()[:160]
    if tipo_entrada != "transferencia" and not descricao:
        raise ValueError("descrição vazia")

    dt = _parse_data_iso(dados.get("data"), "data")

    cat_id: int | None = None
    if tipo_entrada != "transferencia":
        cat_raw = dados.get("categoria_id")
        if type(cat_raw) is int:
            cat = s.get(Categoria, cat_raw)
            tipo_cat = "receita" if tipo_entrada == "receita" else "despesa"
            if cat is not None and cat.ativa and cat.tipo == tipo_cat:
                cat_id = cat.id

    efetivado_raw = dados.get("efetivado", True)
    if not isinstance(efetivado_raw, bool):
        raise ValueError("efetivado inválido")
    efetivado = efetivado_raw

    ignorar_raw = dados.get("ignorar", False)
    if not isinstance(ignorar_raw, bool):
        raise ValueError("ignorar inválido")
    ignorar = ignorar_raw

    repetir = dados.get("repetir") or "nao"
    if repetir not in REPETICOES:
        raise ValueError(f"opção de repetição inválida: {repetir!r}")

    parcelas_raw = dados.get("parcelas", 1)
    if type(parcelas_raw) is not int or parcelas_raw < 1 or parcelas_raw > MAX_PARCELAS:
        raise ValueError("parcelas inválido")
    parcelas = parcelas_raw

    intervalo_raw = dados.get("intervalo", 1)
    if type(intervalo_raw) is not int or not 1 <= intervalo_raw <= 120:
        raise ValueError("intervalo inválido")
    intervalo = intervalo_raw

    unidade = dados.get("unidade") or "mes"
    if unidade not in ("mes", "semana", "ano"):
        raise ValueError("unidade inválida")

    dias_raw = dados.get("dias_semana") or []
    if not isinstance(dias_raw, list) or any(type(d) is not int or d not in range(7) for d in dias_raw):
        raise ValueError("dias_semana inválido")
    dias_semana = sorted(set(dias_raw))

    fim_data: date | None = None
    if dados.get("fim_data"):
        fim_data = _parse_data_iso(dados.get("fim_data"), "fim_data")

    fim_vezes: int | None = None
    if dados.get("fim_vezes") is not None and dados.get("fim_vezes") != "":
        fv = dados.get("fim_vezes")
        if type(fv) is not int or fv < 1 or fv > MAX_PARCELAS:
            raise ValueError("fim_vezes inválido")
        fim_vezes = fv

    fatura_comp: str | None = None
    if tipo_entrada == "cartao" and dados.get("fatura_competencia"):
        fc = str(dados.get("fatura_competencia")).strip()
        if not _RE_COMPETENCIA.fullmatch(fc):
            raise ValueError("fatura_competencia inválida")
        fatura_comp = fc

    tags_raw = dados.get("tags") or []
    if isinstance(tags_raw, str):
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()][:10]
    elif isinstance(tags_raw, list) and all(isinstance(t, str) for t in tags_raw):
        tags = [t.strip() for t in tags_raw if t.strip()][:10]
    else:
        raise ValueError("tags inválidas")

    obs_raw = dados.get("observacao")
    observacao = str(obs_raw).strip()[:500] if obs_raw else None

    caixinha_id: int | None = None
    cx_raw = dados.get("caixinha_id")
    if tipo_entrada != "cartao" and type(cx_raw) is int:
        cx = s.get(Caixinha, cx_raw)
        if cx is not None and cx.ativa and cx.conta_id in (conta.id, conta_destino_id):
            caixinha_id = cx.id

    meta_id: int | None = None
    meta_raw = dados.get("meta_id")
    if tipo_entrada != "cartao" and type(meta_raw) is int:
        meta = s.get(Meta, meta_raw)
        if meta is not None and meta.ativa and meta.tipo != "economia_mensal":
            meta_id = meta.id

    entrada = NovaEntrada(
        tipo=tipo_entrada,
        valor=valor,
        descricao=descricao,
        data=dt,
        conta_id=conta.id,
        conta_destino_id=conta_destino_id,
        categoria_id=cat_id,
        tags=tags,
        efetivado=efetivado,
        repetir=repetir,
        parcelas=parcelas,
        observacao=observacao,
        ignorar=ignorar,
        fatura_competencia=fatura_comp,
        meta_id=meta_id,
        caixinha_id=caixinha_id,
        intervalo=intervalo,
        unidade=unidade,
        dias_semana=dias_semana,
        fim_data=fim_data,
        fim_vezes=fim_vezes,
    )
    return uid, entrada, caixinha_id


def importar_fila(s: Session, pasta: Path, *, commitar: bool = False, hoje: date | None = None) -> dict:
    """Consome `fila/pendente_*.json`, grava via `registrar_entrada` e apaga após gravar.
    Arquivos inválidos vão para `erros/` sem travar os demais.
    `config["erro_mobile_sync"]` só é limpo quando há lote não vazio processado sem erros."""
    fila = pasta / "fila"
    if not fila.exists():
        return {"importados": 0, "duplicados": 0, "erros": 0}

    arquivos = sorted(fila.glob("pendente_*.json"))
    if not arquivos:
        return {"importados": 0, "duplicados": 0, "erros": 0}

    data_ref = hoje or relogio.hoje()
    ja_importados = set(_ids_importados(s))
    importados = duplicados = erros = 0
    ultimo_erro: str | None = None

    for arq in arquivos:
        try:
            dados = json.loads(arq.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("mobile_sync: arquivo inválido %s: %s", arq.name, exc)
            _mover_para_erros(arq, pasta)
            erros += 1
            ultimo_erro = f"{arq.name}: {exc}"
            continue

        uid_bruto = str(dados.get("id") or "").strip() if isinstance(dados, dict) else ""
        if uid_bruto and uid_bruto in ja_importados:
            arq.unlink(missing_ok=True)
            duplicados += 1
            continue

        try:
            with s.begin_nested():
                uid, entrada, caixinha_id = _validar_payload(s, dados)
                criados = registrar_entrada(s, entrada, data_ref)
                if caixinha_id:
                    marcar_caixinha(s, criados, caixinha_id)
                _registrar_id_importado(s, uid)
            if commitar:
                s.commit()
            ja_importados.add(uid)
            arq.unlink(missing_ok=True)
            importados += 1
        except (ValueError, KeyError, TypeError) as exc:
            log.warning("mobile_sync: lançamento rejeitado %s: %s", arq.name, exc)
            _mover_para_erros(arq, pasta)
            erros += 1
            ultimo_erro = f"{arq.name}: {exc}"

    if erros:
        set_config(s, CHAVE_ERRO_MOBILE, f"{datetime.now():%d/%m/%Y %H:%M} — {ultimo_erro}")
        if commitar:
            s.commit()
    elif importados or duplicados:
        set_config(s, CHAVE_ERRO_MOBILE, None)
        if commitar:
            s.commit()

    return {"importados": importados, "duplicados": duplicados, "erros": erros}


def sincronizar_mobile(s: Session, pasta: Path, agora: datetime, hoje: date, *, commitar: bool = False) -> dict:
    """Importa a fila mobile e reexporta `estado.json`. Se a pasta pai (ex.: `Z:\\Meu Drive\\Finanças\\App`)
    não existir, retorna silenciosamente sem erro (máquina sem Drive montado)."""
    if not pasta.parent.exists():
        return {"ativo": False, "importados": 0, "duplicados": 0, "erros": 0}
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / "fila").mkdir(exist_ok=True)
    res = importar_fila(s, pasta, commitar=commitar, hoje=hoje)
    exportar_estado(s, pasta, agora, hoje)
    return {"ativo": True, **res}


def resumo_mobile(s: Session, pasta: Path | None = None) -> dict:
    """Estado resumido da ponte mobile para exibição em Configurações › Backup."""
    p = pasta or pasta_mobile(s)
    atualizado_em: datetime | None = None
    arq_estado = p / "estado.json"
    if arq_estado.exists():
        try:
            gerado = json.loads(arq_estado.read_text(encoding="utf-8")).get("gerado_em")
            if isinstance(gerado, str) and gerado:
                atualizado_em = datetime.fromisoformat(gerado)
        except (OSError, ValueError):
            pass
    fila = p / "fila"
    pendentes = len(list(fila.glob("pendente_*.json"))) if fila.exists() else 0
    return {
        "pasta": str(p),
        "ativo": p.parent.exists(),
        "atualizado_em": atualizado_em,
        "pendentes_fila": pendentes,
        "erro": get_config(s, CHAVE_ERRO_MOBILE, None),
    }
