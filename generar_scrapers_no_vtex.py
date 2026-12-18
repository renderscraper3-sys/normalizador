from __future__ import annotations

import json
import os
import sys
import time
import warnings
from typing import Any, Dict

from bs4 import XMLParsedAsHTMLWarning

from config import EXIT_CODE_INCIDENTE_SCRAPER, INCIDENTE_FILE, OUT_DIR
from core.memoria_evolutiva import (
    cargar_progreso, guardar_progreso, respaldar_todos_los_estados_cloud,
    registrar_error_recurrente, registrar_fallo_generacion, limpiar_fallo_generacion,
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
        "radiografia_compacta": radiografia,
    }
    with open(INCIDENTE_FILE, "w", encoding="utf-8") as f:
        json.dump(incidente, f, ensure_ascii=False, indent=2)
    sys.exit(EXIT_CODE_INCIDENTE_SCRAPER)


def _registrar_pendientes_generacion(progreso: Dict[str, Any], restantes: int, motivo: str) -> None:
    cola_scraping = len(progreso.get("cola_ejecucion", []))
    estado = escribir_estado_continuacion(
        pendientes=cola_scraping,
        pendientes_generacion=max(0, restantes),
        pendientes_scraping=cola_scraping,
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
    if not pendientes:
        print("Todas las tiendas NO-VTEX convenientes ya fueron procesadas.", flush=True)
        return

    if not modo_auto:
        limite_str = input(f"Hay {len(pendientes)} tiendas convenientes. ¿Cuántas procesar? [Enter = todas]: ").strip()
        if limite_str.isdigit():
            pendientes = pendientes[: int(limite_str)]

    progreso = cargar_progreso()
    reporte = cargar_reporte()

    for idx, (sc_tienda, motivo_sc, tienda) in enumerate(pendientes, 1):
        if debe_iniciar_cierre_limpio():
            restantes = len(pendientes) - idx + 1
            print(f"\n[CORTE PREVENTIVO] Deteniendo generación limpiamente ({resumen_tiempo()}); quedan {restantes} tiendas.", flush=True)
            guardar_progreso(progreso, sync_nube=True)
            _registrar_pendientes_generacion(progreso, restantes, "Corte preventivo durante generación")
            guardar_reporte(reporte)
            respaldar_scrapers_generados_cloud()
            respaldar_todos_los_estados_cloud()
            return

        gestionar_cola_slots()
        dom = tienda["dominio"]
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
            if "Timeout" in err_txt or "timed out" in err_txt:
                print(f"  [OMITIDA TEMPORAL] Timeout descargando muestra ({err_txt[:120]})", flush=True)
            else:
                print(f"  [DESCARTADA TRIAJE] Error descargando muestra ({err_txt[:160]})", flush=True)
                progreso["descartados_triaje"].append(dom)
                guardar_progreso(progreso, sync_nube=True)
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
                ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"), contexto_respuesta=radiografia
            )
        else:
            ok, msg, muestras_db, logs_run = False, "", [], ""
            for intento in range(1, MAX_INTENTOS_INTERNOS + 1):
                if debe_iniciar_cierre_limpio():
                    restantes = len(pendientes) - idx + 1
                    guardar_progreso(progreso, sync_nube=True)
                    _registrar_pendientes_generacion(progreso, restantes, "Corte preventivo durante generación Gemini")
                    respaldar_scrapers_generados_cloud()
                    respaldar_todos_los_estados_cloud()
                    return

                intentos_usados = intento
                feedback = "" if intento == 1 else f"{msg}\nLOGS:\n{logs_run[-900:]}"
                print(f"  -> Generando scraper (intento {intento}/{MAX_INTENTOS_INTERNOS})...", flush=True)

                try:
                    est, ana, codigo, modelo_usado = generar_codigo_scraper(radiografia, feedback_error=feedback)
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
                    print(f"     [ESPERA API {intento}/{MAX_INTENTOS_INTERNOS}] {str(e_api)[:140]}", flush=True)
                    time.sleep(8)
                    continue

                estrategia_actual = f"{est} [{modelo_usado}]"
                analisis_actual = ana
                with open(ruta_scraper, "w", encoding="utf-8") as f:
                    f.write(codigo)

                print(f"  -> Validando >= {MIN_PRODUCTOS_VALIDACION} productos + paginación...", flush=True)
                ok, msg, muestras_db, logs_run, duracion_ok = validar_scraper_en_vivo(
                    ruta_scraper, slug, url_muestra, html_muestra, radiografia.get("ean_esperado_muestra_1"), contexto_respuesta=radiografia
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