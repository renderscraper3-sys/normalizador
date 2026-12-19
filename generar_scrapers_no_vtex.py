from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import warnings
from typing import Any, Dict

from bs4 import XMLParsedAsHTMLWarning

from config import EXIT_CODE_INCIDENTE_SCRAPER, INCIDENTE_FILE, OUT_DIR
from core.memoria_evolutiva import (
    cargar_progreso, guardar_progreso, respaldar_todos_los_estados_cloud,
    registrar_error_recurrente, registrar_fallo_generacion, limpiar_fallo_generacion,
)
from core.gemini_pool import obtener_estado_integracion_gemini
from core.generation_resilience import (
    construir_feedback_generacion,
    cargar_contexto_reparacion_persistida,
    es_error_gemini_transitorio,
    es_fallo_acceso_no_reparable_en_ciclo,
)
from core.pipeline_continuation import escribir_estado_continuacion
from core.procesos import gestionar_cola_slots, quitar_www, slug_dominio
from core.supabase_sync import respaldar_scrapers_generados_cloud
from core.tiempo_cloud import debe_iniciar_cierre_limpio, resumen_tiempo
from generador.radiografia import extraer_radiografia_pagina, registrar_fallo_sensor
from generador.sintetizador import cargar_memoria_patrones, generar_codigo_scraper
from generador.triaje import (
    cargar_datos_entrada,
    cargar_reporte,
    guardar_reporte,
    normalizar_tiendas_entrada,
    obtener_pendientes_ordenadas,
)
from generador.validador import (
    MIN_PRODUCTOS_VALIDACION,
    eliminar_archivo_seguro,
    evolucionar_tras_exito,
    promover_y_lanzar_scraper,
    validar_scraper_en_vivo,
)

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

MIN_URLS_ESTIMADAS_CONVENIENCIA = 25
MAX_INTENTOS_INTERNOS = 2
PAUSA_ENTRE_TIENDAS = 1.2

_EVENTO_CIERRE_SOLICITADO = threading.Event()


def _solicitar_cierre(signum: int, frame: Any) -> None:
    """Marca un cierre solicitado por GitHub Actions sin interrumpir una escritura."""
    _EVENTO_CIERRE_SOLICITADO.set()


def _instalar_manejadores_cierre() -> None:
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _solicitar_cierre)


def _debe_cerrar_worker() -> bool:
    return _EVENTO_CIERRE_SOLICITADO.is_set() or debe_iniciar_cierre_limpio()


def _persistir_cierre_worker(
    progreso: Dict[str, Any],
    reporte: list,
    restantes: int,
    motivo: str,
) -> None:
    """Guarda cola, reporte, manifiesto y respaldos antes de abandonar el worker."""
    print(
        f"\n[CIERRE COOPERATIVO] {motivo}; quedan {max(0, restantes)} tiendas por generar.",
        flush=True,
    )
    guardar_progreso(progreso, sync_nube=True)
    _registrar_pendientes_generacion(progreso, max(0, restantes), motivo)
    guardar_reporte(reporte)
    respaldar_scrapers_generados_cloud()
    respaldar_todos_los_estados_cloud()
    print("[CIERRE COOPERATIVO] Finalizaron las operaciones de persistencia y respaldo; el supervisor verificará la salud de las integraciones.", flush=True)


def registrar_incidente_y_salir(
    dominio: str,
    archivo_scraper: str,
    url_muestra: str,
    error_detalle: str,
    radiografia: Dict[str, Any],
    logs_ejecucion: str = "",
) -> None:
    incidente = {
        "dominio": dominio,
        "archivo_scraper": archivo_scraper,
        "url_muestra": url_muestra,
        "error_detalle": error_detalle,
        "logs_ejecucion": logs_ejecucion[-1800:],
        "radiografia_compacta": {
            k: v for k, v in radiografia.items() if k != "_muestras_html_offline"
        },
    }
    with open(INCIDENTE_FILE, "w", encoding="utf-8") as f:
        json.dump(incidente, f, ensure_ascii=False, indent=2)
    sys.exit(EXIT_CODE_INCIDENTE_SCRAPER)


