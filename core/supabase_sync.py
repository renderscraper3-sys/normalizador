import glob
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from supabase import Client, create_client

from core.mercados import cargar_mapa_mercados, clasificar_url_o_tienda, normalizar_dominio
from core.validacion_producto import (
    CATEGORIAS_INVALIDAS,
    auditar_lote_semantico_gemini,
    limpiar_campos_secundarios,
    validar_producto_catalogo,
    validar_producto_ingesta,
)

from core.metricas_corrida import incrementar_metricas_corrida, obtener_metricas_corrida

from config import (
    OUT_DIR,
    SUPABASE_BATCH_SIZE,
    SUPABASE_KEY,
    SUPABASE_TABLA_ESTADO,
    SUPABASE_TABLA_OBSERVACIONES,
    SUPABASE_TABLA_PRODUCTOS,
    SUPABASE_URL,
)


def _quitar_www(dominio: str) -> str:
    d = str(dominio or "").strip().lower()
    return d[4:] if d.startswith("www.") else d


quitar_www = _quitar_www

CATEGORIAS_INVALIDAS_SYNC = CATEGORIAS_INVALIDAS

MAX_REPETIDOS_PROPIOS = 120

_CLIENTE_SB: Optional[Client] = None
_STATS_SB = {"filas_subidas": 0, "filas_actualizadas": 0, "filas_repetidas": 0, "filas_existentes_otros": 0, "filas_procesadas_localmente": 0, "lotes_enviados": 0}
_REPETIDOS_PROPIOS_CONSECUTIVOS: Dict[str, int] = defaultdict(int)
_MARGEN_TIENDA_CACHE: Dict[str, int] = {}
_OBSERVACIONES_SYNC_DESHABILITADA = False

_LOCKS_DB_MASTER = threading.Lock()
_LOCKS_SYNC_DB: Dict[str, threading.RLock] = {}

_ESTADO_INTEGRACION_SUPABASE = {
    "error_configuracion": False,
    "error_observaciones": False,
    "error_productos": False,
    "error_estado": False,
    "error_respaldo": False,
    "error_sqlite": False,
    "errores": [],
}


def _registrar_error_integracion_supabase(tipo: str, mensaje: Any) -> None:
    if tipo not in {
        "error_configuracion",
        "error_observaciones",
        "error_productos",
        "error_estado",
        "error_respaldo",
        "error_sqlite",
    }:
        return
    _ESTADO_INTEGRACION_SUPABASE[tipo] = True
    texto = re.sub(r"(?i)(bearer\s+)[^\s]+", r"\1[REDACTED]", str(mensaje or ""))
    texto = texto[:220]
    errores = _ESTADO_INTEGRACION_SUPABASE["errores"]
    if texto and texto not in errores:
        errores.append(texto)
        del errores[:-8]


def obtener_estado_integracion_supabase() -> Dict[str, Any]:
    estado = {
        clave: valor
        for clave, valor in _ESTADO_INTEGRACION_SUPABASE.items()
        if clave != "errores"
    }
    estado["errores"] = list(_ESTADO_INTEGRACION_SUPABASE["errores"])
    estado["saludable"] = not any(
        estado[k]
        for k in (
            "error_configuracion",
            "error_observaciones",
            "error_productos",
            "error_estado",
            "error_respaldo",
        )
    )
    estado["sqlite_saludable"] = not estado["error_sqlite"]
    return estado


def obtener_cliente_supabase() -> Optional[Client]:
    global _CLIENTE_SB
    if not SUPABASE_URL or not SUPABASE_KEY:
        _registrar_error_integracion_supabase(
            "error_configuracion",
            "Faltan SUPABASE_URL o credencial de servidor en el entorno.",
        )
        print("[SUPABASE AVISO] Faltan SUPABASE_URL o SUPABASE_KEY en el entorno.", flush=True)
        return None
    if _CLIENTE_SB is None:
        try:
            _CLIENTE_SB = create_client(SUPABASE_URL, SUPABASE_KEY)
        except Exception as exc:
            _registrar_error_integracion_supabase("error_configuracion", exc)
            print(f"[SUPABASE ERROR cliente]: {str(exc)[:220]}", flush=True)
            return None
    return _CLIENTE_SB


def obtener_estadisticas_supabase() -> Dict[str, int]:
    persistidas = obtener_metricas_corrida().get("supabase", {})
    return {
        "filas_subidas": int(persistidas.get("filas_subidas", 0)),
        "filas_actualizadas": int(persistidas.get("filas_actualizadas", 0)),
        "filas_repetidas": int(persistidas.get("filas_repetidas", 0)),
        "filas_existentes_otros": int(persistidas.get("filas_existentes_otros", 0)),
        "filas_procesadas_localmente": int(persistidas.get("filas_procesadas_localmente", 0)),
        "filas_rechazadas_calidad": int(persistidas.get("filas_rechazadas_calidad", 0)),
        "filas_mercado_desconocido": int(persistidas.get("filas_mercado_desconocido", 0)),
        "filas_fuera_ar": int(persistidas.get("filas_fuera_ar", 0)),
        "lotes_enviados": int(persistidas.get("lotes_enviados", 0)),
    }


