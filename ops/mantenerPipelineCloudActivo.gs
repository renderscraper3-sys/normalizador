/**
 * Watchdog del pipeline NO-VTEX.
 *
 * Copiar este archivo al proyecto de Google Apps Script y configurar
 * Script Properties:
 *   GITHUB_PAT                Token con Actions: Read and write
 *   TELEGRAM_BOT_TOKEN        (opcional)
 *   TELEGRAM_TEST_CHAT_ID     (opcional; fallback: TELEGRAM_CHAT_ID)
 *   GEMINI_API_KEY            (opcional, para diagnóstico IA del estado de Actions)
 *   GEMINI_MODEL              (opcional; default gemini-3.5-flash-lite)
 *
 * La IA diagnostica; nunca decide ni ejecuta cancelaciones. Las acciones
 * automáticas se basan en estados/antigüedad verificables de GitHub.
 */

const GITHUB_OWNER = "nehuenaguirre1997-blip";
const GITHUB_REPO = "scraper-normalizador-cloud-test";
const WORKFLOW_FILE = "pipeline_cloud.yml";
const TARGET_BRANCH = "main";

const MAX_QUEUED_MINUTES = 30;
const MAX_RUNNING_MINUTES = 25;
const MAX_WAITING_ALERT_MINUTES = 90;
const RECOVERY_WINDOW_HOURS = 6;
const MAX_AUTO_RECOVERIES_PER_WINDOW = 2;
// Evita repetir ejecuciones verdes engañosas o ciclos de errores externos.
// Las cancelaciones hechas por el propio watchdog no activan esta pausa.
const PAUSE_AFTER_FAILED_RUN_MINUTES = 360;
const ACTIVE_STATUSES = ["queued", "requested", "pending", "waiting", "in_progress"];

