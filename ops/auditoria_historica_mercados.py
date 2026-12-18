#!/usr/bin/env python3
"""Auditoría histórica de mercados. Solo lectura sobre Supabase y SQLite."""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable

# Permite ejecutar el archivo directamente desde ops/ sin perder la raíz del repo.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config import (
    OUT_DIR,
    SUPABASE_KEY,
    SUPABASE_TABLA_OBSERVACIONES,
    SUPABASE_TABLA_PRODUCTOS,
    SUPABASE_URL,
)
from core.mercados import (
    cargar_mapa_mercados,
    clasificar_dominio,
    clasificar_url_o_tienda,
    normalizar_dominio,
)


def _bucket(clasificacion: Dict[str, Any]) -> str:
    mercado = str(clasificacion.get("mercado") or "UNKNOWN").upper()
    if mercado == "AR":
        return "AR"
    if mercado == "UNKNOWN":
        return "UNKNOWN"
    return "INTERNATIONAL"


def _slug_dominio(dominio: str) -> str:
    host = normalizar_dominio(dominio)
    return re.sub(r"[^a-z0-9]+", "_", host).strip("_")


def _agregar_dominio(mapa: Dict[str, str], dominio: Any) -> None:
    host = normalizar_dominio(dominio)
    if host:
        mapa[_slug_dominio(host)] = host


