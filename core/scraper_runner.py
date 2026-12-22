from __future__ import annotations

import atexit
import builtins
import collections
import hashlib
import json
import os
import re
import runpy
import signal
import sqlite3
import sys
import time
import traceback
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.scraper_telemetria import (  # noqa: E402
    contar_productos_y_urls,
    limpiar_url_para_log,
    guardar_json_atomico,
)

ESTADO: Dict[str, Any] = {}
CONTADORES = {
    "requests": 0,
    "http_2xx": 0,
    "http_3xx": 0,
    "http_4xx": 0,
    "http_5xx": 0,
    "exceptions": 0,
    "html_responses": 0,
    "xml_responses": 0,
    "sitemap_responses": 0,
    "sitemap_locations": 0,
    "snapshots": 0,
    "product_candidates": 0,
}
_MAX_SNAPSHOTS = 8
_MAX_HTML_CHARS = 180000
_LOCK = None
_RUTA_EVENTOS: Path | None = None
_RUTA_EVENTOS_COLA: Path | None = None
_EVENTOS_COLA_ESCRITOS = 0
_DIR: Path | None = None
_ORIGINAL_REQUEST = None
_DEQUE_ORIGINAL = collections.deque
_SQLITE_CONNECT_ORIGINAL = sqlite3.connect
_COLAS_ACOTADAS = []
_HOST_SCRAPER = str(os.environ.get("SCRAPER_DOMAIN", "") or "").strip().lower().removeprefix("www.")
try:
    # Los sitemaps de farmacias pueden contener más de 10.000 fichas reales.
    # El límite sigue siendo finito, pero ya no descarta el grueso del catálogo
    # por el tope anterior de 3.000 URLs.
    _MAX_COLA_URLS = min(20000, max(1, int(os.environ.get("SCRAPER_MAX_PENDING_URLS", "20000"))))
except (TypeError, ValueError):
    _MAX_COLA_URLS = 20000
# La cola pendiente sigue acotada (p. ej. 3.000 en smoke-test), pero el
# presupuesto de URLs vistas es independiente para que miles de categorías
# no consuman todos los cupos antes de descubrir fichas de producto.
_MAX_URLS_UNICAS_COLA = 20000
try:
    _MAX_EVENTOS = max(100, min(20000, int(os.environ.get("SCRAPER_MAX_TELEMETRY_EVENTS", "5000"))))
except (TypeError, ValueError):
    _MAX_EVENTOS = 5000
try:
    _MAX_EVENTOS_COLA = max(1000, min(100000, int(os.environ.get("SCRAPER_MAX_QUEUE_EVENTS", "50000"))))
except (TypeError, ValueError):
    _MAX_EVENTOS_COLA = 50000
_EVENTOS_COLA_OMITIDOS = 0
_EVENTOS_COLA_OMITIDOS_RESUMEN: Dict[str, Any] = {
    "acciones": {}, "motivos": {}, "tipos_url": {}, "muestras": []
}


def _ahora() -> str:
    return datetime.now(timezone.utc).isoformat()


def _escribir_evento(evento: Dict[str, Any]) -> None:
    if _RUTA_EVENTOS is None:
        return
    if CONTADORES["requests"] + CONTADORES["exceptions"] > _MAX_EVENTOS:
        return
    linea = json.dumps(evento, ensure_ascii=False, separators=(",", ":"))
    with _LOCK:
        with _RUTA_EVENTOS.open("a", encoding="utf-8") as archivo:
            archivo.write(linea + "\n")



def _url_cola_para_log(url: str) -> str:
    """Conserva parámetros útiles para depurar URLs, ocultando credenciales y datos sensibles."""
    try:
        partes = urlsplit(str(url or ""))
        sensibles = ("token", "key", "secret", "session", "auth", "password", "email", "phone")
        query = [
            (k, "[REDACTED]" if any(x in k.lower() for x in sensibles) else v)
            for k, v in parse_qsl(partes.query, keep_blank_values=True)
        ]
        return urlunsplit((partes.scheme, partes.netloc, partes.path, urlencode(query, doseq=True), ""))
    except Exception:
        return str(url or "")[:500]


def _extraer_url_cola(item: Any) -> str:
    candidato = item[0] if isinstance(item, (tuple, list)) and item else item
    if not isinstance(candidato, str):
        return ""
    try:
        partes = urlsplit(candidato.strip())
        if partes.scheme.lower() not in ("http", "https") or not partes.hostname:
            return ""
        return candidato.strip()
    except ValueError:
        return ""


def _normalizar_ruta_clasificacion(path: str) -> str:
    """Decodifica la ruta y quita diacríticos para clasificar slugs de forma estable."""
    texto = unquote(str(path or "/"), errors="replace").casefold()
    texto = unicodedata.normalize("NFKD", texto)
    return "".join(caracter for caracter in texto if not unicodedata.combining(caracter))


