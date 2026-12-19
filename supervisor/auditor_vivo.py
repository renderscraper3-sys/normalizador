from __future__ import annotations
from core.procesos import quitar_www
import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional
def _quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d
from config import (
    CICLOS_ESTANCAMIENTO_RESCATE,
    CICLOS_META_EVOLUCION_SISTEMA,
    ESTADO_AUDITORIA_FILE,
    INTERVALO_AUDITORIA_VIVA_SEG,
    LIVE_LOG_FILE,
    OUT_DIR,
    REPORTE_FILE,
    UMBRAL_INACTIVIDAD_CERO_GUARDADAS_SEG,
    UMBRAL_VISITADAS_CERO_GUARDADAS,
)
from core.procesos import cierre_en_curso, gestionar_cola_slots, quitar_www, slug_dominio
from core.supabase_sync import sincronizar_todas_las_dbs
from core.memoria_evolutiva import (
    registrar_error_recurrente,
    marcar_scraper_en_cuarentena,
    obtener_estado_reparacion_scraper,
    registrar_resultado_reparacion_scraper,
)
from core.metricas_corrida import reservar_reparacion_guardian
from core.scraper_telemetria import (
    ultimo_estado_por_dominio,
    evaluar_rendimiento_intento,
    cargar_evidencias_html,
    cargar_evidencias_sitemap,
    reconciliar_anomalia_con_delta_sqlite,
)
from generador.radiografia import registrar_fallo_sensor
from core.telegram_notifier import tg_enviar_mensaje
from core.tiempo_cloud import debe_iniciar_cierre_limpio
from supervisor.reparador import (
    aplicar_opcion_reparacion,
    consultar_gemini_reparacion,
    ejecutar_plan_multi_archivo,
    relanzar_scraper_en_vivo,
    smoke_test_aprobado,
)


