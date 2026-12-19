"""Evidencia estructural HTML para asistir la generación de scrapers.

No descarga páginas, no genera productos y no sustituye la validación de catálogo.
Analiza únicamente HTML ya descargado por la radiografía y devuelve evidencia acotada.
"""
from __future__ import annotations
import re
from typing import Any
from urllib.parse import urlparse

_MAX_PRODUCTS = 5
_MAX_TEXT = 220
_MAX_FIELDS = 18
_EAN_RE = re.compile(r"(?<!\d)(?:\d{8}|\d{12,14})(?!\d)")
_PRODUCT_TYPES = {"product", "individualproduct", "productmodel", "someproducts"}


def _compact(value: Any, limit: int = _MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else [value] if value is not None else []


def _bounded_value(value: Any, depth: int = 0) -> Any:
    """Limita tamaño/profundidad de datos externos antes de incorporarlos al prompt."""
    if depth >= 4:
        return _compact(value, 180) if value is not None else None
    if isinstance(value, dict):
        return {
            _compact(key, 60): _bounded_value(item, depth + 1)
            for key, item in list(value.items())[:12]
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_value(item, depth + 1) for item in value[:5]]
    if isinstance(value, str):
        return _compact(value, 260)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _compact(value, 180)


def _walk_products(value: Any, found: list[dict], depth: int = 0) -> None:
    if depth > 12 or len(found) >= _MAX_PRODUCTS:
        return
    if isinstance(value, list):
        for item in value:
            _walk_products(item, found, depth + 1)
        return
    if not isinstance(value, dict):
        return
    types = {_compact(x).rstrip("/").rsplit("/", 1)[-1].casefold() for x in _as_list(value.get("@type"))}
    if types & _PRODUCT_TYPES:
        product = {}
        for key in (
            "name", "sku", "mpn", "gtin", "gtin8", "gtin12", "gtin13",
            "gtin14", "brand", "category", "description", "url", "image",
            "offers", "price", "priceCurrency", "availability",
        ):
            if key in value:
                product[key] = _bounded_value(value[key])
        found.append(product)
    for key in ("@graph", "mainEntity", "mainEntityOfPage", "itemListElement", "hasVariant"):
        if key in value:
            _walk_products(value[key], found, depth + 1)


def _normalizar_productos_estructurados(datos: dict) -> list[dict]:
    productos: list[dict] = []
    for formato in ("json-ld", "microdata"):
        for item in _as_list(datos.get(formato)):
            _walk_products(item, productos)
            if len(productos) >= _MAX_PRODUCTS:
                return productos[:_MAX_PRODUCTS]
    return productos[:_MAX_PRODUCTS]


def _extraer_extruct(html: str, url: str) -> dict:
    try:
        import extruct
        datos = extruct.extract(
            html,
            base_url=url,
            syntaxes=("json-ld", "microdata", "opengraph", "microformat"),
            uniform=True,
        )
        productos = _normalizar_productos_estructurados(datos)
        resumen = {
            "formatos_detectados": sorted(
                key for key, value in datos.items() if value
            ),
            "productos": productos,
            "opengraph": [],
        }
        for item in _as_list(datos.get("opengraph"))[:3]:
            if isinstance(item, dict):
                resumen["opengraph"].append({
                    _compact(k, 60): _compact(v)
                    for k, v in list(item.items())[:_MAX_FIELDS]
                    if isinstance(v, (str, int, float))
                })
        return resumen
    except Exception as exc:
        return {
            "formatos_detectados": [],
            "productos": [],
            "opengraph": [],
            "error": f"{type(exc).__name__}: {_compact(exc, 140)}",
        }


def _extraer_scrapling(html: str, url: str) -> dict:
    try:
        from scrapling.parser import Selector
        page = Selector(html, url=url)
        headings = [_compact(x) for x in page.css("h1::text, h2::text").getall()[:8]]
        title = _compact(page.css("title::text").get())
        product_nodes = []
        selectors = (
            "[itemtype*=Product]", "[itemprop*=name]", "[class*=product-detail]",
            "[class*=product-info]", "[id*=product]",
        )
        vistos = set()
        for selector in selectors:
            for node in page.css(selector)[:4]:
                snippet = _compact(node.get(), 500)
                if snippet and snippet not in vistos:
                    vistos.add(snippet)
                    product_nodes.append(snippet)
                if len(product_nodes) >= 8:
                    break
            if len(product_nodes) >= 8:
                break
        metas = {}
        for node in page.css("meta[name], meta[property], meta[itemprop]")[:60]:
            attrs = getattr(node, "attrib", {}) or {}
            key = attrs.get("property") or attrs.get("name") or attrs.get("itemprop")
            val = attrs.get("content")
            if key and val and any(k in key.casefold() for k in (
                "product", "brand", "price", "gtin", "ean", "sku", "category", "og:"
            )):
                metas[_compact(key, 80)] = _compact(val)
                if len(metas) >= _MAX_FIELDS:
                    break
        attrs = set()
        for node in page.css(
            "[itemprop], [itemscope], [data-product], [class*=product], [id*=product]"
        )[:250]:
            for key in (getattr(node, "attrib", {}) or {}).keys():
                if key.startswith(("data-", "itemprop")) and any(
                    k in key.casefold()
                    for k in ("product", "brand", "price", "ean", "gtin", "sku")
                ):
                    attrs.add(_compact(key, 70).casefold())
        attrs = sorted(attrs)[:30]
        return {
            "parser": "scrapling",
            "title": title,
            "headings": headings,
            "meta_producto": metas,
            "atributos_producto": attrs,
            "nodos_candidatos": product_nodes,
        }
    except Exception as exc:
        return {
            "parser": "scrapling",
            "error": f"{type(exc).__name__}: {_compact(exc, 140)}",
            "title": "",
            "headings": [],
            "meta_producto": {},
            "atributos_producto": [],
            "nodos_candidatos": [],
        }


def analizar_html_producto(url: str, html: str) -> dict[str, Any]:
    """Devuelve señales deterministas, acotadas y serializables del HTML recibido."""
    contenido = str(html or "")
    eans = list(dict.fromkeys(_EAN_RE.findall(contenido)))[:20]
    extruct = _extraer_extruct(contenido, url)
    scrapling = _extraer_scrapling(contenido, url)
    host = (urlparse(url).hostname or "").lower()
    return {
        "version": 1,
        "url_host": host,
        "html_chars": len(contenido),
        "ean_like_values": eans,
        "ean_count": len(eans),
        "extruct": extruct,
        "scrapling": scrapling,
        "interpretacion": (
            "product_structured_data" if extruct.get("productos")
            else "ean_without_product_jsonld" if eans
            else "no_strong_product_signal"
        ),
    }
