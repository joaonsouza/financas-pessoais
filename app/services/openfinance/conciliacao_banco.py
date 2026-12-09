"""Conciliação da conta corrente com os movimentos que o banco manda pelo Open Finance.

O que já foi lançado (à mão ou por recorrência) casa sozinho por valor exato e data próxima, sem olhar o nome: o
banco escreve "Pix enviado Fulano" onde o app tem "Condomínio". O que não casa fica guardado em `movimento_banco`
para a caixa de Lançamentos perguntar: confirmar a sugestão, lançar como novo (IOF, juros, tarifa) ou ignorar.
Pix entre contas próprias que o banco marca como tal, sem lançamento nas duas pontas, vira transferência sozinho.
"""
from collections import defaultdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.importers.base import TransacaoBruta
from app.importers.normalizacao import normalizar_descricao
from app.models import SITUACOES_ABERTAS, Conta, Lancamento, MovimentoBanco

DIAS_CANDIDATO = 5
TOLERANCIA_PARECIDO_PCT = 5
DIAS_PAR_PIX_CARTAO = 1
DIAS_PAR_TRANSFERENCIA = 2
_MESMA_PESSOA = "Same person transfer"  # categoria do Pluggy para Pix entre contas do mesmo titular
_PIX_COM_CARTAO = "PIX ENVIADO COM CARTAO"
_CREDITO_LIBERADO = "CREDITO LIBERADO"


def _norm(texto: str) -> str:
    return normalizar_descricao(texto or "")


def _candidatos(s: Session, conta_id: int, excluir: set[int]) -> list[Lancamento]:
    """Lançamentos da conta que ainda podem receber um movimento do banco."""
    ligados = set(s.scalars(select(MovimentoBanco.lancamento_id).where(
        MovimentoBanco.conta_id == conta_id, MovimentoBanco.lancamento_id.is_not(None))))
    return [l for l in s.scalars(select(Lancamento).where(
        Lancamento.conta_id == conta_id, Lancamento.status != "cancelado", Lancamento.ignorar.is_(False),
        Lancamento.tipo != "ajuste", Lancamento.id_externo.is_(None)))
        if l.id not in ligados and l.id not in excluir]


def _parecido(lanc: Lancamento, valor: int) -> bool:
    if (lanc.valor > 0) != (valor > 0) or lanc.valor == valor:
        return False
    return abs(lanc.valor - valor) * 100 <= abs(lanc.valor) * TOLERANCIA_PARECIDO_PCT


def _perto(lanc: Lancamento, d: date) -> bool:
    return abs((lanc.data - d).days) <= DIAS_CANDIDATO


def _ligar(s: Session, mov: MovimentoBanco, lanc: Lancamento) -> None:
    """O lançamento passa a ser o movimento do banco: efetivado, com data e valor do banco; nome e categoria ficam."""
    par = s.get(Lancamento, lanc.transferencia_par_id) if lanc.transferencia_par_id else None
    lanc.status, lanc.data, lanc.valor = "efetivado", mov.data, mov.valor
    lanc.id_externo, lanc.descricao_original, lanc.origem = mov.id_externo, mov.descricao[:300], "openfinance"
    if par is not None:
        par.status, par.data, par.valor = "efetivado", mov.data, -mov.valor
    mov.situacao, mov.lancamento_id, mov.sugestao_id = "conciliado", lanc.id, None
    s.flush()
    if lanc.fatura_id or (par is not None and par.fatura_id):
        from app.models import Fatura
        from app.services.faturas import atualizar_status
        for fid in {lanc.fatura_id, par.fatura_id if par is not None else None} - {None}:
            atualizar_status(s, s.get(Fatura, fid))


def _pares_pix_cartao(transacoes: list[TransacaoBruta]) -> set[int]:
    """Índices dos pares "Pix com cartão" + "Crédito liberado": na conta somam zero, o gasto está no cartão."""
    usados: set[int] = set()
    for i, deb in enumerate(transacoes):
        if deb.valor >= 0 or not _norm(deb.descricao_original).startswith(_PIX_COM_CARTAO):
            continue
        for j, cred in enumerate(transacoes):
            if (j not in usados and cred.valor == -deb.valor and _CREDITO_LIBERADO in _norm(cred.descricao_original)
                    and abs((cred.data - deb.data).days) <= DIAS_PAR_PIX_CARTAO):
                usados |= {i, j}
                break
    return usados