function mantenerPipelineCloudActivo() {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(5000)) {
    Logger.log("Otra instancia del watchdog ya está trabajando. Se omite esta ejecución.");
    return;
  }

  const props = PropertiesService.getScriptProperties();
  try {
    const token = (props.getProperty("GITHUB_PAT") || "").trim();
    if (!token) throw new Error("Falta GITHUB_PAT en Script Properties.");

    const headers = {
      Authorization: "Bearer " + token,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2026-03-10"
    };

    let runs = obtenerRuns_(headers);
    if (runs === null) return;

    const ahora = Date.now();
    const activas = runs
      .filter(function(r) { return ACTIVE_STATUSES.indexOf(r.status) !== -1; })
      .sort(function(a, b) { return new Date(a.created_at) - new Date(b.created_at); });

    // 1) Una corrida queued/pending/requested no puede bloquear el ciclo indefinidamente.
    const colaEstancada = activas.find(function(r) {
      if (["queued", "requested", "pending"].indexOf(r.status) === -1) return false;
      return minutosDesde_(r.created_at, ahora) >= MAX_QUEUED_MINUTES;
    });

    // 2) Un proceso realmente ejecutándose también debe respetar el timeout de 20 min.
    const ejecucionEstancada = activas.find(function(r) {
      if (r.status !== "in_progress") return false;
      const inicio = r.run_started_at || r.created_at;
      return minutosDesde_(inicio, ahora) >= MAX_RUNNING_MINUTES;
    });

    const estancada = colaEstancada || ejecucionEstancada;
    if (estancada) {
      const permitidas = registrarRecuperacionPermitida_(props, ahora);
      const contexto = {
        run_id: estancada.id,
        run_number: estancada.run_number,
        status: estancada.status,
        created_at: estancada.created_at,
        run_started_at: estancada.run_started_at || null,
        updated_at: estancada.updated_at,
        html_url: estancada.html_url,
        umbral_minutos: estancada.status === "in_progress"
          ? MAX_RUNNING_MINUTES : MAX_QUEUED_MINUTES
      };
      const diagnostico = diagnosticarConGemini_(props, contexto);

      if (!permitidas) {
        const aviso = "WATCHDOG BLOQUEADO: la corrida #" + estancada.run_number +
          " sigue estancada (" + estancada.status + "), pero se alcanzó el límite de " +
          MAX_AUTO_RECOVERIES_PER_WINDOW + " recuperaciones automáticas en " +
          RECOVERY_WINDOW_HOURS + " horas. Revisar GitHub Actions.\n" + diagnostico;
        Logger.log(aviso);
        notificarTelegram_(props, aviso);
        return;
      }

      Logger.log("Corrida estancada detectada: #" + estancada.run_number +
        " | " + estancada.status + " | " + diagnostico);

      const baseRunUrl = "https://api.github.com/repos/" + GITHUB_OWNER + "/" +
        GITHUB_REPO + "/actions/runs/" + estancada.id;
      let cancelResp = UrlFetchApp.fetch(baseRunUrl + "/cancel", {
        method: "post",
        headers: headers,
        muteHttpExceptions: true
      });
      let cancelCode = cancelResp.getResponseCode();

      // Primero cancelación normal. Solo usar force-cancel si la corrida no responde
      // o GitHub devuelve conflicto/no acepta la cancelación normal.
      Utilities.sleep(1500);
      let verificada = obtenerRun_(headers, estancada.id);
      if (!verificada || ACTIVE_STATUSES.indexOf(verificada.status) !== -1) {
        Logger.log("Cancelación normal no liberó run #" + estancada.run_number +
          " (HTTP " + cancelCode + "); intentando force-cancel.");
        const forceResp = UrlFetchApp.fetch(baseRunUrl + "/force-cancel", {
          method: "post",
          headers: headers,
          muteHttpExceptions: true
        });
        const forceCode = forceResp.getResponseCode();
        if ([200, 202, 204].indexOf(forceCode) === -1) {
          const detalle = "GitHub rechazó cancelación normal (" + cancelCode +
            ") y force-cancel (" + forceCode + "): " +
            forceResp.getContentText().slice(0, 700);
          Logger.log(detalle);
          notificarTelegram_(props, "No se pudo liberar la corrida #" +
            estancada.run_number + ". " + detalle + "\n" + diagnostico);
          return;
        }
        Utilities.sleep(1500);
        verificada = obtenerRun_(headers, estancada.id);
      }

      // Confirmar terminalidad antes de volver a disparar; nunca crear un duplicado
      // mientras GitHub todavía informe la corrida anterior como activa.
      if (!verificada || ACTIVE_STATUSES.indexOf(verificada.status) !== -1) {
        const estado = verificada ? verificada.status : "sin confirmación";
        const aviso = "Se solicitó cancelar la corrida estancada #" +
          estancada.run_number + ", pero GitHub todavía informa estado " + estado +
          ". No se disparará otra corrida en este ciclo.\n" + diagnostico;
        Logger.log(aviso);
        notificarTelegram_(props, aviso);
        return;
      }

      const liberada = "Corrida #" + estancada.run_number +
        " liberada (" + estancada.status + " -> " + verificada.status + ").\n" +
        diagnostico;
      Logger.log(liberada);
      notificarTelegram_(props, liberada);

      runs = obtenerRuns_(headers);
      if (runs === null) return;
    }

    // 3) No disparar si queda cualquier ejecución activa.
    const activasAhora = runs.filter(function(r) {
      return ACTIVE_STATUSES.indexOf(r.status) !== -1;
    });
    if (activasAhora.length > 0) {
      const r = activasAhora[0];
      const edad = minutosDesde_(r.created_at, Date.now());
      Logger.log("Pipeline protegido: #" + r.run_number + " | " + r.status +
        " | antigüedad " + edad + " min. No se genera otra ejecución.");

      if (r.status === "waiting" &&
          edad >= MAX_WAITING_ALERT_MINUTES &&
          debeNotificarRun_(props, r.id, 60)) {
        const contextoWaiting = {
          run_id: r.id, run_number: r.run_number, status: r.status,
          created_at: r.created_at, updated_at: r.updated_at, html_url: r.html_url
        };
        const iaWaiting = diagnosticarConGemini_(props, contextoWaiting);
        notificarTelegram_(props, "La corrida #" + r.run_number +
          " lleva " + edad + " min en waiting. No se cancela automáticamente porque puede requerir aprobación.\n" +
          iaWaiting);
      }
      return;
    }

    // 4) Enfriamiento después de un pipeline realmente fallido.
    // El supervisor convierte errores de integración en exit code != 0; así el watchdog
    // ya puede distinguir un cierre degradado de un cierre saludable.
    const ultimaTerminada = runs.find(function(r) {
      return r.status === "completed" &&
        (r.conclusion === "failure" || r.conclusion === "timed_out");
    });
    if (ultimaTerminada) {
      const edadFallo = minutosDesde_(ultimaTerminada.updated_at || ultimaTerminada.created_at, Date.now());
      if (edadFallo < PAUSE_AFTER_FAILED_RUN_MINUTES) {
        const restante = PAUSE_AFTER_FAILED_RUN_MINUTES - edadFallo;
        const aviso = "AUTO-DISPARO EN PAUSA: la última corrida #" +
          ultimaTerminada.run_number + " terminó con " + ultimaTerminada.conclusion +
          " hace " + edadFallo + " min. No se iniciará otra ventana durante " +
          restante + " min. Corregir la causa y lanzar manualmente una corrida de verificación.\n" +
          ultimaTerminada.html_url;
        Logger.log(aviso);
        if (debeNotificarRun_(props, ultimaTerminada.id, PAUSE_AFTER_FAILED_RUN_MINUTES)) {
          notificarTelegram_(props, aviso);
        }
        return;
      }
    }

    // 5) Disyuntor: tres fallos consecutivos rápidos. Corrige el umbral a 120 segundos.
    const ultimas3 = runs.slice(0, 3);
    if (ultimas3.length === 3 && ultimas3.every(function(r) {
      return r.conclusion === "failure" && duracionRunSegundos_(r) < 120;
    })) {
      const mensaje = "DISYUNTOR: tres corridas consecutivas fallaron en menos de 120 segundos. " +
        "Se detiene el auto-disparo para evitar un bucle de errores.";
      Logger.log(mensaje);
      notificarTelegram_(props, mensaje);
      return;
    }

    // 6) No hay runs activos ni fallos recientes: iniciar exactamente una nueva ventana.
    const dispatchUrl = "https://api.github.com/repos/" + GITHUB_OWNER + "/" +
      GITHUB_REPO + "/actions/workflows/" + WORKFLOW_FILE + "/dispatches";
    const dispatchResp = UrlFetchApp.fetch(dispatchUrl, {
      method: "post",
      contentType: "application/json",
      headers: headers,
      payload: JSON.stringify({ ref: TARGET_BRANCH }),
      muteHttpExceptions: true
    });

    if (dispatchResp.getResponseCode() === 204) {
      Logger.log("Nueva corrida cloud disparada correctamente.");
    } else {
      const detalle = "Error dispatch (" + dispatchResp.getResponseCode() + "): " +
        dispatchResp.getContentText().slice(0, 900);
      Logger.log(detalle);
      notificarTelegram_(props, detalle);
    }
  } catch (e) {
    const mensaje = "Error del watchdog GitHub: " + String(e).slice(0, 1200);
    Logger.log(mensaje);
    notificarTelegram_(props, mensaje);
  } finally {
    lock.releaseLock();
  }
}

