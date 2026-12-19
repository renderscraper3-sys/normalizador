from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional

from config import MEMORIA_PATRONES_FILE, PROGRESO_FILE, SENSORES_RADIOGRAFIA_FILE
from core.supabase_sync import cargar_estado_cloud, guardar_estado_cloud

LOCK_ESTADO = threading.RLock()
_ULTIMA_SYNC_APRENDIZAJE = 0.0
_INTERVALO_SYNC_SEG = 45.0
_ULTIMO_ERROR_SYNC_LOG: Dict[str, float] = {}

DEFAULT_MEMORIA: Dict[str, Any] = {
    "version": 3,
    "total_exitos": 0,
    "plataformas": {},
    "infraestructuras": {},
    "patrones_globales": [],
    "anti_patrones": {},
    "reglas_evolutivas_globales": [],
    "errores_recurrentes": [],
}


def _escribir_json_atomico(ruta_local: str, data: Dict[str, Any]) -> None:
    carpeta = os.path.dirname(os.path.abspath(ruta_local))
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    tmp_ruta = f"{ruta_local}.tmp.{os.getpid()}.{threading.get_ident()}"
    with LOCK_ESTADO:
        try:
            with open(tmp_ruta, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_ruta, ruta_local)
        except Exception:
            if os.path.exists(tmp_ruta):
                try:
                    os.remove(tmp_ruta)
                except OSError:
                    pass
            raise


