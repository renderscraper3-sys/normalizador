from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from config import (
    EN_CLOUD,
    EXIT_CODE_INCIDENTE_SCRAPER,
    INCIDENTE_FILE,
    INTERVALO_LOGS_CMD_SEG,
    LIVE_LOG_FILE,
    MAX_INTENTOS_SIN_MEJORA,
    MAX_INTENTOS_TOTALES_CON_PROGRESO,
    MAX_PROCESOS_SIMULTANEOS,
    MAX_SILENCIO_WORKER_SEG,
    OUT_DIR,
)
from core.gemini_usage import obtener_reporte_diario
from core.gemini_pool import (
    descubrir_api_keys,
    obtener_diagnostico_api_keys,
    obtener_estado_integracion_gemini,
    obtener_estadisticas_tokens,
)
from core.metricas_corrida import reservar_reparacion_guardian
from core.pipeline_continuation import escribir_estado_continuacion, reencolar_activos_al_final
from core.diagnostico_scrapers import generar_diagnostico_scrapers
from core.memoria_evolutiva import (
    cargar_progreso,
    marcar_scraper_en_cuarentena,
    clasificar_error_scraping,
    guardar_progreso,
    registrar_aprendizaje_evolutivo,
    respaldar_todos_los_estados_cloud,
)
from core.procesos import (
    activar_modo_cierre,
    detener_todos_los_scrapers,
    encolar_scrapers_validados_pendientes,
    gestionar_cola_slots,
    obtener_scrapers_activos,
    quitar_www,
)
from core.supabase_sync import (
    obtener_estadisticas_supabase,
    obtener_estado_integracion_supabase,
    respaldar_scrapers_generados_cloud,
    restaurar_scrapers_generados_cloud,
    sincronizar_todas_las_dbs,
)
from core.telegram_notifier import tg_enviar_mensaje
from core.tiempo_cloud import (
    debe_iniciar_cierre_limpio,
    resumen_tiempo,
    timeout_fusible_cierre_seg,
)
from supervisor.auditor_vivo import ejecutar_bucle_auditor
from supervisor.chat_ui import iniciar_chat_ui, puede_abrir_ui
from supervisor.reparador import (
    aplicar_opcion_reparacion,
    compactar_radiografia_para_tokens,
    consultar_gemini_reparacion,
)

LOCK_LOG = threading.Lock()
BUFFER_LOG: deque[str] = deque(maxlen=250)
BUFFER_CMD_LOG: deque[Tuple[float, str]] = deque(maxlen=160)
EVENTO_REINICIAR_WORKER = threading.Event()
EVENTO_AUTORESTART_GUARDIAN = threading.Event()
CALLBACK_CHAT_UI: Optional[Callable[[str, str], None]] = None