function obtenerRuns_(headers) {
  const url = "https://api.github.com/repos/" + GITHUB_OWNER + "/" +
    GITHUB_REPO + "/actions/workflows/" + WORKFLOW_FILE + "/runs?per_page=100";
  const resp = UrlFetchApp.fetch(url, {
    method: "get", headers: headers, muteHttpExceptions: true
  });
  if (resp.getResponseCode() !== 200) {
    const detalle = "Error consultando runs (" + resp.getResponseCode() + "): " +
      resp.getContentText().slice(0, 900);
    Logger.log(detalle);
    notificarTelegram_(PropertiesService.getScriptProperties(), detalle);
    return null;
  }
  return JSON.parse(resp.getContentText()).workflow_runs || [];
}

function obtenerRun_(headers, runId) {
  const url = "https://api.github.com/repos/" + GITHUB_OWNER + "/" +
    GITHUB_REPO + "/actions/runs/" + runId;
  const resp = UrlFetchApp.fetch(url, {
    method: "get", headers: headers, muteHttpExceptions: true
  });
  if (resp.getResponseCode() !== 200) {
    Logger.log("No se pudo verificar el estado de run " + runId +
      " (HTTP " + resp.getResponseCode() + ").");
    return null;
  }
  return JSON.parse(resp.getContentText());
}

function minutosDesde_(fecha, ahoraMs) {
  const t = new Date(fecha).getTime();
  if (!isFinite(t)) return 0;
  return Math.max(0, Math.floor((ahoraMs - t) / 60000));
}

function duracionRunSegundos_(run) {
  const inicio = new Date(run.run_started_at || run.created_at).getTime();
  const fin = new Date(run.updated_at || run.created_at).getTime();
  if (!isFinite(inicio) || !isFinite(fin) || fin < inicio) return 999999;
  return Math.floor((fin - inicio) / 1000);
}

function registrarRecuperacionPermitida_(props, ahora) {
  const key = "PIPELINE_RECOVERY_TIMES";
  let tiempos = [];
  try { tiempos = JSON.parse(props.getProperty(key) || "[]"); } catch (e) {}
  if (!Array.isArray(tiempos)) tiempos = [];
  const desde = ahora - RECOVERY_WINDOW_HOURS * 60 * 60 * 1000;
  tiempos = tiempos.filter(function(t) { return Number(t) >= desde; });
  if (tiempos.length >= MAX_AUTO_RECOVERIES_PER_WINDOW) {
    props.setProperty(key, JSON.stringify(tiempos));
    return false;
  }
  tiempos.push(ahora);
  props.setProperty(key, JSON.stringify(tiempos));
  return true;
}

