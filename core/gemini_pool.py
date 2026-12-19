import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from google import genai
from google.genai import errors, types

from config import MODELOS_OPERATIVOS, OUT_DIR, TIMEOUT_GEMINI_SEG
from core.metricas_corrida import incrementar_metricas_corrida, obtener_metricas_corrida
from core.gemini_usage import (
    calcular_cooldown_429, huella_api_key, registrar_429, registrar_error,
    registrar_exito, registrar_intento, resolver_proyecto,
)

_LOCK_POOL = threading.RLock()
_INDICE_ROTACION_KEYS = 0
_COOLDOWNS: Dict[str, float] = {}
_CACHE_RESPUESTAS: Dict[str, Tuple[float, str, str]] = {}
_ESTADO_CARGADO = False
_RUTA_ESTADO_COOLDOWN = os.getenv(
    "GEMINI_COOLDOWN_FILE",
    os.path.join(OUT_DIR, "gemini_cooldowns.json"),
)
_LOGS_COOLDOWN_EMITIDOS: set[str] = set()
_STATS_TOKENS = {"llamadas": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0}
_ESTADO_GEMINI = {
    "bloqueado": False,
    "degradado": False,
    "errores_429": 0,
    "ultimo_modelo_limitado": "",
    "ultimo_error": "",
    "retry_until_epoch": 0.0,
}


def _obtener_entradas_api_keys() -> List[Tuple[str, str]]:
    entradas: List[Tuple[str, str]] = []
    principal = str(os.environ.get("GEMINI_API_KEY", "") or "").strip()
    if principal:
        entradas.append(("GEMINI_API_KEY", principal))

    indexadas: List[Tuple[int, str, str]] = []
    for nombre_var, valor in os.environ.items():
        match = re.fullmatch(r"GEMINI_API_KEY_(\d+)", nombre_var)
        val = str(valor or "").strip()
        if match and val:
            indexadas.append((int(match.group(1)), nombre_var, val))
    indexadas.sort(key=lambda par: par[0])
    entradas.extend((nombre, valor) for _idx, nombre, valor in indexadas)

    csv_extra = str(os.environ.get("GEMINI_API_KEYS", "") or "")
    for idx, trozo in enumerate(re.split(r"[,;\s]+", csv_extra), start=1):
        if trozo.strip():
            entradas.append((f"GEMINI_API_KEYS[{idx}]", trozo.strip()))
    return entradas


def descubrir_api_keys() -> List[str]:
    """Devuelve claves únicas; nunca registra ni persiste sus valores."""
    return list(dict.fromkeys(valor for _nombre, valor in _obtener_entradas_api_keys()))


def obtener_diagnostico_api_keys() -> Dict[str, Any]:
    """Diagnóstico seguro de variables presentes, sin exponer credenciales."""
    entradas = _obtener_entradas_api_keys()
    valores = [valor for _nombre, valor in entradas]
    unicas = list(dict.fromkeys(valores))
    return {
        "variables_presentes": [nombre for nombre, _valor in entradas],
        "claves_unicas": len(unicas),
        "valores_duplicados": max(0, len(valores) - len(unicas)),
    }


def obtener_estadisticas_tokens() -> Dict[str, int]:
    persistidas = obtener_metricas_corrida().get("gemini", {})
    return {
        "llamadas": int(persistidas.get("llamadas", 0)),
        "cache_hits": int(persistidas.get("cache_hits", 0)),
        "tokens_in": int(persistidas.get("tokens_in", 0)),
        "tokens_out": int(persistidas.get("tokens_out", 0)),
    }