def _ruta_producto_explicita(path: str) -> bool:
    """True solo para gramáticas de ficha con confianza suficiente para adelantar la cola."""
    segmentos = [
        parte for parte in _normalizar_ruta_clasificacion(path).strip("/").split("/")
        if parte
    ]
    if len(segmentos) >= 2 and segmentos[0] in {"producto", "product", "articulo", "item"}:
        return bool(segmentos[1]) and segmentos[1] not in {
            "categoria", "categorias", "category", "catalogo", "marcas", "ofertas"
        }
    if len(segmentos) >= 3 and segmentos[0] in {"shop", "tienda"}:
        if segmentos[1] in {"producto", "product", "articulo", "item"}:
            return bool(segmentos[2])
    if len(segmentos) == 3 and segmentos[0] in {"p", "products"}:
        identificador = segmentos[2]
        return bool(re.fullmatch(r"(?:\d{5,}|[0-9a-f]{8,}(?:-[0-9a-f]{4,})+)", identificador))
    if len(segmentos) == 2 and segmentos[0] == "p":
        slug = segmentos[1]
        if re.fullmatch(r"\d{6,}", slug):
            return True
        return bool(re.match(r"^(?:item|producto|product|articulo)(?:-[a-z0-9]+)*-\d{5,}$", slug))
    return False


def _clasificar_url_cola(url: str) -> str:
    """Clasifica confianza de ruta; solo fichas explícitas reciben prioridad automática."""
    try:
        partes = urlsplit(str(url or ""))
        path = _normalizar_ruta_clasificacion(partes.path)
        query = partes.query.casefold()
    except ValueError:
        return "url_invalida"

    if _ruta_producto_explicita(path):
        return "producto_probable"

    # Rutas institucionales conocidas nunca deben desplazar fichas de producto.
    if re.search(
        r"(?:^|[-_/])(?:sucursales?|obras?[-_]sociales?|quienes[-_]somos|"
        r"sobre[-_]nosotros|contacto|contact|about|mi[-_]cuenta|my[-_]account|"
        r"login|register|carrito|cart|checkout)(?:[-_/]|$)",
        path,
    ):
        return "pagina_institucional"

    # Indicadores de categoría/catálogo: son navegación, aunque el slug tenga números.
    if re.search(
        r"(?:^|[-_/])(?:categorias?|category|categories|catalogo|catalog|"
        r"collections?|colecciones?|venta[-_]libre|productos?[-_]para|"
        r"marcas?|brands?|ofertas?|promociones?|busqueda|buscar|search|"
        r"filtros?|facetas?)(?:[-_/]|$)",
        path,
    ):
        return "categoria_probable"

    if re.search(r"(?:page|pagina|paged|offset|p)=", query):
        return "paginacion"
    if re.search(r"(?:filter|filtro|brand|marca|sort|orden|facet|atributo)=", query):
        return "filtro_o_faceta"

    segmentos = [segmento for segmento in path.strip("/").split("/") if segmento]
    if segmentos and segmentos[0] == "p":
        return "ruta_p_ambigua"
    if segmentos and segmentos[0] in {"shop", "tienda"}:
        return "ruta_tienda_ambigua"
    if segmentos and segmentos[0] in {"productos", "products"}:
        return "ruta_productos_ambigua"
    # Los slugs largos en raíz no demuestran que sean fichas: también pueden ser campañas.
    if len(segmentos) == 1 and len(segmentos[0]) >= 24:
        return "ruta_raiz_ambigua"
    return "otra"


def _registrar_evento_cola(accion: str, item: Any, motivo: str = "", **extra: Any) -> None:
    global _EVENTOS_COLA_ESCRITOS, _EVENTOS_COLA_OMITIDOS
    if _RUTA_EVENTOS_COLA is None:
        return
    url = _extraer_url_cola(item)
    if not url:
        return
    tipo_url = _clasificar_url_cola(url)
    if _EVENTOS_COLA_ESCRITOS >= _MAX_EVENTOS_COLA:
        _EVENTOS_COLA_OMITIDOS += 1
        resumen = _EVENTOS_COLA_OMITIDOS_RESUMEN
        for grupo, valor in (("acciones", accion), ("motivos", motivo or "sin_motivo"), ("tipos_url", tipo_url)):
            conteos = resumen.setdefault(grupo, {})
            conteos[valor] = int(conteos.get(valor, 0)) + 1
        muestras = resumen.setdefault("muestras", [])
        if len(muestras) < 12:
            muestras.append({
                "action": accion, "reason": motivo, "url_type": tipo_url,
                "url": _url_cola_para_log(url),
            })
        return
    pila = traceback.extract_stack(limit=8)
    origen = pila[-3] if len(pila) >= 3 else (pila[-2] if len(pila) >= 2 else None)
    evento = {
        "time": _ahora(), "event": "QUEUE_URL", "action": accion,
        "reason": motivo, "url": _url_cola_para_log(url),
        "url_type": tipo_url,
        "source_file": origen.filename if origen else "",
        "source_line": origen.lineno if origen else 0,
        "source_function": origen.name if origen else "",
        **extra,
    }
    try:
        with _LOCK:
            with _RUTA_EVENTOS_COLA.open("a", encoding="utf-8") as archivo:
                archivo.write(json.dumps(evento, ensure_ascii=False, separators=(",", ":")) + "\n")
        _EVENTOS_COLA_ESCRITOS += 1
    except Exception as exc:
        print(f"[QUEUE_LOG_ERROR] {type(exc).__name__}: {str(exc)[:160]}", flush=True)