function debeNotificarRun_(props, runId, minutos) {
  const key = "PIPELINE_WAITING_ALERT_" + runId;
  const last = Number(props.getProperty(key) || 0);
  const now = Date.now();
  if (now - last < minutos * 60000) return false;
  props.setProperty(key, String(now));
  return true;
}

function diagnosticarConGemini_(props, contexto) {
  const apiKey = (props.getProperty("GEMINI_API_KEY") || "").trim();
  if (!apiKey) {
    return "Diagnóstico IA omitido: configurar GEMINI_API_KEY en Script Properties para habilitarlo.";
  }

  const modelo = (props.getProperty("GEMINI_MODEL") || "gemini-3.5-flash-lite").trim();
  const endpoint = "https://generativelanguage.googleapis.com/v1beta/models/" +
    encodeURIComponent(modelo) + ":generateContent?key=" + encodeURIComponent(apiKey);
  const prompt = [
    "Actuá como SRE especializado en GitHub Actions.",
    "Analizá estos metadatos públicos de una corrida, no inventes causas.",
    "Indicá: diagnóstico más probable, evidencia disponible y próximo paso seguro.",
    "No pidas ni muestres tokens, claves o secretos. No ordenes acciones destructivas.",
    "Si no hay evidencia suficiente, decilo explícitamente.",
    "Metadatos: " + JSON.stringify(contexto)
  ].join("\n");

  try {
    const resp = UrlFetchApp.fetch(endpoint, {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify({
        contents: [{ parts: [{ text: prompt }] }],
        generationConfig: { temperature: 0.2, maxOutputTokens: 320 }
      }),
      muteHttpExceptions: true
    });
    if (resp.getResponseCode() !== 200) {
      return "Diagnóstico IA no disponible (HTTP " + resp.getResponseCode() + ").";
    }
    const data = JSON.parse(resp.getContentText());
    const parts = data.candidates && data.candidates[0] &&
      data.candidates[0].content && data.candidates[0].content.parts;
    const texto = parts ? parts.map(function(p) { return p.text || ""; }).join("\n").trim() : "";
    return texto ? "Diagnóstico IA:\n" + texto.slice(0, 1200) :
      "Diagnóstico IA: respuesta vacía; usar métricas determinísticas.";
  } catch (e) {
    return "Diagnóstico IA no disponible: " + String(e).slice(0, 250);
  }
}

function notificarTelegram_(props, textoPlano) {
  const botToken = (props.getProperty("TELEGRAM_BOT_TOKEN") || "").trim();
  const chatId = (props.getProperty("TELEGRAM_TEST_CHAT_ID") ||
    props.getProperty("TELEGRAM_CHAT_ID") || "").trim();
  if (!botToken || !chatId) return;

  try {
    UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/sendMessage", {
      method: "post",
      contentType: "application/json",
      payload: JSON.stringify({
        chat_id: chatId,
        text: String(textoPlano).slice(0, 3900),
        disable_web_page_preview: true
      }),
      muteHttpExceptions: true
    });
  } catch (e) {
    Logger.log("No se pudo notificar Telegram: " + String(e).slice(0, 300));
  }
}

/** Ejecutar una vez. Crea un único trigger del watchdog cada 5 minutos. */
function activarVigilanciaCada5Min() {
  pausarVigilancia();
  ScriptApp.newTrigger("mantenerPipelineCloudActivo")
    .timeBased()
    .everyMinutes(5)
    .create();
  Logger.log("Watchdog automático configurado cada 5 minutos.");
}

/** Compatibilidad con el nombre anterior: ahora instala el trigger recomendado cada 5 min. */
function activarVigilanciaCada15Min() {
  activarVigilanciaCada5Min();
}

/** Elimina solamente los triggers de este watchdog; no toca otros triggers del proyecto. */
function pausarVigilancia() {
  const triggers = ScriptApp.getProjectTriggers();
  let eliminados = 0;
  triggers.forEach(function(t) {
    if (t.getHandlerFunction() === "mantenerPipelineCloudActivo") {
      ScriptApp.deleteTrigger(t);
      eliminados++;
    }
  });
  Logger.log("Triggers del watchdog eliminados: " + eliminados + ".");
}
