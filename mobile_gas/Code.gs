/**
 * Finanças Mobile — Google Apps Script (Web App privado)
 *
 * Ponte somente-escritor-único via Google Drive (Finanças/App/mobile):
 * - Lê `estado.json` (escrito apenas pelo app local no PC).
 * - Cria `fila/pendente_<uuid>.json` (1 arquivo imutável por lançamento feito no celular).
 * - Permite cancelar (enviar para lixeira) pendentes ainda não absorvidos pelo PC.
 *
 * Implantação recomendada:
 *   Executar como: Eu
 *   Quem tem acesso: Somente eu
 */

var CAMINHO_PADRAO = ["Finanças", "App", "mobile"];
var UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
var DATA_RE = /^\d{4}-\d{2}-\d{2}$/;

function doGet() {
  return HtmlService.createHtmlOutputFromFile("index")
    .setTitle("Finanças Mobile")
    .addMetaTag("viewport", "width=device-width, initial-scale=1, maximum-scale=1, viewport-fit=cover")
    .setXFrameOptionsMode(HtmlService.XFrameOptionsMode.ALLOWALL);
}

function _obterPastaMobile() {
  var props = PropertiesService.getScriptProperties();
  var salvo = props.getProperty("FOLDER_ID");
  if (salvo) {
    try {
      var pastaSalva = DriveApp.getFolderById(salvo);
      if (pastaSalva && !pastaSalva.isTrashed()) {
        return pastaSalva;
      }
    } catch (e) {
      // ID antigo inválido: tenta localizar novamente pelo caminho padrão
    }
  }

  var atual = DriveApp.getRootFolder();
  for (var i = 0; i < CAMINHO_PADRAO.length; i++) {
    var nome = CAMINHO_PADRAO[i];
    var it = atual.getFoldersByName(nome);
    var achada = null;
    while (it.hasNext()) {
      var candidata = it.next();
      if (!candidata.isTrashed()) {
        achada = candidata;
        break;
      }
    }
    if (!achada) {
      throw new Error(
        "Pasta '" + CAMINHO_PADRAO.join("/") + "' não encontrada no Google Drive. " +
        "Abra o app no PC para gerar o estado.json ou configure FOLDER_ID nas Propriedades do Script."
      );
    }
    atual = achada;
  }

  props.setProperty("FOLDER_ID", atual.getId());
  return atual;
}

function _obterSubpastaFila(pasta) {
  var it = pasta.getFoldersByName("fila");
  while (it.hasNext()) {
    var f = it.next();
    if (!f.isTrashed()) {
      return f;
    }
  }
  return pasta.createFolder("fila");
}

function _lerEstado(pasta) {
  var it = pasta.getFilesByName("estado.json");
  var maisRecente = null;
  while (it.hasNext()) {
    var arq = it.next();
    if (arq.isTrashed()) continue;
    if (!maisRecente || arq.getLastUpdated().getTime() > maisRecente.getLastUpdated().getTime()) {
      maisRecente = arq;
    }
  }
  if (!maisRecente) {
    throw new Error("Arquivo estado.json ainda não encontrado em Finanças/App/mobile. Abra o app no PC.");
  }
  return JSON.parse(maisRecente.getBlob().getDataAsString("UTF-8"));
}