def _validar_ean_gs1(codigo: Any) -> Optional[str]:
    digitos = re.sub(r"\D", "", str(codigo or ""))
    if len(digitos) not in (8, 12, 13, 14) or len(set(digitos)) == 1:
        return None
    if len(digitos) == 13 and digitos[:2] in {str(i) for i in range(20, 30)}:
        return None
    if len(digitos) in (8, 12) and digitos.startswith("2"):
        return None
    cuerpo = digitos[:-1]
    verificador = int(digitos[-1])
    suma = sum(int(ch) * (3 if idx % 2 == 0 else 1) for idx, ch in enumerate(reversed(cuerpo)))
    return digitos if ((10 - (suma % 10)) % 10) == verificador else None


def _parsear_precio_seguro(valor: Any) -> Optional[float]:
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    limpio = re.sub(r"[^\d.,]", "", str(valor)).strip()
    if not limpio:
        return None
    if "," in limpio and "." in limpio:
        limpio = limpio.replace(".", "").replace(",", ".")
    elif "," in limpio:
        limpio = limpio.replace(",", ".")
    try:
        return float(limpio)
    except ValueError:
        return None


def _obtener_lock_sync_db(db_path: str) -> threading.RLock:
    clave = os.path.realpath(db_path)
    with _LOCKS_DB_MASTER:
        lock = _LOCKS_SYNC_DB.get(clave)
        if lock is None:
            lock = threading.RLock()
            _LOCKS_SYNC_DB[clave] = lock
        return lock


def _conectar_sqlite_sync(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _contar_pendientes_locales(db_path: str) -> Optional[int]:
    """Cuenta pendientes sin bloquear la escritura del scraper activo."""
    conn = None
    try:
        uri = "file:" + os.path.abspath(db_path).replace("?", "%3f") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.execute("PRAGMA busy_timeout=1000")
        existe = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='productos'"
        ).fetchone()
        if not existe:
            return 0
        columnas = {fila[1] for fila in conn.execute("PRAGMA table_info(productos)")}
        if "sincronizado_supabase" not in columnas:
            return int(conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0])
        return int(conn.execute(
            "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 0"
        ).fetchone()[0])
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


@contextmanager
def _bloquear_sync_db(db_path: str):
    lock_thread = _obtener_lock_sync_db(db_path)
    with lock_thread:
        lock_path = os.path.realpath(db_path) + ".sync.lock"
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        with open(lock_path, "a+b") as lock_file:
            backend = None
            try:
                if os.name == "nt":
                    import msvcrt
                    lock_file.seek(0)
                    if os.path.getsize(lock_path) == 0:
                        lock_file.write(b"0")
                        lock_file.flush()
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    backend = ("msvcrt", msvcrt)
                else:
                    import fcntl
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    backend = ("fcntl", fcntl)
                yield
            finally:
                if backend:
                    nombre, modulo = backend
                    try:
                        lock_file.seek(0)
                        if nombre == "msvcrt":
                            modulo.locking(lock_file.fileno(), modulo.LK_UNLCK, 1)
                        else:
                            modulo.flock(lock_file.fileno(), modulo.LOCK_UN)
                    except OSError:
                        pass


