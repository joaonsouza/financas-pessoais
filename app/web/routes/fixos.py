"""Fixos: recorrências e assinaturas numa tela só. Os formulários continuam postando nas rotas de cada cadastro."""
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.periodo import INTERVALOS_MESES, competencia_de
from app.models import Categoria, Conta
from app.services.faturas import cartoes_ativos
from app.services.fixos import painel_fixos
from app.web.deps import get_hoje, get_session
from app.web.templating import render

router = APIRouter(prefix="/lancamentos/fixos")
DESTINO = "/lancamentos/fixos"


def tela_fixos(request: Request, s: Session, hoje: date, erro: str | None = None, status_code: int = 200):
    categorias = list(s.scalars(select(Categoria).order_by(Categoria.tipo, Categoria.nome)))
    return render(request, "lancamentos/fixos.html", {
        "painel": painel_fixos(s, hoje), "hoje": hoje, "erro": erro, "competencia_atual": competencia_de(hoje),
        "intervalos": INTERVALOS_MESES,
        "contas": list(s.scalars(select(Conta).where(Conta.ativa).order_by(Conta.nome))),
        "contas_por_id": {c.id: c for c in s.scalars(select(Conta))},
        "cartoes": cartoes_ativos(s),
        "categorias_despesa": [c for c in categorias if c.tipo == "despesa"],
        "categorias_receita": [c for c in categorias if c.tipo == "receita"],
    }, status_code=status_code)


@router.get("", response_class=HTMLResponse)
def fixos(request: Request, s: Session = Depends(get_session), hoje: date = Depends(get_hoje)):
    return tela_fixos(request, s, hoje)