def _casar(s: Session, mov: MovimentoBanco, candidatos: list[Lancamento], usados: set[int]) -> str:
    """Procura o lançamento do movimento: um só de valor exato liga; exato repetido ou parecido vira sugestão."""
    livres = [c for c in candidatos if c.id not in usados and _perto(c, mov.data)]
    exatos = [c for c in livres if c.valor == mov.valor]
    if len(exatos) == 1:
        s.flush()
        _ligar(s, mov, exatos[0])
        usados.add(exatos[0].id)
        return "conciliados"
    opcoes = exatos or [c for c in livres if _parecido(c, mov.valor)]
    if opcoes:
        mov.situacao = "confirmar"
        mov.sugestao_id = min(opcoes, key=lambda c: (abs((c.data - mov.data).days), c.id)).id
        return "confirmar"
    return "sem_lancamento"


def conciliar_movimentos(s: Session, conta: Conta, transacoes: list[TransacaoBruta], desde: date) -> dict[str, int]:
    """Grava os movimentos novos (a partir de `desde`) e concilia o que der. Movimento já resolvido não é tocado;
    o que ficou sem lançamento é tentado de novo, porque o lançamento pode ter sido criado depois."""
    vistos = set(s.scalars(select(MovimentoBanco.id_externo).where(MovimentoBanco.conta_id == conta.id)))
    novos = [t for t in transacoes if t.id_externo and t.id_externo not in vistos and t.data >= desde]
    novos.sort(key=lambda t: (t.data, t.id_externo))
    contagem = {"conciliados": 0, "confirmar": 0, "sem_lancamento": 0, "ignorados": 0}
    criados: list[MovimentoBanco] = []
    pares = _pares_pix_cartao(novos)
    usados: set[int] = set()
    candidatos = _candidatos(s, conta.id, set())
    pendentes = list(s.scalars(select(MovimentoBanco).where(
        MovimentoBanco.conta_id == conta.id, MovimentoBanco.situacao == "sem_lancamento")
        .order_by(MovimentoBanco.data, MovimentoBanco.id)))
    # já ligado antes por importação (mesmo id do banco num lançamento da conta): só registra, sem perguntar
    ids = [t.id_externo for t in novos] + [m.id_externo for m in pendentes]
    carimbados = {l.id_externo: l.id for l in s.scalars(select(Lancamento).where(
        Lancamento.conta_id == conta.id, Lancamento.id_externo.in_(ids)))}
    for mov in pendentes:
        if mov.id_externo in carimbados:
            mov.situacao, mov.lancamento_id = "conciliado", carimbados[mov.id_externo]
            contagem["conciliados"] += 1
            continue
        resultado = _casar(s, mov, candidatos, usados)
        if resultado != "sem_lancamento":
            contagem[resultado] += 1
    for i, t in enumerate(novos):
        mov = MovimentoBanco(conta_id=conta.id, id_externo=t.id_externo, data=t.data, valor=t.valor,
                             descricao=(t.descricao_original or t.descricao)[:300], situacao="sem_lancamento",
                             dica_categoria=(t.dica_categoria or None) and t.dica_categoria[:80])
        s.add(mov)
        criados.append(mov)
        if t.id_externo in carimbados:
            mov.situacao, mov.lancamento_id = "conciliado", carimbados[t.id_externo]
            continue
        if i in pares:
            mov.situacao = "ignorado"
            contagem["ignorados"] += 1
            continue
        contagem[_casar(s, mov, candidatos, usados)] += 1
    s.flush()
    pareados = _parear_transferencias(s, conta)
    contagem["conciliados"] += len(pareados)
    contagem["sem_lancamento"] -= sum(1 for m in criados if m.id in pareados)
    return contagem