def _asegurar_columna_sync(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(productos)").fetchall()}
    if "sincronizado_supabase" not in cols:
        conn.execute("ALTER TABLE productos ADD COLUMN sincronizado_supabase INTEGER DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observaciones_mercado_pendientes (
            ean TEXT NOT NULL,
            mercado TEXT NOT NULL,
            dominio_origen TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            estado TEXT NOT NULL,
            actualizado_en TEXT NOT NULL,
            PRIMARY KEY (ean, mercado, dominio_origen)
        )
    """)
    conn.commit()


def _guardar_observacion_local(
    conn: sqlite3.Connection,
    payload: Dict[str, Any],
    estado: str = "PENDIENTE",
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO observaciones_mercado_pendientes
            (ean, mercado, dominio_origen, payload_json, estado, actualizado_en)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            str(payload.get("ean") or ""),
            str(payload.get("mercado") or "UNKNOWN"),
            str(payload.get("dominio_origen") or "UNKNOWN"),
            json.dumps(payload, ensure_ascii=False),
            estado,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _contar_filas_upsert_confirmadas(respuesta: Any, esperadas: int, tabla: str) -> int:
    """No confía en un HTTP 2xx con RLS que haya filtrado silenciosamente las filas."""
    filas = getattr(respuesta, "data", None)
    cantidad = len(filas) if isinstance(filas, list) else 0
    if cantidad != int(esperadas):
        raise RuntimeError(
            f"UPSERT_NO_CONFIRMADO en {tabla}: esperadas={esperadas}, confirmadas={cantidad}. "
            "Se conservan los datos locales para reintentar; no se contabiliza como subida."
        )
    return cantidad


def _sincronizar_observaciones_pendientes(sb: Client, conn: sqlite3.Connection) -> int:
    global _OBSERVACIONES_SYNC_DESHABILITADA
    if _OBSERVACIONES_SYNC_DESHABILITADA:
        return 0

    filas = conn.execute(
        """
        SELECT ean, mercado, dominio_origen, payload_json
        FROM observaciones_mercado_pendientes
        WHERE estado = 'PENDIENTE'
        ORDER BY actualizado_en
        LIMIT ?
        """,
        (SUPABASE_BATCH_SIZE,),
    ).fetchall()
    payloads = []
    claves = []
    for ean, mercado, dominio, payload_json in filas:
        try:
            payloads.append(json.loads(payload_json))
            claves.append((ean, mercado, dominio))
        except json.JSONDecodeError:
            continue
    if not payloads:
        return 0
    try:
        respuesta = sb.table(SUPABASE_TABLA_OBSERVACIONES).upsert(
            payloads,
            on_conflict="ean,mercado,dominio_origen",
            returning="representation",
        ).execute()
        _contar_filas_upsert_confirmadas(
            respuesta, len(payloads), SUPABASE_TABLA_OBSERVACIONES
        )
    except Exception as exc:
        _OBSERVACIONES_SYNC_DESHABILITADA = True
        _registrar_error_integracion_supabase("error_observaciones", exc)
        print(
            f"[MERCADOS] {len(payloads)} observaciones conservadas localmente; "
            f"se pausa la sincronización remota de observaciones hasta la próxima ejecución. "
            f"Error en {SUPABASE_TABLA_OBSERVACIONES}: {str(exc)[:220]}",
            flush=True,
        )
        return 0

    ahora = datetime.now(timezone.utc).isoformat()
    conn.executemany(
        """
        UPDATE observaciones_mercado_pendientes
        SET estado = 'SINCRONIZADA', actualizado_en = ?
        WHERE ean = ? AND mercado = ? AND dominio_origen = ?
        """,
        [(ahora, *clave) for clave in claves],
    )
    conn.commit()
    return len(payloads)


def _resolver_dominio_tienda(tienda: str, mapa_slugs: Optional[Dict[str, str]] = None) -> str:
    valor = str(tienda or "").strip()
    host = normalizar_dominio(valor)
    if host and "." in host:
        return host
    slug = valor.lower().removeprefix("www.")
    if mapa_slugs:
        dominio = mapa_slugs.get(slug)
        if dominio:
            return normalizar_dominio(dominio)
    return ""


def _obtener_umbral_repetidos_tienda(sb: Client, tienda_norm: str) -> int:
    return MAX_REPETIDOS_PROPIOS


def _rotar_tienda_repetida(slug_tienda: str, umbral_usado: int) -> None:
    try:
        from core.memoria_evolutiva import cargar_progreso, guardar_progreso
        from core.procesos import (
            construir_mapa_slug_a_dominio,
            detener_scraper_dominio,
            gestionar_cola_slots,
            cierre_en_curso,
        )

        if cierre_en_curso():
            print(f"[COLA ROTACIÓN OMITIDA] Cierre de corrida activo; no se relanza {slug_tienda}.", flush=True)
            return

        mapa = construir_mapa_slug_a_dominio()
        dominio = mapa.get(slug_tienda, slug_tienda.replace("_", "."))
        dom_clean = _quitar_www(dominio)

        detener_scraper_dominio(dom_clean)
        prog = cargar_progreso()
        validados = prog.setdefault("scrapers_validados", [])
        if dom_clean not in {_quitar_www(d) for d in validados}:
            validados.append(dom_clean)
        prog["cola_ejecucion"] = [
            d for d in prog.get("cola_ejecucion", []) if _quitar_www(d) != dom_clean
        ]
        guardar_progreso(prog, sync_nube=True)
        print(
            f"[COLA ROTACIÓN] {dom_clean} superó {umbral_usado} EANs propios sin cambios. "
            f"Marcado como scraper validado/rotado y liberando slot...",
            flush=True,
        )
        if not cierre_en_curso():
            gestionar_cola_slots()
    except Exception as e:
        print(f"[COLA ROTACIÓN AVISO] No se pudo rotar {slug_tienda}: {e}", flush=True)


def _sincronizar_db_sqlite_a_supabase_impl(
    db_path: str,
    tienda_origen: str = "",
    permitir_rotacion: bool = True,
    dominio_origen: str = "",
    mapa_slugs: Optional[Dict[str, str]] = None,
    max_lotes_por_sync: Optional[int] = None,
) -> int:
    sb = obtener_cliente_supabase()
    if sb is None or not os.path.exists(db_path):
        print(
            f"[SUPABASE SYNC SKIP] tienda={tienda_origen or dominio_origen or 'desconocida'} "
            f"db={os.path.basename(db_path)} cliente_disponible={sb is not None} "
            f"db_existe={os.path.exists(db_path)}",
            flush=True,
        )
        return 0

    total_nuevos_reales = 0
    total_rechazados_calidad = 0
    tienda_norm = _quitar_www(tienda_origen)[:80]
    dominio_tienda = _resolver_dominio_tienda(dominio_origen or tienda_origen, mapa_slugs)
    umbral_tienda = _obtener_umbral_repetidos_tienda(sb, tienda_norm) if tienda_norm else MAX_REPETIDOS_PROPIOS
    mapa = cargar_mapa_mercados(remoto=True)
    conn = None

    try:
        conn = _conectar_sqlite_sync(db_path)
        _asegurar_columna_sync(conn)
        cur = conn.cursor()
        _sincronizar_observaciones_pendientes(sb, conn)

        lotes_procesados = 0
        if max_lotes_por_sync is None:
            max_lotes_por_sync = int(os.getenv("SUPABASE_MAX_LOTES_POR_SYNC", "4"))
        max_lotes_por_sync = max(1, min(100, int(max_lotes_por_sync)))
        print(
            f"[SUPABASE SYNC START] tienda={tienda_norm or dominio_tienda or 'desconocida'} "
            f"db={os.path.basename(db_path)} batch_size={SUPABASE_BATCH_SIZE} "
            f"max_lotes={max_lotes_por_sync}",
            flush=True,
        )
        while lotes_procesados < max_lotes_por_sync:
            filas = cur.execute(
                """
                SELECT rowid, ean, nombre, marca, cat1, cat2, precio, url, scraped_at
                FROM productos
                WHERE COALESCE(sincronizado_supabase, 0) = 0
                ORDER BY rowid ASC
                LIMIT ?
                """,
                (SUPABASE_BATCH_SIZE,),
            ).fetchall()
            if not filas:
                break
            lotes_procesados += 1

            candidatos_ar: Dict[str, Dict[str, Any]] = {}
            rowids_procesados: List[int] = []
            rechazados_lote = 0
            filas_mercado_desconocido = 0
            filas_fuera_ar = 0

            for rowid, ean, nombre, marca, cat1, cat2, precio, url, scraped_at in filas:
                rowids_procesados.append(int(rowid))
                ean_raw = str(ean or "").strip()

                clasificacion = clasificar_url_o_tienda(
                    url,
                    dominio_tienda,
                    mapa,
                )
                mercado = clasificacion["mercado"]
                dominio_observado = (
                    clasificacion.get("dominio")
                    or dominio_tienda
                    or normalizar_dominio(url)
                    or tienda_norm
                )

                ean_ok = _validar_ean_gs1(ean_raw)
                nombre_ok = str(nombre or "").strip()
                saneados = limpiar_campos_secundarios(
                    {
                        "nombre": nombre_ok,
                        "marca": marca,
                        "cat1": cat1,
                        "cat2": cat2,
                        "url": url,
                    },
                    tienda_origen=tienda_norm,
                    dominio_origen=dominio_tienda or dominio_observado,
                )
                marca_ok = saneados["marca"]
                cat1_ok = saneados["cat1"]
                cat2_ok = saneados["cat2"]

                registro_calidad = {
                    "ean": ean_raw,
                    "nombre": nombre_ok,
                    "marca": marca_ok,
                    "cat1": cat1_ok,
                    "cat2": cat2_ok,
                    "precio": precio,
                    "url": str(url or ""),
                }
                calidad_ok, motivos_calidad = validar_producto_ingesta(registro_calidad)

                observacion = {
                    "ean": ean_ok or ean_raw or f"SIN_EAN_ROWID_{rowid}",
                    "mercado": mercado,
                    "dominio_origen": dominio_observado,
                    "tienda": tienda_norm,
                    "nombre": nombre_ok[:240],
                    "marca": marca_ok[:100],
                    "cat1": cat1_ok[:100],
                    "cat2": cat2_ok[:100],
                    "precio": _parsear_precio_seguro(precio),
                    "moneda": None,
                    "url": str(url or "")[:400],
                    "scraped_at": scraped_at or datetime.now(timezone.utc).isoformat(),
                }

                if not calidad_ok:
                    observacion["errores_validacion"] = motivos_calidad
                    _guardar_observacion_local(conn, observacion, estado="RECHAZADO_CALIDAD")
                    rechazados_lote += 1
                    continue

                observacion["ean"] = ean_ok
                if mercado == "UNKNOWN":
                    filas_mercado_desconocido += 1
                    _guardar_observacion_local(conn, observacion, estado="REVISION")
                    continue

                _guardar_observacion_local(conn, observacion, estado="PENDIENTE")
                if mercado != "AR":
                    filas_fuera_ar += 1
                    continue

                candidatos_ar[ean_ok] = {
                    "ean": ean_ok,
                    "nombre": nombre_ok[:240],
                    "marca": marca_ok[:100],
                    "cat1": cat1_ok[:100],
                    "cat2": cat2_ok[:100],
                    "precio": _parsear_precio_seguro(precio),
                    "url": str(url or "")[:400],
                    "tienda": tienda_norm,
                    "scraped_at": scraped_at or datetime.now(timezone.utc).isoformat(),
                }

            conn.commit()
            _sincronizar_observaciones_pendientes(sb, conn)

            existentes: Dict[str, Dict[str, Any]] = {}
            lote_nuevos: List[Dict[str, Any]] = []
            lote_actualizaciones: List[Dict[str, Any]] = []
            repetidos_propios_en_lote = 0
            existentes_otros_sin_cambio = 0
            confirmadas_nuevas = 0
            confirmadas_actualizadas = 0
            if candidatos_ar:
                respuesta_existentes = (
                    sb.table(SUPABASE_TABLA_PRODUCTOS)
                    .select("ean,precio,tienda,url")
                    .in_("ean", list(candidatos_ar.keys()))
                    .execute()
                )
                for registro in respuesta_existentes.data or []:
                    dominio_existente = _resolver_dominio_tienda(
                        registro.get("tienda") or "",
                        mapa_slugs,
                    )
                    clasif_existente = clasificar_url_o_tienda(
                        registro.get("url"),
                        dominio_existente,
                        mapa,
                    )
                    existentes[registro["ean"]] = {
                        "precio": registro.get("precio"),
                        "tienda": _quitar_www(registro.get("tienda") or ""),
                        "mercado": clasif_existente["mercado"],
                    }

                nuevos_en_lote = 0
                actualizaciones_por_cambio_mercado = 0

                for ean_k, item in candidatos_ar.items():
                    if ean_k not in existentes:
                        item["auditado"] = False
                        lote_nuevos.append(item)
                        nuevos_en_lote += 1
                        continue

                    info_ex = existentes[ean_k]
                    if info_ex["mercado"] != "AR":
                        item["auditado"] = False
                        lote_actualizaciones.append(item)
                        actualizaciones_por_cambio_mercado += 1
                        continue

                    precio_nuevo = item["precio"]
                    precio_viejo = _parsear_precio_seguro(info_ex["precio"])
                    cambio_precio = precio_nuevo is not None and precio_nuevo != precio_viejo
                    if cambio_precio:
                        lote_actualizaciones.append(item)
                    if info_ex["tienda"] == tienda_norm and not cambio_precio:
                        repetidos_propios_en_lote += 1
                    elif not cambio_precio:
                        existentes_otros_sin_cambio += 1

                if lote_nuevos:
                    respuesta_nuevos = sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_nuevos,
                        on_conflict="ean",
                        returning="representation",
                    ).execute()
                    confirmadas_nuevas = _contar_filas_upsert_confirmadas(
                        respuesta_nuevos, len(lote_nuevos), SUPABASE_TABLA_PRODUCTOS
                    )
                    _STATS_SB["lotes_enviados"] += 1
                    incrementar_metricas_corrida("supabase", {"lotes_enviados": 1})

                if lote_actualizaciones:
                    respuesta_actualizaciones = sb.table(SUPABASE_TABLA_PRODUCTOS).upsert(
                        lote_actualizaciones,
                        on_conflict="ean",
                        returning="representation",
                    ).execute()
                    confirmadas_actualizadas = _contar_filas_upsert_confirmadas(
                        respuesta_actualizaciones,
                        len(lote_actualizaciones),
                        SUPABASE_TABLA_PRODUCTOS,
                    )
                    _STATS_SB["filas_actualizadas"] += confirmadas_actualizadas
                    incrementar_metricas_corrida("supabase", {"filas_actualizadas": confirmadas_actualizadas})
                    _STATS_SB["lotes_enviados"] += 1
                    incrementar_metricas_corrida("supabase", {"lotes_enviados": 1})

                if repetidos_propios_en_lote > 0:
                    _STATS_SB["filas_repetidas"] += repetidos_propios_en_lote
                    incrementar_metricas_corrida("supabase", {"filas_repetidas": repetidos_propios_en_lote})

                if confirmadas_nuevas > 0:
                    total_nuevos_reales += confirmadas_nuevas
                    _STATS_SB["filas_subidas"] += confirmadas_nuevas
                    incrementar_metricas_corrida("supabase", {"filas_subidas": confirmadas_nuevas})
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                    _MARGEN_TIENDA_CACHE.pop(tienda_norm, None)
                    umbral_tienda = (
                        _obtener_umbral_repetidos_tienda(sb, tienda_norm)
                        if tienda_norm else MAX_REPETIDOS_PROPIOS
                    )
                elif repetidos_propios_en_lote > 0:
                    _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] += repetidos_propios_en_lote

            if rowids_procesados:
                marcadores = ",".join("?" for _ in rowids_procesados)
                cur.execute(
                    f"UPDATE productos SET sincronizado_supabase = 1 WHERE rowid IN ({marcadores})",
                    rowids_procesados,
                )
                conn.commit()
                _STATS_SB["filas_procesadas_localmente"] += len(rowids_procesados)
                incrementar_metricas_corrida(
                    "supabase", {"filas_procesadas_localmente": len(rowids_procesados)}
                )
            pendientes_restantes = int(cur.execute(
                "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 0"
            ).fetchone()[0])
            _STATS_SB["filas_existentes_otros"] += existentes_otros_sin_cambio
            if existentes_otros_sin_cambio:
                incrementar_metricas_corrida(
                    "supabase", {"filas_existentes_otros": existentes_otros_sin_cambio}
                )
            if rechazados_lote:
                incrementar_metricas_corrida("supabase", {"filas_rechazadas_calidad": rechazados_lote})
            if filas_mercado_desconocido:
                incrementar_metricas_corrida("supabase", {"filas_mercado_desconocido": filas_mercado_desconocido})
            if filas_fuera_ar:
                incrementar_metricas_corrida("supabase", {"filas_fuera_ar": filas_fuera_ar})
            print(
                f"[SUPABASE SYNC BATCH] tienda={tienda_norm or dominio_tienda or 'desconocida'} "
                f"lote={lotes_procesados}/{max_lotes_por_sync} seleccionadas={len(filas)} "
                f"candidatas_ar={len(candidatos_ar)} existentes={len(existentes)} "
                f"nuevas_enviadas={len(lote_nuevos)} nuevas_confirmadas={confirmadas_nuevas} "
                f"actualizaciones_enviadas={len(lote_actualizaciones)} "
                f"actualizaciones_confirmadas={confirmadas_actualizadas} "
                f"repetidos_misma_tienda={repetidos_propios_en_lote} "
                f"existentes_otras_tiendas_sin_cambio={existentes_otros_sin_cambio} "
                f"rechazadas_calidad={rechazados_lote} mercado_unknown={filas_mercado_desconocido} "
                f"fuera_ar={filas_fuera_ar} procesadas_localmente={len(rowids_procesados)} "
                f"pendientes_restantes={pendientes_restantes}",
                flush=True,
            )
            if rechazados_lote:
                total_rechazados_calidad += rechazados_lote
                print(
                    f"[CALIDAD CUARENTENA] {tienda_norm or dominio_tienda}: "
                    f"{rechazados_lote} filas rechazadas; conservadas en SQLite como RECHAZADO_CALIDAD.",
                    flush=True,
                )

            if tienda_norm and _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] >= umbral_tienda:
                conn.close()
                conn = None
                _REPETIDOS_PROPIOS_CONSECUTIVOS[tienda_norm] = 0
                if permitir_rotacion:
                    _rotar_tienda_repetida(tienda_norm, umbral_tienda)
                else:
                    print(
                        f"[COLA ROTACIÓN OMITIDA] Sin relanzamientos durante sincronización de cierre: {tienda_norm}.",
                        flush=True,
                    )
                return total_nuevos_reales

        if conn is not None:
            conn.close()
    except Exception as e:
        if isinstance(e, sqlite3.Error):
            _registrar_error_integracion_supabase("error_sqlite", e)
            print(f"[SQLITE ERROR sincronización ({tienda_norm})]: {e}", flush=True)
        else:
            _registrar_error_integracion_supabase("error_productos", e)
            print(f"[SUPABASE ERROR productos ({tienda_norm})]: {e}", flush=True)
        pendientes_error = _contar_pendientes_locales(db_path)
        print(
            f"[SUPABASE SYNC ERROR] tienda={tienda_norm or dominio_tienda or 'desconocida'} "
            f"db={os.path.basename(db_path)} lote_alcanzado={lotes_procesados if 'lotes_procesados' in locals() else 0} "
            f"pendientes_locales={pendientes_error if pendientes_error is not None else 'N/D'} "
            f"tipo={type(e).__name__} detalle={str(e)[:300]}",
            flush=True,
        )
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return total_nuevos_reales

    print(
        f"[SUPABASE SYNC END] tienda={tienda_norm or dominio_tienda or 'desconocida'} "
        f"db={os.path.basename(db_path)} lotes_locales={lotes_procesados if 'lotes_procesados' in locals() else 0} "
        f"nuevas_confirmadas={total_nuevos_reales} rechazadas_calidad={total_rechazados_calidad} "
        f"resultado=ok",
        flush=True,
    )
    if total_rechazados_calidad:
        print(f"[CALIDAD RESUMEN] {tienda_norm or dominio_tienda}: {total_rechazados_calidad} filas en cuarentena; no se enviaron a productos.", flush=True)
    return total_nuevos_reales


def sincronizar_db_sqlite_a_supabase(
    db_path: str,
    tienda_origen: str = "",
    permitir_rotacion: bool = True,
    dominio_origen: str = "",
    mapa_slugs: Optional[Dict[str, str]] = None,
    max_lotes_por_sync: Optional[int] = None,
) -> int:
    with _bloquear_sync_db(db_path):
        return _sincronizar_db_sqlite_a_supabase_impl(
            db_path,
            tienda_origen=tienda_origen,
            permitir_rotacion=permitir_rotacion,
            dominio_origen=dominio_origen,
            mapa_slugs=mapa_slugs,
            max_lotes_por_sync=max_lotes_por_sync,
        )



def exportar_observaciones_mercado_pendientes(directorio: str = OUT_DIR) -> str:
    """Exporta pendientes solo de DB libres; nunca modifica el esquema al leer."""
    os.makedirs(directorio, exist_ok=True)
    destino = os.path.join(directorio, "observaciones_mercado_pendientes.jsonl")
    temporal = destino + ".tmp"
    total = 0
    omitidas_activas = 0
    activos_slugs = set()
    try:
        from core.procesos import obtener_scrapers_activos, slug_dominio
        activos_slugs = {slug_dominio(dominio) for dominio in obtener_scrapers_activos()}
    except Exception as exc:
        activos_slugs = {
            os.path.basename(path).replace("datos_", "").replace(".db", "")
            for path in glob.glob(os.path.join(directorio, "datos_*.db"))
        }
        print(
            f"[MERCADOS] No se pudo consultar procesos activos ({str(exc)[:140]}); "
            "se difiere la exportación de todas las DB por seguridad.",
            flush=True,
        )

    try:
        with open(temporal, "w", encoding="utf-8") as salida:
            for db_path in sorted(glob.glob(os.path.join(directorio, "datos_*.db"))):
                tienda_slug = os.path.basename(db_path).replace("datos_", "").replace(".db", "")
                if tienda_slug in activos_slugs:
                    omitidas_activas += 1
                    continue

                conn = None
                try:
                    conn = sqlite3.connect(db_path, timeout=10.0)
                    existe = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='observaciones_mercado_pendientes'"
                    ).fetchone()
                    if not existe:
                        continue
                    filas = conn.execute(
                        """
                        SELECT payload_json, estado
                        FROM observaciones_mercado_pendientes
                        WHERE estado IN (
                            'PENDIENTE',
                            'REVISION',
                            'RECHAZADO_CALIDAD',
                            'RECHAZADO_CALIDAD_GEMINI',
                            'REVISION_GEMINI'
                        )
                        """
                    ).fetchall()
                    for payload_json, estado in filas:
                        salida.write(json.dumps({
                            "estado_local": estado,
                            "observacion": json.loads(payload_json),
                        }, ensure_ascii=False) + "\n")
                    total += len(filas)
                except Exception as exc:
                    print(f"[MERCADOS] No se pudo exportar {db_path}: {exc}", flush=True)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        os.replace(temporal, destino)
    except Exception:
        try:
            if os.path.exists(temporal):
                os.remove(temporal)
        except OSError:
            pass
        raise

    if omitidas_activas:
        print(
            f"[MERCADOS] Se difirió la lectura de {omitidas_activas} DB activas; "
            "se exportarán cuando los scrapers se detengan.",
            flush=True,
        )
    print(f"[MERCADOS] Exportadas {total} observaciones pendientes/revisión a {destino}.", flush=True)
    return destino


def sincronizar_todas_las_dbs(
    permitir_rotacion: bool = True,
    max_lotes_por_sync: Optional[int] = None,
) -> int:
    """Sincroniza solo DB libres; las DB activas se conservan localmente para evitar contención."""
    if not os.path.isdir(OUT_DIR):
        return 0
    try:
        from core.procesos import construir_mapa_slug_a_dominio, obtener_scrapers_activos, slug_dominio
        mapa_slugs = construir_mapa_slug_a_dominio()
        activos_slugs = {
            slug_dominio(dominio)
            for dominio in obtener_scrapers_activos()
        }
    except Exception as exc:
        mapa_slugs = {}
        activos_slugs = {
            os.path.basename(path).replace("datos_", "").replace(".db", "")
            for path in glob.glob(os.path.join(OUT_DIR, "datos_*.db"))
        }
        print(
            f"[SUPABASE SYNC] No se pudo consultar el registro de procesos activos: {str(exc)[:140]}. "
            "Se difiere la sincronización de todas las DB por seguridad.",
            flush=True,
        )

    total = 0
    activas_diferidas = 0
    pendientes_diferidas = 0
    for db_path in sorted(glob.glob(os.path.join(OUT_DIR, "datos_*.db"))):
        tienda_slug = os.path.basename(db_path).replace("datos_", "").replace(".db", "")
        if tienda_slug in activos_slugs:
            activas_diferidas += 1
            pendientes_locales = _contar_pendientes_locales(db_path)
            if pendientes_locales is not None:
                pendientes_diferidas += pendientes_locales
            print(
                f"[SUPABASE SYNC DEFERRED] tienda={tienda_slug} "
                f"pendientes_locales={pendientes_locales if pendientes_locales is not None else 'N/D'} "
                "motivo=scraper_activo; se reintentara en proxima corrida.",
                flush=True,
            )
            continue

        dominio = mapa_slugs.get(tienda_slug, "")
        total += sincronizar_db_sqlite_a_supabase(
            db_path,
            tienda_origen=tienda_slug,
            permitir_rotacion=permitir_rotacion,
            dominio_origen=dominio,
            mapa_slugs=mapa_slugs,
            max_lotes_por_sync=max_lotes_por_sync,
        )

    if activas_diferidas:
        print(
            f"[SUPABASE SYNC] {activas_diferidas} DB activas quedan locales y pendientes; "
            "se reintentarán cuando ya no estén en ejecución.",
            flush=True,
        )
    print(
        f"[SUPABASE SYNC SUMMARY] nuevas_confirmadas={total} "
        f"db_activas_diferidas={activas_diferidas} pendientes_en_diferidas={pendientes_diferidas} "
        f"filas_subidas={_STATS_SB['filas_subidas']} filas_actualizadas={_STATS_SB['filas_actualizadas']} "
        f"filas_repetidas_misma_tienda={_STATS_SB['filas_repetidas']} "
        f"existentes_otras_tiendas={_STATS_SB['filas_existentes_otros']} "
        f"filas_procesadas_localmente={_STATS_SB['filas_procesadas_localmente']} "
        f"lotes_remotos={_STATS_SB['lotes_enviados']}",
        flush=True,
    )
    exportar_observaciones_mercado_pendientes(OUT_DIR)
    return total


def cargar_estado_cloud(clave: str) -> Optional[Dict[str, Any]]:
    sb = obtener_cliente_supabase()
    if sb is None:
        return None
    try:
        resp = sb.table(SUPABASE_TABLA_ESTADO).select("payload").eq("clave", clave).limit(1).execute()
        if resp.data and isinstance(resp.data[0].get("payload"), dict):
            return resp.data[0]["payload"]
    except Exception as e:
        _registrar_error_integracion_supabase("error_estado", e)
        print(f"[SUPABASE ERROR cargar_estado ({clave})]: {e}", flush=True)
    return None


def guardar_estado_cloud(clave: str, payload: Dict[str, Any]) -> None:
    sb = obtener_cliente_supabase()
    if sb is None:
        return
    try:
        sb.table(SUPABASE_TABLA_ESTADO).upsert(
            {
                "clave": clave,
                "payload": payload,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            on_conflict="clave",
            returning="minimal",
        ).execute()
    except Exception as e:
        _registrar_error_integracion_supabase("error_estado", e)
        print(f"[SUPABASE ERROR guardar_estado ({clave})]: {e}", flush=True)



def _slug_dominio_metadata(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", _quitar_www(dominio)).strip("_")


def _inferir_metadatos_scraper(archivo: str, codigo: str, mapa_slugs: Optional[Dict[str, str]] = None) -> Dict[str, Optional[str]]:
    slug = os.path.splitext(os.path.basename(archivo))[0].removeprefix("scraper_")
    dominio = (mapa_slugs or {}).get(slug, "")
    if not dominio:
        # Solo aceptar hosts cuyo slug coincide exactamente con el nombre del archivo.
        # Así no se inventan dominios al intentar revertir guiones/puntos ambiguos.
        for host in re.findall(r"https?://(?:www\.)?([a-z0-9.-]+)", codigo, flags=re.I):
            host = _quitar_www(host.rstrip("."))
            if host and _slug_dominio_metadata(host) == slug:
                dominio = host
                break

    indicadores = (
        ("Shopify", r"(?:cdn\.shopify\.com|myshopify\.com|shopify-section|ShopifyAnalytics)"),
        ("WooCommerce", r"(?:woocommerce|wp-content/plugins/woocommerce|wc-ajax)"),
        ("PrestaShop", r"(?:prestashop|ps_shoppingcart|id_product)"),
        ("Magento", r"(?:magento|mage/|form_key|catalog/product/view)"),
        ("Tienda Nube", r"(?:tiendanube|mitiendanube|nuvemshop)"),
    )
    plataformas = [
        nombre for nombre, patron in indicadores
        if re.search(patron, codigo, flags=re.I)
    ]
    plataforma = plataformas[0] if len(plataformas) == 1 else None
    return {
        "dominio": dominio or None,
        "plataforma": plataforma,
    }


def respaldar_scrapers_generados_cloud() -> int:
    sb = obtener_cliente_supabase()
    if sb is None or not os.path.isdir(OUT_DIR):
        return 0
    try:
        from core.procesos import construir_mapa_slug_a_dominio
        mapa_slugs = construir_mapa_slug_a_dominio()
    except Exception:
        mapa_slugs = {}

    lote = []
    ahora = datetime.now(timezone.utc).isoformat()
    for ruta in sorted(glob.glob(os.path.join(OUT_DIR, "scraper_*.py"))):
        nombre = os.path.basename(ruta)
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                codigo = f.read()
            if len(codigo) > 100:
                metadatos = _inferir_metadatos_scraper(nombre, codigo, mapa_slugs)
                registro = {
                    "archivo": nombre,
                    "codigo": codigo,
                    "updated_at": ahora,
                }
                # No borrar metadatos previamente conocidos cuando esta versión del
                # archivo no permite inferirlos de forma inequívoca.
                if metadatos["dominio"]:
                    registro["dominio"] = metadatos["dominio"]
                if metadatos["plataforma"]:
                    registro["plataforma"] = metadatos["plataforma"]
                lote.append(registro)
        except Exception:
            continue
    if not lote:
        return 0
    try:
        sb.table("scrapers_codigo").upsert(
            lote,
            on_conflict="archivo",
            returning="minimal",
        ).execute()
        return len(lote)
    except Exception as e:
        _registrar_error_integracion_supabase("error_respaldo", e)
        print(f"[SUPABASE ERROR respaldar_scrapers]: {e}", flush=True)
        return 0


def restaurar_scrapers_generados_cloud() -> int:
    sb = obtener_cliente_supabase()
    if sb is None:
        return 0
    os.makedirs(OUT_DIR, exist_ok=True)
    try:
        resp = sb.table("scrapers_codigo").select("archivo,codigo").execute()
        restaurados = 0
        for row in resp.data or []:
            ruta = os.path.join(OUT_DIR, row["archivo"])
            if not os.path.exists(ruta) and row.get("codigo"):
                with open(ruta, "w", encoding="utf-8") as f:
                    f.write(row["codigo"])
                restaurados += 1
        return restaurados
    except Exception as e:
        _registrar_error_integracion_supabase("error_respaldo", e)
        print(f"[SUPABASE ERROR restaurar_scrapers]: {e}", flush=True)
        return 0
