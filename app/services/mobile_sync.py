"""Ponte bidirecional sem conflitos no Google Drive para o app mobile (Google Apps Script).

Regra de escritor único:
- `estado.json` é escrito apenas pelo PC (atômico via `.tmp` + `os.replace`).
- `fila/pendente_<uuid>.json` é criado pelo celular (1 arquivo imutável por lançamento);
  o PC importa como `origem="manual"` (`efetivado=True`), guarda o UUID em `config["mobile_ids_importados"]`,
  apaga o arquivo e reexporta `estado.json`.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.periodo import competencia_de
from app.models import Categoria, Conta, Lancamento, get_config, set_config
from app.services.backup import PASTA_BACKUP_PADRAO
from app.services.categorizar_ia import categorias_usaveis, rotulo_categoria
from app.services.faturas import cartoes_ativos, fatura_do_mes, resumo_cartao
from app.services.lancamentos import criar_lancamento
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


def pasta_mobile(s: Session) -> Path:
    return Path(get_config(s, CHAVE_PASTA_MOBILE, str(PASTA_MOBILE_PADRAO)))


def _ids_importados(s: Session) -> list[str]:
    return list(get_config(s, CHAVE_IDS_IMPORTADOS, []) or [])


def _registrar_id_importado(s: Session, uid: str) -> None:
    ids = _ids_importados(s)
    if uid not in ids:
        ids.append(uid)
        set_config(s, CHAVE_IDS_IMPORTADOS, ids[-MAX_IDS_BANCO:])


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
    for c in cartoes:
        r = resumo_cartao(s, c, hoje)
        cartoes_json.append({
            "id": c.id,
            "nome": c.nome,
            "cor": c.cor,
            "moeda": c.moeda,
            "limite": r["limite"],
            "disponivel": r["disponivel"],
            "fatura_aberta": {
                "competencia": r["competencia"],
                "total": r["total"],
                "vencimento": r["vencimento"].isoformat(),
                "fechamento": r["fechamento"].isoformat(),
            },
            "fatura_fechada": {
                "competencia": r["fechada"]["competencia"],
                "total": r["fechada"]["total"],
                "vencimento": r["fechada"]["vencimento"].isoformat(),
                "status": r["fechada"]["status"],
            },
        })

    todas_cats = {c.id: c for c in s.scalars(select(Categoria))}
    cats_json = {
        tipo: [
            {"id": c.id, "nome": rotulo_categoria(c, todas_cats)}
            for c in categorias_usaveis(s, tipo)
        ]
        for tipo in ("despesa", "receita")
    }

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
        },
        "contas": contas_json,
        "cartoes": cartoes_json,
        "categorias": cats_json,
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


def _validar_payload(s: Session, dados: object) -> tuple[str, Conta, date, str, int, str, int | None]:
    if not isinstance(dados, dict):
        raise ValueError("payload não é um objeto JSON")
    uid = str(dados.get("id") or "").strip()
    if not uid:
        raise ValueError("id ausente")
    tipo = dados.get("tipo")
    if tipo not in ("despesa", "receita"):
        raise ValueError(f"tipo inválido: {tipo!r}")
    conta_id = dados.get("conta_id")
    if type(conta_id) is not int:
        raise ValueError("conta_id inválido")
    conta = s.get(Conta, conta_id)
    if conta is None or not conta.ativa:
        raise ValueError(f"conta {conta_id} inexistente ou inativa")
    if conta.tipo == "cartao" and tipo != "despesa":
        raise ValueError("no cartão só é possível lançar despesa")
    valor = dados.get("valor")
    if type(valor) is not int or valor <= 0:
        raise ValueError("valor deve ser inteiro positivo em centavos")
    descricao = str(dados.get("descricao") or "").strip()
    if not descricao:
        raise ValueError("descrição vazia")
    try:
        dt = date.fromisoformat(str(dados.get("data") or "")[:10])
    except ValueError as exc:
        raise ValueError("data inválida") from exc
    cat_raw = dados.get("categoria_id")
    cat_id: int | None = None
    if type(cat_raw) is int:
        cat = s.get(Categoria, cat_raw)
        if cat is not None and cat.ativa and cat.tipo == tipo:
            cat_id = cat.id
    return uid, conta, dt, descricao, valor, tipo, cat_id


def importar_fila(s: Session, pasta: Path, *, commitar: bool = False) -> dict:
    """Consome `fila/pendente_*.json`, grava como `manual`/`efetivado` e apaga após gravar.
    Arquivos inválidos vão para `erros/` sem travar os demais.
    `config["erro_mobile_sync"]` só é limpo quando há lote não vazio processado sem erros."""
    fila = pasta / "fila"
    if not fila.exists():
        return {"importados": 0, "duplicados": 0, "erros": 0}

    arquivos = sorted(fila.glob("pendente_*.json"))
    if not arquivos:
        return {"importados": 0, "duplicados": 0, "erros": 0}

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
                uid, conta, dt, descricao, valor, tipo, cat_id = _validar_payload(s, dados)
                criar_lancamento(
                    s, conta=conta, data=dt, descricao=descricao, valor_abs=valor,
                    tipo=tipo, categoria_id=cat_id, efetivado=True,
                )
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
    res = importar_fila(s, pasta, commitar=commitar)
    exportar_estado(s, pasta, agora, hoje)
    return {"ativo": True, **res}
