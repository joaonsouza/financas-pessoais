"""Sincronização Open Finance (cartões): busca na Pluggy e monta uma proposta por cartão (nada é gravado)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.importers.base import ResultadoLeitura
from app.importers.pluggy_ import identificador_da_conta, inferir_fatura_aberta, resultado_de_conta
from app.models import Conta, get_config, set_config
from app.services.importacao import PagamentoSemFatura, Proposta, aplicar_importacao, propor_importacao
from app.services.openfinance.pluggy import ClientePluggy, OpenFinanceErro

SOBREPOSICAO_DIAS = 10
JANELA_INICIAL_DIAS = 45
JANELA_ABERTA_FALLBACK_DIAS = 31
AVISO_CONSENTIMENTO_DIAS = 30
DESATUALIZADO_DIAS = 3
INTERVALO_AUTO_SYNC = timedelta(hours=6)

CHAVE_ITENS = "pluggy_itens"
CHAVE_ULTIMA_SYNC = "pluggy_ultima_sync"
CHAVE_STATUS = "pluggy_status_itens"
CHAVE_VINCULOS = "pluggy_vinculos"
CHAVE_NOMES = "pluggy_nomes_contas"
CHAVE_AUTO_SYNC = "pluggy_auto_sync"
CHAVE_ULTIMA_AUTO_SYNC = "pluggy_ultima_auto_sync"
CHAVE_PENDENCIAS_AUTO = "pluggy_pendencias_auto"
CHAVE_APELIDOS_ITENS = "pluggy_apelidos_itens"  # {item_id: nome dado pelo usuário}
IGNORADO = "ignorado"


@dataclass
class StatusItem:
    item_id: str
    nome: str = ""
    status: str = ""
    atualizado_em: str | None = None     # ISO
    consentimento_ate: str | None = None  # ISO (data)
    alertas: list[str] = field(default_factory=list)
    erro: str | None = None
    conector: str = ""                    # nome do conector na Pluggy quando há apelido (ex.: "MeuPluggy")

    @property
    def ok(self) -> bool:
        return not self.alertas and not self.erro


@dataclass
class PropostaPorConta:
    item_id: str
    account_id: str
    nome_pluggy: str
    tipo: str                                  # "cartao"
    desde: date
    ate: date
    resultado: ResultadoLeitura | None = None
    conta: Conta | None = None                 # vínculo em config["pluggy_vinculos"]; None = o usuário escolhe
    proposta: Proposta | None = None
    candidatas: list[Conta] = field(default_factory=list)
    erro: str | None = None
    ignorada: bool = False
    conta_json: dict | None = field(default=None, repr=False)
    transacoes_json: list[dict] = field(default_factory=list, repr=False)
    faturas_json: list[dict] = field(default_factory=list, repr=False)


def itens_configurados(s: Session) -> list[str]:
    return list(get_config(s, CHAVE_ITENS, []) or [])


def adicionar_item(s: Session, item_id: str) -> None:
    item_id = item_id.strip()
    if not item_id:
        raise ValueError("informe o ID do item")
    itens = itens_configurados(s)
    if item_id not in itens:
        set_config(s, CHAVE_ITENS, itens + [item_id])


def remover_item(s: Session, item_id: str) -> None:
    set_config(s, CHAVE_ITENS, [i for i in itens_configurados(s) if i != item_id])
    status = {k: v for k, v in (get_config(s, CHAVE_STATUS, {}) or {}).items() if k != item_id}
    set_config(s, CHAVE_STATUS, status)
    renomear_item(s, item_id, "")


def apelidos_itens(s: Session) -> dict[str, str]:
    return dict(get_config(s, CHAVE_APELIDOS_ITENS, {}) or {})


def renomear_item(s: Session, item_id: str, nome: str) -> None:
    """Dá um nome ao item (o Meu Pluggy chama todas as conexões de "MeuPluggy"). Nome vazio volta ao da Pluggy."""
    apelidos = apelidos_itens(s)
    nome = nome.strip()[:60]
    if nome:
        apelidos[item_id] = nome
    else:
        apelidos.pop(item_id, None)
    set_config(s, CHAVE_APELIDOS_ITENS, apelidos)


# ---------- vínculos em config (preserva Conta.identificador_externo dos arquivos) ----------

def vinculos_pluggy(s: Session) -> dict[str, int | str]:
    return dict(get_config(s, CHAVE_VINCULOS, {}) or {})


def _limpar_pendencia_de_vinculo(s: Session, account_id: str) -> None:
    """Vinculada ou ignorada, a conta deixa de estar "ainda não vinculada" sem esperar a próxima sincronização."""
    nome = nomes_contas_pluggy(s).get(account_id)
    pendencias = pendencias_auto(s)
    restantes = [p for p in pendencias if not (nome and p == f"{nome}: cartão ainda não vinculado")]
    if restantes != pendencias:
        set_config(s, CHAVE_PENDENCIAS_AUTO, restantes)


def vincular_conta(s: Session, account_id: str, conta_id: int) -> None:
    mapa = vinculos_pluggy(s)
    mapa[account_id] = int(conta_id)
    set_config(s, CHAVE_VINCULOS, mapa)
    _limpar_pendencia_de_vinculo(s, account_id)


def ignorar_conta(s: Session, account_id: str) -> None:
    mapa = vinculos_pluggy(s)
    mapa[account_id] = IGNORADO
    set_config(s, CHAVE_VINCULOS, mapa)
    _limpar_pendencia_de_vinculo(s, account_id)


def desvincular_conta(s: Session, account_id: str) -> None:
    mapa = vinculos_pluggy(s)
    if account_id in mapa:
        del mapa[account_id]
        set_config(s, CHAVE_VINCULOS, mapa)


def contas_com_openfinance(s: Session) -> dict[int, date | None]:
    """Contas e cartões do app vinculados a uma conta da Pluggy, com a data da última sincronização (para o selo)."""
    ultimas = get_config(s, CHAVE_ULTIMA_SYNC, {}) or {}
    pares = [(a, v) for a, v in vinculos_pluggy(s).items() if isinstance(v, int)]
    # vínculos antigos gravados em Conta.identificador_externo
    pares += [(c.identificador_externo.removeprefix("pluggy:"), c.id) for c in s.scalars(
        select(Conta).where(Conta.identificador_externo.like("pluggy:%")))]
    saida: dict[int, date | None] = {}
    for account_id, conta_id in pares:
        em = _data_iso(ultimas.get(account_id))
        atual = saida.get(conta_id)
        saida[conta_id] = em if atual is None or (em is not None and em > atual) else atual
    return saida


def conta_ignorada(s: Session, account_id: str) -> bool:
    return vinculos_pluggy(s).get(account_id) == IGNORADO


def nomes_contas_pluggy(s: Session) -> dict[str, str]:
    return dict(get_config(s, CHAVE_NOMES, {}) or {})


def _salvar_nome_conta(s: Session, account_id: str, nome: str) -> None:
    if not nome:
        return
    nomes = nomes_contas_pluggy(s)
    if nomes.get(account_id) != nome:
        nomes[account_id] = nome
        set_config(s, CHAVE_NOMES, nomes)


# ---------- status dos itens ----------

_ALERTAS_STATUS = {
    "LOGIN_ERROR": "Erro de login: reconecte a instituição no Meu Pluggy.",
    "OUTDATED": "Conexão desatualizada: atualize o item no Meu Pluggy.",
    "WAITING_USER_INPUT": "A instituição aguarda uma ação sua no Meu Pluggy.",
}


def _data_iso(texto) -> date | None:
    try:
        return date.fromisoformat(str(texto)[:10]) if texto else None
    except ValueError:
        return None


def _status_do_item(item_id: str, dados: dict, hoje: date) -> StatusItem:
    st = StatusItem(item_id=item_id, nome=((dados.get("connector") or {}).get("name") or ""),
                    status=str(dados.get("status") or ""))
    atualizado, consentimento = _data_iso(dados.get("lastUpdatedAt")), _data_iso(dados.get("consentExpiresAt"))
    st.atualizado_em = atualizado.isoformat() if atualizado else None
    st.consentimento_ate = consentimento.isoformat() if consentimento else None
    if st.status in _ALERTAS_STATUS:
        st.alertas.append(_ALERTAS_STATUS[st.status])
    if (dados.get("executionStatus") or "").upper().endswith("ERROR") and st.status not in _ALERTAS_STATUS:
        st.alertas.append("A última atualização da conexão falhou.")
    if atualizado and (hoje - atualizado).days > DESATUALIZADO_DIAS:
        st.alertas.append(f"Dados do banco atualizados pela última vez há {(hoje - atualizado).days} dias.")
    if consentimento and (consentimento - hoje).days <= AVISO_CONSENTIMENTO_DIAS:
        st.alertas.append("Consentimento expirado." if consentimento < hoje
                          else f"Consentimento expira em {consentimento:%d/%m/%Y}.")
    return st


def consultar_itens(s: Session, cliente: ClientePluggy, item_ids: list[str], hoje: date) -> list[StatusItem]:
    """Consulta cada item e guarda o status para a tela. Erro de um item não derruba os outros."""
    cliente.autenticar()  # chaves inválidas ou sem rede: falha logo, uma vez só
    resultado: list[StatusItem] = []
    for item_id in item_ids:
        try:
            resultado.append(_status_do_item(item_id, cliente.item(item_id), hoje))
        except OpenFinanceErro as exc:
            resultado.append(StatusItem(item_id=item_id, erro=str(exc)))
    set_config(s, CHAVE_STATUS, {st.item_id: st.__dict__ for st in resultado})
    return resultado


def status_dos_itens(s: Session) -> dict[str, StatusItem]:
    """Status guardado de cada item, com o apelido no lugar do nome do conector quando houver."""
    apelidos = apelidos_itens(s)
    saida = {}
    for k, v in (get_config(s, CHAVE_STATUS, {}) or {}).items():
        st = StatusItem(**v)
        if apelidos.get(k):
            st.conector, st.nome = st.nome, apelidos[k]
        saida[k] = st
    return saida


# ---------- última sincronização ----------

def ultima_sync_da_conta(s: Session, account_id: str) -> date | None:
    return _data_iso((get_config(s, CHAVE_ULTIMA_SYNC, {}) or {}).get(account_id))


def registrar_sincronizacao(s: Session, account_id: str, quando: date) -> None:
    mapa = dict(get_config(s, CHAVE_ULTIMA_SYNC, {}) or {})
    mapa[account_id] = quando.isoformat()
    set_config(s, CHAVE_ULTIMA_SYNC, mapa)


def ultima_sincronizacao(s: Session) -> date | None:
    datas = [d for d in (_data_iso(v) for v in (get_config(s, CHAVE_ULTIMA_SYNC, {}) or {}).values()) if d]
    return max(datas) if datas else None


# ---------- proposta ----------

def _conta_vinculada(s: Session, account_id: str) -> Conta | None:
    valor = vinculos_pluggy(s).get(account_id)
    if valor == IGNORADO:
        return None
    if isinstance(valor, int):
        conta = s.get(Conta, valor)
        if conta is not None and conta.ativa and conta.tipo == "cartao":
            return conta
    # compatibilidade com vínculos antigos gravados em Conta.identificador_externo
    return s.scalar(select(Conta).where(
        Conta.identificador_externo == identificador_da_conta(account_id),
        Conta.ativa, Conta.tipo == "cartao",
    ))


def _janela_inicio(s: Session, account_id: str, hoje: date, desde: date | None) -> date:
    if desde is not None:
        return desde
    ultima = ultima_sync_da_conta(s, account_id)
    if ultima is not None:
        return ultima - timedelta(days=SOBREPOSICAO_DIAS)  # a deduplicação absorve a sobreposição
    return hoje - timedelta(days=JANELA_INICIAL_DIAS)


def propor_para_conta(s: Session, pc: PropostaPorConta, conta: Conta, hoje: date, *,
                      salvar_vinculo: bool = True) -> PropostaPorConta:
    """Gera a proposta de um cartão já escolhido (vínculo existente ou escolhido na tela)."""
    if salvar_vinculo:
        vincular_conta(s, pc.account_id, conta.id)
    if pc.conta_json is not None:
        comp_aberta, fech_aberta = inferir_fatura_aberta(
            pc.faturas_json, dia_fechamento=conta.dia_fechamento, hoje=hoje,
        )
        pc.resultado = resultado_de_conta(
            pc.conta_json, pc.transacoes_json, pc.faturas_json,
            representa_fatura=False, fechamento_aberta=fech_aberta,
            competencia_aberta=comp_aberta, incluir_pendentes=True,
        )
    pc.conta = conta
    pc.proposta = propor_importacao(s, pc.resultado, conta, hoje,
                                    nome_arquivo=f"Open Finance · {pc.nome_pluggy}")
    return pc


def propor_sincronizacao(s: Session, cliente: ClientePluggy, item_ids: list[str], hoje: date,
                         desde: date | None = None) -> list[PropostaPorConta]:
    """Uma proposta por cartão de crédito (`type == 'CREDIT'`) de cada item. Contas correntes e investimentos são
    ignorados. Cartões marcados como ignorados não buscam transações e aparecem com `ignorada=True`."""
    consultar_itens(s, cliente, item_ids, hoje)
    cartoes_app = list(s.scalars(select(Conta).where(Conta.ativa, Conta.tipo == "cartao").order_by(Conta.nome)))
    propostas: list[PropostaPorConta] = []
    for item_id in item_ids:
        try:
            contas_pluggy = cliente.contas(item_id)
        except OpenFinanceErro as exc:
            propostas.append(PropostaPorConta(item_id, "", item_id, "cartao", hoje, hoje, erro=str(exc)))
            continue
        for cj in contas_pluggy:
            if cj.get("type") == "BANK":
                # a conta corrente não entra aqui, mas fica conhecida para o vínculo em Configurações
                from app.services.openfinance.contas_correntes import _registrar_vista  # evita import circular
                _registrar_vista(s, str(cj["id"]), cj.get("name") or str(cj["id"]), item_id)
            if cj.get("type") != "CREDIT":
                continue
            account_id = str(cj["id"])
            nome = cj.get("name") or account_id
            _salvar_nome_conta(s, account_id, nome)
            if conta_ignorada(s, account_id):
                propostas.append(PropostaPorConta(item_id, account_id, nome, "cartao", hoje, hoje,
                                                  candidatas=list(cartoes_app), ignorada=True))
                continue
            conta = _conta_vinculada(s, account_id)
            inicio = _janela_inicio(s, account_id, hoje, desde)
            try:
                faturas = cliente.faturas(account_id)
                comp_aberta, fech_aberta = inferir_fatura_aberta(
                    faturas, dia_fechamento=conta.dia_fechamento if conta else None, hoje=hoje,
                )
                ate = max(hoje, fech_aberta) if fech_aberta else hoje + timedelta(days=JANELA_ABERTA_FALLBACK_DIAS)
                transacoes = cliente.transacoes(account_id, inicio, ate)
            except OpenFinanceErro as exc:
                propostas.append(PropostaPorConta(item_id, account_id, nome, "cartao", inicio, hoje,
                                                  candidatas=list(cartoes_app), erro=str(exc)))
                continue
            pc = PropostaPorConta(
                item_id, account_id, nome, "cartao", inicio, ate,
                candidatas=list(cartoes_app),
                conta_json=cj, transacoes_json=transacoes, faturas_json=faturas,
            )
            pc.resultado = resultado_de_conta(
                cj, transacoes, faturas, representa_fatura=False,
                fechamento_aberta=fech_aberta, competencia_aberta=comp_aberta, incluir_pendentes=True,
            )
            if conta is not None:
                propor_para_conta(s, pc, conta, hoje, salvar_vinculo=False)
            propostas.append(pc)
    return propostas


# ---------- sincronização automática (só aplica quando não há nada crítico) ----------

def auto_sync_ativo(s: Session) -> bool:
    return bool(get_config(s, CHAVE_AUTO_SYNC, True))


def definir_auto_sync(s: Session, ativo: bool) -> None:
    set_config(s, CHAVE_AUTO_SYNC, bool(ativo))


def ultima_auto_sync(s: Session) -> datetime | None:
    bruto = get_config(s, CHAVE_ULTIMA_AUTO_SYNC, None)
    if not bruto:
        return None
    try:
        return datetime.fromisoformat(str(bruto))
    except ValueError:
        return None


def pendencias_auto(s: Session) -> list[str]:
    return list(get_config(s, CHAVE_PENDENCIAS_AUTO, []) or [])


def precisa_auto_sync(s: Session, agora: datetime, intervalo: timedelta = INTERVALO_AUTO_SYNC) -> bool:
    ultima = ultima_auto_sync(s)
    return ultima is None or (agora - ultima) >= intervalo


def motivo_bloqueio_auto(pc: PropostaPorConta) -> str | None:
    """Devolve o motivo se o cartão precisa de revisão manual; `None` quando é seguro aplicar sozinho."""
    if pc.erro:
        return pc.erro
    if pc.conta is None:
        return "cartão ainda não vinculado"
    if pc.proposta is None:
        return "proposta indisponível"
    if pc.proposta.avisos:
        return "; ".join(pc.proposta.avisos)
    for ln in pc.proposta.linhas:
        if (
            ln.status == "pagamento_fatura"
            and ln.conciliar_com_id is None
            and ln.fatura_id is None
            and not (ln.cartao_id and ln.fatura_competencia)
        ):
            return "há pagamento de fatura aguardando escolha da fatura"
    return None


def sincronizar_automatico(s: Session, cliente: ClientePluggy, agora: datetime, hoje: date) -> dict:
    """Sincroniza todos os itens configurados e aplica automaticamente cada cartão sem pendência crítica.
    Cartões com itens críticos (não vinculados, pagamento ambíguo, avisos) ficam registrados para revisão manual.
    As contas correntes vinculadas são conciliadas com os lançamentos (o que não casa fica para a caixa de Lançamentos)."""
    itens = itens_configurados(s)
    if not itens:
        return {"novas": 0, "conciliadas": 0, "pendencias": []}
    pcs = propor_sincronizacao(s, cliente, itens, hoje)
    novas = conciliadas = 0
    pendencias: list[str] = []
    for pc in pcs:
        if pc.ignorada:
            continue
        motivo = motivo_bloqueio_auto(pc)
        if motivo is not None:
            pendencias.append(f"{pc.nome_pluggy}: {motivo}")
            continue
        tem_acao = any(ln.marcada and ln.status != "duplicada" for ln in pc.proposta.linhas)
        if tem_acao:
            pc.proposta.nome_arquivo = f"Open Finance (auto) · {pc.nome_pluggy}"
            try:
                imp = aplicar_importacao(s, pc.proposta, None, hoje)
                novas += imp.qtd_novas
                conciliadas += imp.qtd_conciliadas
            except PagamentoSemFatura:
                pendencias.append(f"{pc.nome_pluggy}: há pagamento de fatura aguardando escolha da fatura")
                continue
        registrar_sincronizacao(s, pc.account_id, hoje)
    from app.services.openfinance.contas_correntes import sincronizar_contas_correntes  # evita import circular
    corrente = sincronizar_contas_correntes(s, cliente, itens, hoje)
    pendencias += corrente.pop("pendencias")
    set_config(s, CHAVE_ULTIMA_AUTO_SYNC, agora.replace(tzinfo=None).isoformat(timespec="seconds"))
    set_config(s, CHAVE_PENDENCIAS_AUTO, pendencias)
    return {"novas": novas, "conciliadas": conciliadas, "pendencias": pendencias, "conta_corrente": corrente}
