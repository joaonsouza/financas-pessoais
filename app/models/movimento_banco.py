from datetime import date, datetime

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.relogio import agora
from app.db import Base

SITUACOES_MOVIMENTO = ("confirmar", "sem_lancamento", "ignorado", "lancado", "conciliado")
SITUACOES_ABERTAS = ("confirmar", "sem_lancamento")


def _agora_sem_fuso() -> datetime:
    return agora().replace(tzinfo=None)


class MovimentoBanco(Base):
    """Movimento da conta corrente visto no Open Finance e o que foi feito com ele (conciliação com os lançamentos)."""
    __tablename__ = "movimento_banco"
    __table_args__ = (UniqueConstraint("conta_id", "id_externo", name="uq_movimento_banco_conta_externo"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    conta_id: Mapped[int] = mapped_column(ForeignKey("conta.id"), index=True)
    id_externo: Mapped[str] = mapped_column(String(120))
    data: Mapped[date]
    descricao: Mapped[str] = mapped_column(String(300))
    valor: Mapped[int]  # centavos; negativo = saída
    situacao: Mapped[str] = mapped_column(String(16), index=True)
    sugestao_id: Mapped[int | None] = mapped_column(ForeignKey("lancamento.id", ondelete="SET NULL"))
    lancamento_id: Mapped[int | None] = mapped_column(ForeignKey("lancamento.id", ondelete="SET NULL"), index=True)
    dica_categoria: Mapped[str | None] = mapped_column(String(80))
    criado_em: Mapped[datetime] = mapped_column(default=_agora_sem_fuso)