function obterDados() {
  var pasta = _obterPastaMobile();
  var estado = _lerEstado(pasta);
  var processados = {};
  var ids = estado.ids_processados || [];
  for (var i = 0; i < ids.length; i++) {
    processados[ids[i]] = true;
  }

  var fila = _obterSubpastaFila(pasta);
  var pendentes = [];
  var arquivos = fila.getFiles();
  while (arquivos.hasNext()) {
    var arq = arquivos.next();
    if (arq.isTrashed()) continue;
    var nome = arq.getName();
    if (nome.indexOf("pendente_") !== 0 || nome.slice(-5) !== ".json") continue;
    try {
      var item = JSON.parse(arq.getBlob().getDataAsString("UTF-8"));
      if (
        item &&
        typeof item === "object" &&
        UUID_RE.test(String(item.id || "")) &&
        (item.tipo === "despesa" || item.tipo === "receita") &&
        Number.isInteger(item.conta_id) && item.conta_id > 0 &&
        Number.isInteger(item.valor) && item.valor > 0 &&
        DATA_RE.test(String(item.data || "")) &&
        !processados[item.id]
      ) {
        pendentes.push(item);
      }
    } catch (e) {
      // ignora arquivo corrompido (o PC move para erros/)
    }
  }

  pendentes.sort(function (a, b) {
    return String(b.criado_em || "").localeCompare(String(a.criado_em || ""));
  });

  return {
    estado: estado,
    pendentes: pendentes
  };
}

function lancar(payload) {
  if (!payload || typeof payload !== "object") {
    throw new Error("Dados do lançamento inválidos.");
  }
  var tipo = payload.tipo;
  if (tipo !== "despesa" && tipo !== "receita") {
    throw new Error("Tipo deve ser despesa ou receita.");
  }
  var contaId = Number(payload.conta_id);
  if (!Number.isInteger(contaId) || contaId <= 0) {
    throw new Error("Escolha uma conta ou cartão.");
  }
  var valor = Number(payload.valor);
  if (!Number.isInteger(valor) || valor <= 0) {
    throw new Error("Informe um valor maior que zero.");
  }
  var descricao = String(payload.descricao || "").trim();
  if (!descricao) {
    throw new Error("Informe a descrição.");
  }
  if (descricao.length > 160) {
    descricao = descricao.slice(0, 160);
  }
  var data = String(payload.data || "").trim();
  if (!DATA_RE.test(data)) {
    throw new Error("Data inválida (use AAAA-MM-DD).");
  }
  var categoriaId = payload.categoria_id === null || payload.categoria_id === "" || payload.categoria_id === undefined
    ? null
    : Number(payload.categoria_id);
  if (categoriaId !== null && (!Number.isInteger(categoriaId) || categoriaId <= 0)) {
    categoriaId = null;
  }

  var pasta = _obterPastaMobile();
  var estado = _lerEstado(pasta);
  var ehCartao = (estado.cartoes || []).some(function (c) { return c.id === contaId; });
  var ehConta = (estado.contas || []).some(function (c) { return c.id === contaId; });
  if (!ehCartao && !ehConta) {
    throw new Error("Conta ou cartão não encontrado no estado atual.");
  }
  if (ehCartao && tipo !== "despesa") {
    throw new Error("No cartão de crédito só é possível lançar despesa.");
  }

  var id = Utilities.getUuid();
  var criadoEm = Utilities.formatDate(new Date(), Session.getScriptTimeZone(), "yyyy-MM-dd'T'HH:mm:ss");
  var registro = {
    id: id,
    criado_em: criadoEm,
    tipo: tipo,
    conta_id: contaId,
    data: data,
    valor: valor,
    descricao: descricao,
    categoria_id: categoriaId
  };

  var fila = _obterSubpastaFila(pasta);
  fila.createFile("pendente_" + id + ".json", JSON.stringify(registro, null, 2), MimeType.PLAIN_TEXT);
  return registro;
}

function cancelarPendente(id) {
  var uid = String(id || "").trim();
  if (!UUID_RE.test(uid)) {
    throw new Error("Identificador inválido.");
  }
  var pasta = _obterPastaMobile();
  var fila = _obterSubpastaFila(pasta);
  var it = fila.getFilesByName("pendente_" + uid + ".json");
  var removido = false;
  while (it.hasNext()) {
    var arq = it.next();
    if (!arq.isTrashed()) {
      arq.setTrashed(true);
      removido = true;
    }
  }
  return { ok: true, id: uid, removido: removido };
}
