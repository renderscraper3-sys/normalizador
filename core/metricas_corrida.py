from __future__ import annotations

import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator

from config import OUT_DIR

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

_LOCK = threading.RLock()


def _obtener_id_corrida() -> str:
    run_id = str(os.getenv("GITHUB_RUN_ID", "")).strip()
    if run_id:
        attempt = str(os.getenv("GITHUB_RUN_ATTEMPT", "1")).strip() or "1"
        return f"github-{run_id}-attempt-{attempt}"
    local_id = str(os.getenv("PIPELINE_RUN_ID", "")).strip()
    if not local_id:
        local_id = uuid.uuid4().hex
        os.environ["PIPELINE_RUN_ID"] = local_id
    return f"local-{local_id}"


RUN_ID = _obtener_id_corrida()
_RUN_ID_SAFE = re.sub(r"[^a-zA-Z0-9_.-]", "_", RUN_ID)
METRICS_FILE = os.getenv(
    "PIPELINE_METRICS_FILE",
    os.path.join(OUT_DIR, f"metricas_corrida_{_RUN_ID_SAFE}.json"),
)


def _metricas_vacias() -> Dict[str, Any]:
    return {
        "run_id": RUN_ID,
        "gemini": {"llamadas": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0},
        "supabase": {"filas_subidas": 0, "filas_actualizadas": 0, "filas_repetidas": 0, "filas_existentes_otros": 0, "filas_marcadas_sincronizadas": 0, "filas_rechazadas_calidad": 0, "filas_mercado_desconocido": 0, "filas_fuera_ar": 0, "lotes_enviados": 0},
        "guardian": {"reparaciones_por_tienda": {}, "firmas_reparacion": {}},
    }


@contextmanager
def _bloqueo_archivo() -> Iterator[None]:
    os.makedirs(os.path.dirname(os.path.abspath(METRICS_FILE)), exist_ok=True)
    with open(METRICS_FILE + ".lock", "a+", encoding="utf-8") as lock_file:
        if fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _leer_metricas() -> Dict[str, Any]:
    data = _metricas_vacias()
    try:
        with open(METRICS_FILE, "r", encoding="utf-8") as f:
            guardadas = json.load(f)
        if isinstance(guardadas, dict) and guardadas.get("run_id") == RUN_ID:
            for seccion in ("gemini", "supabase", "guardian"):
                if isinstance(guardadas.get(seccion), dict):
                    data[seccion].update(guardadas[seccion])
    except (OSError, ValueError, TypeError):
        pass
    return data


def _guardar_metricas(data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(METRICS_FILE)), exist_ok=True)
    temporal = f"{METRICS_FILE}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, METRICS_FILE)
    finally:
        if os.path.exists(temporal):
            try:
                os.remove(temporal)
            except OSError:
                pass


def obtener_metricas_corrida() -> Dict[str, Any]:
    with _LOCK:
        with _bloqueo_archivo():
            return _leer_metricas()


def incrementar_metricas_corrida(seccion: str, incrementos: Dict[str, int]) -> Dict[str, Any]:
    if seccion not in {"gemini", "supabase"}:
        raise ValueError(f"Sección de métricas no permitida: {seccion}")
    with _LOCK:
        with _bloqueo_archivo():
            data = _leer_metricas()
            for clave, valor in incrementos.items():
                data[seccion][clave] = int(data[seccion].get(clave, 0)) + int(valor)
            _guardar_metricas(data)
            return data


def reservar_reparacion_guardian(
    dominio: str,
    huella: str,
    max_por_tienda: int = 2,
    max_misma_huella: int = 1,
) -> bool:
    """Limita reparaciones repetidas por tienda y firma, incluso tras execv."""
    tienda = str(dominio or "__GENERAL__").strip().lower() or "__GENERAL__"
    firma = f"{tienda}:{str(huella or 'sin-huella')}"
    with _LOCK:
        with _bloqueo_archivo():
            data = _leer_metricas()
            guardian = data["guardian"]
            por_tienda = guardian.setdefault("reparaciones_por_tienda", {})
            firmas = guardian.setdefault("firmas_reparacion", {})
            cuenta_tienda = int(por_tienda.get(tienda, 0))
            cuenta_firma = int(firmas.get(firma, 0))
            if cuenta_tienda >= max(1, int(max_por_tienda)):
                return False
            if cuenta_firma >= max(1, int(max_misma_huella)):
                return False
            por_tienda[tienda] = cuenta_tienda + 1
            firmas[firma] = cuenta_firma + 1
            _guardar_metricas(data)
            return True
