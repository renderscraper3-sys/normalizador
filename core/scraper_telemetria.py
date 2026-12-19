from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit


def normalizar_dominio(dominio: str) -> str:
    host = str(dominio or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return re.sub(r"[^a-z0-9.-]+", "_", host).strip("._-")


def slug_dominio(dominio: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalizar_dominio(dominio)).strip("_")


def obtener_run_id() -> str:
    return str(
        os.environ.get("GITHUB_RUN_ID")
        or os.environ.get("SCRAPER_RUN_ID")
        or os.environ.get("RUN_ID")
        or "local"
    )


def raiz_telemetria(base_dir: Optional[str] = None, run_id: Optional[str] = None) -> Path:
    carpeta = Path(base_dir or os.environ.get("SCRAPER_OUT_DIR") or "scrapers_generados")
    return carpeta / "telemetria_scrapers" / str(run_id or obtener_run_id())


def directorio_intento(
    dominio: str,
    attempt_id: str,
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Path:
    return raiz_telemetria(base_dir, run_id) / slug_dominio(dominio) / str(attempt_id)


def guardar_json_atomico(ruta: Path, payload: Dict[str, Any]) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    temporal = ruta.with_suffix(ruta.suffix + ".tmp")
    with temporal.open("w", encoding="utf-8") as archivo:
        json.dump(payload, archivo, ensure_ascii=False, indent=2)
        archivo.flush()
        os.fsync(archivo.fileno())
    os.replace(temporal, ruta)


def leer_json(ruta: Path) -> Dict[str, Any]:
    try:
        with ruta.open("r", encoding="utf-8") as archivo:
            contenido = json.load(archivo)
        return contenido if isinstance(contenido, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def listar_estados_corrida(
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    raiz = raiz_telemetria(base_dir, run_id)
    if not raiz.is_dir():
        return []
    estados: List[Dict[str, Any]] = []
    for ruta in raiz.glob("*/*/estado.json"):
        estado = leer_json(ruta)
        if estado:
            estado["_ruta_estado"] = str(ruta)
            estado["_directorio_intento"] = str(ruta.parent)
            estados.append(estado)
    estados.sort(key=lambda item: str(item.get("started_at") or ""))
    return estados


def ultimo_estado_por_dominio(
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    salida: Dict[str, Dict[str, Any]] = {}
    for estado in listar_estados_corrida(base_dir, run_id):
        dominio = normalizar_dominio(str(estado.get("domain") or ""))
        if dominio:
            salida[dominio] = estado
    return salida


def cargar_evidencias_html(
    dominio: str,
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
    max_archivos: int = 4,
    max_chars: int = 14000,
    solo_candidatas_producto: bool = False,
) -> List[Dict[str, Any]]:
    estado = ultimo_estado_por_dominio(base_dir, run_id).get(normalizar_dominio(dominio))
    if not estado:
        return []
    directorio = Path(str(estado.get("_directorio_intento") or ""))
    evidencias: List[Dict[str, Any]] = []
    snapshots = estado.get("snapshots") or []
    for item in reversed(snapshots):
        if not isinstance(item, dict):
            continue
        if item.get("snapshot_kind") == "sitemap":
            continue
        if solo_candidatas_producto and not item.get("product_candidate"):
            continue
        nombre = str(item.get("file") or "")
        if not nombre or Path(nombre).name != nombre:
            continue
        ruta = directorio / nombre
        try:
            html = ruta.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        evidencias.append({
            "url": str(item.get("url") or ""),
            "http_status": item.get("http_status"),
            "content_type": str(item.get("content_type") or ""),
            "product_candidate": bool(item.get("product_candidate")),
            "product_jsonld": int(item.get("product_jsonld") or 0),
            "html_chars": int(item.get("html_chars") or len(html)),
            "html": html[:max_chars],
        })
        if len(evidencias) >= max_archivos:
            break
    return evidencias


def cargar_evidencias_sitemap(
    dominio: str,
    base_dir: Optional[str] = None,
    run_id: Optional[str] = None,
    max_archivos: int = 2,
    max_chars: int = 18000,
) -> List[Dict[str, Any]]:
    """Carga sitemaps XML capturados por el runner, sin requests nuevas."""
    estado = ultimo_estado_por_dominio(base_dir, run_id).get(normalizar_dominio(dominio))
    if not estado:
        return []
    directorio = Path(str(estado.get("_directorio_intento") or ""))
    evidencias: List[Dict[str, Any]] = []
    for item in reversed(estado.get("snapshots") or []):
        if not isinstance(item, dict) or item.get("snapshot_kind") != "sitemap":
            continue
        nombre = str(item.get("file") or "")
        if not nombre or Path(nombre).name != nombre:
            continue
        try:
            xml = (directorio / nombre).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        evidencias.append({
            "url": str(item.get("url") or ""),
            "http_status": item.get("http_status"),
            "content_type": str(item.get("content_type") or ""),
            "sitemap_type": str(item.get("sitemap_type") or "xml_desconocido"),
            "sitemap_loc_count": int(item.get("sitemap_loc_count") or 0),
            "sitemap_child_count": int(item.get("sitemap_child_count") or 0),
            "sitemap_url_count": int(item.get("sitemap_url_count") or 0),
            "sitemap_loc_samples": list(item.get("sitemap_loc_samples") or [])[:8],
            "xml": xml[:max_chars],
        })
        if len(evidencias) >= max_archivos:
            break
    return evidencias


def limpiar_url_para_log(url: str) -> str:
    try:
        partes = urlsplit(str(url or ""))
        return urlunsplit((partes.scheme, partes.netloc, partes.path, "", ""))
    except Exception:
        return str(url or "")[:300]


def contar_productos_y_urls(db_path: str) -> Dict[str, Optional[int]]:
    resultado: Dict[str, Optional[int]] = {"productos": None, "urls_visitadas": None}
    if not db_path or not os.path.isfile(db_path):
        return resultado
    try:
        import sqlite3

        uri = "file:" + str(Path(db_path).resolve()) + "?mode=ro"
        conexion = sqlite3.connect(uri, uri=True, timeout=2.0)
        tablas = {
            fila[0]
            for fila in conexion.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "productos" in tablas:
            resultado["productos"] = int(
                conexion.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            )
        if "urls_visitadas" in tablas:
            resultado["urls_visitadas"] = int(
                conexion.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            )
        conexion.close()
    except Exception as exc:
        resultado["error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
    return resultado


def reiniciar_historial_urls_para_corrida(db_path: str) -> int:
    """Reabre URLs solo cuando se solicita explícitamente una recaptura completa.

    Por defecto conserva urls_visitadas entre corridas: vaciar esta tabla en cada
    workflow repetía el mismo catálogo y generaba miles de upserts sin productos
    nuevos. Para una actualización integral puntual se habilita con
    SCRAPER_REVISITAR_URLS=1.
    """
    if str(os.environ.get("SCRAPER_REVISITAR_URLS", "")).strip().lower() not in {"1", "true", "si", "sí", "yes"}:
        return 0
    if not db_path or not os.path.isfile(db_path):
        return 0
    import sqlite3

    ultimo_error = None
    conexion = None
    for intento in range(4):
        try:
            conexion = sqlite3.connect(db_path, timeout=8.0)
            conexion.execute("PRAGMA busy_timeout=8000")
            break
        except sqlite3.OperationalError as exc:
            ultimo_error = exc
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            time.sleep(0.25 * (intento + 1))
    if conexion is None:
        raise ultimo_error or RuntimeError("No se pudo abrir la DB para reiniciar URLs visitadas.")
    try:
        existe = conexion.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='urls_visitadas'"
        ).fetchone()
        if not existe:
            return 0
        cantidad = int(
            conexion.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
        )
        conexion.execute("DELETE FROM urls_visitadas")
        conexion.commit()
        return cantidad
    finally:
        conexion.close()


def evaluar_rendimiento_intento(estado: Dict[str, Any]) -> Dict[str, Any]:
    inicio = estado.get("db_inicio") or {}
    fin = estado.get("db_fin") or {}
    productos_inicio = inicio.get("productos")
    productos_fin = fin.get("productos")
    urls_inicio = inicio.get("urls_visitadas")
    urls_fin = fin.get("urls_visitadas")

    delta_productos = None
    delta_urls = None
    if isinstance(productos_inicio, int) and isinstance(productos_fin, int):
        delta_productos = max(0, productos_fin - productos_inicio)
    if isinstance(urls_inicio, int) and isinstance(urls_fin, int):
        delta_urls = max(0, urls_fin - urls_inicio)

    anomalia = ""
    http = estado.get("http") or {}
    requests_n = int(http.get("requests") or 0)
    progreso = estado.get("progreso_scraper") or {}
    guardadas_en_log = progreso.get("guardadas")
    if not isinstance(guardadas_en_log, int):
        guardadas_en_log = None

    sin_productos = (
        (delta_productos == 0 and guardadas_en_log in (None, 0))
        or (delta_productos is None and guardadas_en_log == 0)
    )
    if estado.get("status") == "failed":
        anomalia = "SCRAPER_EXIT_ERROR"
    elif estado.get("status") == "interrupted":
        anomalia = ""
    elif estado.get("status") == "completed" and requests_n == 0:
        anomalia = "COMPLETED_WITHOUT_HTTP_REQUESTS"
    elif estado.get("status") == "completed" and requests_n > 0 and sin_productos:
        anomalia = "COMPLETED_WITHOUT_PRODUCTS"
    elif estado.get("status") == "completed" and delta_urls is not None and delta_urls >= 30 and sin_productos:
        anomalia = "FINISHED_WITHOUT_PRODUCTS"
    elif estado.get("status") == "completed" and delta_urls is not None and delta_urls >= 100 and delta_productos is not None and delta_productos < 3 and (guardadas_en_log in (None, 0)):
        anomalia = "VERY_LOW_PRODUCT_YIELD"
    return {
        "productos_delta": delta_productos,
        "urls_delta": delta_urls,
        "anomalia": anomalia,
    }


def reconciliar_anomalia_con_delta_sqlite(anomalia: str, productos_delta_real: int | None) -> str:
    """La diferencia real de SQLite prevalece sobre logs incompletos del scraper."""
    if isinstance(productos_delta_real, int) and productos_delta_real > 0:
        if str(anomalia or "") in {
            "COMPLETED_WITHOUT_PRODUCTS",
            "FINISHED_WITHOUT_PRODUCTS",
        }:
            return ""
    return str(anomalia or "")