def obtener_estado_integracion_gemini() -> Dict[str, Any]:
    with _LOCK_POOL:
        _cargar_cooldowns_locked()
        ahora = time.time()
        entradas = _obtener_entradas_api_keys()
        nombre_por_valor = {}
        for nombre, valor in entradas:
            nombre_por_valor.setdefault(valor, nombre)
        keys = list(dict.fromkeys(valor for _nombre, valor in entradas))
        modelos = list(dict.fromkeys(MODELOS_OPERATIVOS))
        ids_pares = {
            _id_cooldown(api_key, modelo, nombre_por_valor.get(api_key, ""))
            for api_key in keys for modelo in modelos
        }
        pares_activos = {
            clave for clave in ids_pares
            if _COOLDOWNS.get(clave, 0.0) > ahora
        }
        total_pares = len(ids_pares)
        if not keys:
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "No hay claves API configuradas."
        elif not modelos:
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "No hay modelos operativos configurados."
        elif total_pares and len(pares_activos) == total_pares:
            _ESTADO_GEMINI["bloqueado"] = True
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = (
                "Todas las claves y modelos continúan en enfriamiento persistido."
            )
            _ESTADO_GEMINI["retry_until_epoch"] = min(
                _COOLDOWNS[par] for par in pares_activos
            )
        elif _ESTADO_GEMINI["bloqueado"] and total_pares:
            # El cooldown venció para al menos una combinación: el pool vuelve
            # a estar disponible para reintentar y no debe conservar un bloqueo viejo.
            _ESTADO_GEMINI["bloqueado"] = False
            if "enfriamiento" in str(_ESTADO_GEMINI.get("ultimo_error", "")).lower():
                _ESTADO_GEMINI["degradado"] = False
                _ESTADO_GEMINI["ultimo_error"] = ""
            _ESTADO_GEMINI["retry_until_epoch"] = 0.0

        activos = [hasta for hasta in _COOLDOWNS.values() if hasta > ahora]
        retry_until = min(activos) if activos else float(
            _ESTADO_GEMINI.get("retry_until_epoch", 0.0) or 0.0
        )
        return {
            "bloqueado": bool(_ESTADO_GEMINI["bloqueado"]),
            "degradado": bool(_ESTADO_GEMINI["degradado"]),
            "errores_429": int(_ESTADO_GEMINI["errores_429"]),
            "ultimo_modelo_limitado": str(_ESTADO_GEMINI["ultimo_modelo_limitado"]),
            "ultimo_error": str(_ESTADO_GEMINI["ultimo_error"]),
            "retry_until_epoch": retry_until,
            "retry_after_seconds": max(0, int(retry_until - ahora)),
        }

def _huella_clave(api_key: str) -> str:
    # Solo se persiste una huella unidireccional; nunca la API key.
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:20]


def _id_cooldown(api_key: str, modelo: str, nombre_variable: str = "") -> str:
    proyecto = resolver_proyecto(nombre_variable, api_key) if nombre_variable else ""
    # Cuotas y cooldowns se agrupan por proyecto cuando se declara el mapeo.
    # Sin mapeo se conserva el aislamiento histórico por huella de credencial.
    identidad = proyecto if proyecto and not proyecto.startswith("sin_asignar:") else _huella_clave(api_key)
    return f"{identidad}::{modelo}"


def _cargar_cooldowns_locked() -> None:
    global _ESTADO_CARGADO, _INDICE_ROTACION_KEYS
    if _ESTADO_CARGADO:
        return
    _ESTADO_CARGADO = True
    try:
        with open(_RUTA_ESTADO_COOLDOWN, "r", encoding="utf-8") as f:
            data = json.load(f)
        registros = data.get("cooldowns", {}) if isinstance(data, dict) else {}
        if isinstance(data, dict):
            try:
                _INDICE_ROTACION_KEYS = max(0, int(data.get("rotation_index", 0)))
            except (TypeError, ValueError):
                _INDICE_ROTACION_KEYS = 0
        ahora = time.time()
        if isinstance(registros, dict):
            for clave, hasta in registros.items():
                try:
                    valor = float(hasta)
                except (TypeError, ValueError):
                    continue
                if valor > ahora:
                    _COOLDOWNS[str(clave)] = valor
    except (FileNotFoundError, json.JSONDecodeError, OSError, AttributeError):
        return


def _guardar_cooldowns_locked() -> None:
    ahora = time.time()
    vigentes = {
        clave: float(hasta)
        for clave, hasta in _COOLDOWNS.items()
        if float(hasta) > ahora
    }
    carpeta = os.path.dirname(os.path.abspath(_RUTA_ESTADO_COOLDOWN))
    os.makedirs(carpeta, exist_ok=True)
    temporal = f"{_RUTA_ESTADO_COOLDOWN}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(temporal, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": 2,
                    "cooldowns": vigentes,
                    "rotation_index": int(_INDICE_ROTACION_KEYS),
                },
                f,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, _RUTA_ESTADO_COOLDOWN)
    finally:
        if os.path.exists(temporal):
            try:
                os.remove(temporal)
            except OSError:
                pass


