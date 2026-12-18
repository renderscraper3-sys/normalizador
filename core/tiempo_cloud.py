from __future__ import annotations

import os
import time
from config import EN_CLOUD, MARGEN_CIERRE_SEG, MAX_RUNTIME_MIN

# El epoch se hereda por os.execv y por los subprocesos del supervisor.
# De este modo un auto-reinicio del Guardián no renueva la ventana de GitHub Actions.
try:
    _INICIO_PIPELINE_EPOCH = float(os.environ.setdefault("PIPELINE_START_EPOCH", str(time.time())))
except (TypeError, ValueError):
    _INICIO_PIPELINE_EPOCH = time.time()
    os.environ["PIPELINE_START_EPOCH"] = str(_INICIO_PIPELINE_EPOCH)


def segundos_transcurridos() -> int:
    return max(0, int(time.time() - _INICIO_PIPELINE_EPOCH))


def segundos_restantes() -> int:
    if MAX_RUNTIME_MIN <= 0:
        return 999_999
    limite_seg = MAX_RUNTIME_MIN * 60
    return max(0, limite_seg - segundos_transcurridos())


def debe_iniciar_cierre_limpio() -> bool:
    if MAX_RUNTIME_MIN <= 0:
        return False
    return segundos_restantes() <= MARGEN_CIERRE_SEG


def timeout_fusible_cierre_seg() -> int:
    """Tiempo máximo del cierre antes de forzar salida por bloqueo real.

    El fusible debe permitir completar la sincronización/backup después de consumir
    el margen de cierre de la ventana cloud. El workflow de Actions conserva además
    su timeout externo como límite duro.
    """
    return max(300, int(MARGEN_CIERRE_SEG) + 180)


def resumen_tiempo() -> str:
    trans_m = segundos_transcurridos() // 60
    if MAX_RUNTIME_MIN <= 0:
        return f"{trans_m}m activos (sin límite)"
    rest_m = segundos_restantes() // 60
    modo = "CLOUD" if EN_CLOUD else "LOCAL"
    return f"[{modo}] {trans_m}m usados | {rest_m}m restantes (tope {MAX_RUNTIME_MIN}m)"