def _extraer_resumen_html(html: str) -> Dict[str, Any]:
    title = re.search(r"<title\b[^>]*>(.*?)</title>", html, re.I | re.S)
    h1 = re.search(r"<h1\b[^>]*>(.*?)</h1>", html, re.I | re.S)
    product_jsonld = len(re.findall(
        r'"@type"\s*:\s*(?:\[\s*)?"Product"',
        html,
        re.I,
    ))
    product_microdata = len(re.findall(
        r'itemtype\s*=\s*["\'][^"\']*Product[^"\']*["\']',
        html,
        re.I,
    ))
    gtin_itemprop = len(re.findall(
        r'itemprop\s*=\s*["\'][^"\']*(?:gtin|barcode|ean)[^"\']*["\']',
        html,
        re.I,
    ))
    og_product = bool(re.search(
        r'<meta\b[^>]*property\s*=\s*["\']og:type["\'][^>]*content\s*=\s*["\']product["\']',
        html,
        re.I,
    ))
    product_meta = og_product or bool(re.search(
        r'<meta\b[^>]*(?:property|name)\s*=\s*["\']product:(?:price:amount|brand|availability)["\']',
        html,
        re.I,
    ))
    ean_count = len(set(re.findall(r"(?<!\d)\d{8,14}(?!\d)", html)))

    def texto(match):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", match.group(1))).strip()[:160] if match else ""

    return {
        "title": texto(title),
        "h1": texto(h1),
        "product_jsonld": product_jsonld,
        "product_microdata": product_microdata,
        "gtin_itemprop": gtin_itemprop,
        "product_meta": product_meta,
        "ean_like_values": ean_count,
    }


def _es_candidata_producto(meta: Dict[str, Any], path: str) -> bool:
    """Evita capturar páginas de navegación por EANs de grilla y respeta evidencia estructurada."""
    if not isinstance(meta, dict):
        return False
    ruta = str(path or "/")
    if not ruta.startswith("/"):
        ruta = "/" + ruta
    clase_ruta = _clasificar_url_cola("https://evidencia.invalid" + ruta)

    # Una ruta institucional es una exclusión fuerte: no es ficha aunque contenga
    # widgets globales, códigos de sucursal o marcado accidental.
    if clase_ruta == "pagina_institucional":
        return False

    # El marcado Product/microdata/meta prevalece sobre rutas genéricas de catálogo:
    # algunas tiendas publican fichas reales bajo /catalogo/<id>.
    evidencia_producto = any((
        int(meta.get("product_jsonld") or 0) > 0,
        int(meta.get("product_microdata") or 0) > 0,
        bool(meta.get("product_meta")),
        int(meta.get("gtin_itemprop") or 0) > 0 and bool(meta.get("h1")),
    ))
    if evidencia_producto:
        return True

    # Sin evidencia estructurada, una categoría/catálogo nunca se promueve por el EAN
    # que aparezca en una grilla o por su H1 general.
    if clase_ruta == "categoria_probable":
        return False

    # Para una ruta no explícita, H1 + EAN aislado no alcanza: puede venir de una grilla.
    return bool(
        clase_ruta == "producto_probable"
        and bool(meta.get("h1"))
        and int(meta.get("ean_like_values") or 0) > 0
    )


def _resumir_xml_sitemap(contenido: str) -> Dict[str, Any]:
    """Resume sitemaps XML con o sin prefijo de namespace."""
    texto = str(contenido or "")
    raiz = re.search(
        r"<(?:[A-Za-z_][\w.-]*:)?(sitemapindex|urlset)\b",
        texto[:12000],
        flags=re.IGNORECASE,
    )
    tipo = raiz.group(1).lower() if raiz else "xml_desconocido"
    locs = re.findall(
        r"<(?:[A-Za-z_][\w.-]*:)?loc\b[^>]*>\s*([^<]+?)\s*</(?:[A-Za-z_][\w.-]*:)?loc\s*>",
        texto,
        flags=re.IGNORECASE | re.DOTALL,
    )
    valores = [re.sub(r"\s+", "", valor)[:500] for valor in locs if valor.strip()]
    hijos = [
        valor for valor in valores
        if re.search(r"(?:\.xml(?:\.gz)?(?:$|[?#])|sitemap)", valor, re.IGNORECASE)
    ]
    return {
        "sitemap_type": tipo,
        "sitemap_loc_count": len(valores),
        "sitemap_child_count": len(hijos) if tipo == "sitemapindex" else 0,
        "sitemap_url_count": len(valores) if tipo == "urlset" else 0,
        "sitemap_loc_samples": valores[:8],
    }