def _leer_cola_archivo(ruta: str, max_chars: int = 3500) -> str:
    if not os.path.exists(ruta):
        return ""
    try:
        with open(ruta, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        return txt[-max_chars:]
    except Exception:
        return ""


def _snapshot_modulos_core() -> Dict[str, str]:
    """Entrega a Gemini los módulos centrales para que pueda parcharlos con precisión literal."""
    archivos = (
        "config.py",
        "generar_scrapers_no_vtex.py",
        "generador/validador.py",
        "generador/sintetizador.py",
    )
    snap: Dict[str, str] = {}
    for ruta in archivos:
        if os.path.exists(ruta):
            try:
                with open(ruta, "r", encoding="utf-8") as f:
                    snap[ruta] = f.read()[:11000]
            except Exception:
                pass
    return snap


def obtener_muestras_dominio(dominio: str) -> List[Dict[str, Any]]:
    dom_obj = quitar_www(dominio)
    for archivo in ("urls_con_ean_verificado.json", REPORTE_FILE):
        if not os.path.exists(archivo):
            continue
        try:
            with open(archivo, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for t in data.get("tiendas_agrupadas", []):
                    if quitar_www(t.get("dominio", "")) == dom_obj:
                        return (t.get("urls_muestra") or [])[:4]
        except Exception:
            continue
    return []


def inspeccionar_db_solo_lectura(db_path: str) -> Dict[str, Any]:
    if not os.path.exists(db_path):
        return {"existe": False, "total": 0, "visitadas": 0, "segundos_sin_escribir": -1}
    try:
        seg_inactivo = int(time.time() - os.path.getmtime(db_path))
        uri = f"file:{os.path.abspath(db_path)}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        cur = conn.cursor()
        total = int(cur.execute("SELECT COUNT(*) FROM productos").fetchone()[0])
        genericas = int(
            cur.execute(
                "SELECT COUNT(*) FROM productos WHERE LOWER(TRIM(marca)) IN ('generica', 'genérica', 'sin marca', 'n/a', '')"
            ).fetchone()[0]
        )
        visitadas = 0
        try:
            visitadas = int(cur.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0])
        except sqlite3.Error:
            pass
        conn.close()
        return {
            "existe": True,
            "total": total,
            "visitadas": visitadas,
            "segundos_sin_escribir": seg_inactivo,
            "marcas_genericas": genericas,
        }
    except Exception as e:
        return {"existe": True, "total": -1, "visitadas": -1, "error": str(e)}


def diagnosticar_terminales(
    activos: Dict[str, int],
    estado_previo: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Cruza procesos vivos, deltas SQLite y telemetría del intento actual."""
    reporte: List[Dict[str, Any]] = []
    estados_telemetria = ultimo_estado_por_dominio()
    dominios = set(activos.keys()) | set(estados_telemetria.keys())
    if estado_previo:
        for dom, reg in estado_previo.items():
            if reg.get("activo") and dom not in dominios:
                dominios.add(quitar_www(dom))

    for dom in sorted(dominios):
        pid = activos.get(dom, 0)
        db_path = os.path.join(OUT_DIR, f"datos_{slug_dominio(dom)}.db")
        stats = inspeccionar_db_solo_lectura(db_path)
        total = int(stats.get("total", 0))
        visitadas = int(stats.get("visitadas", 0))
        genericas = int(stats.get("marcas_genericas", 0))
        inactivo = int(stats.get("segundos_sin_escribir", -1))

        telemetria = estados_telemetria.get(quitar_www(dom), {})
        rendimiento = evaluar_rendimiento_intento(telemetria) if telemetria else {}
        db_inicio = telemetria.get("db_inicio") or {}
        progreso_scraper = telemetria.get("progreso_scraper") or {}
        total_inicio = db_inicio.get("productos")
        visitadas_inicio = db_inicio.get("urls_visitadas")
        productos_delta = (
            max(0, total - total_inicio)
            if isinstance(total_inicio, int) and total >= 0 else rendimiento.get("productos_delta")
        )
        urls_delta = (
            max(0, visitadas - visitadas_inicio)
            if isinstance(visitadas_inicio, int) and visitadas >= 0 else rendimiento.get("urls_delta")
        )
        guardadas_log = progreso_scraper.get("guardadas")
        http = telemetria.get("http") or {}
        requests_http = int(http.get("requests") or 0)

        anomalia = ""
        estado_ejecucion = str(telemetria.get("status") or "")
        sin_guardadas = (
            (productos_delta == 0 and guardadas_log in (None, 0))
            or (productos_delta is None and guardadas_log == 0)
        )

        if telemetria:
            if estado_ejecucion == "failed":
                anomalia = (
                    f"SCRAPER_EXIT_ERROR (exit={telemetria.get('exit_code')}; "
                    f"error={str(telemetria.get('error') or '')[:180]})"
                )
            elif estado_ejecucion == "running" and pid == 0:
                anomalia = "SCRAPER_PROCESO_INTERRUMPIDO_SIN_RESUMEN"
            elif estado_ejecucion == "running" and urls_delta is not None:
                if urls_delta >= 50 and sin_guardadas:
                    anomalia = f"CERO_GUARDADAS_EN_CORRIDA ({urls_delta} URLs nuevas; 0 productos)"
                elif urls_delta >= 120 and productos_delta is not None and productos_delta < 3 and guardadas_log in (None, 0):
                    anomalia = f"RENDIMIENTO_MUY_BAJO ({urls_delta} URLs; {productos_delta} filas nuevas)"
            elif estado_ejecucion == "completed":
                anomalia_eval = reconciliar_anomalia_con_delta_sqlite(
                    str(rendimiento.get("anomalia") or ""), productos_delta
                )
                if anomalia_eval:
                    anomalia = (
                        f"{anomalia_eval} (URLs nuevas={urls_delta}; filas nuevas={productos_delta}; "
                        f"guardadas_log={guardadas_log}; HTTP={requests_http})"
                    )
                elif requests_http == 0:
                    anomalia = "SCRAPER_SIN_PETICIONES_HTTP"
        else:
            # Compatibilidad con scrapers de ejecuciones anteriores que aún no tienen runner.
            previo = (estado_previo or {}).get(dom, {})
            if pid == 0 and previo.get("activo") and total < 15:
                anomalia = f"CAIDO_PREMATURO ({total} guardadas históricas)"
            elif pid > 0 and total == 0 and visitadas >= UMBRAL_VISITADAS_CERO_GUARDADAS:
                anomalia = f"CERO_GUARDADAS_TRAS_CRAWL ({visitadas} visitadas históricas)"
            elif pid > 0 and total >= 25 and genericas > (total * 0.85):
                anomalia = f"MARCAS_GENERICAS ({genericas}/{total})"
            elif pid > 0 and total > 0 and inactivo > 360:
                anomalia = f"CONGELADO_SQLITE ({inactivo}s)"

        if pid > 0 or anomalia or telemetria:
            reporte.append({
                "dominio": dom,
                "pid": pid,
                "estado": "ANOMALIA" if anomalia else ("ACTIVO" if pid > 0 else "FINALIZADO"),
                "anomalia": anomalia,
                "guardadas": total,
                "visitadas": visitadas,
                "productos_delta": productos_delta,
                "urls_delta": urls_delta,
                "segundos_sin_escribir": inactivo,
                "attempt_id": str(telemetria.get("attempt_id") or ""),
                "telemetria": telemetria,
            })
    return reporte


def _rescatar_scraper(
    dominio: str,
    motivo: str,
    stats: Dict[str, Any],
    limpiar_genericas: bool,
    log_fn: Callable[[str], None],
    ui_fn: Callable[[str, str], None],
    telemetria: Optional[Dict[str, Any]] = None,
) -> bool:
    """Pide reparación con logs/HTML reales y solo relanza si el parche supera el smoke-test."""
    if cierre_en_curso():
        log_fn(f"[AUDITOR] Rescate omitido por cierre de corrida: {dominio}")
        return False

    slug = slug_dominio(dominio)
    ruta_sc = os.path.join(OUT_DIR, f"scraper_{slug}.py")
    if not os.path.exists(ruta_sc):
        log_fn(f"[AUDITOR] No se puede reparar {dominio}: falta {ruta_sc}.")
        return False

    with open(ruta_sc, "r", encoding="utf-8") as f:
        codigo_actual = f.read()

    log_scraper = _leer_cola_archivo(
        os.path.join(OUT_DIR, f"log_{slug}.txt"),
        max_chars=10000,
    )
    evidencias_html = cargar_evidencias_html(
        dominio,
        max_archivos=4,
        max_chars=11000,
        solo_candidatas_producto=True,
    )
    evidencias_sitemap = cargar_evidencias_sitemap(
        dominio,
        max_archivos=2,
        max_chars=18000,
    )
    solo_productos = [
        e for e in evidencias_html
        if e.get("product_candidate") and e.get("html")
    ]
    # Sin HTML de ficha ni sitemap cacheado no hay evidencia para reparar.
    # Un sitemap sí permite una reparación acotada de descubrimiento, validada
    # offline contra el XML guardado y sin reabrir todo el historial de URLs.
    if not solo_productos and not evidencias_sitemap:
        log_fn(
            f"[REPARACION BLOQUEADA SIN EVIDENCIA] {dominio}: "
            f"HTML de ficha={len(solo_productos)}; sitemaps XML={len(evidencias_sitemap)}. "
            "No se modifica ni relanza el scraper. Revisar acceso y capturar una ficha "
            "o un sitemap real antes de reparar."
        )
        return False

    error_key = registrar_error_recurrente(
        "GENERAL",
        dominio,
        motivo,
        prevencion=(
            "Analizar HTML capturado y errores HTTP. Probar el extractor contra páginas guardadas; "
            "no relanzar solo porque el archivo compile."
        ),
    )
    registrar_fallo_sensor("GENERAL", error_key, motivo)

    telemetria_compacta = {}
    if telemetria:
        telemetria_compacta = {
            k: telemetria.get(k)
            for k in (
                "status", "exit_code", "error", "started_at", "finished_at",
                "attempt_id", "db_inicio", "db_fin", "productos_delta",
                "urls_delta", "http", "progreso_scraper", "snapshots",
            )
        }

    contexto = {
        "tipo": "RESCATE_SCRAPER_EN_VIVO",
        "plataforma": "GENERAL",
        "error_key": error_key,
        "dominio": dominio,
        "archivo_scraper": ruta_sc,
        "detalle_error": motivo,
        "stats_db": stats,
        "telemetria_runtime": telemetria_compacta,
        "log_scraper_completo_relevante": log_scraper,
        "muestras": obtener_muestras_dominio(dominio),
        "evidencia_html_real": evidencias_html,
        "evidencia_sitemap_real": evidencias_sitemap,
        "codigo_scraper": codigo_actual[:18000],
    }
    huella = hashlib.sha256(
        (
            error_key
            + "\n"
            + codigo_actual
            + "\n"
            + json.dumps(telemetria_compacta, ensure_ascii=False, sort_keys=True)
        ).encode("utf-8", errors="ignore")
    ).hexdigest()

    if not reservar_reparacion_guardian(dominio, huella, max_por_tienda=2):
        log_fn(
            f"[AUDITOR] Reparación omitida para {dominio}: límite por tienda/huella alcanzado "
            "o ya se intentó exactamente la misma reparación."
        )
        return False

    try:
        plan, modelo = consultar_gemini_reparacion(contexto, log_fn=log_fn)
        log_fn(
            f"[GEMINI DIAGNÓSTICO] {dominio} | modelo={modelo} | "
            f"causa={str(plan.causa_raiz)[:300]} | "
            f"HTML capturado={len(evidencias_html)} | fichas candidatas={len(solo_productos)} | "
            f"sitemaps XML={len(evidencias_sitemap)}"
        )
        if cierre_en_curso():
            log_fn(f"[AUDITOR] Reparación omitida por cierre de corrida: {dominio}")
            return False
        if not plan.requiere_aplicar_codigo or not plan.soluciones:
            log_fn(
                f"[GEMINI SIN PARCHE] {dominio}: {plan.respuesta_directa[:300]} "
                f"| causa={plan.causa_raiz[:240]}"
            )
            return False

        from supervisor.reparador import (
            aplicar_opcion_reparacion,
            probar_extractor_con_evidencia,
            probar_descubrimiento_sitemap_con_evidencia,
            relanzar_scraper_en_vivo,
        )

        rechazos = []
        for solucion in sorted(plan.soluciones, key=lambda item: item.prioridad):
            if cierre_en_curso():
                return False
            with open(ruta_sc, "r", encoding="utf-8") as f:
                codigo_anterior = f.read()

            ok, mensaje, detalle = aplicar_opcion_reparacion(solucion)
            if not ok:
                rechazos.append(f"{solucion.titulo}: {mensaje}")
                log_fn(f"[GEMINI PARCHE RECHAZADO] {dominio} | {solucion.titulo}: {mensaje}")
                continue

            if solo_productos:
                smoke = probar_extractor_con_evidencia(
                    ruta_sc,
                    dominio,
                    evidencias_html,
                )
                smoke_ok = smoke_test_aprobado(smoke)
                smoke_tipo = "extractor"
            else:
                smoke = probar_descubrimiento_sitemap_con_evidencia(
                    ruta_sc,
                    dominio,
                    evidencias_sitemap,
                )
                smoke_ok = bool(
                    smoke.get("evaluado") is True
                    and smoke.get("ok") is True
                    and int(smoke.get("urls_descubiertas") or 0) > 0
                )
                smoke_tipo = "sitemap"
            if not smoke_ok:
                with open(ruta_sc, "w", encoding="utf-8") as f:
                    f.write(codigo_anterior)
                estado_smoke = "NO EVALUABLE" if not smoke.get("evaluado") else "FALLIDO"
                rechazos.append(
                    f"{solucion.titulo}: smoke-test {estado_smoke.lower()} "
                    f"({smoke.get('motivo', '')})"
                )
                log_fn(
                    f"[GEMINI ROLLBACK] {dominio} | {solucion.titulo} | "
                    f"smoke-test={estado_smoke} | "
                    f"productos válidos={smoke.get('productos_validos', 0)} | "
                    f"URLs sitemap={smoke.get('urls_descubiertas', 0)} | "
                    f"{smoke.get('motivo', '')}. Se restaura el scraper anterior; "
                    "no se relanza ni se reabre el historial de URLs."
                )
                continue

            log_fn(
                f"[GEMINI SMOKE TEST OK] {dominio}: "
                f"{smoke.get('productos_validos', 0)} productos válidos "
                f"en {smoke.get('muestras', 0)} HTML capturados."
            )

            cons, lanzado = relanzar_scraper_en_vivo(
                dominio,
                limpiar_genericas=limpiar_genericas,
                reiniciar_historial=bool(solo_productos),
            )
            resumen = (
                f"🧬 Auto-fix ({modelo}) en {dominio}: {solucion.titulo} | "
                f"{'reiniciado' if lanzado else 'encolado'}; "
                f"smoke-test=OK ({smoke.get('productos_validos', 0)} productos válidos; "
                f"{smoke.get('urls_descubiertas', 0)} URLs sitemap); "
                + (
                    f"se conservaron {cons} registros previos y se reabrió el historial de URLs."
                    if solo_productos else
                    f"se conservaron {cons} registros previos y el historial de URLs."
                )
            )
            log_fn(resumen)
            ui_fn("Gemini (Auto-Fix)", resumen)
            tg_enviar_mensaje(f"{resumen}\n{detalle}")
            return True

        log_fn(
            f"[GEMINI SIN PARCHE APLICABLE] {dominio}: "
            + " | ".join(rechazos[:4])
        )
        return False
    except Exception as exc:
        log_fn(
            f"[AUDITOR] Error reparando {dominio}: "
            f"{type(exc).__name__}: {str(exc)[:260]}"
        )
        return False


def ejecutar_bucle_auditor(
    log_fn: Callable[[str], None],
    ui_fn: Callable[[str, str], None],
    on_restart_worker: Callable[[], None],
    on_restart_guardian: Callable[[], None],
) -> None:
    estado_previo: Dict[str, Dict[str, Any]] = {}
    if os.path.exists(ESTADO_AUDITORIA_FILE):
        try:
            with open(ESTADO_AUDITORIA_FILE, "r", encoding="utf-8") as f:
                estado_previo = json.load(f)
        except Exception:
            pass

    ciclo = 0
    while not cierre_en_curso() and not debe_iniciar_cierre_limpio():
        try:
            if cierre_en_curso():
                break
            ciclo += 1
            activos = gestionar_cola_slots()
            diagnostico = diagnosticar_terminales(activos, estado_previo)

            # No permitir que una sincronización concurrente libere slots durante el cierre.
            if cierre_en_curso():
                break
            subidas_ciclo = sincronizar_todas_las_dbs(permitir_rotacion=not cierre_en_curso())
            if subidas_ciclo > 0:
                log_fn(f"[SUPABASE DELTA] +{subidas_ciclo} productos nuevos sincronizados.")

            # Diagnóstico autónomo sobre el log en vivo (misma lógica que este chat, sin frenar scrapers)
            if not cierre_en_curso() and ciclo % CICLOS_META_EVOLUCION_SISTEMA == 0:
                log_vivo = _leer_cola_archivo(LIVE_LOG_FILE, max_chars=4500)
                señales_fallo = (
                    log_vivo.count("[ESCALANDO AL GUARDIÁN]")
                    + log_vivo.count("[FALLÓ")
                    + log_vivo.count("Tienda saltada")
                    + log_vivo.count("Traceback")
                )
                anomalias = [d for d in diagnostico if d["estado"] == "ANOMALIA"]

                if señales_fallo >= 4 or len(anomalias) >= 2:
                    ctx_meta = {
                        "tipo": "DIAGNOSTICO_LOG_AUTONOMO",
                        "detalle_error": f"Log con {señales_fallo} eventos de fallo/escalamiento y {len(anomalias)} anomalías vivas",
                        "anomalias": anomalias,
                        "log_en_vivo": log_vivo,
                        "modulos_core": _snapshot_modulos_core(),
                    }
                    huella_meta = hashlib.sha256(
                        log_vivo.encode("utf-8", errors="ignore")
                    ).hexdigest()
                    try:
                        if not reservar_reparacion_guardian(
                            "__SISTEMA__", huella_meta, max_por_tienda=1
                        ):
                            log_fn("[AUDITOR META] Auto-evolución global omitida: ya se alcanzó el límite de una propuesta por corrida.")
                            continue
                        plan, modelo = consultar_gemini_reparacion(ctx_meta, log_fn=log_fn)
                        if plan.requiere_aplicar_codigo and plan.soluciones:
                            # Forzar recarga limpia del worker sin tocar los scrapers activos en background
                            plan.reiniciar_worker = True
                            ap, rt = ejecutar_plan_multi_archivo(plan, on_restart_worker, on_restart_guardian)
                            if ap:
                                msg = (
                                    f"🧬 Auto-Evolución desde Log ({modelo}): {plan.causa_raiz}\n"
                                    + "\n".join(ap)
                                    + (f"\n⚙️ {', '.join(rt)}" if rt else "")
                                )
                                log_fn(msg)
                                ui_fn("Gemini (Auto-Evolución)", msg)
                                tg_enviar_mensaje(msg)
                    except Exception as e_meta:
                        log_fn(f"[AUDITOR META] {str(e_meta)[:140]}")

            for item in diagnostico:
                if cierre_en_curso():
                    break
                dom = item["dominio"]
                pid = int(item["pid"])
                total = int(item["guardadas"])
                vis = int(item["visitadas"])
                anomalia = str(item.get("anomalia") or "")
                telemetria = item.get("telemetria") or {}
                attempt_id = str(item.get("attempt_id") or "")
                if not attempt_id:
                    attempt_id = f"legacy-{pid}-{vis}-{total}-{anomalia[:40]}"

                reg = estado_previo.setdefault(
                    dom,
                    {
                        "activo": True,
                        "ultimo_total": total,
                        "sin_avance": 0,
                        "rescates": 0,
                        "fallos_reparacion": 0,
                        "ultimo_attempt_rescatado": "",
                    },
                )
                reg["activo"] = pid > 0
                delta = total - int(reg.get("ultimo_total", total))
                reg["ultimo_total"] = total

                productos_delta = item.get("productos_delta")
                urls_delta = item.get("urls_delta")
                guardadas_log = (telemetria.get("progreso_scraper") or {}).get("guardadas")
                hubo_extraccion = (
                    (isinstance(productos_delta, int) and productos_delta > 0)
                    or (isinstance(guardadas_log, int) and guardadas_log > 0)
                )
                if hubo_extraccion:
                    reg["sin_avance"] = 0
                    # Un intento nuevo que sí extrae productos demuestra recuperación.
                    reg["fallos_reparacion"] = 0
                else:
                    sano_chico = total >= 20 and (total / max(1, vis)) >= 0.60
                    reg["sin_avance"] = (
                        0 if (delta > 1 or sano_chico)
                        else int(reg.get("sin_avance", 0)) + 1
                    )

                estado_reparacion = obtener_estado_reparacion_scraper(dom)
                pendiente_verificacion = bool(estado_reparacion.get("pendiente_verificacion"))
                attempt_parche = str(estado_reparacion.get("attempt_id_parche") or "")
                if pendiente_verificacion and attempt_id and attempt_id != attempt_parche:
                    if hubo_extraccion:
                        estado_reparacion = registrar_resultado_reparacion_scraper(
                            dom,
                            "MEJORO",
                            attempt_id=attempt_id,
                            detalle=(
                                f"El intento posterior al parche guardó productos: "
                                f"productos_delta={productos_delta}; guardadas_log={guardadas_log}."
                            ),
                        )
                        log_fn(
                            f"[REPARACIÓN VERIFICADA] {dom}: el parser corregido produjo "
                            f"{productos_delta if productos_delta is not None else guardadas_log} productos."
                        )
                    elif anomalia:
                        estado_reparacion = registrar_resultado_reparacion_scraper(
                            dom,
                            "SIN_MEJORA",
                            attempt_id=attempt_id,
                            detalle=f"El intento posterior al parche sigue sin extraer: {anomalia}",
                        )
                        if estado_reparacion.get("cuarentena_recomendada"):
                            if pid > 0:
                                from core.procesos import detener_scraper_dominio
                                detener_scraper_dominio(dom)
                            marcar_scraper_en_cuarentena(
                                dom,
                                "Dos reparaciones consecutivas no mejoraron la extracción real.",
                                detalles={
                                    "fallos_consecutivos": estado_reparacion.get("fallos_consecutivos"),
                                    "ultimo_attempt_id": attempt_id,
                                    "productos_delta": productos_delta,
                                    "urls_delta": urls_delta,
                                    "motivo": anomalia,
                                },
                            )
                            reg["activo"] = False
                            continue

                motivo_rescate = anomalia
                if not motivo_rescate and reg["sin_avance"] >= CICLOS_ESTANCAMIENTO_RESCATE and pid > 0:
                    motivo_rescate = (
                        f"ESTANCAMIENTO_SIN_PRODUCTOS: +{delta} filas en "
                        f"{CICLOS_ESTANCAMIENTO_RESCATE} ciclos de auditoría"
                    )

                if not motivo_rescate:
                    continue

                if int(reg.get("rescates", 0)) >= 2:
                    if pid > 0:
                        from core.procesos import detener_scraper_dominio
                        detener_scraper_dominio(dom)
                    registro_cuarentena = marcar_scraper_en_cuarentena(
                        dom,
                        motivo_rescate,
                        detalles={
                            "rescates": int(reg.get("rescates", 0)),
                            "fallos_reparacion": int(reg.get("fallos_reparacion", 0)),
                            "ultimo_attempt_id": attempt_id,
                            "productos_delta": productos_delta,
                            "urls_delta": urls_delta,
                            "guardadas_log": guardadas_log,
                        },
                    )
                    reg["activo"] = False
                    reg["cuarentena"] = registro_cuarentena
                    continue

                if reg.get("ultimo_attempt_rescatado") == attempt_id:
                    continue

                reg["ultimo_attempt_rescatado"] = attempt_id
                reg["rescates"] = int(reg.get("rescates", 0)) + 1
                reg["sin_avance"] = 0
                db_p = os.path.join(OUT_DIR, f"datos_{slug_dominio(dom)}.db")
                stats = inspeccionar_db_solo_lectura(db_p)

                log_fn(
                    f"[AUDITOR ANOMALÍA] {dom} | {motivo_rescate} | "
                    f"productos_delta={productos_delta} | urls_delta={urls_delta} | "
                    f"guardadas_log={guardadas_log} | rescate={reg['rescates']}/2"
                )
                reparado = _rescatar_scraper(
                    dom,
                    motivo_rescate,
                    stats,
                    "MARCAS_GENERICAS" in motivo_rescate,
                    log_fn,
                    ui_fn,
                    telemetria=telemetria,
                )
                if reparado:
                    resultado_reparacion = registrar_resultado_reparacion_scraper(
                        dom,
                        "PARCHE_APLICADO",
                        attempt_id=attempt_id,
                        detalle=f"Parche de Gemini aplicado; HTML capturado: {len(cargar_evidencias_html(dom))} muestras.",
                    )
                    reg["fallos_reparacion"] = int(resultado_reparacion.get("fallos_consecutivos", 0))
                else:
                    resultado_reparacion = registrar_resultado_reparacion_scraper(
                        dom,
                        "SIN_PARCHE",
                        attempt_id=attempt_id,
                        detalle="Gemini no consiguió aplicar un parche válido o el smoke-test offline lo rechazó.",
                    )
                    reg["fallos_reparacion"] = int(resultado_reparacion.get("fallos_consecutivos", 0))
                    log_fn(
                        f"[AUDITOR REPARACIÓN SIN RESULTADO] {dom} | "
                        f"fallos consecutivos={reg['fallos_reparacion']} | "
                        "Gemini no consiguió aplicar un parche comprobable."
                    )
                    if resultado_reparacion.get("cuarentena_recomendada"):
                        if pid > 0:
                            from core.procesos import detener_scraper_dominio
                            detener_scraper_dominio(dom)
                        registro_cuarentena = marcar_scraper_en_cuarentena(
                            dom,
                            "Dos intentos consecutivos de reparación sin parche aplicable o sin prueba offline válida.",
                            detalles={
                                "rescates": int(reg.get("rescates", 0)),
                                "fallos_reparacion": int(reg.get("fallos_reparacion", 0)),
                                "ultimo_attempt_id": attempt_id,
                                "productos_delta": productos_delta,
                                "urls_delta": urls_delta,
                            },
                        )
                        reg["activo"] = False
                        reg["cuarentena"] = registro_cuarentena

            with open(ESTADO_AUDITORIA_FILE, "w", encoding="utf-8") as f:
                json.dump(estado_previo, f, ensure_ascii=False, indent=2)

        except Exception as e:
            import traceback
            tb = [l.strip() for l in traceback.format_exc().splitlines() if "File " in l]
            origen = tb[-1] if tb else "desconocido"
            log_fn(f"[Aviso Auditor] {e} | {origen}")

        time.sleep(INTERVALO_AUDITORIA_VIVA_SEG)
