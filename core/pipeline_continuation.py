"""Persistencia del estado de continuidad entre ejecuciones cloud."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from typing import Any


def escribir_estado_continuacion(
    pendientes: int,
    motivo: str = "",
    ruta: str | None = None,
    pendientes_generacion: int | None = None,
    pendientes_scraping: int | None = None,
    continuar: bool | None = None,
    retry_after_epoch: float | None = None,
) -> dict[str, Any]:
    """Escribe un manifiesto atómico para continuar tanto generación como scraping.

    Si el cierre del supervisor no informa pendientes de generación, conserva
    tanto su cantidad como una pausa explícita por cuota Gemini.
    """
    destino = os.path.abspath(
        ruta or os.environ.get("PIPELINE_CONTINUATION_FILE", "pipeline_continuation.json")
    )
    previo: dict[str, Any] = {}
    if pendientes_generacion is None or continuar is None or retry_after_epoch is None:
        try:
            with open(destino, "r", encoding="utf-8") as archivo:
                cargado = json.load(archivo)
                if isinstance(cargado, dict):
                    previo = cargado
        except (OSError, ValueError, TypeError):
            previo = {}

    generacion = pendientes_generacion
    if generacion is None:
        generacion = int(previo.get("pendientes_generacion", 0) or 0)
    total_generacion = max(0, int(generacion or 0))
    total_scraping = max(
        0,
        int(pendientes if pendientes_scraping is None else pendientes_scraping),
    )
    total_pendientes = total_generacion + total_scraping

    retry_epoch = (
        float(retry_after_epoch)
        if retry_after_epoch is not None
        else float(previo.get("retry_after_epoch", 0) or 0)
    )
    if continuar is None:
        # Si el supervisor agrega trabajo de scraping, siempre debe continuar.
        # Si solo queda generación bloqueada por cuota, respeta la pausa del worker.
        continuar_final = total_scraping > 0 or (
            total_generacion > 0 and previo.get("continuar") is not False
        )
    else:
        continuar_final = bool(continuar) and total_pendientes > 0

    estado: dict[str, Any] = {
        "continuar": continuar_final,
        "pendientes": total_pendientes,
        "pendientes_generacion": total_generacion,
        "pendientes_scraping": total_scraping,
        "retry_after_epoch": retry_epoch,
        "retry_after_seconds": max(0, int(retry_epoch - time.time())) if retry_epoch else 0,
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


def continuacion_elegible(estado: Any, ahora: float | None = None) -> bool:
    """Indica si el manifiesto permite despachar otra ventana cloud.

    Un retry_after_epoch futuro bloquea la continuación. Los manifiestos legacy
    que solo contienen retry_after_seconds positivo se bloquean de forma
    conservadora y requieren un dispatch manual, porque ese contador puede estar
    desactualizado al restaurarse desde un artifact/cache.
    """
    if not isinstance(estado, dict):
        return False
    try:
        pendientes = max(0, int(estado.get("pendientes", 0) or 0))
    except (TypeError, ValueError):
        return False
    if estado.get("continuar") is not True or pendientes <= 0:
        return False
    instante = time.time() if ahora is None else float(ahora)
    retry_epoch = estado.get("retry_after_epoch")
    if retry_epoch not in (None, "", 0, 0.0):
        try:
            if float(retry_epoch) > instante:
                return False
        except (TypeError, ValueError):
            return False
    elif estado.get("retry_after_seconds"):
        try:
            if float(estado.get("retry_after_seconds") or 0) > 0:
                return False
        except (TypeError, ValueError):
            return False
    return True