def _capturar_respuesta(method: str, url: str, response: Any, elapsed_ms: int) -> None:
    try:
        status = int(response.status_code)
        headers = getattr(response, "headers", {}) or {}
        content_type = str(headers.get("Content-Type") or "")[:120]
        body = response.content or b""
        bytes_n = len(body)
        path = urlsplit(str(url)).path.lower()
        html = ""
        xml_text = ""
        if "html" in content_type.lower() or body[:300].lower().find(b"<html") >= 0:
            try:
                html = response.text or ""
            except Exception:
                html = body[:_MAX_HTML_CHARS].decode("utf-8", errors="replace")
        elif (
            "xml" in content_type.lower()
            or path.endswith((".xml", ".xml.gz"))
            or re.search(rb"<(?:[A-Za-z_][\w.-]*:)?(?:sitemapindex|urlset)\b", body[:12000], re.I)
        ):
            try:
                xml_text = response.text or ""
            except Exception:
                xml_text = body[:_MAX_HTML_CHARS].decode("utf-8", errors="replace")
            if path.endswith(".gz") or "gzip" in content_type.lower():
                try:
                    import gzip
                    xml_text = gzip.decompress(body).decode("utf-8", errors="replace")
                except Exception:
                    pass

        if status < 300:
            CONTADORES["http_2xx"] += 1
        elif status < 400:
            CONTADORES["http_3xx"] += 1
        elif status < 500:
            CONTADORES["http_4xx"] += 1
        else:
            CONTADORES["http_5xx"] += 1

        meta = _extraer_resumen_html(html) if html else {}
        sitemap_meta = _resumir_xml_sitemap(xml_text) if xml_text else {}
        es_sitemap = bool(
            xml_text and (
                "sitemap" in path
                or sitemap_meta.get("sitemap_type") in {"sitemapindex", "urlset"}
            )
        )
        if xml_text:
            CONTADORES["xml_responses"] += 1
        if es_sitemap:
            CONTADORES["sitemap_responses"] += 1
            CONTADORES["sitemap_locations"] += int(sitemap_meta.get("sitemap_loc_count") or 0)

        candidata = bool(html and _es_candidata_producto(meta, path))
        snapshot_file = ""
        if html:
            CONTADORES["html_responses"] += 1

        if html and _DIR is not None:
            capturar = (
                candidata and CONTADORES["product_candidates"] < 6
            ) or (
                not candidata and status >= 400 and sum(
                    1 for item in ESTADO.get("snapshots", []) if item.get("http_status", 200) >= 400
                ) < 2
            ) or (
                not candidata and CONTADORES["snapshots"] < 2
            )
            if capturar and CONTADORES["snapshots"] < _MAX_SNAPSHOTS:
                indice = CONTADORES["snapshots"] + 1
                digest = hashlib.sha1((str(url) + html[:400]).encode("utf-8", errors="ignore")).hexdigest()[:10]
                snapshot_file = f"pagina_{indice:02d}_{digest}.html"
                (_DIR / snapshot_file).write_text(html[:_MAX_HTML_CHARS], encoding="utf-8")
                CONTADORES["snapshots"] += 1
                if candidata:
                    CONTADORES["product_candidates"] += 1
                ESTADO.setdefault("snapshots", []).append({
                    "file": snapshot_file,
                    "snapshot_kind": "html",
                    "url": limpiar_url_para_log(url),
                    "http_status": status,
                    "content_type": content_type,
                    "product_candidate": candidata,
                    "product_jsonld": int(meta.get("product_jsonld", 0)),
                    "product_microdata": int(meta.get("product_microdata", 0)),
                    "gtin_itemprop": int(meta.get("gtin_itemprop", 0)),
                    "product_meta": bool(meta.get("product_meta")),
                    "html_chars": len(html),
                    "title": meta.get("title", ""),
                    "h1": meta.get("h1", ""),
                    "ean_like_values": int(meta.get("ean_like_values", 0)),
                })
        elif es_sitemap and _DIR is not None:
            sitemap_snapshots = sum(
                1 for item in ESTADO.get("snapshots", [])
                if item.get("snapshot_kind") == "sitemap"
            )
            if sitemap_snapshots < 2 and CONTADORES["snapshots"] < _MAX_SNAPSHOTS:
                indice = CONTADORES["snapshots"] + 1
                digest = hashlib.sha1((str(url) + xml_text[:400]).encode("utf-8", errors="ignore")).hexdigest()[:10]
                snapshot_file = f"sitemap_{indice:02d}_{digest}.xml"
                (_DIR / snapshot_file).write_text(xml_text[:_MAX_HTML_CHARS], encoding="utf-8")
                CONTADORES["snapshots"] += 1
                ESTADO.setdefault("snapshots", []).append({
                    "file": snapshot_file,
                    "snapshot_kind": "sitemap",
                    "url": limpiar_url_para_log(url),
                    "http_status": status,
                    "content_type": content_type,
                    "product_candidate": False,
                    "product_jsonld": 0,
                    "html_chars": 0,
                    **sitemap_meta,
                })

        ESTADO["http"] = dict(CONTADORES)
        if CONTADORES["requests"] % 10 == 0 or snapshot_file:
            try:
                guardar_json_atomico(_DIR / "estado.json", ESTADO)
            except Exception:
                pass

        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "status": status,
            "elapsed_ms": elapsed_ms,
            "content_type": content_type,
            "bytes": bytes_n,
            "snapshot": snapshot_file,
            "title": meta.get("title", ""),
            "h1": meta.get("h1", ""),
            "product_jsonld": int(meta.get("product_jsonld", 0)),
            "product_microdata": int(meta.get("product_microdata", 0)),
            "gtin_itemprop": int(meta.get("gtin_itemprop", 0)),
            "product_candidate": candidata,
            **sitemap_meta,
        })
    except Exception as exc:
        _escribir_evento({
            "time": _ahora(),
            "method": str(method).upper(),
            "url": limpiar_url_para_log(url),
            "telemetry_error": f"{type(exc).__name__}: {str(exc)[:180]}",
        })