def construir_mapa_slug_a_dominio(root: Path, datos_urls: Dict[str, Any]) -> Dict[str, str]:
    """Reconstruye el vínculo SQLite -> tienda usando archivos históricos, sin escribirlos."""
    mapa: Dict[str, str] = {}
    for tienda in datos_urls.get("tiendas_agrupadas", []) or []:
        if isinstance(tienda, dict):
            _agregar_dominio(mapa, tienda.get("dominio"))

    for nombre in ("progreso_scrapers.json", "reporte_scrapers_no_vtex.json"):
        ruta = root / nombre
        if not ruta.is_file():
            continue
        try:
            payload = json.loads(ruta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        for clave in ("completados", "cola_ejecucion", "cola_internacional", "cola_revision_mercado"):
            for dominio in payload.get(clave, []) or []:
                _agregar_dominio(mapa, dominio)
        for tienda in payload.get("tiendas_agrupadas", []) or []:
            if isinstance(tienda, dict):
                _agregar_dominio(mapa, tienda.get("dominio"))
    return mapa


def _resolver_dominio_tienda(tienda: Any, mapa_slugs: Dict[str, str]) -> str:
    raw = str(tienda or "").strip()
    if not raw:
        return ""
    host = normalizar_dominio(raw)
    if host and "." in host:
        return host
    return mapa_slugs.get(_slug_dominio(raw), "")


def _clasificar_origen(
    tienda: Any,
    url: Any,
    mapa_slugs: Dict[str, str],
    mapa_mercados: Dict[str, Any],
) -> Dict[str, Any]:
    dominio = _resolver_dominio_tienda(tienda, mapa_slugs)
    if dominio:
        return clasificar_url_o_tienda(url, dominio, mapa_mercados)
    return clasificar_url_o_tienda(url, "", mapa_mercados)


def auditar_inventario_urls(
    datos_urls: Dict[str, Any],
    mapa_mercados: Dict[str, Any],
) -> Dict[str, Any]:
    conteos = Counter()
    desconocidos_com = []
    dominios = []
    for tienda in datos_urls.get("tiendas_agrupadas", []) or []:
        if not isinstance(tienda, dict):
            continue
        dominio = normalizar_dominio(tienda.get("dominio"))
        if not dominio:
            continue
        clasificacion = clasificar_dominio(dominio, mapa_mercados)
        bucket = _bucket(clasificacion)
        conteos[bucket] += 1
        tld = dominio.rsplit(".", 1)[-1]
        if tld == "com" and bucket == "UNKNOWN":
            desconocidos_com.append(dominio)
        dominios.append({
            "dominio": dominio,
            "mercado": clasificacion.get("mercado", "UNKNOWN"),
            "estado": clasificacion.get("estado", "REVISION"),
            "fuente": clasificacion.get("fuente", "sin_evidencia"),
            "urls_muestra": len(tienda.get("urls_muestra", []) or []),
        })

    return {
        "dominios": len(dominios),
        "urls_verificadas": len(datos_urls.get("todas_las_urls_verificadas", []) or []),
        "conteo_por_mercado": {k: conteos.get(k, 0) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
        "dominios_com_desconocidos": sorted(set(desconocidos_com)),
        "detalle_dominios": sorted(dominios, key=lambda x: (x["mercado"], x["dominio"])),
    }


def _abrir_sqlite_solo_lectura(path: str) -> sqlite3.Connection:
    # URI mode=ro impide ALTER, UPDATE, INSERT y cualquier escritura accidental.
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)


def auditar_bases_locales(
    db_paths: Iterable[str],
    mapa_slugs: Dict[str, str],
    mapa_mercados: Dict[str, Any],
) -> Dict[str, Any]:
    filas_por_mercado = Counter()
    eans_por_mercado = {k: set() for k in ("AR", "INTERNATIONAL", "UNKNOWN")}
    mercados_por_ean: Dict[str, set[str]] = defaultdict(set)
    sidecar = Counter()
    detalle_bases = []
    errores = []

    for db_path in sorted(db_paths):
        slug = Path(db_path).stem.replace("datos_", "", 1)
        dominio = mapa_slugs.get(slug, "")
        clasificacion_base = clasificar_dominio(dominio, mapa_mercados) if dominio else {
            "mercado": "UNKNOWN", "estado": "REVISION", "fuente": "sin_dominio"
        }
        filas_db = 0
        eans_db = set()
        conteo_db = Counter()

        try:
            conn = _abrir_sqlite_solo_lectura(db_path)
            try:
                tablas = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                if "productos" not in tablas:
                    detalle_bases.append({
                        "archivo": Path(db_path).name,
                        "dominio": dominio or None,
                        "estado": "sin_tabla_productos",
                        "filas": 0,
                    })
                    continue

                columnas = {
                    row[1] for row in conn.execute("PRAGMA table_info(productos)").fetchall()
                }
                if "ean" not in columnas:
                    detalle_bases.append({
                        "archivo": Path(db_path).name,
                        "dominio": dominio or None,
                        "estado": "sin_columna_ean",
                        "filas": 0,
                    })
                    continue

                seleccion = "ean, url" if "url" in columnas else "ean"
                for registro in conn.execute(f"SELECT {seleccion} FROM productos"):
                    ean = str(registro[0] or "").strip()
                    if not ean:
                        continue
                    url = registro[1] if len(registro) > 1 else ""
                    clasificacion = (
                        clasificacion_base if dominio
                        else clasificar_url_o_tienda(url, "", mapa_mercados)
                    )
                    bucket = _bucket(clasificacion)
                    filas_db += 1
                    eans_db.add(ean)
                    conteo_db[bucket] += 1
                    eans_por_mercado[bucket].add(ean)
                    mercados_por_ean[ean].add(bucket)

                if "observaciones_mercado_pendientes" in tablas:
                    for mercado, estado, cantidad in conn.execute(
                        """
                        SELECT mercado, estado, COUNT(*)
                        FROM observaciones_mercado_pendientes
                        GROUP BY mercado, estado
                        """
                    ).fetchall():
                        sidecar[(str(mercado or "UNKNOWN"), str(estado or "UNKNOWN"))] += int(cantidad)
            finally:
                conn.close()

            filas_por_mercado.update(conteo_db)
            detalle_bases.append({
                "archivo": Path(db_path).name,
                "dominio": dominio or None,
                "mercado_base": clasificacion_base.get("mercado", "UNKNOWN"),
                "filas_producto": filas_db,
                "eans_unicos": len(eans_db),
                "filas_por_mercado": {k: conteo_db.get(k, 0) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
                "estado": "leida_solo_lectura",
            })
        except Exception as exc:
            errores.append({
                "archivo": Path(db_path).name,
                "error": type(exc).__name__,
                "detalle": str(exc)[:180],
            })

    eans_multimercado = sum(1 for mercados in mercados_por_ean.values() if len(mercados) > 1)
    return {
        "archivos_sqlite": len(detalle_bases) + len(errores),
        "bases_leidas": sum(1 for item in detalle_bases if item.get("estado") == "leida_solo_lectura"),
        "filas_producto_por_mercado": {k: filas_por_mercado.get(k, 0) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
        "eans_unicos_por_mercado": {k: len(eans_por_mercado[k]) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
        "eans_observados_en_mas_de_un_mercado": eans_multimercado,
        "observaciones_sidecar_por_mercado_y_estado": [
            {"mercado": m, "estado": e, "cantidad": n}
            for (m, e), n in sorted(sidecar.items())
        ],
        "detalle_bases": detalle_bases,
        "errores": errores,
        "_eans_ar": eans_por_mercado["AR"],
    }


def auditar_supabase(
    cliente: Any,
    mapa_slugs: Dict[str, str],
    mapa_mercados: Dict[str, Any],
    eans_locales_ar: set[str],
    tabla_productos: str = SUPABASE_TABLA_PRODUCTOS,
    tabla_observaciones: str = SUPABASE_TABLA_OBSERVACIONES,
    page_size: int = 1000,
) -> Dict[str, Any]:
    filas_por_mercado = Counter()
    eans_por_mercado = {k: set() for k in ("AR", "INTERNATIONAL", "UNKNOWN")}
    candidatos_revisables = Counter()
    eans_candidatos = {k: set() for k in ("INTERNATIONAL", "UNKNOWN")}
    por_dominio: Dict[str, Counter] = defaultdict(Counter)
    candidatos_filas_por_dominio = Counter()
    candidatos_eans_por_dominio: Dict[str, set[str]] = defaultdict(set)
    offset = 0
    error = None
    filas_leidas = 0

    try:
        while True:
            respuesta = (
                cliente.table(tabla_productos)
                .select("ean,tienda,url")
                .order("ean", desc=False)
                .range(offset, offset + page_size - 1)
                .execute()
            )
            pagina = respuesta.data or []
            if not pagina:
                break
            for fila in pagina:
                ean = str(fila.get("ean") or "").strip()
                clasificacion = _clasificar_origen(
                    fila.get("tienda"), fila.get("url"), mapa_slugs, mapa_mercados
                )
                bucket = _bucket(clasificacion)
                filas_por_mercado[bucket] += 1
                dominio = (
                    clasificacion.get("dominio")
                    or _resolver_dominio_tienda(fila.get("tienda"), mapa_slugs)
                    or "DOMINIO_DESCONOCIDO"
                )
                if ean:
                    eans_por_mercado[bucket].add(ean)
                    if bucket != "AR" and ean in eans_locales_ar:
                        candidatos_revisables[bucket] += 1
                        eans_candidatos[bucket].add(ean)
                        candidatos_filas_por_dominio[dominio] += 1
                        candidatos_eans_por_dominio[dominio].add(ean)
                por_dominio[dominio][bucket] += 1
            filas_leidas += len(pagina)
            if len(pagina) < page_size:
                break
            offset += len(pagina)
    except Exception as exc:
        error = {"tipo": type(exc).__name__, "detalle": str(exc)[:220]}

    migracion = {"estado": "NO_VERIFICADA", "filas": None}
    try:
        respuesta = (
            cliente.table(tabla_observaciones)
            .select("ean", count="exact")
            .limit(1)
            .execute()
        )
        migracion = {
            "estado": "ACCESIBLE",
            "filas": getattr(respuesta, "count", None),
        }
    except Exception as exc:
        migracion = {
            "estado": "NO_ACCESIBLE_TABLA_AUSENTE_O_PERMISOS",
            "error": type(exc).__name__,
        }

    return {
        "estado_lectura": "PARCIAL" if error else "COMPLETA",
        "filas_leidas": filas_leidas,
        "error_lectura": error,
        "filas_producto_por_mercado": {k: filas_por_mercado.get(k, 0) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
        "eans_unicos_por_mercado": {k: len(eans_por_mercado[k]) for k in ("AR", "INTERNATIONAL", "UNKNOWN")},
        "filas_no_ar_con_contraparte_local_ar": {
            k: candidatos_revisables.get(k, 0) for k in ("INTERNATIONAL", "UNKNOWN")
        },
        "eans_no_ar_con_contraparte_local_ar": {
            k: len(eans_candidatos[k]) for k in ("INTERNATIONAL", "UNKNOWN")
        },
        "dominios_con_registros": [
            {
                "dominio": dominio,
                "filas": sum(conteos.values()),
                "por_mercado": dict(conteos),
                "filas_no_ar_con_contraparte_local_ar": candidatos_filas_por_dominio.get(dominio, 0),
                "eans_no_ar_con_contraparte_local_ar": len(candidatos_eans_por_dominio.get(dominio, set())),
            }
            for dominio, conteos in sorted(
                por_dominio.items(),
                key=lambda item: (
                    -len(candidatos_eans_por_dominio.get(item[0], set())),
                    -candidatos_filas_por_dominio.get(item[0], 0),
                    item[0],
                ),
            )
        ],
        "migracion_observaciones_productos": migracion,
    }


def _markdown_reporte(reporte: Dict[str, Any]) -> str:
    inventario = reporte["inventario_urls"]
    sqlite = reporte["sqlite"]
    supabase = reporte["supabase"]
    lineas = [
        "# Auditoría histórica de mercados",
        "",
        f"- Fecha UTC: {reporte['generado_utc']}",
        f"- Commit: {reporte.get('commit_sha') or 'no informado'}",
        "- Modo: solo lectura (no modifica Supabase ni las SQLite)",
        "",
        "## Inventario de URLs verificadas",
        "",
        f"- Tiendas: **{inventario['dominios']}**",
        f"- URLs con EAN verificado: **{inventario['urls_verificadas']}**",
        f"- Argentina: **{inventario['conteo_por_mercado']['AR']}**",
        f"- Internacional: **{inventario['conteo_por_mercado']['INTERNATIONAL']}**",
        f"- Revisión: **{inventario['conteo_por_mercado']['UNKNOWN']}**",
        f"- Dominios .com sin mercado demostrado: **{len(inventario['dominios_com_desconocidos'])}**",
        "",
        "## SQLite recuperadas del caché",
        "",
        f"- Bases leídas: **{sqlite['bases_leidas']} / {sqlite['archivos_sqlite']}**",
        f"- Filas de productos por mercado: {json.dumps(sqlite['filas_producto_por_mercado'], ensure_ascii=False)}",
        f"- EAN únicos por mercado: {json.dumps(sqlite['eans_unicos_por_mercado'], ensure_ascii=False)}",
        f"- EAN presentes en más de un mercado: **{sqlite['eans_observados_en_mas_de_un_mercado']}**",
        "",
        "## Supabase",
        "",
        f"- Estado de lectura de productos: **{supabase['estado_lectura']}**",
        f"- Filas leídas: **{supabase['filas_leidas']}**",
        f"- Filas por mercado: {json.dumps(supabase.get('filas_producto_por_mercado', {}), ensure_ascii=False)}",
        f"- Filas no argentinas/desconocidas con contraparte local argentina: "
        f"{json.dumps(supabase.get('filas_no_ar_con_contraparte_local_ar', {}), ensure_ascii=False)}",
        f"- EAN candidatos a recuperación: "
        f"{json.dumps(supabase.get('eans_no_ar_con_contraparte_local_ar', {}), ensure_ascii=False)}",
        f"- Tabla de observaciones: **{supabase.get('migracion_observaciones_productos', {}).get('estado', 'NO_VERIFICADA')}**",
        "",
        "## Interpretación",
        "",
        "Los registros UNKNOWN no se consideran extranjeros: simplemente no hay evidencia suficiente para demostrar su mercado. "
        "Los EAN con contraparte argentina son candidatos para una revisión posterior; este informe no cambia ni recupera filas.",
        "",
    ]
    dominios_candidatos = [
        item for item in supabase.get("dominios_con_registros", [])
        if item.get("eans_no_ar_con_contraparte_local_ar", 0) > 0
    ][:15]
    if dominios_candidatos:
        lineas.extend([
            "## Tiendas con EANs candidatos a recuperación",
            "",
            "| Dominio | Filas coincidentes | EAN distintos |",
            "|---|---:|---:|",
        ])
        for item in dominios_candidatos:
            lineas.append(
                f"| {item['dominio']} | "
                f"{item.get('filas_no_ar_con_contraparte_local_ar', 0)} | "
                f"{item.get('eans_no_ar_con_contraparte_local_ar', 0)} |"
            )
        lineas.append("")

    if sqlite["errores"]:
        lineas.extend(["## Errores al leer SQLite", ""])
        for error in sqlite["errores"]:
            lineas.append(f"- {error['archivo']}: {error['error']} — {error['detalle']}")
        lineas.append("")
    if supabase.get("error_lectura"):
        detalle = supabase["error_lectura"].get("detalle", "sin detalle")
        lineas.extend(["## Estado de acceso a Supabase", "", f"- {detalle}", ""])
    return "\n".join(lineas)


def ejecutar_auditoria(root: Path, output_dir: Path) -> Dict[str, Any]:
    archivo_urls = root / "urls_con_ean_verificado.json"
    if not archivo_urls.is_file():
        raise FileNotFoundError(f"No se encontró {archivo_urls}")
    datos_urls = json.loads(archivo_urls.read_text(encoding="utf-8"))

    # Solo lectura: cargar mapa remoto/local; no se llama a guardar_mapa_mercados.
    mapa_mercados = cargar_mapa_mercados(remoto=True)
    mapa_slugs = construir_mapa_slug_a_dominio(root, datos_urls)
    inventario = auditar_inventario_urls(datos_urls, mapa_mercados)

    db_paths = glob.glob(str(root / OUT_DIR / "datos_*.db"))
    sqlite_reporte = auditar_bases_locales(db_paths, mapa_slugs, mapa_mercados)
    eans_locales_ar = sqlite_reporte.pop("_eans_ar")

    if SUPABASE_URL and SUPABASE_KEY:
        try:
            from supabase import create_client
            cliente = create_client(SUPABASE_URL, SUPABASE_KEY)
            supabase_reporte = auditar_supabase(
                cliente, mapa_slugs, mapa_mercados, eans_locales_ar
            )
        except Exception as exc:
            supabase_reporte = {
                "estado_lectura": "NO_DISPONIBLE",
                "filas_leidas": 0,
                "error_lectura": {"tipo": type(exc).__name__, "detalle": str(exc)[:220]},
            }
    else:
        supabase_reporte = {
            "estado_lectura": "NO_CONFIGURADO",
            "filas_leidas": 0,
            "error_lectura": {"detalle": "Faltan SUPABASE_URL o SUPABASE_KEY."},
        }

    reporte = {
        "schema_version": 1,
        "generado_utc": datetime.now(timezone.utc).isoformat(),
        "commit_sha": os.getenv("GITHUB_SHA", ""),
        "run_id": os.getenv("GITHUB_RUN_ID", ""),
        "solo_lectura": True,
        "inventario_urls": inventario,
        "sqlite": sqlite_reporte,
        "supabase": supabase_reporte,
        "limitaciones": [
            "Los dominios .com sin override o evidencia histórica suficiente quedan en UNKNOWN.",
            "No se inspecciona ni modifica el historial de versiones remoto de Supabase.",
            "Las coincidencias EAN entre Supabase y SQLite son candidatos, no una autorización de restauración.",
            "Los archivos SQLite se abren con mode=ro y Supabase se consulta mediante SELECT/GET.",
        ],
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "auditoria_historica_mercados.json"
    md_path = output_dir / "auditoria_historica_mercados.md"
    json_path.write_text(json.dumps(reporte, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_markdown_reporte(reporte), encoding="utf-8")

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(_markdown_reporte(reporte))

    print(_markdown_reporte(reporte), flush=True)
    print(f"[AUDITORIA] JSON: {json_path}", flush=True)
    print(f"[AUDITORIA] Markdown: {md_path}", flush=True)
    return reporte


def main() -> None:
    parser = argparse.ArgumentParser(description="Audita mercados históricos en modo solo lectura.")
    parser.add_argument("--root", default=".", help="Directorio raíz del repositorio.")
    parser.add_argument("--output", default="audit_output", help="Directorio de salida del informe.")
    args = parser.parse_args()
    ejecutar_auditoria(Path(args.root).resolve(), Path(args.output).resolve())


if __name__ == "__main__":
    main()
