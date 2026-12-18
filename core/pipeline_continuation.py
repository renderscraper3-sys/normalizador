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
) -> dict[str, Any]:
    """Escribe un manifiesto atómico para decidir si debe iniciarse otro workflow.

    Solo marca continuidad cuando la cola persistida tiene elementos pendientes.
    El workflow posterior, además, exige que el cierre anterior haya sido exitoso.
    """
    total_pendientes = max(0, int(pendientes))
    estado: dict[str, Any] = {
        "continuar": total_pendientes > 0,
        "pendientes": total_pendientes,
        "motivo": str(motivo or ""),
        "run_id": os.environ.get("GITHUB_RUN_ID") or None,
        "run_number": os.environ.get("GITHUB_RUN_NUMBER") or None,
        "generado_en_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }

    destino = os.path.abspath(
        ruta or os.environ.get("PIPELINE_CONTINUATION_FILE", "pipeline_continuation.json")
    )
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
