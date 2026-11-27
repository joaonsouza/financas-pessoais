"""Perfil local do consultor financeiro e acesso estritamente somente leitura ao SQLite."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

import app.models  # noqa: F401  (garante registro das tabelas)
from app.models import Conta

PISO_RESERVA_PADRAO = 600_000  # R$ 6.000,00 em centavos
CAMINHO_PERFIL_PADRAO = Path(__file__).resolve().parents[3] / "data" / "perfil_consultor.json"


def _dec(valor, padrao: str | None = None) -> Decimal | None:
    if valor is None:
        return Decimal(padrao) if padrao is not None else None
    return Decimal(str(valor))


@dataclass(frozen=True)
class TaxasReferencia:
    cheque_especial_am_pct: Decimal = Decimal("8.0")
    cheque_especial_dias_sem_juros: int = 0
    cheque_especial_cobra_retroativo: bool = True
    parcelamento_fatura_am_pct: Decimal = Decimal("7.5")
    rotativo_am_pct: Decimal = Decimal("13.5")
    emprestimo_pessoal_am_pct: Decimal = Decimal("4.0")


@dataclass(frozen=True)
class ConfigCreditoConta:
    cheque_especial_am_pct: Decimal | None = None
    cheque_especial_dias_sem_juros: int | None = None
    cheque_especial_cobra_retroativo: bool | None = None
    limite_cheque_especial_centavos: int | None = None
    parcelamento_fatura_am_pct: Decimal | None = None
    rotativo_am_pct: Decimal | None = None


@dataclass(frozen=True)
class PerfilConsultor:
    piso_reserva_centavos: int = PISO_RESERVA_PADRAO
    proteger_investimentos: bool = True
    cdi_aa_fallback_pct: Decimal = Decimal("14.25")
    taxas_referencia: TaxasReferencia = field(default_factory=TaxasReferencia)
    emprestimo_pessoal_disponivel: bool = False
    contas_credito: dict[str, ConfigCreditoConta] = field(default_factory=dict)
    caixinhas_intocaveis: tuple[str, ...] = ()
    despesas_inegociaveis: tuple[str, ...] = ()
    renda_fixa_liquidez_diaria: tuple[str, ...] = ()

    def config_conta(self, nome: str | None) -> ConfigCreditoConta | None:
        if not nome:
            return None
        alvo = nome.strip().casefold()
        for chave, cfg in self.contas_credito.items():
            if chave.strip().casefold() == alvo:
                return cfg
        return None

    def caixinha_eh_intocavel(self, nome: str) -> bool:
        alvo = nome.strip().casefold()
        return any(item.strip().casefold() == alvo for item in self.caixinhas_intocaveis)

    def rf_tem_liquidez_confirmada(self, codigo: str, nome: str = "") -> bool:
        alvos = {codigo.strip().casefold(), nome.strip().casefold()} - {""}
        return any(item.strip().casefold() in alvos for item in self.renda_fixa_liquidez_diaria)


def carregar_perfil(caminho: Path | str | None = None) -> tuple[PerfilConsultor, bool]:
    """Lê `data/perfil_consultor.json` (ou caminho informado). Sem arquivo, retorna defaults e `False`."""
    arq = Path(caminho) if caminho is not None else CAMINHO_PERFIL_PADRAO
    if not arq.exists():
        return PerfilConsultor(), False

    bruto = json.loads(arq.read_text(encoding="utf-8"))
    ref_raw = bruto.get("taxas_referencia") or {}
    ref = TaxasReferencia(
        cheque_especial_am_pct=_dec(ref_raw.get("cheque_especial_am_pct"), "8.0"),
        cheque_especial_dias_sem_juros=int(ref_raw.get("cheque_especial_dias_sem_juros", 0)),
        cheque_especial_cobra_retroativo=bool(ref_raw.get("cheque_especial_cobra_retroativo", True)),
        parcelamento_fatura_am_pct=_dec(ref_raw.get("parcelamento_fatura_am_pct"), "7.5"),
        rotativo_am_pct=_dec(ref_raw.get("rotativo_am_pct"), "13.5"),
        emprestimo_pessoal_am_pct=_dec(ref_raw.get("emprestimo_pessoal_am_pct"), "4.0"),
    )

    contas_credito: dict[str, ConfigCreditoConta] = {}
    for nome_conta, dados in (bruto.get("contas_credito") or {}).items():
        if not isinstance(dados, dict):
            continue
        lim = dados.get("limite_cheque_especial_centavos")
        dias_sj = dados.get("cheque_especial_dias_sem_juros")
        retro = dados.get("cheque_especial_cobra_retroativo")
        contas_credito[str(nome_conta)] = ConfigCreditoConta(
            cheque_especial_am_pct=_dec(dados.get("cheque_especial_am_pct")),
            cheque_especial_dias_sem_juros=int(dias_sj) if dias_sj is not None else None,
            cheque_especial_cobra_retroativo=bool(retro) if retro is not None else None,
            limite_cheque_especial_centavos=int(lim) if lim is not None else None,
            parcelamento_fatura_am_pct=_dec(dados.get("parcelamento_fatura_am_pct")),
            rotativo_am_pct=_dec(dados.get("rotativo_am_pct")),
        )

    perfil = PerfilConsultor(
        piso_reserva_centavos=int(bruto.get("piso_reserva_centavos", PISO_RESERVA_PADRAO)),
        proteger_investimentos=bool(bruto.get("proteger_investimentos", True)),
        cdi_aa_fallback_pct=_dec(bruto.get("cdi_aa_fallback_pct"), "14.25"),
        taxas_referencia=ref,
        emprestimo_pessoal_disponivel=bool(bruto.get("emprestimo_pessoal_disponivel", False)),
        contas_credito=contas_credito,
        caixinhas_intocaveis=tuple(str(x) for x in (bruto.get("caixinhas_intocaveis") or ())),
        despesas_inegociaveis=tuple(str(x) for x in (bruto.get("despesas_inegociaveis") or ())),
        renda_fixa_liquidez_diaria=tuple(str(x) for x in (bruto.get("renda_fixa_liquidez_diaria") or ())),
    )
    return perfil, True


def gerar_template_perfil(s: Session, caminho: Path | str | None = None, *, forcar: bool = False) -> Path:
    """Cria `data/perfil_consultor.json` pré-populado com contas/cartões ativos do banco (taxas em null)."""
    arq = Path(caminho) if caminho is not None else CAMINHO_PERFIL_PADRAO
    if arq.exists() and not forcar:
        raise FileExistsError(f"Perfil já existe em {arq}. Use --forcar para sobrescrever.")

    contas_credito: dict[str, dict] = {}
    for conta in s.scalars(select(Conta).where(Conta.ativa).order_by(Conta.tipo, Conta.nome)):
        if conta.tipo == "corrente":
            contas_credito[conta.nome] = {
                "cheque_especial_am_pct": None,
                "cheque_especial_dias_sem_juros": None,
                "cheque_especial_cobra_retroativo": True,
                "limite_cheque_especial_centavos": None,
            }
        elif conta.tipo == "cartao":
            contas_credito[conta.nome] = {
                "parcelamento_fatura_am_pct": None,
                "rotativo_am_pct": None,
            }

    conteudo = {
        "piso_reserva_centavos": PISO_RESERVA_PADRAO,
        "proteger_investimentos": True,
        "cdi_aa_fallback_pct": 14.25,
        "taxas_referencia": {
            "cheque_especial_am_pct": 8.0,
            "cheque_especial_dias_sem_juros": 0,
            "cheque_especial_cobra_retroativo": True,
            "parcelamento_fatura_am_pct": 7.5,
            "rotativo_am_pct": 13.5,
            "emprestimo_pessoal_am_pct": 4.0,
        },
        "emprestimo_pessoal_disponivel": False,
        "contas_credito": contas_credito,
        "caixinhas_intocaveis": [],
        "despesas_inegociaveis": [],
        "renda_fixa_liquidez_diaria": [],
    }
    arq.parent.mkdir(parents=True, exist_ok=True)
    arq.write_text(json.dumps(conteudo, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return arq


@contextmanager
def abrir_sessao_ro(caminho_db: Path | str) -> Iterator[Session]:
    """Abre sessão SQLAlchemy estritamente somente leitura (`mode=ro` + `PRAGMA query_only=ON`)."""
    caminho = Path(caminho_db).resolve()
    if not caminho.exists():
        raise FileNotFoundError(f"Banco SQLite não encontrado: {caminho}")

    uri = f"file:{caminho.as_posix()}?mode=ro"

    def _conectar():
        return sqlite3.connect(uri, uri=True, check_same_thread=False)

    engine = create_engine("sqlite://", creator=_conectar)

    @event.listens_for(engine, "connect")
    def _somente_leitura(con, _reg):
        con.execute("PRAGMA query_only = ON")

    fabrica = sessionmaker(engine, expire_on_commit=False, autoflush=False)
    try:
        with fabrica() as sessao:
            yield sessao
    finally:
        engine.dispose()