def registrar_log(mensaje: str, consola: bool = True, desde_cmd: bool = False) -> None:
    linea = f"[{datetime.now().strftime('%H:%M:%S')}] {mensaje.rstrip()}"
    with LOCK_LOG:
        BUFFER_LOG.append(linea)
        if desde_cmd:
            BUFFER_CMD_LOG.append((time.time(), linea))
        try:
            with open(LIVE_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(linea + "\n")
        except Exception:
            pass
    if consola:
        print(mensaje.rstrip(), flush=True)


def obtener_ultimos_logs(n: int = 80) -> str:
    with LOCK_LOG:
        return "\n".join(list(BUFFER_LOG)[-n:])


def _tail_archivo(ruta: str, cantidad: int = 4) -> list[str]:
    try:
        with open(ruta, "rb") as f:
            f.seek(0, os.SEEK_END)
            posicion = f.tell()
            bloque = b""
            while posicion > 0 and bloque.count(b"\n") <= cantidad:
                paso = min(4096, posicion)
                posicion -= paso
                f.seek(posicion)
                bloque = f.read(paso) + bloque
        return bloque.decode("utf-8", errors="replace").splitlines()[-cantidad:]
    except Exception:
        return []


def obtener_ultimos_logs_cmd(n: int = 10) -> str:
    entradas: list[Tuple[float, str]] = []
    with LOCK_LOG:
        entradas.extend(list(BUFFER_CMD_LOG)[-80:])

    # Los scrapers escriben logs independientes. Incluir los más recientes aunque
    # el proceso ya haya terminado, y siempre incluir los que siguen activos.
    try:
        from core.procesos import slug_dominio
        activos = obtener_scrapers_activos()
        slugs_activos = {slug_dominio(d) for d in activos}
        archivos = []
        if os.path.isdir(OUT_DIR):
            for nombre in os.listdir(OUT_DIR):
                if nombre.startswith("log_") and nombre.endswith(".txt"):
                    ruta = os.path.join(OUT_DIR, nombre)
                    try:
                        mtime = os.path.getmtime(ruta)
                    except OSError:
                        continue
                    slug = nombre[4:-4]
                    archivos.append((mtime, ruta, slug, slug in slugs_activos))

        recientes = sorted(archivos, key=lambda x: x[0], reverse=True)[:12]
        seleccion = {ruta for _, ruta, _, _ in recientes}
        for fila in archivos:
            if fila[3]:
                seleccion.add(fila[1])
        for mtime, ruta, slug, activo in archivos:
            if ruta not in seleccion:
                continue
            estado = "activo" if activo else "finalizado"
            for linea in _tail_archivo(ruta, 3 if activo else 2):
                entradas.append((mtime, f"[CMD {slug} / {estado}] {linea}"))
    except Exception as exc:
        entradas.append((time.time(), f"[CMD-LOG] No se pudo leer tail de scrapers: {exc}"))

    entradas.sort(key=lambda x: x[0])
    ultimos = entradas[-max(1, n):]
    patrones = [
        (r"AIza[0-9A-Za-z_-]{20,}", "[REDACTED_GEMINI_KEY]"),
        (r"bot\d{6,}:[A-Za-z0-9_-]{20,}", "[REDACTED_TELEGRAM_TOKEN]"),
        (r"gh[pousr]_[A-Za-z0-9_]{20,}", "[REDACTED_GITHUB_TOKEN]"),
        (r"(?i)(Bearer\s+)[A-Za-z0-9._-]{16,}", r"\1[REDACTED]"),
    ]
    resultado = []
    for _, linea in ultimos:
        limpio = linea[:330]
        for patron, reemplazo in patrones:
            limpio = re.sub(patron, reemplazo, limpio)
        resultado.append(limpio)
    return "\n".join(resultado)


def bucle_reporte_logs_cmd() -> None:
    while True:
        time.sleep(max(60, INTERVALO_LOGS_CMD_SEG))
        logs = obtener_ultimos_logs_cmd(10)
        mensaje = (
            "📟 <b>Últimos 10 logs de CMD / subprocesos</b> "
            f"(intervalo {INTERVALO_LOGS_CMD_SEG // 60} min)\n"
            + (logs if logs else "Sin nuevas líneas de CMD en este intervalo.")
        )
        tg_enviar_mensaje(mensaje)


def notificar_ui(remitente: str, texto: str) -> None:
    if CALLBACK_CHAT_UI:
        try:
            CALLBACK_CHAT_UI(remitente, texto)
        except Exception:
            pass


def _set_callback_ui(cb: Optional[Callable[[str, str], None]] = None) -> None:
    global CALLBACK_CHAT_UI
    CALLBACK_CHAT_UI = cb


def resolver_worker_script() -> str:
    for cand in ("generar_scrapers_no_vtex.py", "generar_scrapers_no_vtex_2.py"):
        if os.path.exists(cand):
            return cand
    raise FileNotFoundError("No se encontró 'generar_scrapers_no_vtex.py'.")


def _reencolar_activos_antes_de_cerrar() -> int:
    """Devuelve a la cola los scrapers que estaban corriendo para que la próxima corrida los retome."""
    activos = list(obtener_scrapers_activos().keys())
    if not activos:
        return 0
    prog = cargar_progreso()
    cola_actual = [quitar_www(d) for d in prog.get("cola_ejecucion", [])]
    activos_norm = [quitar_www(d) for d in activos]
    nueva_cola = reencolar_activos_al_final(cola_actual, activos_norm)
    prog["cola_ejecucion"] = nueva_cola
    guardar_progreso(prog, sync_nube=False)
    return len(activos)


def _detener_scrapers_con_timeout(timeout_seg: float = 10.0) -> int:
    """Ejecuta detener_todos_los_scrapers() sin permitir que un subproceso colgado bloquee el cierre."""
    resultado = [0]

    def _tarea_detener() -> None:
        try:
            resultado[0] = detener_todos_los_scrapers()
        except Exception as exc:
            registrar_log(f"[CIERRE LIMPIO] Aviso deteniendo scrapers: {exc}")

    hilo = threading.Thread(target=_tarea_detener, daemon=True)
    hilo.start()
    hilo.join(timeout=timeout_seg)
    if hilo.is_alive():
        registrar_log(
            f"[CIERRE LIMPIO] Timeout ({timeout_seg:.0f}s) esperando cierre de scrapers; "
            "continuando con sincronización y salida forzada..."
        )
    return resultado[0]


def ejecutar_cierre_limpio_cloud(motivo: str) -> None:
    registrar_log(f"\n[CIERRE LIMPIO] {motivo} | {resumen_tiempo()}")
    # Primero se bloquean nuevos lanzamientos en todos los hilos (worker/auditor/sync).
    activar_modo_cierre()

    # Fusible final: debe dar tiempo a sincronizar y respaldar todas las DB.
    # El timeout nunca puede ser menor al margen configurado + 180s, y tiene un
    # mínimo de 5 minutos. El workflow de Actions conserva un límite externo de 20m.
    timeout_fusible = timeout_fusible_cierre_seg()
    registrar_log(
        f"[CIERRE LIMPIO] Fusible de seguridad: {timeout_fusible}s "
        "(se fuerza salida solo si el cierre queda bloqueado)."
    )
    fusible_salida = threading.Timer(timeout_fusible, lambda: os._exit(124))
    fusible_salida.daemon = True
    fusible_salida.start()

    # El cierre exitoso solo devuelve 0 cuando las integraciones esenciales están sanas.
    # Si el propio cierre falla, conservar código no-cero para que Actions no pinte verde.
    exit_code = 1
    try:
        registrar_log("[CIERRE LIMPIO][1/5] Reencolando procesos activos...")
        reencolados = _reencolar_activos_antes_de_cerrar()

        activos_antes_cierre = len(obtener_scrapers_activos())
        registrar_log("[CIERRE LIMPIO][2/5] Deteniendo scrapers; no se permiten nuevos lanzamientos...")
        detenidos = _detener_scrapers_con_timeout(timeout_seg=10.0)

        registrar_log("[CIERRE LIMPIO][3/5] Sincronizando SQLite a Supabase sin rotaciones...")
        # Durante el cierre no quedan escritores SQLite activos. Se amplía el
        # presupuesto de lotes para drenar el backlog acumulado, sin cambiar
        # el límite conservador de las sincronizaciones durante el scraping.
        subidas = sincronizar_todas_las_dbs(
            permitir_rotacion=False,
            max_lotes_por_sync=20,
        )

        registrar_log("[CIERRE LIMPIO][4/5] Respaldando scrapers y estado...")
        scrapers_respaldados = respaldar_scrapers_generados_cloud()
        respaldar_todos_los_estados_cloud()

        try:
            diagnostico_scrapers = generar_diagnostico_scrapers()
            registrar_log(
                "[DIAGNÓSTICO SCRAPERS] "
                f"DBs={diagnostico_scrapers['bases_detectadas']} | "
                f"con productos={diagnostico_scrapers['bases_con_productos']} | "
                f"productos locales={diagnostico_scrapers['productos_locales']} | "
                f"URLs visitadas={diagnostico_scrapers['urls_visitadas']} | "
                f"pendientes Supabase={diagnostico_scrapers['productos_pendientes_supabase']} | "
                f"DBs con error={diagnostico_scrapers['bases_con_error_lectura']}"
            )
        except Exception as exc_diag:
            diagnostico_scrapers = {
                "bases_detectadas": 0,
                "bases_con_productos": 0,
                "productos_locales": 0,
                "urls_visitadas": 0,
                "productos_pendientes_supabase": 0,
                "bases_con_error_lectura": 1,
            }
            registrar_log(f"[DIAGNÓSTICO SCRAPERS] No se pudo generar snapshot: {exc_diag}")

        st_tok = obtener_estadisticas_tokens()
        st_sb = obtener_estadisticas_supabase()
        estado_gemini = obtener_estado_integracion_gemini()
        estado_supabase = obtener_estado_integracion_supabase()
        diagnostico_keys = obtener_diagnostico_api_keys()
        keys_n = diagnostico_keys["claves_unicas"]
        prog_actual = cargar_progreso()
        en_cola = len(prog_actual.get("cola_ejecucion", []))
        validados_tot = len(prog_actual.get("scrapers_validados", []))
        saltados_tot = len(prog_actual.get("saltados", []))
        descartados_tot = len(prog_actual.get("descartados_triaje", []))

        nuevos_tot = st_sb.get("filas_subidas", 0)
        repetidos_tot = st_sb.get("filas_repetidas", 0)
        sqlite_ok = estado_supabase.get("sqlite_saludable", True)
        # Gemini es una dependencia de generación/reparación, no de la ejecución
        # de scrapers ya validados ni de la sincronización. Un 429/cuota agotada
        # debe quedar visible como degradación, pero no convertir en fallo un ciclo
        # de scraping y persistencia que terminó correctamente.
        integraciones_criticas_ok = estado_supabase["saludable"] and sqlite_ok
        exit_code = 0 if integraciones_criticas_ok else 1

        # Dejar un manifiesto explícito para que GitHub Actions pueda continuar
        # la cola en un workflow nuevo cuando el cierre haya sido saludable.
        try:
            estado_continuacion = escribir_estado_continuacion(
                pendientes=en_cola,
                motivo=motivo,
            )
            estado_txt = (
                "SIGUIENTE WORKFLOW REQUERIDO"
                if estado_continuacion["continuar"]
                else "COLA VACÍA; NO SE DISPARA OTRO WORKFLOW"
            )
            registrar_log(
                f"[AUTO-CONTINUACIÓN] {estado_txt} | "
                f"pendientes={estado_continuacion['pendientes']} | "
                f"run_id={estado_continuacion.get('run_id') or 'local'}"
            )
        except Exception as exc_continuacion:
            exit_code = 1
            registrar_log(
                "[AUTO-CONTINUACIÓN] No se pudo guardar el estado de continuidad: "
                f"{type(exc_continuacion).__name__}: {str(exc_continuacion)[:240]}"
            )

        if diagnostico_keys["variables_presentes"]:
            registrar_log(
                "[GEMINI CONFIG] Variables presentes: "
                + ", ".join(diagnostico_keys["variables_presentes"])
                + f" | claves únicas: {keys_n}"
                + f" | valores duplicados: {diagnostico_keys['valores_duplicados']}"
            )
        else:
            registrar_log("[GEMINI CONFIG] No hay variables GEMINI_API_KEY* configuradas.")

        estado_integraciones_txt = (
            f"Supabase={'OK' if estado_supabase['saludable'] else 'DEGRADADO'} "
            f"| SQLite={'OK' if sqlite_ok else 'DEGRADADO'} "
            f"| Gemini={'OK' if not estado_gemini['degradado'] and not estado_gemini['bloqueado'] else 'DEGRADADO'}"
        )
        if not estado_supabase["saludable"]:
            registrar_log("[SUPABASE ESTADO] " + " | ".join(estado_supabase["errores"]))
        if not sqlite_ok:
            registrar_log(
                "[SQLITE ESTADO] Conflicto o error en base local: "
                + " | ".join(estado_supabase["errores"])
            )
        if estado_gemini["degradado"] or estado_gemini["bloqueado"]:
            registrar_log(
                "[GEMINI ESTADO] "
                + str(estado_gemini.get("ultimo_error") or "Proveedor no disponible.")
                + f" | reintento en {estado_gemini.get('retry_after_seconds', 0)} segundos."
            )

        resumen = (
            f"⏸️ <b>Corte Limpio Cloud</b> ({motivo})\n"
            f"⏱️ <b>Tiempo:</b> {resumen_tiempo()}\n"
            f"🛑 <b>Scrapers pausados y reencolados:</b> {detenidos} ({reencolados} listos para próxima corrida)\n"
            f"📋 <b>Estado tiendas:</b> {validados_tot} scrapers validados (histórico) | {activos_antes_cierre} activos al cierre | {en_cola} en cola | {saltados_tot} saltados | {descartados_tot} descartados\n"
            f"💾 <b>Scrapers respaldados en nube:</b> {scrapers_respaldados}\n"
            f"🗄️ <b>Supabase delta:</b> +{subidas} en cierre (corrida: {nuevos_tot} nuevos reales / {repetidos_tot} repetidos | {st_sb['lotes_enviados']} lotes)\n"
            f"📊 <b>Extracción local:</b> {diagnostico_scrapers['productos_locales']} productos en {diagnostico_scrapers['bases_con_productos']}/{diagnostico_scrapers['bases_detectadas']} DBs | {diagnostico_scrapers['urls_visitadas']} URLs visitadas | {diagnostico_scrapers['productos_pendientes_supabase']} pendientes de sincronizar\n"
            f"🔌 <b>Integraciones:</b> {estado_integraciones_txt}\n"
            f"🧠 <b>Gemini ({keys_n} claves únicas):</b> {st_tok['llamadas']} llamadas ({st_tok['cache_hits']} caché) | "
            f"In: {st_tok['tokens_in']} / Out: {st_tok['tokens_out']} tokens\n\n"
            + obtener_reporte_diario()
        )
        registrar_log("[CIERRE LIMPIO][5/5] Enviando resumen y cerrando supervisor.")
        registrar_log(resumen)
        tg_enviar_mensaje(resumen, parse_mode="HTML")
        if not integraciones_criticas_ok:
            registrar_log(
                "[CIERRE LIMPIO] Falló una integración crítica (Supabase o SQLite); "
                "GitHub Actions recibirá código de salida 1."
            )
        elif estado_gemini["degradado"] or estado_gemini["bloqueado"]:
            registrar_log(
                "[CIERRE LIMPIO] Scraping y sincronización críticos finalizaron correctamente. "
                "Gemini queda degradado por cuota/disponibilidad; se informa sin marcar "
                "como fallida la extracción ya realizada."
            )
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        time.sleep(0.3)
        os._exit(exit_code)


def _reiniciar_proceso_actual() -> None:
    """Reinicia solo el supervisor y conserva los scrapers que corren en background."""
    if debe_iniciar_cierre_limpio():
        ejecutar_cierre_limpio_cloud("Se omitió autoreinicio: deadline cloud alcanzado")
        return

    activar_modo_cierre()
    registrar_log("[GUARDIÁN] Reiniciando supervisor; scrapers background permanecen activos.")
    # Los scrapers usan start_new_session y registran sus PIDs en disco: no necesitan
    # ser detenidos para reemplazar el proceso supervisor mediante execv.
    sincronizar_todas_las_dbs(permitir_rotacion=False)
    respaldar_scrapers_generados_cloud()
    respaldar_todos_los_estados_cloud()
    os.execv(sys.executable, [sys.executable] + sys.argv)


def _lector_stream(stream: Any, cola: queue.Queue[Optional[str]]) -> None:
    try:
        for linea in stream:
            cola.put(linea)
    finally:
        cola.put(None)


def _marcar_tienda_saltada(dominio: str) -> None:
    if not dominio:
        return
    prog = cargar_progreso()
    if dominio not in prog.get("saltados", []):
        prog.setdefault("saltados", []).append(dominio)
        guardar_progreso(prog, sync_nube=True)


def _puntaje_avance(incidente: Dict[str, Any]) -> Tuple[int, int]:
    det = str(incidente.get("error_detalle", ""))
    m_v = re.search(r"Solo descargó (\d+)/\d+ productos válidos", det)
    val = int(m_v.group(1)) if m_v else 0
    m_db = re.search(r"En SQLite hay (\d+) filas", det)
    tot = int(m_db.group(1)) if m_db else val
    return val, (val * 10) + max(0, tot - val)


def bucle_supervisor_worker() -> None:
    worker = resolver_worker_script()
    keys = descubrir_api_keys()

    registrar_log("=" * 78)
    diagnostico_keys = obtener_diagnostico_api_keys()
    registrar_log(
        f"SUPERVISOR MODULAR INICIADO | Worker: {worker} | "
        f"Keys Gemini únicas: {len(keys)} | {resumen_tiempo()}"
    )
    registrar_log(
        "[GEMINI CONFIG] Variables presentes: "
        + (", ".join(diagnostico_keys["variables_presentes"]) or "ninguna")
        + f" | claves únicas: {diagnostico_keys['claves_unicas']}"
        + f" | valores duplicados: {diagnostico_keys['valores_duplicados']}"
    )
    fuente_supabase = (
        "SUPABASE_SERVICE_ROLE_KEY"
        if os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        else "SUPABASE_KEY"
        if os.environ.get("SUPABASE_KEY", "").strip()
        else "NINGUNA"
    )
    registrar_log(
        f"[SUPABASE CONFIG] URL={'presente' if os.environ.get('SUPABASE_URL', '').strip() else 'ausente'}"
        f" | credencial seleccionada: {fuente_supabase}"
    )
    registrar_log(f"Concurrencia máx: {MAX_PROCESOS_SIMULTANEOS} | Modo Cloud: {EN_CLOUD}")
    registrar_log("=" * 78)

    restaurados = restaurar_scrapers_generados_cloud()
    if restaurados > 0:
        registrar_log(f"[SUPABASE] Restaurados {restaurados} scrapers previos desde la nube (0 tokens gastados).")

    estado_cola_inicial = encolar_scrapers_validados_pendientes()
    registrar_log(
        "[COLA INICIAL] "
        f"Validados={estado_cola_inicial['validados']} | "
        f"encolados para scraping={estado_cola_inicial['encolados']} | "
        f"ya en cola={estado_cola_inicial['ya_en_cola']} | "
        f"activos={estado_cola_inicial['ya_activos']} | "
        f"sin archivo={estado_cola_inicial['sin_archivo']} | "
        f"fuera de AR={estado_cola_inicial['fuera_mercado']} | "
        f"omitidos={estado_cola_inicial['omitidos']} | "
        f"en cuarentena={estado_cola_inicial.get('en_cuarentena', 0)}"
    )

    activos_init = gestionar_cola_slots()
    if activos_init:
        registrar_log(f"[COLA] Reactivados {len(activos_init)} scrapers pendientes: {list(activos_init.keys())}")

    threading.Thread(
        target=ejecutar_bucle_auditor,
        args=(registrar_log, notificar_ui, EVENTO_REINICIAR_WORKER.set, EVENTO_AUTORESTART_GUARDIAN.set),
        daemon=True,
    ).start()

    threading.Thread(target=bucle_reporte_logs_cmd, name="telegram-cmd-log-reporter", daemon=True).start()

    env_sub = os.environ.copy()
    env_sub["PYTHONIOENCODING"] = "utf-8"
    tracker_dominios: Dict[str, Dict[str, int]] = {}

    while True:
        # El cierre de la ventana siempre tiene prioridad sobre la auto-evolución.
        if debe_iniciar_cierre_limpio():
            ejecutar_cierre_limpio_cloud("Ventana de tiempo GitHub Actions alcanzada (listo para próximo disparo)")
            return

        if EVENTO_AUTORESTART_GUARDIAN.is_set() and not puede_abrir_ui():
            registrar_log("[GUARDIÁN] Aplicando auto-reinicio en caliente...")
            _reiniciar_proceso_actual()

        EVENTO_REINICIAR_WORKER.clear()
        proc = subprocess.Popen(
            [sys.executable, "-u", worker, "--auto"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env_sub,
        )

        cola_out: queue.Queue[Optional[str]] = queue.Queue()
        threading.Thread(target=_lector_stream, args=(proc.stdout, cola_out), daemon=True).start()

        ultimo_latido = time.time()
        congelado = False
        hot_reload = False

        while True:
            if debe_iniciar_cierre_limpio():
                registrar_log(
                    "[GUARDIÁN] Deadline alcanzado: solicitando cierre cooperativo del worker "
                    "(hasta 180s para guardar estado y terminar operaciones acotadas en curso)."
                )
                proc.terminate()  # SIGTERM: el worker lo convierte en una solicitud cooperativa.
                try:
                    proc.wait(timeout=180)
                except subprocess.TimeoutExpired:
                    registrar_log(
                        "[GUARDIÁN] El worker no confirmó el cierre cooperativo en 180s; "
                        "se fuerza su detención para proteger el cierre global."
                    )
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        registrar_log("[GUARDIÁN] Aviso: el worker no confirmó salida tras SIGKILL.")
                ejecutar_cierre_limpio_cloud("Límite preventivo antes de fin de ventana cloud")
                return

            if EVENTO_AUTORESTART_GUARDIAN.is_set() and not puede_abrir_ui():
                proc.terminate()
                _reiniciar_proceso_actual()

            if EVENTO_REINICIAR_WORKER.is_set():
                hot_reload = True
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break

            try:
                linea = cola_out.get(timeout=2.0)
                if linea is None:
                    break
                ultimo_latido = time.time()
                registrar_log(linea, consola=True, desde_cmd=True)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                if (time.time() - ultimo_latido) > MAX_SILENCIO_WORKER_SEG:
                    congelado = True
                    registrar_log(f"[WATCHDOG] Worker sin actividad >{MAX_SILENCIO_WORKER_SEG}s. Reiniciando...")
                    proc.kill()
                    break

        if hot_reload or congelado:
            time.sleep(1.5)
            continue

        # stderr se combina con stdout para evitar que un pipe sin lector bloquee al worker.
        stderr_txt = obtener_ultimos_logs(60)
        rc = proc.wait()

        if rc == 0:
            registrar_log("[GUARDIÁN] Worker sin tiendas pendientes. Vigilando scrapers activos hasta finalizar...")
            while True:
                if debe_iniciar_cierre_limpio():
                    ejecutar_cierre_limpio_cloud("Fin de ventana de tiempo mientras corrían scrapers")
                    return
                if EVENTO_AUTORESTART_GUARDIAN.is_set() and not puede_abrir_ui():
                    _reiniciar_proceso_actual()
                if EVENTO_REINICIAR_WORKER.is_set():
                    break
                activos = gestionar_cola_slots()
                if not activos:
                    ejecutar_cierre_limpio_cloud("Cola vacía y todos los scrapers completados")
                    return
                time.sleep(5)
            continue

        dominio = ""
        plataforma = "GENERAL"

        if rc == EXIT_CODE_INCIDENTE_SCRAPER and os.path.exists(INCIDENTE_FILE):
            with open(INCIDENTE_FILE, "r", encoding="utf-8") as f:
                inc = json.load(f)
            dominio = inc.get("dominio", "")
            rad_compacta = compactar_radiografia_para_tokens(inc.get("radiografia_compacta", {}))
            plataforma = str(rad_compacta.get("plataforma") or "GENERAL")

            val_act, pts_act = _puntaje_avance(inc)
            st = tracker_dominios.setdefault(dominio, {"totales": 0, "sin_mejora": 0, "mejor_pts": -1})
            st["totales"] += 1
            if pts_act > st["mejor_pts"] and pts_act > 0:
                st["mejor_pts"] = pts_act
                st["sin_mejora"] = 0
            else:
                st["sin_mejora"] += 1

            if st["sin_mejora"] > MAX_INTENTOS_SIN_MEJORA or st["totales"] > MAX_INTENTOS_TOTALES_CON_PROGRESO:
                marcar_scraper_en_cuarentena(
                    dominio,
                    "Se agotaron los reintentos del Guardián sin mejora medible.",
                    {"intentos": st["totales"], "sin_mejora": st["sin_mejora"]},
                )
                _marcar_tienda_saltada(dominio)
                if os.path.exists(INCIDENTE_FILE):
                    os.remove(INCIDENTE_FILE)
                registrar_log(f"[GUARDIÁN] Tienda saltada tras reintentos: {dominio}")
                continue

            ruta_sc = inc.get("archivo_scraper", "")
            cod_sc = ""
            if ruta_sc and os.path.exists(ruta_sc):
                with open(ruta_sc, "r", encoding="utf-8") as f:
                    cod_sc = f.read()[:11000]

            ctx_err = {
                "tipo": "FALLO_PRUEBA_10_PRODUCTOS",
                "plataforma": plataforma,
                "dominio": dominio,
                "archivo_scraper": ruta_sc,
                "detalle_error": inc.get("error_detalle", ""),
                "logs": str(inc.get("logs_ejecucion", ""))[-1000:],
                "radiografia_compacta": rad_compacta,
                "codigo_scraper": cod_sc,
            }
            resumen_err = f"Fallo en {dominio}: {inc.get('error_detalle', '')}"
        else:
            if stderr_txt:
                registrar_log("[STDERR]\n" + stderr_txt[-1500:])
            ctx_err = {
                "tipo": "EXCEPCION_PYTHON",
                "returncode": rc,
                "salida_reciente": stderr_txt[-3500:],
                "traceback": stderr_txt[-1600:],
            }
            resumen_err = f"Excepción Python (exit {rc})"

        detalle_para_clasificar = str(
            ctx_err.get("detalle_error") or ctx_err.get("traceback") or resumen_err
        )
        clave_error = clasificar_error_scraping(detalle_para_clasificar)
        codigo_actual = str(ctx_err.get("codigo_scraper") or "")
        huella_reparacion = hashlib.sha256(
            (clave_error + "\\n" + codigo_actual).encode("utf-8", errors="ignore")
        ).hexdigest()
        if not reservar_reparacion_guardian(
            dominio or "__GENERAL__", huella_reparacion, max_por_tienda=2
        ):
            if dominio:
                marcar_scraper_en_cuarentena(
                    dominio,
                    "Se agotó el límite de reparaciones del Guardián para esta tienda.",
                    {"clave_error": clave_error, "huella_reparacion": huella_reparacion},
                )
                _marcar_tienda_saltada(dominio)
            if os.path.exists(INCIDENTE_FILE):
                os.remove(INCIDENTE_FILE)
            registrar_log(
                f"[GUARDIÁN] Reparación bloqueada para {dominio or 'incidente general'}: "
                "misma huella ya reparada o límite de 2 reparaciones por tienda alcanzado."
            )
            continue

        try:
            plan, modelo = consultar_gemini_reparacion(ctx_err, log_fn=registrar_log)
            for sol in sorted(plan.soluciones, key=lambda s: s.prioridad):
                ok, msg_est, det = aplicar_opcion_reparacion(sol)
                if ok:
                    registrar_aprendizaje_evolutivo(
                        plataforma,
                        plan.regla_preventiva_aprendida,
                        plan.reflexion_evolutiva,
                        plan.nuevos_params_url_basura,
                    )
                    registrar_log(f"[AUTO-FIX {modelo}] {sol.titulo} -> {msg_est}")
                    if plan.es_cambio_grande:
                        tg_enviar_mensaje(f"🧬 AUTO-FIX ({modelo})\n{resumen_err}\n✅ {sol.titulo}\n{det}")
                    break
        except Exception as e_gem:
            registrar_log(f"[GUARDIÁN] Espera por Gemini ({str(e_gem)[:120]})...")
            time.sleep(20)


def main() -> None:
    if puede_abrir_ui():
        threading.Thread(target=bucle_supervisor_worker, daemon=True).start()
        iniciar_chat_ui(
            _set_callback_ui,
            registrar_log,
            obtener_ultimos_logs,
            EVENTO_REINICIAR_WORKER.set,
            EVENTO_AUTORESTART_GUARDIAN,
        )
    else:
        bucle_supervisor_worker()


if __name__ == "__main__":
    main()
