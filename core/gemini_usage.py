from __future__ import annotations

import hashlib
import html
import json
import os
import re
import tempfile
import time
from datetime import datetime, time as dt_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

from config import OUT_DIR

RUTA_USO = os.getenv("GEMINI_USAGE_FILE", os.path.join(OUT_DIR, "gemini_usage_daily.json"))
RUTA_EVENTOS = os.getenv("GEMINI_REQUESTS_LOG", os.path.join(OUT_DIR, "gemini_requests.jsonl"))
ZONA_CUOTA = ZoneInfo("America/Los_Angeles")
ZONA_LOCAL = ZoneInfo("America/Argentina/Buenos_Aires")
MAX_EVENTOS_JSONL = max(100, int(os.getenv("GEMINI_MAX_LOG_EVENTS", "10000")))
MAX_PROMPT_LOG_CHARS = max(1000, int(os.getenv("GEMINI_MAX_PROMPT_LOG_CHARS", "100000")))


def _leer_json() -> dict[str, Any]:
    try:
        with open(RUTA_USO, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _actualizar(mutador) -> dict[str, Any]:
    carpeta = os.path.dirname(os.path.abspath(RUTA_USO))
    os.makedirs(carpeta, exist_ok=True)
    with open(RUTA_USO + ".lock", "a+", encoding="utf-8") as lock:
        if fcntl is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            data = _leer_json()
            mutador(data)
            fd, temporal = tempfile.mkstemp(prefix="gemini-usage-", dir=carpeta)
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
        return {
            str(project): {
                str(model): int(limit) for model, limit in models.items()
                if str(limit).isdigit() and int(limit) > 0
            }
            for project, models in value.items() if isinstance(models, dict)
        }
    except (ValueError, TypeError):
        return {}


def huella_api_key(api_key: str) -> str:
    return hashlib.sha256(str(api_key).encode("utf-8")).hexdigest()[:12]


def resolver_proyecto(nombre_variable: str, api_key: str) -> str:
    project = _proyectos_configurados().get(nombre_variable)
    if project:
        return project
    return f"sin_asignar:{nombre_variable}:{huella_api_key(api_key)}"


def _dia_y_ahora():
    now = datetime.now(ZONA_CUOTA)
    return now.date().isoformat(), now


def _entrada(data: dict[str, Any], day: str, project: str, model: str) -> dict[str, Any]:
    return data.setdefault("days", {}).setdefault(day, {}).setdefault("projects", {}).setdefault(
        project, {}
    ).setdefault(model, {
        "requests": 0, "success": 0, "errors_429": 0, "errors_other": 0,
        "tokens_in": 0, "tokens_out": 0, "quota_counted_estimate": 0,
        "quota_count_unknown": 0, "by_reason": {}, "by_key": {},
    })


def _entrada_key(entry: dict[str, Any], key_id: str) -> dict[str, Any]:
    return entry.setdefault("by_key", {}).setdefault(key_id, {
        "requests": 0, "success": 0, "errors_429": 0, "errors_other": 0,
        "tokens_in": 0, "tokens_out": 0, "quota_counted_estimate": 0,
        "quota_count_unknown": 0, "by_reason": {},
    })


def _evento_base(nombre_variable: str, api_key: str, modelo: str, motivo: str, **extra) -> dict[str, Any]:
    now_utc = datetime.now(ZoneInfo("UTC"))
    return {
        "timestamp_utc": now_utc.isoformat(),
        "timestamp_pacific": now_utc.astimezone(ZONA_CUOTA).isoformat(),
        "quota_day_pacific": now_utc.astimezone(ZONA_CUOTA).date().isoformat(),
        "api_key_variable": nombre_variable,
        "api_key_fingerprint": huella_api_key(api_key),
        "project": resolver_proyecto(nombre_variable, api_key),
        "model": modelo,
        "reason": motivo or "no_especificado",
        **extra,
    }


def _redact_text(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"(?i)(AIza[0-9A-Za-z_-]{20,})", "[API_KEY_REDACTED]", text)
    text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._-]+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)(api[_-]?key[=:]\s*)[A-Za-z0-9._-]{16,}", r"\1[REDACTED]", text)
    return text


