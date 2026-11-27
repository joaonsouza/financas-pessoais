"""Visão das parcelas futuras do cartão: quanto falta, mês a mês, contra um teto mensal editável."""
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.periodo import competencia_de, somar_meses
from app.models import Conta, Fatura, Lancamento
from app.models.config import get_config, set_config
from app.services.mes_caixa import com_status, no_mes

TETO_PADRAO = 200000  # R$ 2.000,00 em centavos
CHAVE_TETO = "teto_parcelas"


@dataclass
class MesParcelas:
    competencia: str
    total: int
    qtd: int
    acima: bool
    passado: bool = False
    ultimas: int = 0
    primeiras: int = 0

    @property
    def continuam(self) -> int:
        return self.total - self.ultimas

    @property
    def em_andamento(self) -> int:
        return self.total - self.ultimas - self.primeiras


@dataclass
class CompraParcelada:
    grupo: str
    descricao: str
    cartao_id: int
    cartao: str
    proxima_num: int | None
    total_parcelas: int | None
    valor_parcela: int
    restantes: int
    falta: int
    ultimo_mes: str


@dataclass
class Sobra:
    id: int
    descricao: str
    cartao: str
    data: date
    valor: int


@dataclass
class ItemParcela:
    competencia: str
    descricao: str
    cartao_id: int
    cartao: str
    parcela_num: int | None
    parcela_total: int | None
    valor: int
    status: str
    tipo: str  # "em_andamento" | "primeira" | "ultima"


@dataclass
class VisaoParcelas:
    teto: int
    total_a_pagar: int = 0
    qtd_compras: int = 0
    meses: list[MesParcelas] = field(default_factory=list)
    pico: MesParcelas | None = None
    meses_acima: int = 0
    compras: list[CompraParcelada] = field(default_factory=list)
    sobras: list[Sobra] = field(default_factory=list)
    itens: list[ItemParcela] = field(default_factory=list)


def teto_parcelas(s: Session) -> int:
    return int(get_config(s, CHAVE_TETO, TETO_PADRAO))


def definir_teto_parcelas(s: Session, centavos: int) -> None:
    if centavos < 0:
        raise ValueError("O teto não pode ser negativo.")
    set_config(s, CHAVE_TETO, int(centavos))


def _lancadas(s: Session, cartao_id: int | None):
    """Toda parcela de cartão ativo (pendente e efetivada): (lançamento, competência, vencimento, cartão, status_fatura)."""
    consulta = (
        select(Lancamento, Fatura.competencia, Fatura.data_vencimento, Conta.nome, Fatura.status)
        .join(Conta, Conta.id == Lancamento.conta_id)
        .outerjoin(Fatura, Fatura.id == Lancamento.fatura_id)
        .where(Conta.tipo == "cartao", Conta.ativa, Lancamento.grupo_parcela_id.is_not(None),
               Lancamento.status != "cancelado", Lancamento.valor < 0, Lancamento.ignorar.is_(False))
        .order_by(Lancamento.data, Lancamento.parcela_num, Lancamento.id)
    )
    if cartao_id is not None:
        consulta = consulta.where(Lancamento.conta_id == cartao_id)
    # competência da fatura (mês em que ela fecha); sem fatura, o mês da data do lançamento
    return [
        (lanc, comp or competencia_de(lanc.data), venc, cartao, fat_status)
        for lanc, comp, venc, cartao, fat_status in s.execute(consulta)
    ]


def _eh_ultima(lanc: Lancamento) -> bool:
    return (
        lanc.parcela_num is not None
        and lanc.parcela_total is not None
        and lanc.parcela_num >= lanc.parcela_total
    )


def _eh_primeira(lanc: Lancamento) -> bool:
    return not _eh_ultima(lanc) and lanc.parcela_num == 1


def _tipo_parcela(lanc: Lancamento) -> str:
    if _eh_ultima(lanc):
        return "ultima"
    if _eh_primeira(lanc):
        return "primeira"
    return "em_andamento"