def _instalar_interceptor_requests() -> bool:
    global _ORIGINAL_REQUEST
    try:
        import requests
    except Exception as exc:
        print(f"[TELEMETRIA] requests no disponible: {exc}", flush=True)
        return False

    _ORIGINAL_REQUEST = requests.sessions.Session.request

    def request_interceptado(self, method, url, *args, **kwargs):
        inicio = time.monotonic()
        CONTADORES["requests"] += 1
        try:
            response = _ORIGINAL_REQUEST(self, method, url, *args, **kwargs)
            _capturar_respuesta(
                str(method),
                str(url),
                response,
                int((time.monotonic() - inicio) * 1000),
            )
            return response
        except Exception as exc:
            CONTADORES["exceptions"] += 1
            _escribir_evento({
                "time": _ahora(),
                "method": str(method).upper(),
                "url": limpiar_url_para_log(str(url)),
                "exception": f"{type(exc).__name__}: {str(exc)[:220]}",
                "elapsed_ms": int((time.monotonic() - inicio) * 1000),
            })
            raise

    requests.sessions.Session.request = request_interceptado
    return True


def _finalizar(exit_code: int, status: str, error: str = "") -> None:
    if not ESTADO:
        return
    ESTADO["finished_at"] = _ahora()
    ESTADO["status"] = status
    ESTADO["exit_code"] = int(exit_code)
    ESTADO["error"] = str(error or "")[:1200]
    ESTADO["http"] = dict(CONTADORES)
    ESTADO["cola_control"] = _resumen_control_colas()
    ESTADO["db_fin"] = contar_productos_y_urls(str(ESTADO.get("db_path") or ""))
    inicio = ESTADO.get("db_inicio") or {}
    fin = ESTADO.get("db_fin") or {}
    for clave, campo in (("productos", "productos_delta"), ("urls_visitadas", "urls_delta")):
        a, b = inicio.get(clave), fin.get(clave)
        ESTADO[campo] = max(0, b - a) if isinstance(a, int) and isinstance(b, int) else None
    try:
        guardar_json_atomico(_DIR / "estado.json", ESTADO)
    except Exception as exc:
        print(f"[TELEMETRIA] No se pudo guardar estado final: {exc}", flush=True)
    print(
        "[TELEMETRIA RESUMEN] "
        f"dominio={ESTADO.get('domain')} | status={status} | exit={exit_code} | "
        f"HTTP={CONTADORES['requests']} | 2xx={CONTADORES['http_2xx']} | "
        f"4xx={CONTADORES['http_4xx']} | 5xx={CONTADORES['http_5xx']} | "
        f"excepciones={CONTADORES['exceptions']} | HTML={CONTADORES['html_responses']} | "
        f"XML={CONTADORES['xml_responses']} | sitemaps={CONTADORES['sitemap_responses']} "
        f"(loc={CONTADORES['sitemap_locations']}) | muestras={CONTADORES['snapshots']} | "
        f"productos_delta={ESTADO.get('productos_delta')} | urls_delta={ESTADO.get('urls_delta')}",
        flush=True,
    )
    print(
        "[TELEMETRIA COLA] " + json.dumps(ESTADO.get("cola_control", {}), ensure_ascii=False),
        flush=True,
    )


