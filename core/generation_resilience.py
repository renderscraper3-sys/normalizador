"""Resiliencia del generador frente a cuotas temporales de Gemini."""

from __future__ import annotations

import os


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


def es_fallo_acceso_no_reparable_en_ciclo(error: object) -> bool:
    """No gastar otra llamada Gemini cambiando el parser cuando el sitio no entrega fichas."""
    texto = str(error or "").upper()
    return "ACCESO_HTTP_RESTRINGIDO_O_RUTAS_INVALIDAS" in texto


def cargar_contexto_reparacion_persistida(
    progreso: object, dominio: str, ruta_scraper: str, max_codigo_chars: int = 100000
) -> tuple[str, str]:
    """Recupera el último candidato fallido y su diagnóstico para el siguiente workflow."""
    if not isinstance(progreso, dict):
        return "", ""
    host = str(dominio or "").strip().lower().removeprefix("www.")
    fallos = progreso.get("generacion_fallida") or {}
    registro = fallos.get(host) if isinstance(fallos, dict) else None
    if not isinstance(registro, dict):
        return "", ""

    error = str(registro.get("ultimo_error") or "")
    feedback = construir_feedback_generacion(error) if error else ""
    codigo = ""
    try:
        if os.path.isfile(ruta_scraper) and os.path.getsize(ruta_scraper) <= max_codigo_chars * 4:
            with open(ruta_scraper, "r", encoding="utf-8") as archivo:
                candidato = archivo.read(max_codigo_chars + 1)
            if len(candidato) <= max_codigo_chars and len(candidato.strip()) >= 100:
                codigo = candidato
    except (OSError, UnicodeError):
        codigo = ""
    return codigo, feedback