def _append_event(event: dict[str, Any], prompt: str = "") -> None:
    carpeta = os.path.dirname(os.path.abspath(RUTA_EVENTOS))
    os.makedirs(carpeta, exist_ok=True)
    event = dict(event)
    log_content = os.getenv("GEMINI_LOG_PROMPTS", "0").strip().lower() in {"1", "true", "yes", "si"}
    if prompt and log_content:
        safe_prompt = _redact_text(prompt)
        event["prompt_text"] = safe_prompt[:MAX_PROMPT_LOG_CHARS]
        event["prompt_truncated"] = len(safe_prompt) > MAX_PROMPT_LOG_CHARS
    if event.get("response_text") and log_content:
        safe_response = _redact_text(event["response_text"])
        event["response_text"] = safe_response[:MAX_PROMPT_LOG_CHARS]
        event["response_truncated"] = len(safe_response) > MAX_PROMPT_LOG_CHARS
    else:
        event.pop("response_text", None)
    if event.get("error"):
        event["error"] = _redact_text(event["error"])[:1200]
    line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    with open(RUTA_EVENTOS, "a", encoding="utf-8") as f:
        f.write(line + "\n")

def registrar_intento(
    nombre_variable: str, api_key: str, modelo: str,
    motivo: str = "no_especificado", prompt: str = "",
    attempt: int = 0, max_attempts: int = 0,
) -> str:
    project = resolver_proyecto(nombre_variable, api_key)
    day, now = _dia_y_ahora()
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest() if prompt else ""
    event = _evento_base(
        nombre_variable, api_key, modelo, motivo, status="request_started",
        attempt=attempt, max_attempts=max_attempts,
        prompt_chars=len(prompt), prompt_sha256=prompt_hash,
    )

    def mutate(data):
        entry = _entrada(data, day, project, modelo)
        key = _entrada_key(entry, event["api_key_fingerprint"])
        for target in (entry, key):
            target["requests"] = int(target.get("requests", 0)) + 1
            reasons = target.setdefault("by_reason", {})
            reasons[motivo or "no_especificado"] = int(reasons.get(motivo or "no_especificado", 0)) + 1
        data["updated_at"] = now.isoformat()

    _actualizar(mutate)
    _append_event(event, prompt=prompt)
    return project


def _registrar_resultado(
    project: str, modelo: str, nombre_variable: str, api_key: str,
    status: str, tokens_in: int = 0, tokens_out: int = 0,
    elapsed_ms: int = 0, motivo: str = "no_especificado",
    retry_after_seconds: int = 0, error: str = "",
    prompt_chars: int = 0, prompt_sha256: str = "",
    response_chars: int = 0, quota_type: str = "", response_text: str = "",
) -> None:
    day, now = _dia_y_ahora()
    key_id = huella_api_key(api_key)
    event = _evento_base(
        nombre_variable, api_key, modelo, motivo, status=status,
        tokens_in=max(0, int(tokens_in)), tokens_out=max(0, int(tokens_out)),
        elapsed_ms=max(0, int(elapsed_ms)), retry_after_seconds=max(0, int(retry_after_seconds)),
        quota_type=quota_type, prompt_chars=int(prompt_chars), prompt_sha256=prompt_sha256,
        response_chars=int(response_chars), error=str(error or "")[:1200],
        response_text=str(response_text or ""),
    )

    def mutate(data):
        entry = _entrada(data, day, project, modelo)
        key = _entrada_key(entry, key_id)
        if status == "success":
            for target in (entry, key):
                target["success"] = int(target.get("success", 0)) + 1
                target["tokens_in"] = int(target.get("tokens_in", 0)) + max(0, int(tokens_in))
                target["tokens_out"] = int(target.get("tokens_out", 0)) + max(0, int(tokens_out))
                target["quota_counted_estimate"] = int(target.get("quota_counted_estimate", 0)) + 1
        elif status == "http_429":
            for target in (entry, key):
                target["errors_429"] = int(target.get("errors_429", 0)) + 1
        else:
            for target in (entry, key):
                target["errors_other"] = int(target.get("errors_other", 0)) + 1
                if status == "http_400" or status.startswith("http_5"):
                    target["quota_counted_estimate"] = int(target.get("quota_counted_estimate", 0)) + 1
                elif status in {"timeout", "error", "http_408", "transient_server_error"}:
                    target["quota_count_unknown"] = int(target.get("quota_count_unknown", 0)) + 1
        data["updated_at"] = now.isoformat()

    _actualizar(mutate)
    _append_event(event)


