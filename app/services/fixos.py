"""Fixos: o que se repete todo mês, recorrências e assinaturas juntas. O custo fixo é a soma, por mês, das despesas
recorrentes e das assinaturas ativas; entradas (salário) e aportes (transferências) ficam em blocos à parte.

Os dois cadastros continuam diferentes por baixo: a recorrência cria o lançamento previsto (e a conciliação casa com
ele); a assinatura só reconhece a cobrança que chega na fatura. Aqui eles só aparecem juntos.
"""
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Assinatura, Conta, Recorrencia
from app.services.assinaturas import ItemAssinatura, PainelControle, painel_assinaturas
from app.services.recorrencia import GRUPOS_RECORRENCIA, encerrada, grupo_frequencia, valor_mensal


@dataclass
class ItemFixo:
    nome: str
    conta_id: int
    mensal: int  # centavos por mês (semanal e anual convertidos)
    grupo: str   # Semanais, Mensais, A cada alguns meses, Anuais
    dia: int | None
    recorrencia: Recorrencia | None = None
    assinatura: ItemAssinatura | None = None


@dataclass
class GrupoConta:
    conta: Conta
    itens: list[ItemFixo] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(i.mensal for i in self.itens)


@dataclass
class PainelFixos:
    na_conta: list[GrupoConta]
    no_cartao: list[GrupoConta]
    entradas: list[ItemFixo]
    aportes: list[ItemFixo]
    encerradas: list[ItemFixo]
    assinaturas: PainelControle  # alertas, sugestões e gasto real das assinaturas

    @property
    def total_conta(self) -> int:
        return sum(g.total for g in self.na_conta)

    @property
    def total_cartao(self) -> int:
        return sum(g.total for g in self.no_cartao)

    @property
    def custo_mensal(self) -> int:
        return self.total_conta + self.total_cartao

    @property
    def custo_anual(self) -> int:
        return self.custo_mensal * 12

    @property
    def total_entradas(self) -> int:
        return sum(i.mensal for i in self.entradas)

    @property
    def total_aportes(self) -> int:
        return sum(i.mensal for i in self.aportes)

    @property
    def pct_da_renda(self) -> int | None:
        return round(self.custo_mensal * 100 / self.total_entradas) if self.total_entradas else None


def _ordem(i: ItemFixo) -> tuple:
    return GRUPOS_RECORRENCIA.index(i.grupo), i.dia or 0, i.nome.casefold()


def _da_recorrencia(r: Recorrencia) -> ItemFixo:
    return ItemFixo(nome=r.descricao, conta_id=r.conta_id, mensal=valor_mensal(r), grupo=grupo_frequencia(r),
                    dia=None if r.frequencia == "semanal" else r.dia, recorrencia=r)


def _da_assinatura(it: ItemAssinatura) -> ItemFixo:
    a = it.assinatura
    grupo = "Mensais" if a.intervalo_meses == 1 else "Anuais" if a.intervalo_meses % 12 == 0 else "A cada alguns meses"
    return ItemFixo(nome=a.nome, conta_id=a.conta_id, mensal=a.valor // a.intervalo_meses, grupo=grupo, dia=a.dia,
                    assinatura=it)


def _por_conta(itens: list[ItemFixo], contas: dict[int, Conta]) -> list[GrupoConta]:
    grupos: dict[int, GrupoConta] = {}
    for i in itens:
        grupos.setdefault(i.conta_id, GrupoConta(contas[i.conta_id])).itens.append(i)
    saida = list(grupos.values())
    for g in saida:
        g.itens.sort(key=_ordem)
    return sorted(saida, key=lambda g: (-g.total, g.conta.nome.casefold()))


def painel_fixos(s: Session, hoje: date) -> PainelFixos:
    contas = {c.id: c for c in s.scalars(select(Conta))}
    ass = painel_assinaturas(s, hoje)
    custos, entradas, aportes, encerradas = [], [], [], []
    for r in s.scalars(select(Recorrencia)):
        item = _da_recorrencia(r)
        if encerrada(r, hoje):
            encerradas.append(item)
        elif r.tipo == "receita":
            entradas.append(item)
        elif r.tipo == "transferencia":
            aportes.append(item)
        else:
            custos.append(item)
    custos += [_da_assinatura(it) for it in ass.ativas]
    encerradas += [_da_assinatura(it) for it in ass.canceladas]
    cartao = [i for i in custos if contas[i.conta_id].tipo == "cartao"]
    conta = [i for i in custos if contas[i.conta_id].tipo != "cartao"]
    return PainelFixos(
        na_conta=_por_conta(conta, contas), no_cartao=_por_conta(cartao, contas),
        entradas=sorted(entradas, key=_ordem), aportes=sorted(aportes, key=_ordem),
        encerradas=sorted(encerradas, key=lambda i: i.nome.casefold()), assinaturas=ass)


def custo_fixo_mensal(s: Session, hoje: date) -> tuple[int, int]:
    """(quantidade, centavos por mês) do custo fixo, sem o detalhe das cobranças: para os atalhos."""
    recs = [r for r in s.scalars(select(Recorrencia).where(Recorrencia.tipo == "despesa")) if not encerrada(r, hoje)]
    assinaturas = list(s.scalars(select(Assinatura).where(Assinatura.ativa)))
    total = sum(valor_mensal(r) for r in recs) + sum(a.valor // a.intervalo_meses for a in assinaturas)
    return len(recs) + len(assinaturas), total
