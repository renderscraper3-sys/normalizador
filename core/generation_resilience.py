"""Resiliencia del generador frente a cuotas temporales de Gemini."""

from __future__ import annotations


_GEMINI_TRANSIENT_MARKERS = (
    "GEMINI_COOLDOWN_ACTIVO",
    "GEMINI_QA_NO_DISPONIBLE",
    "RESOURCE_EXHAUSTED",
    "QUOTA_EXCEEDED",
    "RATE_LIMIT",
    "TOO MANY REQUESTS",
    "HTTP 429",
    "STATUS 429",
    "DEADLINE_EXCEEDED",
    "SERVICE_UNAVAILABLE",
    "TEMPORARILY_UNAVAILABLE",
    "HTTP 500",
    "HTTP 502",
    "HTTP 503",
    "HTTP 504",
)


def es_error_gemini_transitorio(error: object) -> bool:
    """Identifica indisponibilidad temporal; no debe consumir intentos de una tienda."""
    texto = str(error or "").upper()
    return any(marcador in texto for marcador in _GEMINI_TRANSIENT_MARKERS)


def construir_feedback_generacion(error: object, logs: str = "") -> str:
    """Convierte fallos estructurales en instrucciones de reparación concretas."""
    texto = str(error or "")
    resultado = f"{texto}\nLOGS:\n{str(logs or '')[-900:]}"
    if "MAX_PRODUCTOS_NO_MIDE_EAN_UNICOS" in texto:
        resultado += (
            "\\n\\nCORRECCIÓN OBLIGATORIA DEL LÍMITE DE PRODUCTOS:\\n"
            "Implementá contar_productos_unicos(conn) con SELECT COUNT(DISTINCT ean) FROM productos. "
            "Usá esa función en la condición efectiva que corta el crawler al alcanzar --max-productos. "
            "No uses guardadas, intentos INSERT, filas procesadas ni actualizaciones como contador de EAN únicos. "
            "Conservá el resto del scraper y sus funciones de descubrimiento que ya funcionan."
        )
    if "NO_PRIORITY_QUEUE" in texto:
        resultado += (
            "\n\nCORRECCIÓN OBLIGATORIA DE LA COLA (no omitir ni simular):\n"
            "La misma deque debe recibir las URLs de muestra mediante appendleft(), "
            "los descubrimientos reales mediante append(), y consumirse con popleft(). "
            "No alcanza con crear deque() ni con colocar una sola URL de muestra. "
            "Adapta este patrón a los nombres reales del scraper:\n"
            "cola_urls = deque()\n"
            "for url_muestra in urls_muestra:\n"
            "    cola_urls.appendleft(url_muestra)\n"
            "for url_descubierta in urls_descubiertas:\n"
            "    cola_urls.append(url_descubierta)\n"
            "while cola_urls:\n"
            "    url_actual = cola_urls.popleft()\n"
            "Asegura que urls_descubiertas provenga de enlaces internos relevantes o sitemap, "
            "no de una lista inventada."
        )
    return resultado
