from __future__ import annotations

import glob
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict

from config import OUT_DIR
from core.metricas_corrida import RUN_ID


def _contar_db(ruta: str) -> Dict[str, Any]:
    resultado: Dict[str, Any] = {
        "archivo": os.path.basename(ruta),
        "existe": os.path.exists(ruta),
        "productos": 0,
        "urls_visitadas": 0,
        "pendientes_supabase": None,
        "sincronizados_supabase": None,
        "ultima_escritura_segundos": None,
        "error": "",
    }
    if not resultado["existe"]:
        return resultado

    try:
        resultado["ultima_escritura_segundos"] = max(
            0, int(datetime.now().timestamp() - os.path.getmtime(ruta))
        )
        uri = "file:" + os.path.abspath(ruta) + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        tablas = {
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "productos" in tablas:
            resultado["productos"] = int(
                conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            )
            columnas = {
                row[1] for row in conn.execute("PRAGMA table_info(productos)").fetchall()
            }
            if "sincronizado_supabase" in columnas:
                resultado["sincronizados_supabase"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 1"
                    ).fetchone()[0]
                )
                resultado["pendientes_supabase"] = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM productos WHERE COALESCE(sincronizado_supabase, 0) = 0"
                    ).fetchone()[0]
                )
        if "urls_visitadas" in tablas:
            resultado["urls_visitadas"] = int(
                conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            )
        conn.close()
    except Exception as exc:
        resultado["error"] = f"{type(exc).__name__}: {str(exc)[:220]}"
    return resultado


def generar_diagnostico_scrapers(directorio: str | None = None) -> Dict[str, Any]:
    """Escribe un snapshot legible de DB, cobertura de URLs y pendientes de sincronización."""
    carpeta = directorio or OUT_DIR
    bases = sorted(glob.glob(os.path.join(carpeta, "datos_*.db")))
    detalles = [_contar_db(ruta) for ruta in bases]
    resumen = {
        "run_id": RUN_ID,
        "generado_en": datetime.now(timezone.utc).isoformat(),
        "bases_detectadas": len(detalles),
        "bases_con_productos": sum(1 for item in detalles if item["productos"] > 0),
        "productos_locales": sum(int(item["productos"]) for item in detalles),
        "urls_visitadas": sum(int(item["urls_visitadas"]) for item in detalles),
        "productos_pendientes_supabase": sum(
            int(item["pendientes_supabase"] or 0)
            for item in detalles if item["pendientes_supabase"] is not None
        ),
        "bases_con_error_lectura": sum(1 for item in detalles if item["error"]),
        "bases": detalles,
    }
    seguro = "".join(c if c.isalnum() or c in "._-" else "_" for c in RUN_ID)
    destino = os.path.join(carpeta, f"diagnostico_scrapers_{seguro}.json")
    temporal = destino + ".tmp"
    os.makedirs(carpeta, exist_ok=True)
    try:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(resumen, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, destino)
    finally:
        if os.path.exists(temporal):
            try:
                os.remove(temporal)
            except OSError:
                pass
    return resumen