def _extraer_retry_delay_segundos(mensaje: str, defecto: int = 60) -> int:
    """Lee RetryInfo.retryDelay de Google; evita reintentar antes del plazo indicado."""
    texto = str(mensaje or "")

    match = re.search(
        r"retryDelay['\"]?\s*:\s*['\"](?P<segundos>\d+(?:\.\d+)?)s",
        texto,
        flags=re.IGNORECASE,
    )
    if match:
        return max(1, int(float(match.group("segundos"))))

    match = re.search(
        r"Please retry in\s+(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?P<s>\d+(?:\.\d+)?)s",
        texto,
        flags=re.IGNORECASE,
    )
    if match:
        horas = int(match.group("h") or 0)
        minutos = int(match.group("m") or 0)
        segundos = float(match.group("s") or 0)
        return max(1, int(horas * 3600 + minutos * 60 + segundos))

    match = re.search(
        r"retry\s+after\s+(?P<segundos>\d+(?:\.\d+)?)\s*(?:seconds|secs|s)\b",
        texto,
        flags=re.IGNORECASE,
    )
    if match:
        return max(1, int(float(match.group("segundos"))))
    return max(1, int(defecto))


def _registrar_uso(
    resp: Any, proyecto: str, modelo: str, nombre_variable: str, api_key: str,
    motivo: str, prompt: str, inicio: float,
) -> None:
    meta = getattr(resp, "usage_metadata", None)
    tokens_in = int(getattr(meta, "prompt_token_count", 0) or 0) if meta else 0
    tokens_out = int(getattr(meta, "candidates_token_count", 0) or 0) if meta else 0
    texto = str(getattr(resp, "text", "") or "")
    elapsed_ms = int((time.perf_counter() - inicio) * 1000)
    with _LOCK_POOL:
        _STATS_TOKENS["llamadas"] += 1
        _STATS_TOKENS["tokens_in"] += tokens_in
        _STATS_TOKENS["tokens_out"] += tokens_out
    incrementar_metricas_corrida(
        "gemini",
        {"llamadas": 1, "tokens_in": tokens_in, "tokens_out": tokens_out},
    )
    try:
        registrar_exito(
            proyecto, modelo, tokens_in, tokens_out,
            nombre_variable=nombre_variable, api_key=api_key, elapsed_ms=elapsed_ms,
            motivo=motivo, prompt_chars=len(prompt),
            prompt_sha256=hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            response_chars=len(texto),
            response_text=texto,
        )
    except Exception as telemetry_error:
        # La respuesta ya fue exitosa: un fallo al escribir el ledger nunca
        # debe convertirla en error de generación y provocar otra llamada.
        print(
            f"[GEMINI TELEMETRIA ERROR] No se pudo persistir el éxito "
            f"({nombre_variable}/{modelo}): {telemetry_error}",
            flush=True,
        )


def _llamar_sync(
    api_key: str, modelo: str, prompt: str, schema_cls: Any = None,
    proyecto: str = "", nombre_variable: str = "",
    motivo: str = "no_especificado", inicio: float | None = None,
) -> str:
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=TIMEOUT_GEMINI_SEG * 1000,
            # El pool es el único dueño de los reintentos. Evita que el SDK
            # repita 429/5xx por debajo de la telemetría.
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )
    # Una generación lógica debe corresponder a una única petición HTTP
    # observable; desactivar también continuaciones automáticas del SDK.
    cfg_kwargs: Dict[str, Any] = {
        "temperature": 0.15,
        "automatic_continuation": False,
    }
    if schema_cls is not None:
        cfg_kwargs["response_mime_type"] = "application/json"
        cfg_kwargs["response_schema"] = schema_cls

    resp = client.models.generate_content(
        model=modelo,
        contents=prompt,
        config=types.GenerateContentConfig(**cfg_kwargs),
    )
    _registrar_uso(
        resp, proyecto, modelo, nombre_variable, api_key, motivo, prompt,
        inicio if inicio is not None else time.perf_counter(),
    )
    return resp.text or ""


def _formatear_espera(segundos: int) -> str:
    segundos = max(0, int(segundos))
    horas, resto = divmod(segundos, 3600)
    minutos, _ = divmod(resto, 60)
    if horas:
        return f"{horas}h {minutos}m"
    if minutos:
        return f"{minutos}m"
    return f"{segundos}s"