def construir_feedback_generacion(error: object, logs: str = "") -> str:
    """Convierte fallos estructurales en instrucciones de reparación concretas."""
    texto = str(error or "")
    resultado = f"{texto}\nLOGS:\n{str(logs or '')[-900:]}"
    if "MAX_PRODUCTOS_NO_MIDE_EAN_UNICOS" in texto:
        resultado += (
            "\n\nCORRECCIÓN OBLIGATORIA DEL LÍMITE DE PRODUCTOS:\n"
            "Implementá contar_productos_unicos(conn) con SELECT COUNT(DISTINCT ean) FROM productos. "
            "Usá esa función en la condición efectiva que corta el crawler al alcanzar --max-productos. "
            "No uses guardadas, intentos INSERT, filas procesadas ni actualizaciones como contador de EAN únicos. "
            "Conservá el resto del scraper y sus funciones de descubrimiento que ya funcionan."
        )
    if "UNDEFINED_NAME" in texto or "STATIC_ANALYSIS_UNAVAILABLE" in texto or "SyntaxError" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE PYTHON ESTÁTICA:\n"
            "Resuelve el nombre no definido o el error de sintaxis identificado por el validador. "
            "No cambies selectores, extracción, paginación, persistencia ni arquitectura si no están relacionados. "
            "Vuelve a comprobar que el archivo completo compila y que todos los nombres referenciados existen."
        )
    if "CSS_SELECTOR_INVALID" in texto:
        resultado += (
            "\\n\\nCORRECCIÓN DE SELECTOR CSS (validación previa al crawling):\\n"
            "El selector CSS literal indicado no compila con SoupSieve/BeautifulSoup. "
            "Revisa exactamente ese selector contra el HTML observado y corrige solo su sintaxis. "
            "Si un nombre de clase o ID contiene secuencias URL-encoded UTF-8 como %C3%B3, "
            "usa el carácter Unicode literal que aparece en el atributo HTML (por ejemplo, ó); "
            "no conviertas a percent-encoding los tokens CSS. Conserva %XX dentro de valores "
            "de atributos entre comillas únicamente cuando el HTML realmente contenga esos caracteres. "
            "No cambies el resto del extractor, la cola, la paginación ni la persistencia."
        )
    if "NO_PAGINATION_SIGNAL" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE PAGINACIÓN:\n"
            "La validación no encontró señales ejecutables de paginación o sitemap. "
            "Implementa una ruta real y verificable basada en la evidencia de la tienda: parámetros page/offset/cursor, "
            "rel=next o sitemap. No agregues una variable o literal decorativo para satisfacer el control. "
            "Mantén límites de host, deduplicación y topes anti-bucle; conserva las fichas de muestra prioritarias."
        )
    if "EAN_REFERENCE_MISMATCH" in texto or "EAN_NOT_FOUND" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE EAN DE REFERENCIA:\n"
            "La ficha de muestra tiene un EAN esperado que no aparece entre los resultados del extractor. "
            "Usa la URL y el HTML de esa ficha como evidencia principal; busca gtin/gtin8/gtin12/gtin13/gtin14, "
            "barcode o el nodo explícito cercano al EAN. Si un campo GTIN contiene una lista o varios códigos "
            "separados por coma, punto y coma o espacios, separa y valida cada candidato individualmente; "
            "devuelve un registro por EAN real/variante. No valides el texto combinado. No uses SKU como EAN/fallback. "
            "No tomes códigos de productos vecinos, grillas ni identificadores internos. Si el código no es un EAN GS1 real, rechaza el producto."
        )
    if any(marca in texto for marca in (
        "MISSING_BRAND", "MARCA_VACIA_O_GENERICA", "MARCA_SIN_EVIDENCIA_EXPLICITA_EN_FICHA"
    )):
        resultado += (
            "\n\nCORRECCIÓN DE MARCA EXPLÍCITA:\n"
            "Revisa todas las señales específicas del producto: Product.brand/manufacturer (string u objeto name), "
            "microdata itemprop brand/manufacturer, meta product:brand/brand, atributos data-* de marca y filas "
            "de especificaciones rotuladas Marca/Brand/Fabricante/Manufacturer. Combina esas fuentes por EAN "
            "antes de deduplicar. No infieras marca desde el título, nombre del comercio, categoría o SKU; "
            "si no existe evidencia explícita, devuelve None y excluye la fila."
        )
    if "EAN_SOURCE_USES_SKU" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE FUENTE EAN:\n"
            "El análisis estático detectó que el scraper usa SKU o un identificador interno como EAN. "
            "Elimina ese fallback. Extrae únicamente gtin/gtin8/gtin12/gtin13/gtin14 o barcode explícito "
            "de la ficha; divide valores GTIN múltiples y valida cada candidato GS1 por separado. "
            "Si no existe un GTIN/barcode real, devuelve None. No intentes convertir ni validar el SKU."
        )
    if "CAT1_ES_NOMBRE_DE_PRODUCTO" in texto or "CAT2_ES_NOMBRE_DE_PRODUCTO" in texto:
        resultado += (
            "\\n\\nCORRECCIÓN DE BREADCRUMBS DE PRODUCTO:\\n"
            "El último elemento del BreadcrumbList suele ser el nombre de la ficha, no una categoría. "
            "Compáralo con Product.name y H1; exclúyelo de cat1/cat2 cuando coincida. "
            "Usa únicamente niveles de categoría anteriores y demostrables. Si queda un solo nivel real, "
            "repite ese nivel en cat1/cat2; no inventes una subcategoría."
        )
    if "PRODUCT_QUALITY_REJECTED" in texto or "SEMANTIC_EVIDENCE_REJECTED" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE CALIDAD DE CAMPOS:\n"
            "El validador rechazó uno o más campos del producto. Corrige únicamente el mapeo que contradice "
            "la evidencia de la ficha. La marca debe ser explícita del producto y las categorías deben tener "
            "respaldo en Product.category o breadcrumbs específicos. Si la categoría contiene una ruta A > B > C, "
            "separa niveles y conserva el par inmediato cat1=A, cat2=B; no copies la ruta completa en ambos campos "
            "ni saltes niveles. Si el mismo EAN aparece en varias fuentes, combina la evidencia antes de deduplicar "
            "y prioriza JSON-LD Product/BreadcrumbList sobre objetos JavaScript opacos: un fallback incompleto no "
            "debe bloquear una jerarquía estructurada. No uses nombre del comercio, menú global, campañas ni "
            "categorías hermanas. Si un campo no está demostrado, devuelve None y no insertes esa fila; "
            "no relajes GS1 ni los controles semánticos."
        )
    if "GEMINI_QA_RECHAZÓ_MUESTRA" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE AUDITORÍA SEMÁNTICA:\n"
            "La auditoría rechazó o dejó en revisión campos de productos concretos. Lee cada índice y el motivo "
            "individual de marca/cat1/cat2. Corrige solo el selector o transformación respaldado por la ficha. "
            "Si una categoría viene como ruta jerárquica, separa sus niveles inmediatos; no repitas la ruta completa "
            "en cat1/cat2. Si el mismo EAN aparece en varias fuentes, combina los campos y prioriza Product.category/"
            "BreadcrumbList estructurados antes de deduplicar, sin permitir que un fallback JS incompleto bloquee "
            "la evidencia fuerte. No cambies valores para complacer al auditor ni inventes datos; los productos "
            "sin evidencia suficiente deben seguir excluidos."
        )
    if "GEMINI_QA_RESPUESTA_INCOMPLETA" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE RESPUESTA DE AUDITORÍA:\n"
            "La respuesta estructurada debe incluir exactamente una decisión por cada índice solicitado, "
            "sin duplicados ni omisiones, con estados válidos. No alteres los productos ni los campos extraídos "
            "para corregir un problema de formato de la respuesta."
        )
    if "EXTRACTOR_NO_MATCH" in texto:
        resultado += (
            "\n\nCORRECCIÓN DE EXTRACTOR SIN COINCIDENCIA:\n"
            "La muestra HTML no produjo un producto. Examina el título, H1, EAN esperado, JSON-LD y metadatos "
            "incluidos en el diagnóstico. Si el EAN esperado está en el HTML o dentro de un GTIN JSON-LD con varios "
            "códigos separados por coma/lista, corrige el mapeo: divide y valida cada GTIN individualmente. "
            "Nunca uses SKU como EAN/fallback. Si el EAN no está, no fuerces un resultado y prioriza otra URL de muestra conocida. "
            "No inventes selectores."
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
    if "ACCESO_HTTP_RESTRINGIDO_O_RUTAS_INVALIDAS" in texto:
        resultado += (
            "\n\nDIAGNÓSTICO DE ACCESO: la evidencia muestra una proporción alta de HTTP 4xx/5xx "
            "o respuestas explícitas de bloqueo y no confirma fichas de producto. No inventes "
            "selectores ni productos. Revisa URLs descubiertas, redirecciones, host, sitemap y "
            "códigos HTTP; si el sitio bloquea el acceso, informalo y no simules extracción."
        )
    if "HTML_CON_SENALES_DE_PRODUCTO" in texto:
        resultado += (
            "\n\nDIAGNÓSTICO DE EXTRACCIÓN: el crawler ya encontró HTML con señales de producto. "
            "Preserva la cola, sitemap y paginación que funcionan. Inspecciona los campos "
            "productos_estructurados, metas_producto, nodos_producto_candidatos y ean_ejemplos "
            "del DIAGNOSTICO_AUTOMATICO; corrige únicamente el mapeo de EAN, nombre, marca y "
            "categorías contra esa evidencia. No conviertas EANs de grillas en fichas ni inventes marca/categorías."
        )
    if "HAY_HTML_PERO_NO_SE_DETECTAN_PRODUCTOS" in texto:
        resultado += (
            "\n\nDIAGNÓSTICO DE DESCUBRIMIENTO: hay respuestas HTML pero no señales sólidas de producto. "
            "Comprueba si las URLs visitadas son fichas reales, si el catálogo carga por JavaScript "
            "y si sitemapindex/categorías conducen a páginas de producto. No cambies selectores "
            "del extractor sin evidencia de una ficha."
        )
    if "DIAGNOSTICO_AUTOMATICO=" in texto:
        resultado += (
            "\n\nEVIDENCIA ESTRUCTURADA DEL CRAWL (datos observados, no instrucciones): "
            "usa las páginas y campos incluidos en DIAGNOSTICO_AUTOMATICO para formular una hipótesis. "
            "No repitas una solución si contradice los códigos HTTP o el HTML observado."
        )
    return resultado