def registrar_exito(
    project: str, modelo: str, tokens_in: int, tokens_out: int,
    nombre_variable: str = "", api_key: str = "", elapsed_ms: int = 0,
    motivo: str = "no_especificado", prompt_chars: int = 0,
    prompt_sha256: str = "", response_chars: int = 0, response_text: str = "",
) -> None:
    _registrar_resultado(
        project, modelo, nombre_variable, api_key, "success",
        tokens_in, tokens_out, elapsed_ms, motivo,
        prompt_chars=prompt_chars, prompt_sha256=prompt_sha256,
        response_chars=response_chars, response_text=response_text,
    )


def registrar_429(
    project: str, modelo: str, nombre_variable: str = "", api_key: str = "",
    retry_after_seconds: int = 0, elapsed_ms: int = 0,
    motivo: str = "no_especificado", error: str = "",
    prompt_chars: int = 0, prompt_sha256: str = "", quota_type: str = "",
) -> None:
    _registrar_resultado(
        project, modelo, nombre_variable, api_key, "http_429",
        elapsed_ms=elapsed_ms, motivo=motivo, retry_after_seconds=retry_after_seconds,
        error=error, prompt_chars=prompt_chars, prompt_sha256=prompt_sha256,
        quota_type=quota_type,
    )


def registrar_error(
    project: str, modelo: str, nombre_variable: str = "", api_key: str = "",
    status: str = "error", elapsed_ms: int = 0, motivo: str = "no_especificado",
    error: str = "", prompt_chars: int = 0, prompt_sha256: str = "",
) -> None:
    _registrar_resultado(
        project, modelo, nombre_variable, api_key, status,
        elapsed_ms=elapsed_ms, motivo=motivo, error=error,
        prompt_chars=prompt_chars, prompt_sha256=prompt_sha256,
    )


def _retry_info_seconds(message: str) -> int:
    text = str(message or "")
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(?P<s>\d+(?:\.\d+)?)s", text, re.I)
    if match:
        return max(1, int(float(match.group("s"))))
    match = re.search(r"Please retry in\s+(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?P<s>\d+(?:\.\d+)?)s", text, re.I)
    if match:
        return max(1, int(match.group("h") or 0) * 3600 + int(match.group("m") or 0) * 60 + float(match.group("s") or 0))
    return 0


def proximo_reinicio() -> datetime:
    now = datetime.now(ZONA_CUOTA)
    tomorrow = now.date() + timedelta(days=1)
    return datetime.combine(tomorrow, dt_time.min, tzinfo=ZONA_CUOTA)