def _registrar_cooldown(
    api_key: str, modelo: str, segundos: int, nombre_variable: str = "",
) -> float:
    hasta = time.time() + max(1, int(segundos))
    clave = _id_cooldown(api_key, modelo, nombre_variable)
    with _LOCK_POOL:
        _cargar_cooldowns_locked()
        _COOLDOWNS[clave] = max(_COOLDOWNS.get(clave, 0.0), hasta)
        _ESTADO_GEMINI["errores_429"] += 1
        _ESTADO_GEMINI["ultimo_modelo_limitado"] = modelo
        _guardar_cooldowns_locked()
    return hasta


def consultar_gemini_con_pool(
    prompt: str,
    schema_cls: Any = None,
    clave_cache: str = "",
    ttl_cache_seg: int = 1800,
    log_fn: Optional[Any] = None,
    motivo: str = "no_especificado",
) -> Tuple[str, str]:
    global _INDICE_ROTACION_KEYS
    entradas_keys = _obtener_entradas_api_keys()
    nombre_por_valor = {}
    for nombre, valor in entradas_keys:
        nombre_por_valor.setdefault(valor, nombre)
    keys = list(dict.fromkeys(valor for _nombre, valor in entradas_keys))
    if not keys:
        with _LOCK_POOL:
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "No hay claves API configuradas."
        raise RuntimeError("No se detectó ninguna variable GEMINI_API_KEY* en el entorno.")

    hash_prompt = clave_cache or hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    ahora_monotonic = time.monotonic()

    with _LOCK_POOL:
        _cargar_cooldowns_locked()
        cached = _CACHE_RESPUESTAS.get(hash_prompt)
        if cached and cached[0] > ahora_monotonic:
            _STATS_TOKENS["cache_hits"] += 1
            incrementar_metricas_corrida("gemini", {"cache_hits": 1})
            return cached[1], f"{cached[2]} (caché)"

    modelos = list(dict.fromkeys(MODELOS_OPERATIVOS))
    if not modelos:
        with _LOCK_POOL:
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "No hay modelos operativos configurados."
        raise RuntimeError("No hay modelos Gemini operativos configurados.")

    ultimo_error: Optional[Exception] = None
    intentos_red = 0
    cooldowns_vistos: List[float] = []
    error_solicitud_fatal = False
    # Se prueba primero el modelo preferido; las claves se recorren en orden
    # rotativo persistido. El presupuesto por consulta no crece al agregar keys.
    total_combinaciones = len(keys) * len(modelos)
    # Presupuesto estable: agregar claves aumenta disponibilidad y reparto,
    # pero no multiplica automáticamente las llamadas de una generación.
    default_max = min(total_combinaciones, 4)
    try:
        max_intentos = max(1, min(total_combinaciones, int(
            os.getenv("GEMINI_MAX_INTENTOS_POR_CONSULTA", str(default_max))
        )))
    except (TypeError, ValueError):
        max_intentos = default_max

    with _LOCK_POOL:
        _cargar_cooldowns_locked()
        inicio_rotacion = _INDICE_ROTACION_KEYS % len(keys)
        _INDICE_ROTACION_KEYS = (_INDICE_ROTACION_KEYS + 1) % len(keys)
        _guardar_cooldowns_locked()
    keys_ordenadas = keys[inicio_rotacion:] + keys[:inicio_rotacion]
    indice_original = {key: keys.index(key) + 1 for key in keys}

    for modelo in modelos:
        for api_key in keys_ordenadas:
            if intentos_red >= max_intentos:
                break
            idx_real = indice_original[api_key]
            nombre_variable = nombre_por_valor.get(api_key, "GEMINI_API_KEY")
            clave = _id_cooldown(api_key, modelo, nombre_variable)
            ahora = time.time()
            with _LOCK_POOL:
                hasta = _COOLDOWNS.get(clave, 0.0)

            if hasta > ahora:
                cooldowns_vistos.append(hasta)
                if log_fn and clave not in _LOGS_COOLDOWN_EMITIDOS:
                    restante = max(1, int(hasta - ahora))
                    log_fn(
                        f"[GEMINI POOL] Pausado {modelo} (Key #{idx_real}/{len(keys)}): "
                        f"cuota/enfriamiento activo por {_formatear_espera(restante)}."
                    )
                    _LOGS_COOLDOWN_EMITIDOS.add(clave)
                continue

            # Un intento por combinación clave/modelo; no repetir 503 en cascada.
            intentos_red += 1
            try:
                if log_fn:
                    log_fn(
                        f"[GEMINI POOL] Intento {intentos_red}/{max_intentos}: "
                        f"{modelo} (Key #{idx_real}/{len(keys)}) | motivo={motivo}"
                    )
                inicio_llamada = time.perf_counter()
                prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                proyecto = registrar_intento(
                    nombre_variable, api_key, modelo, motivo=motivo,
                    prompt=prompt, attempt=intentos_red, max_attempts=max_intentos,
                )
                if log_fn:
                    log_fn(
                        f"[GEMINI REQUEST] variable={nombre_variable} "
                        f"key_fp={huella_api_key(api_key)} project={proyecto} "
                        f"model={modelo} prompt_chars={len(prompt)} "
                        f"prompt_sha256={prompt_sha256} motivo={motivo}"
                    )
                texto = _llamar_sync(
                    api_key, modelo, prompt, schema_cls, proyecto,
                    nombre_variable=nombre_variable, motivo=motivo,
                    inicio=inicio_llamada,
                )
                if log_fn:
                    log_fn(
                        f"[GEMINI RESULT] status=success variable={nombre_variable} "
                        f"key_fp={huella_api_key(api_key)} project={proyecto} model={modelo} "
                        f"response_chars={len(texto)} elapsed_ms={int((time.perf_counter() - inicio_llamada) * 1000)}"
                    )

                etiqueta = f"{modelo} (Key #{idx_real}/{len(keys)})"
                with _LOCK_POOL:
                    _CACHE_RESPUESTAS[hash_prompt] = (
                        time.monotonic() + ttl_cache_seg,
                        texto,
                        etiqueta,
                    )
                    _ESTADO_GEMINI["bloqueado"] = False
                    _ESTADO_GEMINI["degradado"] = False
                    _ESTADO_GEMINI["ultimo_error"] = ""
                    _ESTADO_GEMINI["retry_until_epoch"] = 0.0
                return texto, etiqueta

            except TimeoutError as err:
                ultimo_error = TimeoutError(
                    f"Timeout HTTP en {modelo}: {str(err)[:160]}"
                )
                try:
                    registrar_error(
                        proyecto, modelo, nombre_variable, api_key, status="timeout",
                        elapsed_ms=int((time.perf_counter() - inicio_llamada) * 1000),
                        motivo=motivo, error=str(err), prompt_chars=len(prompt),
                        prompt_sha256=prompt_sha256,
                    )
                except Exception as telemetry_error:
                    print(f"[GEMINI TELEMETRIA ERROR] {telemetry_error}", flush=True)
                if log_fn:
                    log_fn(
                        f"[GEMINI POOL] Timeout en {modelo} (Key #{idx_real}); "
                        "se probará la siguiente combinación."
                    )

            except Exception as err:
                ultimo_error = err
                msg_err = str(err)
                elapsed_ms = int((time.perf_counter() - inicio_llamada) * 1000)
                if "429" in msg_err or "RESOURCE_EXHAUSTED" in msg_err.upper():
                    demora, tipo_cuota, reset_estimado = calcular_cooldown_429(msg_err)
                    try:
                        registrar_429(
                            proyecto, modelo, nombre_variable, api_key,
                            retry_after_seconds=demora, elapsed_ms=elapsed_ms,
                            motivo=motivo, error=msg_err, prompt_chars=len(prompt),
                            prompt_sha256=prompt_sha256, quota_type=tipo_cuota,
                        )
                    except Exception as telemetry_error:
                        print(f"[GEMINI TELEMETRIA ERROR] {telemetry_error}", flush=True)
                    hasta = _registrar_cooldown(api_key, modelo, demora, nombre_variable)
                    cooldowns_vistos.append(hasta)
                    if log_fn:
                        log_fn(
                            f"[GEMINI CUOTA] {modelo} (Key #{idx_real}/{len(keys)}) "
                            f"en pausa por {_formatear_espera(demora)} "
                            f"(tipo={tipo_cuota}, reintento_estimado={reset_estimado.isoformat()}); "
                            "se intentará otra combinación disponible."
                        )
                elif any(code in msg_err for code in ("503", "500", "502", "504", "529", "408")) or any(
                    marker in msg_err.upper() for marker in ("UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED")
                ):
                    status_http = next(
                        (f"http_{code}" for code in ("503", "500", "502", "504", "529", "408") if code in msg_err),
                        "transient_server_error",
                    )
                    try:
                        registrar_error(
                            proyecto, modelo, nombre_variable, api_key, status=status_http,
                            elapsed_ms=elapsed_ms, motivo=motivo, error=msg_err,
                            prompt_chars=len(prompt), prompt_sha256=prompt_sha256,
                        )
                    except Exception as telemetry_error:
                        print(f"[GEMINI TELEMETRIA ERROR] {telemetry_error}", flush=True)
                    # Backoff corto por combinación/proyecto; el próximo intento
                    # queda bajo control explícito del pool y la telemetría.
                    hasta = time.time() + 20.0
                    with _LOCK_POOL:
                        _COOLDOWNS[clave] = hasta
                        _guardar_cooldowns_locked()
                    cooldowns_vistos.append(hasta)
                elif any(code in msg_err for code in ("400", "INVALID_ARGUMENT")):
                    try:
                        registrar_error(
                            proyecto, modelo, nombre_variable, api_key, status="http_400",
                            elapsed_ms=elapsed_ms, motivo=motivo, error=msg_err,
                            prompt_chars=len(prompt), prompt_sha256=prompt_sha256,
                        )
                    except Exception as telemetry_error:
                        print(f"[GEMINI TELEMETRIA ERROR] {telemetry_error}", flush=True)
                    # Error de prompt/solicitud: repetirlo con otras cuentas/modelos no lo corrige.
                    error_solicitud_fatal = True
                    break
                else:
                    try:
                        registrar_error(
                            proyecto, modelo, nombre_variable, api_key, status="error",
                            elapsed_ms=elapsed_ms, motivo=motivo, error=msg_err,
                            prompt_chars=len(prompt), prompt_sha256=prompt_sha256,
                        )
                    except Exception as telemetry_error:
                        print(f"[GEMINI TELEMETRIA ERROR] {telemetry_error}", flush=True)
                    if log_fn:
                        log_fn(
                            f"[GEMINI POOL] Error no recuperable para esta combinación "
                            f"({modelo}, Key #{idx_real}): {msg_err[:160]}"
                        )
        if error_solicitud_fatal or intentos_red >= max_intentos:
            break

    if log_fn and intentos_red >= max_intentos and max_intentos < total_combinaciones:
        log_fn(
            f"[GEMINI POOL] Límite de intentos alcanzado ({max_intentos}/"
            f"{total_combinaciones}); se conserva el trabajo pendiente."
        )

    ahora = time.time()
    combinaciones_en_cooldown = []
    for api_key in keys:
        for modelo in modelos:
            hasta = _COOLDOWNS.get(_id_cooldown(api_key, modelo, nombre_por_valor.get(api_key, "")), 0.0)
            if hasta > ahora:
                combinaciones_en_cooldown.append(hasta)

    if combinaciones_en_cooldown and len(combinaciones_en_cooldown) == len(keys) * len(modelos):
        retry_until = min(combinaciones_en_cooldown)
        with _LOCK_POOL:
            _ESTADO_GEMINI["bloqueado"] = True
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "Todas las claves y modelos están en enfriamiento."
            _ESTADO_GEMINI["retry_until_epoch"] = retry_until
        restante = max(1, int(retry_until - ahora))
        raise RuntimeError(
            "GEMINI_COOLDOWN_ACTIVO: todos los pares clave/modelo están pausados; "
            f"próximo reintento en {_formatear_espera(restante)}."
        )

    if intentos_red == 0 and cooldowns_vistos:
        retry_until = min(cooldowns_vistos)
        with _LOCK_POOL:
            _ESTADO_GEMINI["bloqueado"] = True
            _ESTADO_GEMINI["degradado"] = True
            _ESTADO_GEMINI["ultimo_error"] = "No hay pares clave/modelo disponibles durante el enfriamiento."
            _ESTADO_GEMINI["retry_until_epoch"] = retry_until
        restante = max(1, int(retry_until - ahora))
        raise RuntimeError(
            "GEMINI_COOLDOWN_ACTIVO: no hay claves/modelos disponibles; "
            f"próximo reintento en {_formatear_espera(restante)}."
        )

    with _LOCK_POOL:
        _ESTADO_GEMINI["degradado"] = True
        _ESTADO_GEMINI["ultimo_error"] = str(ultimo_error or "Error desconocido")[:240]
    raise RuntimeError(
        f"Todas las keys/modelos fallaron ({len(keys)} claves únicas, "
        f"{len(modelos)} modelos): {ultimo_error}"
    )