class _BoundedUniqueDeque(_DEQUE_ORIGINAL):
    """Deque compatible: solo limita y registra elementos URL del dominio del scraper."""

    def __init__(self, iterable=(), maxlen=None):
        self._maxlen_original = maxlen
        solicitado = _MAX_COLA_URLS if maxlen is None else max(1, int(maxlen))
        self._limite_scraper = min(_MAX_COLA_URLS, solicitado)
        self._claves_vistas = set()
        self._duplicadas = 0
        self._descartadas = 0
        self._externas_bloqueadas = 0
        self._aceptadas = 0
        self._elementos_no_url_observados = 0
        self._items_observados = 0
        self._limite_unicas = _MAX_URLS_UNICAS_COLA
        self._modo_urls = False
        self._urls_pendientes = 0
        self._host_scraper = _HOST_SCRAPER
        super().__init__(maxlen=maxlen)
        _COLAS_ACOTADAS.append(self)
        self.extend(iterable)

    @property
    def maxlen(self):
        return self._limite_scraper if self._modo_urls else self._maxlen_original

    @staticmethod
    def _host(item):
        url = _extraer_url_cola(item)
        if not url:
            return ""
        try:
            return (urlsplit(url).hostname or "").lower().removeprefix("www.")
        except ValueError:
            return ""

    def _es_host_permitido(self, item):
        host = self._host(item)
        if not host or not self._host_scraper:
            return bool(host)
        return host == self._host_scraper or host.endswith("." + self._host_scraper)

    def _cantidad_urls(self):
        # Contador incremental: evita recorrer y parsear toda la cola en cada append.
        return self._urls_pendientes

    def _puede_encolar(self, item):
        url = _extraer_url_cola(item)
        if not url:
            return True
        if not self._modo_urls:
            if self._es_host_permitido(item):
                self._modo_urls = True
            else:
                return True
        if not self._es_host_permitido(item):
            self._externas_bloqueadas += 1
            self._descartadas += 1
            _registrar_evento_cola("blocked", item, "host_externo", queue_id=id(self), pending=self._cantidad_urls())
            return False
        clave = self._clave(item)
        if clave in self._claves_vistas:
            self._duplicadas += 1
            _registrar_evento_cola("rejected", item, "duplicada", queue_id=id(self), pending=self._cantidad_urls())
            return False
        if len(self._claves_vistas) >= self._limite_unicas:
            self._descartadas += 1
            _registrar_evento_cola("rejected", item, "limite_urls_unicas", queue_id=id(self), pending=self._cantidad_urls())
            return False
        return True

    @staticmethod
    def _clave(item):
        url = _extraer_url_cola(item)
        if url:
            try:
                partes = urlsplit(url)
                return "url:" + str((partes.scheme.lower(), partes.netloc.lower(), partes.path or "/", partes.query))
            except ValueError:
                return "url:" + url
        return repr(item)

    def _encolar_al_frente(self, item, motivo):
        """Inserta una ficha prioritaria y, si hace falta, desplaza URLs de menor prioridad."""
        if self._cantidad_urls() >= self._limite_scraper:
            expulsado = None
            if self and self._es_host_permitido(self[-1]):
                expulsado = super().pop()
            else:
                items = list(self)
                indice = next(
                    (i for i in range(len(items) - 1, -1, -1) if self._es_host_permitido(items[i])),
                    None,
                )
                if indice is not None:
                    expulsado = items.pop(indice)
                    super().clear()
                    super().extend(items)
            if expulsado is None:
                self._descartadas += 1
                _registrar_evento_cola(
                    "rejected", item, "cola_llena_sin_victima",
                    queue_id=id(self), pending=self._cantidad_urls(), limit=self._limite_scraper,
                )
                return
            self._urls_pendientes = max(0, self._urls_pendientes - 1)
            self._descartadas += 1
            _registrar_evento_cola(
                "evicted", expulsado, "desplazada_por_prioridad",
                queue_id=id(self), pending=self._cantidad_urls(),
                replacement=_url_cola_para_log(_extraer_url_cola(item)),
                prioridad_nueva=motivo,
            )
        self._claves_vistas.add(self._clave(item))
        super().appendleft(item)
        self._urls_pendientes += 1
        self._aceptadas += 1
        if motivo == "producto_probable":
            # Mantener action=enqueued para compatibilidad; el motivo identifica
            # que el runner aplicó prioridad aunque el scraper llamara append().
            _registrar_evento_cola(
                "enqueued", item, "producto_prioritario",
                queue_id=id(self), pending=self._cantidad_urls(),
                limit=self._limite_scraper, priority="product",
            )
        else:
            _registrar_evento_cola(
                "enqueued_priority", item, "appendleft",
                queue_id=id(self), pending=self._cantidad_urls(), limit=self._limite_scraper,
            )

    def append(self, item):
        self._items_observados += 1
        url = _extraer_url_cola(item)
        if not url:
            self._elementos_no_url_observados += 1
            super().append(item)
            return
        if not self._puede_encolar(item):
            return
        if not self._modo_urls:
            super().append(item)
            return
        if _clasificar_url_cola(url) == "producto_probable":
            # No depender de que Gemini recuerde usar appendleft para fichas:
            # el ejecutor promueve automáticamente las rutas de producto.
            self._encolar_al_frente(item, "producto_probable")
            return
        if self._cantidad_urls() >= self._limite_scraper:
            self._descartadas += 1
            _registrar_evento_cola("rejected", item, "cola_llena", queue_id=id(self), pending=self._cantidad_urls(), limit=self._limite_scraper)
            return
        self._claves_vistas.add(self._clave(item))
        super().append(item)
        self._urls_pendientes += 1
        self._aceptadas += 1
        _registrar_evento_cola("enqueued", item, "append", queue_id=id(self), pending=self._cantidad_urls(), limit=self._limite_scraper)

    def appendleft(self, item):
        self._items_observados += 1
        if not _extraer_url_cola(item):
            self._elementos_no_url_observados += 1
            super().appendleft(item)
            return
        if not self._puede_encolar(item):
            return
        if not self._modo_urls:
            super().appendleft(item)
            return
        self._encolar_al_frente(item, "appendleft")

    def popleft(self):
        item = super().popleft()
        if self._es_host_permitido(item):
            self._urls_pendientes = max(0, self._urls_pendientes - 1)
            _registrar_evento_cola("dequeued", item, "popleft", queue_id=id(self), pending=self._cantidad_urls())
        return item

    def pop(self):
        item = super().pop()
        if self._es_host_permitido(item):
            self._urls_pendientes = max(0, self._urls_pendientes - 1)
            _registrar_evento_cola("dequeued", item, "pop", queue_id=id(self), pending=self._cantidad_urls())
        return item

    def extend(self, iterable):
        for item in iterable:
            self.append(item)

    def extendleft(self, iterable):
        for item in iterable:
            self.appendleft(item)

    def __iadd__(self, iterable):
        self.extend(iterable)
        return self

    def clear(self):
        super().clear()
        self._claves_vistas.clear()
        self._urls_pendientes = 0

    def resumen_control(self):
        return {
            "es_cola_urls": self._modo_urls,
            "pendientes": self._cantidad_urls(),
            "elementos_no_url": len(self) - self._cantidad_urls(),
            "elementos_no_url_observados": self._elementos_no_url_observados,
            "items_observados": self._items_observados,
            "limite": self._limite_scraper,
            "urls_unicas_vistas": len(self._claves_vistas),
            "limite_urls_unicas": self._limite_unicas,
            "duplicadas_bloqueadas": self._duplicadas,
            "externas_bloqueadas": self._externas_bloqueadas,
            "descartadas_por_limite": self._descartadas,
            "aceptadas": self._aceptadas,
        }