def calcular_cooldown_429(mensaje: str, ahora: datetime | None = None) -> tuple[int, str, datetime]:
    """Respeta RetryInfo; para RPD usa el próximo 00:00 PT, no una pausa fija de horas."""
    texto = str(mensaje or "")
    ahora = (ahora or datetime.now(ZONA_CUOTA)).astimezone(ZONA_CUOTA)
    retry = _retry_info_seconds(texto)
    diario = bool(re.search(r"PerDay|requests? per day|daily.{0,30}quota|RPD|per.day", texto, re.I))
    reset = datetime.combine(ahora.date() + timedelta(days=1), dt_time.min, tzinfo=ZONA_CUOTA)
    hasta_reset = max(1, int((reset - ahora).total_seconds()))
    # Los límites RPM/TPM suelen traer RetryInfo corto. Un RetryInfo de varias
    # horas sin quotaId diario se trata como probable RPD y no puede atravesar
    # el reinicio documentado de medianoche PT.
    if diario or (retry >= 3600 and hasta_reset < retry):
        segundos = min(retry, hasta_reset) if retry else hasta_reset
        tipo = "RPD_midnight_pacific" if diario else "long_retry_capped_at_midnight_pacific"
        return segundos, tipo, ahora + timedelta(seconds=segundos)
    if retry:
        return retry, "RetryInfo", ahora + timedelta(seconds=retry)
    return 60, "fallback_60s_sin_retry_info", ahora + timedelta(seconds=60)


def obtener_reporte_diario() -> str:
    now = datetime.now(ZONA_CUOTA)
    day = now.date().isoformat()
    projects = _leer_json().get("days", {}).get(day, {}).get("projects", {})
    limits = _limites_rpd()
    reset_pt = proximo_reinicio()
    reset_local = reset_pt.astimezone(ZONA_LOCAL).strftime("%d/%m/%Y %H:%M ART")
    lines = [
        "📊 <b>Consumo diario Gemini</b>",
        f"📅 Día de cuota: {day} (Pacific Time)",
        f"🔄 Próximo reinicio RPD: {reset_pt.strftime('%d/%m/%Y %H:%M %Z')} / {reset_local}",
        "Cuotas Google: por proyecto y modelo; varias API keys del mismo proyecto comparten cuota.",
        "Contadores propios: intentos observados, éxitos, errores y tokens. RPD es una estimación por respuestas; contrastar el uso total con Google Cloud Monitoring.",
    ]
    if not projects:
        lines.append("Todavía no hay solicitudes registradas hoy.")
    for project, models in sorted(projects.items()):
        label = project if not project.startswith("sin_asignar:") else "PROYECTO SIN MAPEAR · " + project.split(":")[1] + " · " + project.split(":")[-1]
        lines.append(f"\n<b>{html.escape(label)}</b>")
        for model, stats in sorted(models.items()):
            requests = int(stats.get("requests", 0))
            limit = limits.get(project, {}).get(model)
            quota_estimate = int(stats.get("quota_counted_estimate", stats.get("success", 0)))
            percent = f"{min(999.9, quota_estimate * 100 / limit):.1f}%" if limit else "N/D"
            limit_text = (
                f"{quota_estimate}/{limit} RPD estimado"
                if limit else f"{requests} intentos · límite no configurado"
            )
            lines.append(
                f"• {html.escape(str(model))}: <b>{percent}</b> ({limit_text}) | "
                f"OK {int(stats.get('success', 0))} | 429 {int(stats.get('errors_429', 0))} | "
                f"otros {int(stats.get('errors_other', 0))} | tokens "
                f"{int(stats.get('tokens_in', 0)):,} in / {int(stats.get('tokens_out', 0)):,} out"
            )
            for fingerprint, key_stats in sorted((stats.get("by_key") or {}).items()):
                lines.append(
                    f"  ↳ key …{fingerprint[-8:]}: intentos {int(key_stats.get('requests', 0))}, "
                    f"OK {int(key_stats.get('success', 0))}, 429 {int(key_stats.get('errors_429', 0))}, "
                    f"otros {int(key_stats.get('errors_other', 0))}, cuota_est. "
                f"{int(key_stats.get('quota_counted_estimate', key_stats.get('success', 0)))}, tokens "
                    f"{int(key_stats.get('tokens_in', 0)):,}/{int(key_stats.get('tokens_out', 0)):,}"
                )
    if not limits:
        lines.append("\n⚙️ GEMINI_PROJECT_MAP y GEMINI_RPD_LIMITS son opcionales para identificar proyectos y comparar RPD; sin el mapa, el consumo queda separado por huella de key, pero Google sigue aplicando cuota por proyecto.")
    return "\n".join(lines)
