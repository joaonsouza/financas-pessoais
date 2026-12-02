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
var COMP_RE = /^\d{4}-(0[1-9]|1[0-2])$/;
var TIPOS_VALIDOS = { despesa: true, receita: true, transferencia: true };
var REPETIR_VALIDOS = { nao: true, fixa: true, parcelada: true, repetida: true };
var UNIDADES_VALIDAS = { mes: true, semana: true, ano: true };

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

function _intOpcional(v) {
  if (v === null || v === "" || v === undefined) return null;
  var n = Number(v);
  return Number.isInteger(n) && n > 0 ? n : null;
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
        TIPOS_VALIDOS[item.tipo] &&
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
  if (!TIPOS_VALIDOS[tipo]) {
    throw new Error("Tipo deve ser despesa, receita ou transferência.");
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
  if (tipo !== "transferencia" && !descricao) {
    throw new Error("Informe a descrição.");
  }
  if (descricao.length > 160) {
    descricao = descricao.slice(0, 160);
  }
  var data = String(payload.data || "").trim();
  if (!DATA_RE.test(data)) {
    throw new Error("Data inválida (use AAAA-MM-DD).");
  }

  var pasta = _obterPastaMobile();
  var estado = _lerEstado(pasta);
  var contaObj = (estado.contas || []).find(function (c) { return c.id === contaId; }) || null;
  var cartaoObj = (estado.cartoes || []).find(function (c) { return c.id === contaId; }) || null;
  if (!contaObj && !cartaoObj) {
    throw new Error("Conta ou cartão não encontrado no estado atual.");
  }
  if (cartaoObj && tipo !== "despesa") {
    throw new Error("No cartão de crédito só é possível lançar despesa.");
  }

  var contaDestinoId = null;
  if (tipo === "transferencia") {
    contaDestinoId = _intOpcional(payload.conta_destino_id);
    if (!contaDestinoId || contaDestinoId === contaId) {
      throw new Error("Escolha uma conta de destino diferente da origem.");
    }
    var destObj = (estado.contas || []).find(function (c) { return c.id === contaDestinoId; }) || null;
    if (!destObj) {
      throw new Error("Conta de destino não encontrada.");
    }
    if (destObj.moeda !== contaObj.moeda) {
      throw new Error("Transferência entre contas de moedas diferentes não é suportada.");
    }
  }

  var repetir = payload.repetir || "nao";
  if (!REPETIR_VALIDOS[repetir]) {
    throw new Error("Opção de repetição inválida.");
  }
  if (repetir === "parcelada" && tipo !== "despesa") {
    throw new Error("Só despesas podem ser parceladas.");
  }
  if (repetir === "repetida" && tipo === "transferencia") {
    throw new Error("Transferência não pode ser repetida; use transferência fixa.");
  }

  var parcelas = 1;
  if (repetir === "parcelada" || repetir === "repetida") {
    parcelas = Number(payload.parcelas);
    if (!Number.isInteger(parcelas) || parcelas < 2 || parcelas > 120) {
      throw new Error("Informe entre 2 e 120 parcelas/vezes.");
    }
  }

  var intervalo = 1;
  var unidade = "mes";
  var diasSemana = [];
  var fimData = null;
  var fimVezes = null;

  if (repetir === "repetida") {
    intervalo = Number(payload.intervalo || 1);
    if (!Number.isInteger(intervalo) || intervalo < 1 || intervalo > 120) {
      throw new Error("Intervalo inválido.");
    }
  } else if (repetir === "fixa") {
    unidade = payload.unidade || "mes";
    if (!UNIDADES_VALIDAS[unidade]) {
      throw new Error("Unidade de recorrência inválida.");
    }
    intervalo = Number(payload.intervalo || 1);
    if (!Number.isInteger(intervalo) || intervalo < 1 || intervalo > 120) {
      throw new Error("Intervalo de recorrência inválido.");
    }
    if (unidade === "semana" && Array.isArray(payload.dias_semana)) {
      var vistos = {};
      for (var d = 0; d < payload.dias_semana.length; d++) {
        var dia = Number(payload.dias_semana[d]);
        if (Number.isInteger(dia) && dia >= 0 && dia <= 6 && !vistos[dia]) {
          vistos[dia] = true;
          diasSemana.push(dia);
        }
      }
      diasSemana.sort();
    }
    if (payload.fim_data) {
      var fd = String(payload.fim_data).trim();
      if (!DATA_RE.test(fd) || fd < data) {
        throw new Error("Data de término inválida (não pode ser antes do início).");
      }
      fimData = fd;
    } else if (payload.fim_vezes !== null && payload.fim_vezes !== "" && payload.fim_vezes !== undefined) {
      var fv = Number(payload.fim_vezes);
      if (!Number.isInteger(fv) || fv < 1 || fv > 120) {
        throw new Error("Informe um número válido de ocorrências (1 a 120).");
      }
      fimVezes = fv;
    }
  }

  var categoriaId = tipo === "transferencia" ? null : _intOpcional(payload.categoria_id);
  var efetivado = payload.efetivado === false ? false : true;
  var ignorar = payload.ignorar === true;

  var faturaCompetencia = null;
  if (cartaoObj && payload.fatura_competencia) {
    var fc = String(payload.fatura_competencia).trim();
    if (!COMP_RE.test(fc)) {
      throw new Error("Competência da fatura inválida.");
    }
    faturaCompetencia = fc;
  }

  var tags = [];
  if (Array.isArray(payload.tags)) {
    for (var t = 0; t < payload.tags.length && tags.length < 10; t++) {
      var tg = String(payload.tags[t] || "").trim();
      if (tg) tags.push(tg);
    }
  } else if (typeof payload.tags === "string" && payload.tags.trim()) {
    var partes = payload.tags.split(",");
    for (var p = 0; p < partes.length && tags.length < 10; p++) {
      var pt = partes[p].trim();
      if (pt) tags.push(pt);
    }
  }

  var observacao = payload.observacao ? String(payload.observacao).trim().slice(0, 500) : null;
  var caixinhaId = cartaoObj ? null : _intOpcional(payload.caixinha_id);
  var metaId = cartaoObj ? null : _intOpcional(payload.meta_id);

  var id = Utilities.getUuid();
  var criadoEm = Utilities.formatDate(new Date(), Session.getScriptTimeZone(), "yyyy-MM-dd'T'HH:mm:ss");
  var registro = {
    id: id,
    criado_em: criadoEm,
    tipo: tipo,
    conta_id: contaId,
    conta_destino_id: contaDestinoId,
    data: data,
    valor: valor,
    descricao: descricao || "Transferência",
    categoria_id: categoriaId,
    efetivado: efetivado,
    ignorar: ignorar,
    repetir: repetir,
    parcelas: parcelas,
    intervalo: intervalo,
    unidade: unidade,
    dias_semana: diasSemana,
    fim_data: fimData,
    fim_vezes: fimVezes,
    fatura_competencia: faturaCompetencia,
    tags: tags,
    observacao: observacao,
    caixinha_id: caixinhaId,
    meta_id: metaId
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
