from __future__ import annotations

import hashlib
import html
import json
import os
import tempfile
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from config import OUT_DIR

RUTA_USO = os.getenv("GEMINI_USAGE_FILE", os.path.join(OUT_DIR, "gemini_usage_daily.json"))
ZONA_CUOTA = ZoneInfo("America/Los_Angeles")
ZONA_LOCAL = ZoneInfo("America/Argentina/Buenos_Aires")


def _leer_json() -> dict[str, Any]:
    try:
        with open(RUTA_USO, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _actualizar(mutador) -> dict[str, Any]:
    os.makedirs(os.path.dirname(os.path.abspath(RUTA_USO)), exist_ok=True)
    lock_path = RUTA_USO + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = _leer_json()
            mutador(data)
            fd, temporal = tempfile.mkstemp(prefix="gemini-usage-", dir=os.path.dirname(os.path.abspath(RUTA_USO)))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporal, RUTA_USO)
            finally:
                if os.path.exists(temporal):
                    os.remove(temporal)
            return data
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _proyectos_configurados() -> dict[str, str]:
    try:
        value = json.loads(os.getenv("GEMINI_PROJECT_MAP", "{}") or "{}")
        return {str(k): str(v).strip() for k, v in value.items() if str(v).strip()} if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _limites_rpd() -> dict[str, dict[str, int]]:
    try:
        value = json.loads(os.getenv("GEMINI_RPD_LIMITS", "{}") or "{}")
        if not isinstance(value, dict):
            return {}
        result = {}
        for project, models in value.items():
            if isinstance(models, dict):
                result[str(project)] = {
                    str(model): int(limit) for model, limit in models.items()
                    if str(limit).isdigit() and int(limit) > 0
                }
        return result
    except (ValueError, TypeError):
        return {}


def resolver_proyecto(nombre_variable: str, api_key: str) -> str:
    """Agrupa keys del mismo proyecto solo cuando el usuario declara el mapeo."""
    project = _proyectos_configurados().get(nombre_variable)
    if project:
        return project
    huella = hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:10]
    return f"sin_asignar:{nombre_variable}:{huella}"


def registrar_intento(nombre_variable: str, api_key: str, modelo: str, motivo: str = "no_especificado") -> str:
    project = resolver_proyecto(nombre_variable, api_key)
    now = datetime.now(ZONA_CUOTA)
    day = now.date().isoformat()

    def mutate(data):
        days = data.setdefault("days", {})
        entry = days.setdefault(day, {}).setdefault("projects", {}).setdefault(project, {}).setdefault(
            modelo, {"requests": 0, "success": 0, "tokens_in": 0, "tokens_out": 0, "errors_429": 0}
        )
        entry["requests"] = int(entry.get("requests", 0)) + 1
        motivos = entry.setdefault("by_reason", {})
        motivos[motivo] = int(motivos.get(motivo, 0)) + 1
        data["updated_at"] = now.isoformat()

    _actualizar(mutate)
    return project


def registrar_exito(project: str, modelo: str, tokens_in: int, tokens_out: int) -> None:
    day = datetime.now(ZONA_CUOTA).date().isoformat()

    def mutate(data):
        entry = data.setdefault("days", {}).setdefault(day, {}).setdefault("projects", {}).setdefault(
            project, {}
        ).setdefault(modelo, {"requests": 0, "success": 0, "tokens_in": 0, "tokens_out": 0, "errors_429": 0})
        entry["success"] = int(entry.get("success", 0)) + 1
        entry["tokens_in"] = int(entry.get("tokens_in", 0)) + max(0, int(tokens_in))
        entry["tokens_out"] = int(entry.get("tokens_out", 0)) + max(0, int(tokens_out))

    _actualizar(mutate)


def registrar_429(project: str, modelo: str) -> None:
    day = datetime.now(ZONA_CUOTA).date().isoformat()

    def mutate(data):
        entry = data.setdefault("days", {}).setdefault(day, {}).setdefault("projects", {}).setdefault(
            project, {}
        ).setdefault(modelo, {"requests": 0, "success": 0, "tokens_in": 0, "tokens_out": 0, "errors_429": 0})
        entry["errors_429"] = int(entry.get("errors_429", 0)) + 1

    _actualizar(mutate)


def proximo_reinicio() -> datetime:
    now = datetime.now(ZONA_CUOTA)
    tomorrow = now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=ZONA_CUOTA)


def obtener_reporte_diario() -> str:
    now = datetime.now(ZONA_CUOTA)
    day = now.date().isoformat()
    data = _leer_json()
    projects = data.get("days", {}).get(day, {}).get("projects", {})
    limits = _limites_rpd()
    reset_local = proximo_reinicio().astimezone(ZONA_LOCAL).strftime("%d/%m %H:%M ART")
    lines = [
        "📊 <b>Consumo diario Gemini</b>",
        f"📅 Día de cuota: {day} (hora del Pacífico)",
        f"🔄 Reinicio diario estimado: {reset_local}",
        "Los contadores son solicitudes observadas por este worker; AI Studio no expone una API pública de cuota restante.",
    ]
    if not projects:
        lines.append("Todavía no hay solicitudes registradas hoy.")
    for project, models in sorted(projects.items()):
        configured = not project.startswith("sin_asignar:")
        project_label = project if configured else "Proyecto sin mapear · " + project.split(":")[1]
        lines.append(f"\n<b>{project_label}</b>")
        for model, stats in sorted(models.items()):
            model = html.escape(str(model))
            requests = int(stats.get("requests", 0))
            limit = limits.get(project, {}).get(model)
            percent = f"{min(999.9, requests * 100 / limit):.1f}%" if limit else "N/D"
            limit_text = f"{requests}/{limit} RPD" if limit else f"{requests} solicitudes · límite no configurado"
            lines.append(
                f"• {model}: <b>{percent}</b> ({limit_text}) | OK {int(stats.get('success', 0))} "
                f"| 429 {int(stats.get('errors_429', 0))} | tokens {int(stats.get('tokens_in', 0)):,} in / "
                f"{int(stats.get('tokens_out', 0)):,} out"
            )
    if not limits:
        lines.append("\n⚙️ Para mostrar porcentaje RPD, configurar GEMINI_PROJECT_MAP y GEMINI_RPD_LIMITS con los límites visibles en AI Studio.")
    return "\n".join(lines)