def visao_parcelas(s: Session, hoje: date, cartao_id: int | None = None, mes_ref: str | None = None) -> VisaoParcelas:
    """Dois recortes.

    Totais de "o que falta pagar" (total_a_pagar, compras, sobras): só parcela pendente futura, isto é, com
    vencimento da fatura (ou data, sem fatura) >= hoje; pendente com data anterior é sobra.
    A curva mensal (meses) soma todas as parcelas, pendentes e já lançadas, pela competência da fatura.
    """
    teto = teto_parcelas(s)
    todas = _lancadas(s, cartao_id)
    futuras: list[tuple[Lancamento, str, str]] = []
    sobras: list[Sobra] = []
    for lanc, comp, vencimento, cartao, fat_status in todas:
        if lanc.status != "pendente" or fat_status == "paga":
            continue
        referencia = vencimento or lanc.data  # vencimento da fatura; sem fatura, a data do lançamento
        if referencia < hoje:
            sobras.append(Sobra(lanc.id, lanc.descricao, cartao, lanc.data, lanc.valor))
        else:
            futuras.append((lanc, comp, cartao))
    visao = VisaoParcelas(teto=teto, sobras=sobras)
    if not todas:
        return visao

    atual = competencia_de(hoje)
    por_mes: dict[str, list[int]] = {}
    ultimas_por_mes: dict[str, int] = {}
    primeiras_por_mes: dict[str, int] = {}
    for lanc, comp, _, _, _ in todas:
        valor = -lanc.valor
        tipo = _tipo_parcela(lanc)
        por_mes.setdefault(comp, []).append(valor)
        if tipo == "ultima":
            ultimas_por_mes[comp] = ultimas_por_mes.get(comp, 0) + valor
        elif tipo == "primeira":
            primeiras_por_mes[comp] = primeiras_por_mes.get(comp, 0) + valor
    por_compra: dict[str, list[tuple[Lancamento, str, str]]] = {}
    for item in futuras:
        por_compra.setdefault(item[0].grupo_parcela_id, []).append(item)

    ref = mes_ref or atual
    inicio = somar_meses(min(atual, ref), -2)
    fim = max([atual, ref] + [i[1] for i in futuras])
    mes = inicio
    while mes <= fim:
        valores = por_mes.get(mes, [])
        total = sum(valores)
        ultimas = ultimas_por_mes.get(mes, 0)
        primeiras = primeiras_por_mes.get(mes, 0)
        visao.meses.append(
            MesParcelas(mes, total, len(valores), teto > 0 and total > teto, mes < atual, ultimas, primeiras)
        )
        mes = somar_meses(mes, 1)

    for lanc, comp, _, cartao, fat_status in todas:
        if inicio <= comp <= fim:
            visao.itens.append(ItemParcela(
                competencia=comp, descricao=lanc.descricao, cartao_id=lanc.conta_id, cartao=cartao,
                parcela_num=lanc.parcela_num, parcela_total=lanc.parcela_total,
                valor=-lanc.valor, status="efetivado" if fat_status == "paga" else lanc.status,
                tipo=_tipo_parcela(lanc),
            ))
    visao.itens.sort(key=lambda it: (it.competencia, -it.valor, it.descricao))

    visao.total_a_pagar = sum(-i[0].valor for i in futuras)
    visao.qtd_compras = len(por_compra)
    daqui = [m for m in visao.meses if not m.passado]
    visao.meses_acima = sum(m.acima for m in daqui)
    visao.pico = max(daqui, key=lambda m: m.total)  # empate: o mês mais cedo
    for grupo, itens in por_compra.items():
        proxima, _, cartao = itens[0]
        visao.compras.append(CompraParcelada(
            grupo=grupo, descricao=proxima.descricao, cartao_id=proxima.conta_id, cartao=cartao,
            proxima_num=proxima.parcela_num, total_parcelas=proxima.parcela_total,
            valor_parcela=-proxima.valor, restantes=len(itens), falta=sum(-i[0].valor for i in itens),
            ultimo_mes=max(i[1] for i in itens)))
    visao.compras.sort(key=lambda c: (-c.falta, c.descricao))
    return visao


def parcelas_do_mes(s: Session, hoje: date, competencia: str) -> tuple[int, int]:
    """(total de parcelas da fatura da competência, pendentes e já lançadas; teto): o resumo do Planejamento."""
    total = sum(-lanc.valor for lanc, comp, _, _, _ in _lancadas(s, None) if comp == competencia)
    return total, teto_parcelas(s)


def parcelas_no_gasto_do_mes(s: Session, competencia: str) -> int:
    """Parte do gasto do mês que é parcela, pela mesma regra do orçamento e do teto (compra no cartão conta no
    mês em que a fatura vence; efetivada ou pendente): é o pedaço da barra do teto total que vem de parcelas."""
    soma = s.scalar(select(func.coalesce(func.sum(Lancamento.valor), 0)).where(
        Lancamento.grupo_parcela_id.is_not(None), Lancamento.tipo == "despesa", Lancamento.valor < 0,
        Lancamento.ignorar.is_(False), no_mes(competencia), com_status(("efetivado", "pendente"))))
    return -int(soma)