def _leer_json_seguro(ruta_local: str) -> Optional[Dict[str, Any]]:
    with LOCK_ESTADO:
        if not os.path.exists(ruta_local) or os.path.getsize(ruta_local) == 0:
            return None
        try:
            with open(ruta_local, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except Exception:
            return None


def _leer_o_hidratar_json(ruta_local: str, clave_cloud: str, default_data: Dict[str, Any]) -> Dict[str, Any]:
    data = _leer_json_seguro(ruta_local)
    if data is not None:
        for k, v in default_data.items():
            if k not in data:
                data[k] = copy.deepcopy(v)
        return data

    # Si no existe, pesa 0 bytes o quedó truncado, hidratar desde Supabase (pipeline_estado)
    remoto = cargar_estado_cloud(clave_cloud)
    if isinstance(remoto, dict) and remoto:
        for k, v in default_data.items():
            if k not in remoto:
                remoto[k] = copy.deepcopy(v)
        _escribir_json_atomico(ruta_local, remoto)
        return remoto

    respaldo = copy.deepcopy(default_data)
    _escribir_json_atomico(ruta_local, respaldo)
    return respaldo


def _fusionar_memorias(local_mem: Dict[str, Any], remoto_mem: Dict[str, Any]) -> Dict[str, Any]:
    """Fusiona memoria sin perder aprendizajes por plataforma ni duplicar contadores."""
    fusion = copy.deepcopy(local_mem)
    for k, v in DEFAULT_MEMORIA.items():
        fusion.setdefault(k, copy.deepcopy(v))
    if not isinstance(remoto_mem, dict):
        return fusion

    for regla in remoto_mem.get("reglas_evolutivas_globales") or []:
        if isinstance(regla, str) and regla.strip() and regla not in fusion["reglas_evolutivas_globales"]:
            fusion["reglas_evolutivas_globales"].append(regla)
    fusion["reglas_evolutivas_globales"] = fusion["reglas_evolutivas_globales"][-40:]

    anti_local = fusion.setdefault("anti_patrones", {})
    for plat, reglas in (remoto_mem.get("anti_patrones") or {}).items():
        if not isinstance(reglas, list):
            continue
        dest = anti_local.setdefault(plat, [])
        for regla in reglas:
            if isinstance(regla, str) and regla.strip() and regla not in dest:
                dest.append(regla)
        anti_local[plat] = dest[-25:]

    patrones_globales = fusion.setdefault("patrones_globales", [])
    for patron in remoto_mem.get("patrones_globales") or []:
        if patron not in patrones_globales:
            patrones_globales.append(copy.deepcopy(patron))
    fusion["patrones_globales"] = patrones_globales[-40:]

    plataformas = fusion.setdefault("plataformas", {})
    for plat, remoto in (remoto_mem.get("plataformas") or {}).items():
        if not isinstance(remoto, dict):
            continue
        local = plataformas.setdefault(plat, {"exitos": 0, "patrones": []})
        local["exitos"] = max(int(local.get("exitos", 0)), int(remoto.get("exitos", 0)))
        mapa = {}
        for patron in (local.get("patrones") or []) + (remoto.get("patrones") or []):
            if not isinstance(patron, dict):
                continue
            clave = (
                str(patron.get("dominio_origen", "")),
                str(patron.get("fecha", "")),
                str(patron.get("estrategia", "")),
            )
            if clave not in mapa or float(patron.get("score", 0) or 0) > float(mapa[clave].get("score", 0) or 0):
                mapa[clave] = copy.deepcopy(patron)
        local["patrones"] = sorted(
            mapa.values(), key=lambda p: float(p.get("score", 0) or 0), reverse=True
        )[:8]

    # Memoria por infraestructura para transferir soluciones entre plataformas.
    infra_local = fusion.setdefault("infraestructuras", {})
    for huella, remoto in (remoto_mem.get("infraestructuras") or {}).items():
        if not isinstance(remoto, dict):
            continue
        local = infra_local.setdefault(huella, {"exitos": 0, "senales": [], "patrones": []})
        local["exitos"] = max(int(local.get("exitos", 0)), int(remoto.get("exitos", 0)))
        local["senales"] = sorted(set(local.get("senales", []) or []) | set(remoto.get("senales", []) or []))[:40]
        mapa_infra = {}
        for patron in (local.get("patrones") or []) + (remoto.get("patrones") or []):
            if not isinstance(patron, dict):
                continue
            clave = (str(patron.get("dominio_origen", "")), str(patron.get("estrategia", "")))
            previo = mapa_infra.get(clave)
            if previo is None or float(patron.get("score", 0) or 0) > float(previo.get("score", 0) or 0):
                mapa_infra[clave] = copy.deepcopy(patron)
        local["patrones"] = sorted(
            mapa_infra.values(), key=lambda p: float(p.get("score", 0) or 0), reverse=True
        )[:8]

    errores = fusion.setdefault("errores_recurrentes", [])
    indice = {
        (str(x.get("plataforma", "GENERAL")), str(x.get("error_key", "OTHER"))): x
        for x in errores if isinstance(x, dict)
    }
    for item in remoto_mem.get("errores_recurrentes") or []:
        if not isinstance(item, dict):
            continue
        clave = (str(item.get("plataforma", "GENERAL")), str(item.get("error_key", "OTHER")))
        previo = indice.get(clave)
        if previo is None:
            indice[clave] = copy.deepcopy(item)
        else:
            mas_nuevo = item if str(item.get("ultima_vez", "")) > str(previo.get("ultima_vez", "")) else previo
            combinado = copy.deepcopy(mas_nuevo)
            combinado["veces"] = max(int(item.get("veces", 0)), int(previo.get("veces", 0)))
            indice[clave] = combinado
    fusion["errores_recurrentes"] = sorted(
        indice.values(), key=lambda x: str(x.get("ultima_vez", "")), reverse=True
    )[:40]
    fusion["total_exitos"] = max(int(fusion.get("total_exitos", 0)), int(remoto_mem.get("total_exitos", 0)))
    fusion["version"] = 3
    return fusion


def clasificar_error_scraping(mensaje: str) -> str:
    """Clasifica por evidencia de fallo; mencionar SQLite en un diagnóstico no implica bloqueo."""
    txt = str(mensaje or "").lower()
    if re.search(r"\bsolo\s+\d+\s*/\s*\d+\s+v[aá]lidos", txt):
        return "INSUFFICIENT_PRODUCTS"

    reglas = (
        ("SAMPLE_EAN_MISSING", (
            "ean_referencia_ausente_en_html",
            "ean_esperado_en_html=no",
            "ean_reference_not_in_html",
        )),
        ("EXTRACTOR_NO_MATCH", (
            "extractor_no_match",
            "extraer_producto devolvió none",
            "extraer_producto devolvio none",
        )),
        ("SQLITE_LOCK", (
            "database is locked", "database table is locked", "sqlite_busy",
            "sqlite_locked", "operationalerror: database is locked",
        )),
        ("SQLITE", (
            "no se creó el sqlite", "no se creo el sqlite",
            "unable to open database file", "database disk image is malformed",
            "disk i/o error", "sqlite error:", "sqliteexception",
        )),
        ("ZERO_SAVED", ("cero_guardadas", "0 guardadas", "visitadas y 0")),
        ("STAGNATION", ("estancado", "congelado", "sin avance", "sin actividad")),
        ("PRIORITY_QUEUE", ("appendleft", "cola entre fichas", "prioridad de fichas")),
        ("PAGINATION", ("paginación", "paginacion", "soporte de pagin", "sitemap", "no se encontraron páginas")),
        ("EAN_NOT_FOUND", ("ean", "gtin", "código de barras", "codigo de barras")),
        ("MISSING_BRAND", ("marca", "brand")),
        ("BAD_CATEGORY", ("categoría", "categoria", "cat1", "cat2", "shop", "general")),
        ("SYNTAX", ("syntaxerror", "sintaxis", "walrus", ":=")),
        ("TIMEOUT", ("timeout", "timed out", "tiempo de espera")),
    )
    for clave, señales in reglas:
        if any(s in txt for s in señales):
            return clave
    return "OTHER"


def registrar_error_recurrente(
    plataforma: str,
    dominio: str,
    mensaje: str,
    prevencion: str = "",
) -> str:
    """Registra el tipo de fallo para que generaciones y reparaciones futuras lo reciban."""
    clave = clasificar_error_scraping(mensaje)
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    prevenciones = {
        "PRIORITY_QUEUE": "Usar collections.deque: appendleft() para URLs de muestra/fichas y append() para categorías, paginación y sitemaps; las llamadas deben estar en el crawler real.",
        "PAGINATION": "Implementar next/page/offset/cursor y explorar sitemap XML (<loc>) además de enlaces de categorías; poner topes para evitar bucles y comprobar más de una página.",
        "EAN_NOT_FOUND": "Buscar gtin/ean/barcode/código en JSON-LD, meta, atributos y nodos cercanos; conservar solo EAN GS1 válido y nunca fabricar códigos.",
        "MISSING_BRAND": "Buscar brand/manufacturer en JSON-LD, meta, datos estructurados y especificaciones; devolver None si no hay evidencia, nunca una marca genérica.",
        "BAD_CATEGORY": "Extraer categorías desde breadcrumbs o taxonomía de la ficha, no desde el menú global; normalizar nombres y no usar Home/Shop/General.",
        "SYNTAX": "Compilar el archivo antes de guardarlo y evitar walrus/asignaciones encadenadas; mantener una prueba de sintaxis antes de ejecutar.",
        "SQLITE": "Escribir exclusivamente en la ruta --db, crear esquema de productos, hacer commit y cerrar conexión; no usar DBs globales como fallback.",
        "TIMEOUT": "Reutilizar requests.Session, timeouts explícitos, reintentos con backoff y límites de páginas; no repetir requests sin progreso.",
        "ZERO_SAVED": "Comparar EAN de referencia con HTML y respuesta extraer_producto; si no hay evidencia real, detener pronto y no recorrer miles de URLs inútiles.",
        "STAGNATION": "Comparar URLs visitadas, filas SQLite y timestamps; rescatar solo con evidencia nueva y evitar reiniciar el mismo proceso sin cambio de hipótesis.",
    }
    prevencion_base = prevenciones.get(clave, "Usar la radiografía y los logs de la corrida para formular una hipótesis comprobable.")
    observacion = str(prevencion or "").strip()
    prevencion_final = (prevencion_base + (" Observación: " + observacion if observacion else ""))[:520]
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with LOCK_ESTADO:
        data = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
        item = next(
            (x for x in data.setdefault("errores_recurrentes", [])
             if isinstance(x, dict) and x.get("plataforma") == plat and x.get("error_key") == clave),
            None,
        )
        if item is None:
            item = {
                "plataforma": plat, "error_key": clave, "veces": 0,
                "dominios": [], "detalle": "", "prevencion": "",
            }
            data["errores_recurrentes"].append(item)
        item["veces"] = int(item.get("veces", 0)) + 1
        item["ultima_vez"] = ahora
        item["detalle"] = str(mensaje or "")[:360]
        item["prevencion"] = prevencion_final
        dominios = item.setdefault("dominios", [])
        if dominio and dominio not in dominios:
            dominios.append(dominio)
        item["dominios"] = dominios[-12:]
        data["errores_recurrentes"] = sorted(
            data["errores_recurrentes"], key=lambda x: str(x.get("ultima_vez", "")), reverse=True
        )[:40]
        _escribir_json_atomico(MEMORIA_PATRONES_FILE, data)
    guardar_estado_cloud("memoria_patrones", data)
    return clave

def _es_fallo_http_transitorio_generacion(detalle: object) -> bool:
    """Detecta rate limits/errores gateway del sitio; no son fallos del parser."""
    texto = str(detalle or "").upper()
    patrones = (
        r"HTTPERROR\s*:\s*(?:429|502|503|504)\b",
        r"HTTP\s*[:=]?\s*(?:429|502|503|504)\b",
        r"STATUS(?:_CODE)?\s*[:=]\s*(?:429|502|503|504)\b",
        r'"HTTP"\s*:\s*(?:429|502|503|504)\b',
        r"\b(?:429 CLIENT ERROR|502 SERVER ERROR|503 SERVER ERROR|504 SERVER ERROR)\b",
    )
    return any(re.search(patron, texto) for patron in patrones)


def registrar_fallo_generacion(
    progreso: Dict[str, Any],
    dominio: str,
    plataforma: str,
    detalle: str,
    huella_infraestructura: Optional[Dict[str, Any]] = None,
    max_intentos: int = 3,
) -> Dict[str, Any]:
    """Difiere fallos; los bloqueos HTTP temporales no consumen intentos ni cuarentena."""
    host = str(dominio or "").strip().lower().removeprefix("www.")
    if not host:
        raise ValueError("Se requiere dominio para registrar un fallo de generación.")
    fallos = progreso.setdefault("generacion_fallida", {})
    previo = fallos.get(host, {}) if isinstance(fallos.get(host), dict) else {}
    transitorio = _es_fallo_http_transitorio_generacion(detalle)
    fallos_transitorios = int(previo.get("fallos_transitorios", 0) or 0)
    intentos = int(previo.get("intentos", 0) or 0) + (0 if transitorio else 1)
    registro = {
        "dominio": host,
        "plataforma": str(plataforma or "GENERAL"),
        "intentos": intentos,
        "ultimo_error": str(detalle or "")[:1200],
        "huella_infraestructura": str((huella_infraestructura or {}).get("id") or ""),
        "ultima_falla": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    reabierto_por_version = int(previo.get("reabierto_por_version", 0) or 0)
    if reabierto_por_version:
        registro["reabierto_por_version"] = reabierto_por_version
    if transitorio:
        fallos_transitorios += 1
        espera = min(7200, 900 * (2 ** min(3, fallos_transitorios - 1)))
        registro.update({
            "transitorio": True,
            "fallos_transitorios": fallos_transitorios,
            "reintento_despues_epoch": time.time() + espera,
        })
        fallos[host] = registro
        return {
            "estado": "DIFERIDA_TEMPORAL",
            "intentos": intentos,
            "dominio": host,
            "retry_after_seconds": espera,
        }
    if intentos >= max(1, int(max_intentos)):
        progreso.setdefault("scrapers_cuarentena", {})[host] = {
            "motivo": "Generación fallida en varios workflows; requiere nueva evidencia o revisión.",
            "intentos_generacion": intentos,
            "ultimo_error": registro["ultimo_error"],
            "huella_infraestructura": registro["huella_infraestructura"],
            "ultima_falla": registro["ultima_falla"],
            **({"reabierto_por_version": reabierto_por_version} if reabierto_por_version else {}),
        }
        fallos.pop(host, None)
        progreso["cola_ejecucion"] = [
            d for d in progreso.get("cola_ejecucion", [])
            if str(d or "").strip().lower().removeprefix("www.") != host
        ]
        estado = "CUARENTENA"
    else:
        fallos[host] = registro
        estado = "DIFERIDA"
    return {"estado": estado, "intentos": intentos, "dominio": host}


def limpiar_fallo_generacion(progreso: Dict[str, Any], dominio: str) -> None:
    host = str(dominio or "").strip().lower().removeprefix("www.")
    fallos = progreso.get("generacion_fallida", {})
    if isinstance(fallos, dict):
        fallos.pop(host, None)


def _fusionar_sensores(local: Dict[str, Any], remoto: Dict[str, Any]) -> Dict[str, Any]:
    combinado = copy.deepcopy(local or {})
    combinado.setdefault("version", 3)
    for clave, valor in (remoto or {}).items():
        actual = combinado.get(clave)
        if clave == "params_basura_globales" and isinstance(valor, list):
            combinado[clave] = list(dict.fromkeys((actual or []) + valor))[-60:]
        elif clave in ("keywords_nodos", "keywords_meta", "keywords_breadcrumbs", "presupuesto_caracteres"):
            destino = combinado.setdefault(clave, {})
            for k, v in (valor or {}).items():
                if isinstance(v, (int, float)) and isinstance(destino.get(k), (int, float)):
                    destino[k] = max(destino[k], v)
                elif k not in destino:
                    destino[k] = copy.deepcopy(v)
        elif clave in ("aprendizaje_fallos", "fuentes_exitosas_por_plataforma"):
            destino = combinado.setdefault(clave, {})
            for plataforma, datos in (valor or {}).items():
                fila = destino.setdefault(plataforma, {})
                for k, v in (datos or {}).items():
                    if isinstance(v, (int, float)) and isinstance(fila.get(k), (int, float)):
                        fila[k] = max(fila[k], v)
                    elif k == "ultima_vez":
                        fila[k] = max(str(fila.get(k, "")), str(v))
                    elif k not in fila or not fila[k]:
                        fila[k] = copy.deepcopy(v)
        elif isinstance(valor, dict) and isinstance(actual, dict):
            destino = combinado.setdefault(clave, {})
            for k, v in valor.items():
                if isinstance(v, (int, float)) and isinstance(destino.get(k), (int, float)):
                    destino[k] = max(destino[k], v)
                elif k not in destino:
                    destino[k] = copy.deepcopy(v)
        elif clave not in combinado:
            combinado[clave] = copy.deepcopy(valor)
    combinado["version"] = max(int(combinado.get("version", 1)), int((remoto or {}).get("version", 1)))
    return combinado


def _reportar_error_sync(tipo: str, exc: Exception) -> None:
    ahora = time.monotonic()
    ultimo = _ULTIMO_ERROR_SYNC_LOG.get(tipo, 0.0)
    if ahora - ultimo >= 300:
        _ULTIMO_ERROR_SYNC_LOG[tipo] = ahora
        print(f"[MEMORIA][SYNC][{tipo}] {type(exc).__name__}: {str(exc)[:220]}", flush=True)


def sincronizar_aprendizaje_desde_cloud(forzar: bool = False) -> None:
    global _ULTIMA_SYNC_APRENDIZAJE
    ahora = time.monotonic()
    if not forzar and (ahora - _ULTIMA_SYNC_APRENDIZAJE) < _INTERVALO_SYNC_SEG:
        return
    _ULTIMA_SYNC_APRENDIZAJE = ahora

    try:
        remoto_mem = cargar_estado_cloud("memoria_patrones")
        if isinstance(remoto_mem, dict) and remoto_mem:
            local_mem = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
            fusion = _fusionar_memorias(local_mem, remoto_mem)
            if fusion != local_mem:
                _escribir_json_atomico(MEMORIA_PATRONES_FILE, fusion)
    except Exception as exc:
        _reportar_error_sync("memoria_patrones", exc)

    try:
        remoto_sens = cargar_estado_cloud("sensores_radiografia")
        if isinstance(remoto_sens, dict) and remoto_sens:
            local_sens = _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", {})
            combinado = _fusionar_sensores(local_sens, remoto_sens)
            if combinado != local_sens:
                _escribir_json_atomico(SENSORES_RADIOGRAFIA_FILE, combinado)
    except Exception as exc:
        _reportar_error_sync("sensores_radiografia", exc)


def _es_fallo_reintentable_por_mejora(detalle: object) -> bool:
    texto = str(detalle or "").upper()
    marcadores = (
        "NO_PRIORITY_QUEUE",
        "GEMINI_COOLDOWN_ACTIVO",
        "FALLO TEMPORAL DE API GEMINI",
        "GEMINI_QA_NO_DISPONIBLE",
        "RESOURCE_EXHAUSTED",
        "QUOTA_EXCEEDED",
        "HTTP 429",
        "HTTP 503",
        "HTTP 504",
        "DEADLINE_EXCEEDED",
    )
    return any(marcador in texto for marcador in marcadores)


def _reabrir_fallos_recuperables(progreso: Dict[str, Any]) -> list[str]:
    """Reabre una sola vez cuarentenas causadas por cuota temporal o cola incompleta."""
    fallos = progreso.get("generacion_fallida")
    if not isinstance(fallos, dict):
        fallos = {}
        progreso["generacion_fallida"] = fallos
    cuarentena = progreso.get("scrapers_cuarentena")
    if not isinstance(cuarentena, dict):
        cuarentena = {}
        progreso["scrapers_cuarentena"] = cuarentena
    validados = {
        str(d).strip().lower().removeprefix("www.")
        for d in progreso.get("scrapers_validados", [])
    }
    descartados = {
        str(d).strip().lower().removeprefix("www.")
        for d in progreso.get("descartados_triaje", [])
    }
    reabiertos: list[str] = []

    for dominio, registro in list(fallos.items()):
        if not isinstance(registro, dict):
            continue
        host = str(dominio or "").strip().lower().removeprefix("www.")
        if not host or host in validados or host in descartados:
            continue
        if (
            _es_fallo_reintentable_por_mejora(registro.get("ultimo_error"))
            and int(registro.get("reabierto_por_version", 0) or 0) < 2
        ):
            registro["intentos"] = 0
            registro["reabierto_por_version"] = 2
            reabiertos.append(host)

    for dominio, registro in list(cuarentena.items()):
        if not isinstance(registro, dict):
            continue
        if (
            not _es_fallo_reintentable_por_mejora(registro.get("ultimo_error"))
            or int(registro.get("reabierto_por_version", 0) or 0) >= 2
        ):
            continue
        host = str(dominio or "").strip().lower().removeprefix("www.")
        if not host or host in validados or host in descartados:
            continue
        cuarentena.pop(dominio, None)
        fallos[host] = {
            "dominio": host,
            "plataforma": str(registro.get("plataforma") or "GENERAL"),
            "intentos": 0,
            "ultimo_error": str(registro.get("ultimo_error") or registro.get("motivo") or "")[:1200],
            "huella_infraestructura": str(registro.get("huella_infraestructura") or ""),
            "ultima_falla": str(registro.get("ultima_falla") or ""),
            "reabierto_por_version": 2,
        }
        reabiertos.append(host)

    return sorted(set(reabiertos))


def cargar_progreso() -> Dict[str, Any]:
    sincronizar_aprendizaje_desde_cloud(forzar=False)
    default_prog = {
        "scrapers_validados": [],
        "completados": [],
        "saltados": [],
        "descartados_triaje": [],
        "cola_ejecucion": [],
        "scrapers_cuarentena": {},
        "scrapers_reparaciones": {},
        "generacion_fallida": {},
    }
    migrado = False
    with LOCK_ESTADO:
        progreso = _leer_o_hidratar_json(PROGRESO_FILE, "progreso_scrapers", default_prog)
        if not isinstance(progreso, dict):
            progreso = dict(default_prog)
        validados = progreso.setdefault("scrapers_validados", [])
        legacy = progreso.get("completados", [])
        if isinstance(legacy, list) and legacy:
            vistos = {str(d).strip().lower() for d in validados}
            for dominio in legacy:
                limpio = str(dominio or "").strip()
                if limpio and limpio.lower() not in vistos:
                    validados.append(limpio)
                    vistos.add(limpio.lower())
            # El campo antiguo contaba scrapers generados/validados, no crawls terminados.
            progreso["completados"] = []
            _escribir_json_atomico(PROGRESO_FILE, progreso)
            migrado = True
        progreso.setdefault("saltados", [])
        progreso.setdefault("descartados_triaje", [])
        progreso.setdefault("cola_ejecucion", [])
        progreso.setdefault("scrapers_cuarentena", {})
        progreso.setdefault("scrapers_reparaciones", {})
        fallos_generacion = progreso.setdefault("generacion_fallida", {})
        cuarentena = progreso.get("scrapers_cuarentena") or {}
        # Reabrir una sola vez las cuarentenas heredadas del Guardián anterior:
        # el nuevo ejecutor, la radiografía y la memoria cambiaron sustancialmente.
        # Las cuarentenas creadas por el nuevo sistema no se tocan.
        reabiertas = []
        for dominio, registro in list(cuarentena.items()):
            if not isinstance(registro, dict):
                continue
            motivo = str(registro.get("motivo") or "")
            host = str(dominio or "").strip().lower().removeprefix("www.")
            if (
                "Se agotó el límite de reparaciones del Guardián" in motivo
                and host
                and host not in {str(x).strip().lower().removeprefix("www.") for x in validados}
            ):
                cuarentena.pop(dominio, None)
                fallos_generacion.setdefault(host, {
                    "dominio": host,
                    "plataforma": "GENERAL",
                    "intentos": 0,
                    "ultimo_error": (
                        motivo + " Detalles anteriores: "
                        + json.dumps(registro.get("detalles") or {}, ensure_ascii=False)[:700]
                    ),
                    "huella_infraestructura": "",
                    "ultima_falla": str(registro.get("actualizado_en") or ""),
                    "reabierto_por_version": 1,
                })
                reabiertas.append(host)
        if reabiertas:
            print(
                f"[MIGRACIÓN CUARENTENA] Se reabren {len(reabiertas)} tiendas "
                "por mejoras del generador y del ejecutor: " + ", ".join(sorted(reabiertas)[:12]),
                flush=True,
            )
            migrado = True

        recuperables = _reabrir_fallos_recuperables(progreso)
        if recuperables:
            print(
                f"[MIGRACIÓN REINTENTOS] Reabiertas/reset {len(recuperables)} tiendas "
                "por cooldown Gemini transitorio o NO_PRIORITY_QUEUE: "
                + ", ".join(recuperables[:16]),
                flush=True,
            )
            migrado = True

        if migrado:
            _escribir_json_atomico(PROGRESO_FILE, progreso)
    if migrado:
        guardar_estado_cloud("progreso_scrapers", progreso)
    return progreso


def guardar_progreso(progreso: Dict[str, Any], sync_nube: bool = True) -> None:
    with LOCK_ESTADO:
        _escribir_json_atomico(PROGRESO_FILE, progreso)
    if sync_nube:
        guardar_estado_cloud("progreso_scrapers", progreso)


def obtener_estado_reparacion_scraper(dominio: str) -> Dict[str, Any]:
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return {}
    progreso = cargar_progreso()
    estados = progreso.get("scrapers_reparaciones") or {}
    registro = estados.get(host, {}) if isinstance(estados, dict) else {}
    return dict(registro) if isinstance(registro, dict) else {}


def registrar_resultado_reparacion_scraper(
    dominio: str,
    resultado: str,
    attempt_id: str = "",
    detalle: str = "",
) -> Dict[str, Any]:
    """Persiste si un parche funcionó en ejecución real o falló dos veces."""
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise ValueError("No se puede registrar una reparación sin dominio.")

    progreso = cargar_progreso()
    estados = progreso.setdefault("scrapers_reparaciones", {})
    registro = estados.setdefault(host, {
        "parches_aplicados": 0,
        "fallos_consecutivos": 0,
        "pendiente_verificacion": False,
    })
    resultado = str(resultado or "").upper()
    ahora = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if resultado == "PARCHE_APLICADO":
        registro["parches_aplicados"] = int(registro.get("parches_aplicados", 0)) + 1
        registro["pendiente_verificacion"] = True
        registro["attempt_id_parche"] = str(attempt_id or "")
        registro["parche_aplicado_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    elif resultado == "MEJORO":
        registro["fallos_consecutivos"] = 0
        registro["pendiente_verificacion"] = False
        registro["ultimo_resultado"] = "MEJORO"
        registro["ultimo_attempt_evaluado"] = str(attempt_id or "")
        registro["ultima_mejora_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    elif resultado in {"SIN_PARCHE", "SIN_MEJORA"}:
        intento = str(attempt_id or "")
        if intento and registro.get("ultimo_attempt_fallido") == intento:
            return dict(registro)
        registro["fallos_consecutivos"] = int(registro.get("fallos_consecutivos", 0)) + 1
        registro["pendiente_verificacion"] = False
        registro["ultimo_resultado"] = resultado
        registro["ultimo_attempt_fallido"] = intento
        registro["ultima_falla_en"] = ahora
        registro["ultimo_detalle"] = str(detalle or "")[:500]
    else:
        raise ValueError(f"Resultado de reparación desconocido: {resultado}")

    cuarentena_recomendada = int(registro.get("fallos_consecutivos", 0)) >= 2
    registro["cuarentena_recomendada"] = cuarentena_recomendada
    progreso["scrapers_reparaciones"] = estados
    guardar_progreso(progreso, sync_nube=True)
    print(
        f"[REPARACIÓN SCRAPER] {host} | resultado={resultado} | "
        f"fallos_consecutivos={registro.get('fallos_consecutivos', 0)} | "
        f"cuarentena_recomendada={cuarentena_recomendada}",
        flush=True,
    )
    return dict(registro)


def marcar_scraper_en_cuarentena(
    dominio: str,
    motivo: str,
    detalles: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Bloquea persistentemente un scraper que agotó reparaciones sin extraer productos."""
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        raise ValueError("No se puede poner en cuarentena un dominio vacío.")

    progreso = cargar_progreso()
    cuarentena = progreso.setdefault("scrapers_cuarentena", {})
    anterior = cuarentena.get(host, {}) if isinstance(cuarentena, dict) else {}
    registro = {
        "motivo": str(motivo or "Extracción sin resultados tras reparaciones")[:700],
        "intentos_cuarentena": int(anterior.get("intentos_cuarentena", 0)) + 1,
        "actualizado_en": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "detalles": dict(detalles or {}),
    }
    cuarentena[host] = registro
    progreso["scrapers_cuarentena"] = cuarentena
    progreso["cola_ejecucion"] = [
        d for d in progreso.get("cola_ejecucion", [])
        if str(d or "").strip().lower().removeprefix("www.") != host
    ]
    guardar_progreso(progreso, sync_nube=True)
    print(
        f"[CUARENTENA SCRAPER] {host}: {registro['motivo']} | "
        "no se volverá a ejecutar automáticamente hasta revisión.",
        flush=True,
    )
    return registro


def registrar_aprendizaje_evolutivo(
    plataforma: str,
    regla_preventiva: str,
    regla_global_evolucion: str = "",
    nuevos_params_basura: Optional[List[str]] = None,
) -> None:
    remoto_mem = cargar_estado_cloud("memoria_patrones")

    with LOCK_ESTADO:
        plat_key = (plataforma or "GENERAL").strip() or "GENERAL"
        data = _leer_o_hidratar_json(MEMORIA_PATRONES_FILE, "memoria_patrones", DEFAULT_MEMORIA)
        if isinstance(remoto_mem, dict) and remoto_mem:
            data = _fusionar_memorias(data, remoto_mem)

        if regla_preventiva.strip():
            lista = data.setdefault("anti_patrones", {}).setdefault(plat_key, [])
            regla_limpia = regla_preventiva.strip()[:260]
            if regla_limpia not in lista:
                lista.append(regla_limpia)
                data["anti_patrones"][plat_key] = lista[-15:]

        if regla_global_evolucion.strip():
            globales = data.setdefault("reglas_evolutivas_globales", [])
            rg = regla_global_evolucion.strip()[:280]
            if rg not in globales:
                globales.append(rg)
                data["reglas_evolutivas_globales"] = globales[-25:]

        _escribir_json_atomico(MEMORIA_PATRONES_FILE, data)

        sensores_actualizados: Optional[Dict[str, Any]] = None
        if nuevos_params_basura:
            sensores = _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", {})
            actuales = sensores.setdefault("params_basura_globales", [])
            for p in nuevos_params_basura:
                p_clean = re.sub(r"[^a-zA-Z0-9_-]", "", str(p)).lower()
                if p_clean and p_clean not in actuales and len(actuales) < 60:
                    actuales.append(p_clean)
            _escribir_json_atomico(SENSORES_RADIOGRAFIA_FILE, sensores)
            sensores_actualizados = sensores

    if sensores_actualizados is not None:
        guardar_estado_cloud("sensores_radiografia", sensores_actualizados)
    guardar_estado_cloud("memoria_patrones", data)


def respaldar_todos_los_estados_cloud() -> None:
    for archivo, clave in (
        (PROGRESO_FILE, "progreso_scrapers"),
        (MEMORIA_PATRONES_FILE, "memoria_patrones"),
        (SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia"),
    ):
        payload = _leer_json_seguro(archivo)
        if payload is not None:
            guardar_estado_cloud(clave, payload)