def _resumen_control_colas():
    resumenes = [cola.resumen_control() for cola in _COLAS_ACOTADAS]
    colas_url = [x for x in resumenes if x["es_cola_urls"]]
    deques_vacias = [
        x for x in resumenes
        if not x["es_cola_urls"] and int(x.get("items_observados") or 0) == 0
    ]
    deques_no_url = [
        x for x in resumenes
        if not x["es_cola_urls"] and int(x.get("elementos_no_url_observados") or 0) > 0
    ]
    return {
        "deques_observados": len(resumenes),
        "colas_creadas": len(colas_url),
        "deques_no_url": len(deques_no_url),
        "deques_vacias": len(deques_vacias),
        "limite_por_cola": _MAX_COLA_URLS,
        "limite_urls_unicas_por_cola": _MAX_URLS_UNICAS_COLA,
        "pendientes_totales": sum(x["pendientes"] for x in colas_url),
        "elementos_no_url": sum(x["elementos_no_url"] for x in resumenes),
        "elementos_no_url_observados": sum(x.get("elementos_no_url_observados", 0) for x in resumenes),
        "duplicadas_bloqueadas": sum(x["duplicadas_bloqueadas"] for x in colas_url),
        "descartadas_por_limite": sum(x["descartadas_por_limite"] for x in colas_url),
        "externas_bloqueadas": sum(x["externas_bloqueadas"] for x in colas_url),
        "aceptadas": sum(x["aceptadas"] for x in colas_url),
        "eventos_detallados_escritos": _EVENTOS_COLA_ESCRITOS,
        "eventos_omitidos_por_cap": _EVENTOS_COLA_OMITIDOS,
        "eventos_omitidos_resumen": _EVENTOS_COLA_OMITIDOS_RESUMEN,
        "cap_eventos": _MAX_EVENTOS_COLA,
    }


def _conectar_sqlite_seguro(*args, **kwargs):
    """Abre SQLite con espera explícita y activa WAL solo si todavía no está habilitado."""
    # El timeout de conexión cubre el primer acceso; busy_timeout cubre las consultas
    # posteriores. No sobrescribir un timeout que el scraper haya especificado.
    if len(args) < 2 and "timeout" not in kwargs:
        kwargs["timeout"] = 30.0
    conn = _SQLITE_CONNECT_ORIGINAL(*args, **kwargs)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        modo_actual = conn.execute("PRAGMA journal_mode").fetchone()
        if not modo_actual or str(modo_actual[0]).lower() != "wal":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        # No bloquear la extracción por un cambio de journal mode no disponible.
        # El sincronizador difiere las DB activas para evitar competir con el scraper.
        pass
    return conn


class _CapturadorProgreso:
    def __init__(self, destino):
        self.destino = destino
        self.buffer = ""

    def write(self, texto):
        escrito = self.destino.write(texto)
        self.buffer += str(texto)
        while "\n" in self.buffer:
            linea, self.buffer = self.buffer.split("\n", 1)
            coincidencia = re.search(
                r"Visitadas\s*:\s*(\d+).*?Guardadas\s*:\s*(\d+)",
                linea,
                re.I,
            )
            if coincidencia:
                ESTADO["progreso_scraper"] = {
                    "visitadas": int(coincidencia.group(1)),
                    "guardadas": int(coincidencia.group(2)),
                    "linea": linea[:300],
                    "actualizado_en": _ahora(),
                }
                if _DIR is not None:
                    try:
                        guardar_json_atomico(_DIR / "estado.json", ESTADO)
                    except Exception:
                        pass
        return escrito

    def flush(self):
        return self.destino.flush()

    def fileno(self):
        return self.destino.fileno()

    def isatty(self):
        return self.destino.isatty()

    @property
    def encoding(self):
        return getattr(self.destino, "encoding", "utf-8")