def _registrar_pendientes_generacion(
    progreso: Dict[str, Any],
    restantes: int,
    motivo: str,
    *,
    continuar: bool | None = None,
    retry_after_epoch: float | None = None,
) -> None:
    cola_scraping = len(progreso.get("cola_ejecucion", []))
    estado = escribir_estado_continuacion(
        pendientes=cola_scraping,
        pendientes_generacion=max(0, restantes),
        pendientes_scraping=cola_scraping,
        continuar=continuar,
        retry_after_epoch=retry_after_epoch,
        motivo=motivo,
    )
    print(
        "[AUTO-CONTINUACIÓN] "
        f"generación pendiente={estado['pendientes_generacion']} | "
        f"scraping pendiente={estado['pendientes_scraping']} | "
        f"total={estado['pendientes']}",
        flush=True,
    )


def main() -> None:
    _instalar_manejadores_cierre()
    modo_auto = "--auto" in sys.argv
    os.makedirs(OUT_DIR, exist_ok=True)

    data = cargar_datos_entrada()
    memoria = cargar_memoria_patrones()
    todas_tiendas = normalizar_tiendas_entrada(data)
    if not todas_tiendas:
        print("No se encontraron tiendas NO-VTEX en el JSON.", flush=True)
        return

    gestionar_cola_slots()
    pendientes = obtener_pendientes_ordenadas(todas_tiendas, memoria)
    progreso = cargar_progreso()
    reporte = cargar_reporte()
    if not pendientes:
        cola_scraping = len(progreso.get("cola_ejecucion", []))
        _registrar_pendientes_generacion(
            progreso, 0, "No hay nuevas tiendas elegibles",
            continuar=cola_scraping > 0,
        )
        print("Todas las tiendas NO-VTEX convenientes ya fueron procesadas.", flush=True)
        return

    if not modo_auto:
        limite_str = input(f"Hay {len(pendientes)} tiendas convenientes. ¿Cuántas procesar? [Enter = todas]: ").strip()
        if limite_str.isdigit():
            pendientes = pendientes[: int(limite_str)]

    estado_gemini = obtener_estado_integracion_gemini()
    gemini_no_disponible = bool(
        estado_gemini.get("bloqueado") or estado_gemini.get("degradado")
    )
    cola_scraping = len(progreso.get("cola_ejecucion", []))
    retry_after_epoch = float(estado_gemini.get("retry_until_epoch") or 0)
    _registrar_pendientes_generacion(
        progreso,
        len(pendientes),
        "Gemini en cooldown" if gemini_no_disponible else "Generación de scrapers en curso",
        continuar=(cola_scraping > 0 or not gemini_no_disponible),
        retry_after_epoch=retry_after_epoch,
    )
    if gemini_no_disponible:
        restante = int(estado_gemini.get("retry_after_seconds") or 0)
        print(
            "[GENERACIÓN PAUSADA][GEMINI_COOLDOWN] "
            f"Se conservan {len(pendientes)} tiendas para reintento; "
            f"no se consume ningún intento ni se envían más solicitudes. "
            f"Reintento estimado en {restante}s. "
            f"Scraping pendiente={cola_scraping}.",
            flush=True,
        )
        return

    for idx, (sc_tienda, motivo_sc, tienda) in enumerate(pendientes, 1):
        if _debe_cerrar_worker():
            restantes = len(pendientes) - idx + 1
            _persistir_cierre_worker(
                progreso, reporte, restantes,
                f"Corte preventivo durante generación ({resumen_tiempo()})",
            )
            return

        gestionar_cola_slots()
        dom = tienda["dominio"]
        fallo_previo = (progreso.get("generacion_fallida") or {}).get(quitar_www(dom), {})
        retry_after = float(fallo_previo.get("reintento_despues_epoch", 0) or 0) if isinstance(fallo_previo, dict) else 0.0
        if retry_after > time.time():
            espera = max(1, int(retry_after - time.time()))
            print(
                f"  [GENERACIÓN POSPUESTA][HTTP_COOLDOWN] {dom} | "
                f"reintento en {espera}s | no se consume Gemini ni intento de generación.",
                flush=True,
            )
            continue
        plat = str(tienda.get("plataforma", "Desconocida"))
        slug = slug_dominio(dom)
        ruta_scraper = os.path.join(OUT_DIR, f"scraper_{slug}.py")

        print("\n" + "=" * 78, flush=True)
        print(f"[{idx}/{len(pendientes)}] {dom} ({plat}) | Score: {sc_tienda} ({motivo_sc})", flush=True)
        print("=" * 78, flush=True)

        try:
            url_muestra, html_muestra, radiografia = extraer_radiografia_pagina(tienda)
        except Exception as e_rad:
            err_txt = str(e_rad)
            print(f"  [RADIografía FALLIDA] Se conserva para reintento: {err_txt[:160]}", flush=True)
            registrar_error_recurrente(
                plat, dom, f"Fallo de radiografía: {err_txt}",
                prevencion="Reintentar descarga con evidencia renovada; distinguir bloqueo temporal de estructura no disponible.",
            )
            registro_fallo = registrar_fallo_generacion(
                progreso, dom, plat, f"Radiografía fallida: {err_txt}", max_intentos=3,
            )
            guardar_progreso(progreso, sync_nube=True)
            print(
                f"  [GENERACIÓN DIFERIDA] {dom} | {registro_fallo['estado']} "
                f"| intento {registro_fallo['intentos']}/3 | {err_txt[:180]}",
                flush=True,
            )
            continue

        if _debe_cerrar_worker():
            restantes = len(pendientes) - idx + 1
            _persistir_cierre_worker(
                progreso, reporte, restantes,
                "Cierre solicitado después de completar la radiografía",
            )
            return

        sm_info = radiografia.get("sitemap_info", {})
        urls_sm = int(sm_info.get("total_urls_estimadas_sitemap", 0))
        links_int = len(radiografia.get("links_internos_muestra", []))
        n_muestras = len(tienda.get("urls_muestra") or [])
        if 0 < urls_sm < MIN_URLS_ESTIMADAS_CONVENIENCIA and links_int < 12 and n_muestras < 3:
            print(f"  [DESCARTADA TRIAJE] Catálogo chico (sitemap={urls_sm}, links={links_int})", flush=True)
            progreso["descartados_triaje"].append(dom)
            guardar_progreso(progreso, sync_nube=True)
            continue

        retest_parche = False
        gemini_pausado = False
        if os.path.exists(ruta_scraper) and os.path.exists(INCIDENTE_FILE):
            with open(INCIDENTE_FILE, "r", encoding="utf-8") as f:
                inc_prev = json.load(f)
            if inc_prev.get("dominio") == dom:
                retest_parche = True
                eliminar_archivo_seguro(INCIDENTE_FILE)

        estrategia_actual = "Parche aplicado por Guardián"
        analisis_actual = "Validado tras autorreparación"
        intentos_usados = 1
        duracion_ok = 0

        if retest_parche:
            print("  -> Re-testeando scraper parcheado por Guardián...", flush=True)
            ok, msg, muestras_db, logs_run, duracion_ok = validar_scraper_en_vivo(
                ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"),
                contexto_respuesta=radiografia,
                muestras_html_offline=radiografia.get("_muestras_html_offline")
            )
        else:
            ok, msg, muestras_db, logs_run = False, "", [], ""
            # Si este dominio falló en un workflow anterior, recuperar su último
            # candidato y diagnóstico. Si no hay código restaurado, al menos se conserva
            # el feedback persistido para no volver a empezar a ciegas.
            codigo_anterior, feedback_persistido = cargar_contexto_reparacion_persistida(
                progreso, dom, ruta_scraper
            )
            if feedback_persistido:
                print(
                    "  -> [REPARACIÓN CONTINUA] Se recuperó el diagnóstico del workflow anterior "
                    f"| código_base={'presente' if codigo_anterior else 'no disponible'}.",
                    flush=True,
                )
            for intento in range(1, MAX_INTENTOS_INTERNOS + 1):
                if _debe_cerrar_worker():
                    restantes = len(pendientes) - idx + 1
                    _persistir_cierre_worker(
                        progreso, reporte, restantes,
                        "Corte preventivo antes de una llamada Gemini",
                    )
                    return

                intentos_usados = intento
                feedback = (
                    feedback_persistido
                    if intento == 1 and feedback_persistido
                    else "" if intento == 1
                    else construir_feedback_generacion(msg, logs_run)
                )
                print(f"  -> Generando scraper (intento {intento}/{MAX_INTENTOS_INTERNOS})...", flush=True)

                try:
                    est, ana, codigo, modelo_usado = generar_codigo_scraper(
                        radiografia,
                        feedback_error=feedback,
                        motivo="correccion_validacion" if feedback else "generacion_inicial",
                        codigo_anterior=codigo_anterior,
                    )
                except ValueError as e_syn:
                    msg = f"Error de sintaxis en código generado: {e_syn}. No uses ':=' ni asignaciones encadenadas."
                    logs_run = ""
                    error_key = registrar_error_recurrente(
                        plat, dom, msg,
                        prevencion="Corregir sintaxis Python y volver a compilar antes de ejecutar.",
                    )
                    registrar_fallo_sensor(plat, error_key, msg)
                    print(f"     [FALLÓ {intento}/{MAX_INTENTOS_INTERNOS}] [{error_key}] {msg}", flush=True)
                    continue
                except RuntimeError as e_api:
                    msg = f"Fallo temporal de API Gemini: {e_api}"
                    logs_run = ""
                    if es_error_gemini_transitorio(e_api):
                        gemini_pausado = True
                        print(
                            "     [GENERACIÓN PAUSADA][GEMINI_TRANSITORIO] "
                            f"No se contabiliza intento para {dom}: {str(e_api)[:180]}",
                            flush=True,
                        )
                        break
                    print(f"     [ESPERA API {intento}/{MAX_INTENTOS_INTERNOS}] {str(e_api)[:140]}", flush=True)
                    time.sleep(8)
                    continue

                # Si llegó SIGTERM durante la petición, no sobrescribir un scraper
                # existente con un candidato todavía no validado.
                if _debe_cerrar_worker():
                    restantes = len(pendientes) - idx + 1
                    _persistir_cierre_worker(
                        progreso, reporte, restantes,
                        "Cierre solicitado después de recibir la respuesta Gemini",
                    )
                    return

                estrategia_actual = f"{est} [{modelo_usado}]"
                analisis_actual = ana
                codigo_anterior = codigo
                with open(ruta_scraper, "w", encoding="utf-8") as f:
                    f.write(codigo)

                print(f"  -> Validando >= {MIN_PRODUCTOS_VALIDACION} productos + paginación...", flush=True)
                ok, msg, muestras_db, logs_run, duracion_ok = validar_scraper_en_vivo(
                    ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"),
                    contexto_respuesta=radiografia,
                    muestras_html_offline=radiografia.get("_muestras_html_offline")
                )
                if ok:
                    print(f"     [VALIDADO] {msg}", flush=True)
                    break
                error_key = registrar_error_recurrente(
                    plat, dom, msg,
                    prevencion=f"Aplicar corrección guiada por radiografía y memoria; volver a validar EAN {radiografia.get('ean_esperado_muestra_1')}.",
                )
                registrar_fallo_sensor(plat, error_key, msg)
                print(f"     [FALLÓ {intento}/{MAX_INTENTOS_INTERNOS}] [{error_key}] {msg}", flush=True)
                if intento < MAX_INTENTOS_INTERNOS and es_fallo_acceso_no_reparable_en_ciclo(msg):
                    print(
                        "     [REPARACIÓN OMITIDA] La evidencia confirma acceso HTTP restringido/rutas no disponibles; "
                        "otra llamada Gemini no puede reparar el acceso. Se difiere para nueva evidencia.",
                        flush=True,
                    )
                    break

        if gemini_pausado or (not ok and es_error_gemini_transitorio(msg)):
            # La cuota/cooldown de Gemini no es un fallo de esta tienda. Pausar el lote
            # completo, conservar el backlog y no consumir intentos ni enviar cada dominio
            # a cuarentena por una indisponibilidad global del proveedor.
            dominios_entrada = {
                quitar_www(str(item.get("dominio") or ""))
                for item in todas_tiendas
                if item.get("dominio")
            }
            dominios_restantes = {
                quitar_www(str(item[2].get("dominio") or ""))
                for item in pendientes[idx - 1:]
                if item[2].get("dominio")
            }
            dominios_fallidos = {
                quitar_www(str(dominio))
                for dominio in (progreso.get("generacion_fallida") or {})
            }
            pendientes_generacion = len(
                (dominios_restantes | dominios_fallidos) & dominios_entrada
            )
            estado_gemini = obtener_estado_integracion_gemini()
            cola_scraping = len(progreso.get("cola_ejecucion", []))
            _registrar_pendientes_generacion(
                progreso,
                pendientes_generacion,
                "Generación pausada por cuota/disponibilidad temporal de Gemini",
                continuar=cola_scraping > 0,
                retry_after_epoch=float(estado_gemini.get("retry_until_epoch") or 0),
            )
            guardar_progreso(progreso, sync_nube=True)
            guardar_reporte(reporte)
            respaldar_scrapers_generados_cloud()
            respaldar_todos_los_estados_cloud()
            print(
                "[GENERACIÓN PAUSADA][GEMINI_TRANSITORIO] "
                f"pendientes_generacion={pendientes_generacion} | "
                f"pendientes_scraping={cola_scraping} | "
                f"retry_after_seconds={estado_gemini.get('retry_after_seconds', 0)} | "
                f"continuar={cola_scraping > 0}",
                flush=True,
            )
            return

        if not ok:
            # No bloquear las otras tiendas por un único scraper fallido. El error queda
            # persistido y se reintenta en un workflow posterior con memoria actualizada.
            error_key = registrar_error_recurrente(
                plat, dom, msg,
                prevencion=f"Usar evidencia de múltiples fichas y huella de infraestructura; no repetir selectores sin prueba. EAN={radiografia.get('ean_esperado_muestra_1')}.",
            )
            registrar_fallo_sensor(plat, error_key, msg)
            registro_fallo = registrar_fallo_generacion(
                progreso, dom, plat, msg,
                huella_infraestructura=radiografia.get("huella_infraestructura"),
                max_intentos=3,
            )
            guardar_progreso(progreso, sync_nube=True)
            print(
                f"  [GENERACIÓN DIFERIDA] {dom} | {registro_fallo['estado']} "
                f"| intento {registro_fallo['intentos']}/3 | {error_key} | {msg[:260]}",
                flush=True,
            )
            reporte.append({
                "dominio": dom, "plataforma": plat, "estado": registro_fallo["estado"],
                "intentos": registro_fallo["intentos"], "error": msg[:900],
                "huella_infraestructura": (radiografia.get("huella_infraestructura") or {}).get("id", ""),
            })
            guardar_reporte(reporte)
            continue

        limpiar_fallo_generacion(progreso, dom)
        evolucionar_tras_exito(
            dom, plat, estrategia_actual, ruta_scraper, duracion_ok,
            intentos_usados, retest_parche, radiografia=radiografia,
        )
        info_ejec = promover_y_lanzar_scraper(dom, slug)
        respaldar_scrapers_generados_cloud()
        print(f"  -> [EJECUCIÓN] {info_ejec}", flush=True)

        dom_limpio = quitar_www(dom)
        validados = progreso.setdefault("scrapers_validados", [])
        if dom_limpio not in {quitar_www(d) for d in validados}:
            validados.append(dom_limpio)
        if dom_limpio not in progreso.get("cola_ejecucion", []):
            progreso.setdefault("cola_ejecucion", []).append(dom_limpio)
        guardar_progreso(progreso, sync_nube=True)

        reporte.append(
            {
                "dominio": dom,
                "plataforma": plat,
                "score_conveniencia": sc_tienda,
                "archivo_scraper": ruta_scraper,
                "estrategia": estrategia_actual,
                "analisis": analisis_actual,
                "productos_prueba": len(muestras_db),
                "ejecucion": info_ejec,
            }
        )
        guardar_reporte(reporte)

        if idx < len(pendientes):
            time.sleep(PAUSA_ENTRE_TIENDAS)

    fallos_pendientes = len(progreso.get("generacion_fallida", {}) or {})
    if fallos_pendientes:
        _registrar_pendientes_generacion(
            progreso, fallos_pendientes,
            "Tiendas con generación diferida; continuar en próximo workflow",
        )
    print(
        "\nTodas las tiendas convenientes fueron procesadas. "
        f"Fallos diferidos={fallos_pendientes}; no bloquearon el lote.",
        flush=True,
    )


if __name__ == "__main__":
    main()