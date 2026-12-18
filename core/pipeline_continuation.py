"""Persistencia del estado de continuidad entre ejecuciones cloud."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any


def escribir_estado_continuacion(
    pendientes: int,
    motivo: str = "",
    ruta: str | None = None,
    pendientes_generacion: int | None = None,
    pendientes_scraping: int | None = None,
) -> dict[str, Any]:
    """Escribe un manifiesto atómico para continuar tanto generación como scraping.

    Si el cierre del supervisor no informa pendientes de generación, conserva los
    que haya registrado el worker al alcanzar el límite de tiempo.
    """
    destino = os.path.abspath(
        ruta or os.environ.get("PIPELINE_CONTINUATION_FILE", "pipeline_continuation.json")
    )
    generacion = pendientes_generacion
    if generacion is None:
        try:
            with open(destino, "r", encoding="utf-8") as previo:
                generacion = int(json.load(previo).get("pendientes_generacion", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            generacion = 0
    total_generacion = max(0, int(generacion or 0))
    total_scraping = max(
        0,
        int(pendientes if pendientes_scraping is None else pendientes_scraping),
    )
    total_pendientes = total_generacion + total_scraping
    estado: dict[str, Any] = {
        "continuar": total_pendientes > 0,
        "pendientes": total_pendientes,
        "pendientes_generacion": total_generacion,
        "pendientes_scraping": total_scraping,
        "motivo": str(motivo or ""),
        "run_id": os.environ.get("GITHUB_RUN_ID") or None,
        "run_number": os.environ.get("GITHUB_RUN_NUMBER") or None,
        "generado_en_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    directorio = os.path.dirname(destino)
    os.makedirs(directorio, exist_ok=True)
    temporal = destino + ".tmp"
    try:
        with open(temporal, "w", encoding="utf-8") as archivo:
            json.dump(estado, archivo, ensure_ascii=False, indent=2)
        os.replace(temporal, destino)
    except Exception:
        try:
            if os.path.exists(temporal):
                os.remove(temporal)
        except OSError:
            pass
        raise

    return estado


def reencolar_activos_al_final(
    cola_actual: list[str],
    activos: list[str],
) -> list[str]:
    """Conserva primero los pendientes y rota los procesos pausados al final.

    Así, un scraper que necesita varias ventanas para terminar no puede ocupar
    permanentemente los mismos slots delante de tiendas que aún no empezaron.
    """
    activos_unicos = list(dict.fromkeys(str(d) for d in activos if str(d)))
    activos_set = set(activos_unicos)
    pendientes = [
        str(d) for d in cola_actual
        if str(d) and str(d) not in activos_set
    ]
    return list(dict.fromkeys(pendientes + activos_unicos))