def main() -> int:
    global _LOCK, _RUTA_EVENTOS, _RUTA_EVENTOS_COLA, _EVENTOS_COLA_ESCRITOS, _EVENTOS_COLA_OMITIDOS, _EVENTOS_COLA_OMITIDOS_RESUMEN, _DIR
    if len(sys.argv) < 2:
        print("[TELEMETRIA] Uso: scraper_runner.py RUTA_SCRAPER [ARGS...]", flush=True)
        return 64

    script = os.path.abspath(sys.argv[1])
    args_scraper = sys.argv[2:]
    dominio = os.environ.get("SCRAPER_DOMAIN", "")
    attempt_id = os.environ.get("SCRAPER_ATTEMPT_ID", "sin-intento")
    directorio = os.environ.get("SCRAPER_TELEMETRY_DIR", "")
    db_path = os.environ.get("SCRAPER_DB_PATH", "")
    _DIR = Path(directorio) if directorio else Path.cwd() / "telemetria_scraper"
    _DIR.mkdir(parents=True, exist_ok=True)
    _LOCK = __import__("threading").Lock()
    _RUTA_EVENTOS = _DIR / "requests.jsonl"
    _RUTA_EVENTOS_COLA = _DIR / "queue_events.jsonl"
    _EVENTOS_COLA_ESCRITOS = 0
    _EVENTOS_COLA_OMITIDOS = 0
    _EVENTOS_COLA_OMITIDOS_RESUMEN = {"acciones": {}, "motivos": {}, "tipos_url": {}, "muestras": []}
    CONTADORES.update({k: 0 for k in CONTADORES})

    ESTADO.update({
        "version": 1,
        "domain": dominio,
        "script": os.path.basename(script),
        "run_id": os.environ.get("SCRAPER_RUN_ID", "local"),
        "attempt_id": attempt_id,
        "started_at": _ahora(),
        "status": "running",
        "db_path": db_path,
        "db_inicio": contar_productos_y_urls(db_path),
        "http": dict(CONTADORES),
        "snapshots": [],
        "queue_events_file": "queue_events.jsonl",
        "requests_events_file": "requests.jsonl",
    })
    guardar_json_atomico(_DIR / "estado.json", ESTADO)
    print(
        f"[SCRAPER_START] dominio={dominio} intento={attempt_id} script={os.path.basename(script)} "
        f"db={db_path} db_inicio={ESTADO['db_inicio']}",
        flush=True,
    )
    print(
        f"[SCRAPER_LIMITS] queue_pending={_MAX_COLA_URLS} queue_unique={_MAX_URLS_UNICAS_COLA} "
        f"queue_event_cap={_MAX_EVENTOS_COLA} request_event_cap={_MAX_EVENTOS}",
        flush=True,
    )
    _instalar_interceptor_requests()

    exit_code = 0
    status = "completed"
    error = ""

    def manejar_sigterm(_signum, _frame):
        raise SystemExit(143)

    try:
        signal.signal(signal.SIGTERM, manejar_sigterm)
    except Exception:
        pass

    sys.argv = [script] + args_scraper
    stdout_original = sys.stdout
    sys.stdout = _CapturadorProgreso(stdout_original)
    try:
        # Interceptar collections solo para el módulo del scraper generado.
        # Un parche global también captura deque internos de requests/urllib3/bs4,
        # inflando "deques_no_url" y contaminando la telemetría de navegación.
        _COLAS_ACOTADAS.clear()
        import bs4  # precarga dependencias antes del interceptor temporal
        collections_proxy = types.ModuleType("collections")
        collections_proxy.__dict__.update(collections.__dict__)
        collections_proxy.deque = _BoundedUniqueDeque
        import_original = builtins.__import__
        script_path = os.path.abspath(script)

        def importar_para_scraper(name, globals=None, locals=None, fromlist=(), level=0):
            modulo = import_original(name, globals, locals, fromlist, level)
            archivo_importador = (globals or {}).get("__file__", "")
            if (
                name == "collections"
                and archivo_importador
                and os.path.abspath(archivo_importador) == script_path
            ):
                return collections_proxy
            return modulo

        builtins.__import__ = importar_para_scraper
        sqlite3.connect = _conectar_sqlite_seguro
        try:
            runpy.run_path(script, run_name="__main__")
        finally:
            builtins.__import__ = import_original
            sqlite3.connect = _SQLITE_CONNECT_ORIGINAL
    except SystemExit as exc:
        valor = exc.code
        exit_code = int(valor) if isinstance(valor, int) else (0 if valor is None else 1)
        if exit_code == 143:
            status = "interrupted"
            error = "Proceso detenido mediante SIGTERM (pausa, reparación o cierre del supervisor)."
        else:
            status = "completed" if exit_code == 0 else "failed"
    except BaseException as exc:
        exit_code = 1
        status = "failed"
        error = f"{type(exc).__name__}: {str(exc)}"
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        sys.stdout = stdout_original
        collections.deque = _DEQUE_ORIGINAL
        sqlite3.connect = _SQLITE_CONNECT_ORIGINAL
        _finalizar(exit_code, status, error)
        # Evita que pruebas u otros módulos escriban en rutas temporales ya cerradas.
        _RUTA_EVENTOS = None
        _RUTA_EVENTOS_COLA = None

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