def _parear_transferencias(s: Session, conta: Conta) -> set[int]:
    """Movimentos sem lançamento desta conta que têm a outra ponta, também sem lançamento, noutra conta própria:
    valor oposto, data próxima e o banco dizendo que é para o mesmo titular. Vira uma transferência efetivada."""
    from app.services.lancamentos import criar_transferencia

    abertos = list(s.scalars(select(MovimentoBanco).where(MovimentoBanco.situacao == "sem_lancamento")
                             .order_by(MovimentoBanco.data, MovimentoBanco.id)))
    usados: set[int] = set()
    pareados: set[int] = set()
    for mov in [m for m in abertos if m.conta_id == conta.id]:
        if mov.id in usados:
            continue
        outras = [o for o in abertos if o.id not in usados and o.conta_id != conta.id and o.valor == -mov.valor
                  and abs((o.data - mov.data).days) <= DIAS_PAR_TRANSFERENCIA
                  and _MESMA_PESSOA in {mov.dica_categoria, o.dica_categoria}]
        if not outras:
            continue
        outra = min(outras, key=lambda o: (abs((o.data - mov.data).days), o.id))
        sai, entra = (mov, outra) if mov.valor < 0 else (outra, mov)
        origem, destino = s.get(Conta, sai.conta_id), s.get(Conta, entra.conta_id)
        try:
            pernas = criar_transferencia(s, origem=origem, destino=destino, data=sai.data, valor_abs=entra.valor,
                                         efetivado=True)
        except ValueError:  # cartão, moedas diferentes: fica para a caixa perguntar
            continue
        for perna, m in zip(pernas, (sai, entra)):
            perna.data, perna.id_externo, perna.descricao_original, perna.origem = (
                m.data, m.id_externo, m.descricao[:300], "openfinance")
            m.situacao, m.lancamento_id, m.sugestao_id = "lancado", perna.id, None
        usados |= {mov.id, outra.id}
        pareados.add(mov.id)
    s.flush()
    return pareados


def candidatos_do_movimento(s: Session, mov: MovimentoBanco) -> list[Lancamento]:
    """Para o "outro…": lançamentos livres da conta, de mesmo sinal, perto da data; a sugestão primeiro."""
    livres = [c for c in _candidatos(s, mov.conta_id, set())
              if (c.valor > 0) == (mov.valor > 0) and abs((c.data - mov.data).days) <= 2 * DIAS_CANDIDATO]
    return sorted(livres, key=lambda c: (c.id != mov.sugestao_id, abs(c.valor - mov.valor),
                                         abs((c.data - mov.data).days), c.id))


def _aberto(mov: MovimentoBanco) -> None:
    if mov.situacao not in SITUACOES_ABERTAS:
        raise ValueError("este movimento do banco já foi resolvido")


def confirmar_movimento(s: Session, mov: MovimentoBanco, lancamento_id: int) -> Lancamento:
    _aberto(mov)
    lanc = s.get(Lancamento, lancamento_id)
    if lanc is None or lanc.id not in {c.id for c in _candidatos(s, mov.conta_id, set())}:
        raise ValueError("este lançamento não pode ser ligado a esse movimento do banco")
    _ligar(s, mov, lanc)
    return lanc


def lancar_movimento(s: Session, mov: MovimentoBanco, categoria_id: int | None,
                     descricao: str | None = None) -> Lancamento:
    _aberto(mov)
    lanc = Lancamento(conta_id=mov.conta_id, data=mov.data, valor=mov.valor,
                      descricao=(descricao or mov.descricao)[:200], descricao_original=mov.descricao[:300],
                      tipo="receita" if mov.valor > 0 else "despesa", status="efetivado",
                      categoria_id=categoria_id, origem="openfinance", id_externo=mov.id_externo)
    s.add(lanc)
    s.flush()
    mov.situacao, mov.lancamento_id, mov.sugestao_id = "lancado", lanc.id, None
    s.flush()
    return lanc


def ignorar_movimento(s: Session, mov: MovimentoBanco) -> None:
    _aberto(mov)
    mov.situacao, mov.sugestao_id = "ignorado", None
    s.flush()


def movimentos_abertos(s: Session) -> dict[int, list[MovimentoBanco]]:
    """Movimentos à espera de decisão, por conta, em ordem de data."""
    saida: dict[int, list[MovimentoBanco]] = defaultdict(list)
    for mov in s.scalars(select(MovimentoBanco).where(MovimentoBanco.situacao.in_(SITUACOES_ABERTAS))
                         .order_by(MovimentoBanco.data, MovimentoBanco.id)):
        saida[mov.conta_id].append(mov)
    return dict(saida)
