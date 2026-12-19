from __future__ import annotations

import json
import re
import unicodedata
from typing import Any, Dict, Iterable, List

from bs4 import BeautifulSoup


_TEMPORADA = re.compile(
    r"\b(?:temporada|verano|invierno|otono|primavera|coleccion|colección|"
    r"sale|oferta|ofertas|promocion|promoción|black\s*friday|cyber\s*monday|"
    r"liquidacion|liquidación|novedades|destacados|outlet)\b",
    re.IGNORECASE,
)
_NAVEGACION = {
    "inicio", "home", "shop", "tienda", "catalogo", "catálogo", "productos",
    "marcas", "brands", "ofertas", "novedades", "ver todo", "todos",
}


def normalizar_semantica(valor: Any) -> str:
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", texto.lower()).strip()


def validar_categoria_comercial(valor: Any) -> List[str]:
    texto = str(valor or "").strip()
    clave = normalizar_semantica(texto)
    motivos: List[str] = []
    if not clave:
        return ["CATEGORIA_VACIA"]
    if clave in _NAVEGACION:
        motivos.append("CATEGORIA_NAVEGACION")
    if _TEMPORADA.search(clave):
        motivos.append("CATEGORIA_TEMPORAL_O_PROMOCIONAL")
    if re.search(r"\b(?:filtros?|ordenar por|mas vendidos|más vendidos|best sellers?)\b", clave):
        motivos.append("CATEGORIA_FILTRO_O_ORDEN")
    return motivos


def _tipo_producto(item: Dict[str, Any]) -> bool:
    tipo = item.get("@type", [])
    tipos = tipo if isinstance(tipo, list) else [tipo]
    return any(str(x).lower().rsplit("/", 1)[-1] == "product" for x in tipos)


def _recorrer_json(valor: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(valor, dict):
        yield valor
        for child in valor.values():
            yield from _recorrer_json(child)
    elif isinstance(valor, list):
        for child in valor:
            yield from _recorrer_json(child)


def _nombre_marca(valor: Any) -> str:
    if isinstance(valor, dict):
        return str(valor.get("name") or valor.get("legalName") or "").strip()
    if isinstance(valor, list):
        return ", ".join(filter(None, (_nombre_marca(x) for x in valor)))
    return str(valor or "").strip()


def _texto_categoria(valor: Any) -> str:
    if isinstance(valor, dict):
        return str(valor.get("name") or valor.get("value") or "").strip()
    if isinstance(valor, list):
        partes = [_texto_categoria(x) for x in valor]
        return " > ".join(x for x in partes if x)
    return str(valor or "").strip()


def extraer_evidencia_semantica(html: str) -> Dict[str, Any]:
    """Extrae señales de la ficha de producto; deliberadamente no usa menús globales."""
    soup = BeautifulSoup(str(html or ""), "html.parser")
    productos: List[Dict[str, Any]] = []
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = tag.string or tag.get_text(" ", strip=True)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        for item in _recorrer_json(data):
            if _tipo_producto(item):
                brand = _nombre_marca(item.get("brand") or item.get("manufacturer"))
                category = _texto_categoria(item.get("category"))
                productos.append({
                    "name": str(item.get("name") or "")[:180],
                    "brand": brand[:100],
                    "category": str(category or "")[:180],
                    "gtin": str(item.get("gtin13") or item.get("gtin") or item.get("gtin14") or "")[:20],
                })

    # Product microdata es frecuente en PrestaShop y complementa JSON-LD.
    for scope in soup.select('[itemscope][itemtype*="Product" i]')[:8]:
        def microdato(propiedad: str) -> str:
            nodo = scope.select_one(f'[itemprop="{propiedad}"]')
            if nodo is None:
                return ""
            return str(nodo.get("content") or nodo.get("value") or " ".join(nodo.stripped_strings)).strip()

        nombre = microdato("name")
        marca = _nombre_marca(microdato("brand") or microdato("manufacturer"))
        categorias_micro = [
            str(n.get("content") or n.get("value") or " ".join(n.stripped_strings)).strip()
            for n in scope.select('[itemprop="category"]')
        ]
        categorias_micro = [x for x in categorias_micro if x]
        if nombre or marca or categorias_micro:
            productos.append({
                "name": nombre[:180],
                "brand": marca[:100],
                "category": " > ".join(categorias_micro)[:180],
                "gtin": microdato("gtin13") or microdato("gtin") or microdato("gtin14"),
            })

    meta_brand: List[str] = []
    meta_category: List[str] = []
    for tag in soup.find_all("meta"):
        key = " ".join(str(tag.get(k) or "") for k in ("itemprop", "property", "name")).lower()
        content = str(tag.get("content") or "").strip()
        if content and any(x in key for x in ("brand", "manufacturer", "marca")):
            meta_brand.append(content[:100])
        if content and any(x in key for x in ("product:category", "product.category", "product_category")):
            meta_category.append(content[:140])

    spec_brands: List[str] = []
    for scope in soup.select("main, [role='main'], #product, .product, .product-detail, .product-view")[:8]:
        for row in scope.select("tr, li, .attribute, .product-attribute, dl > div")[:80]:
            label = " ".join((row.select_one("th, dt, .label, strong") or row).stripped_strings)
            value_node = row.select_one("td, dd, .value")
            value = " ".join(value_node.stripped_strings) if value_node else ""
            if re.search(r"\b(marca|brand|fabricante|manufacturer)\b", label, re.I) and value:
                spec_brands.append(value[:100])

    breadcrumbs: List[str] = []
    selectors = (
        "nav.breadcrumb", "ol.breadcrumb", "ul.breadcrumb", "div.breadcrumb",
        ".breadcrumb", ".breadcrumbs[aria-label]",
        "[aria-label*='breadcrumb' i]", "[itemtype*='BreadcrumbList']",
    )
    for selector in selectors:
        for container in soup.select(selector)[:4]:
            for node in container.select("a, span, li, [itemprop='name']")[:20]:
                value = " ".join(node.stripped_strings).strip()
                if value and len(value) <= 100 and value not in breadcrumbs:
                    breadcrumbs.append(value)

    product_names = [x["name"] for x in productos if x["name"]]
    h1 = soup.find("h1")
    return {
        "jsonld_products": productos[:5],
        "meta_brand": list(dict.fromkeys(meta_brand))[:8],
        "meta_category": list(dict.fromkeys(meta_category))[:8],
        "specification_brand": list(dict.fromkeys(spec_brands))[:8],
        "product_breadcrumbs": breadcrumbs[:16],
        "h1": " ".join(h1.stripped_strings)[:180] if h1 else "",
        "jsonld_product_names": product_names[:5],
    }


def validar_campos_contra_evidencia(producto: Dict[str, Any], evidencia: Dict[str, Any]) -> List[str]:
    """Exige que marca y categorías aparezcan en señales de la ficha, no en el menú."""
    motivos: List[str] = []
    if not isinstance(evidencia, dict) or evidencia.get("error"):
        return ["FICHA_SIN_EVIDENCIA_DESCARGABLE"]

    marcas = []
    categorias = []
    rutas: List[List[str]] = []
    nombres_producto = {
        normalizar_semantica(valor)
        for valor in [
            evidencia.get("h1"),
            *(evidencia.get("jsonld_product_names") or []),
            *[item.get("name") for item in (evidencia.get("jsonld_products") or []) if isinstance(item, dict)],
        ]
        if normalizar_semantica(valor)
    }
    for item in evidencia.get("jsonld_products") or []:
        if item.get("brand"):
            marcas.append(str(item["brand"]))
        categoria = str(item.get("category") or "").strip()
        if categoria:
            partes = [
                x.strip() for x in re.split(r"\s*(?:>|/|\\|»|›)\s*", categoria)
                if x.strip() and normalizar_semantica(x) not in nombres_producto
            ]
            if partes:
                rutas.append(partes)
                categorias.extend(partes)
    marcas.extend(evidencia.get("meta_brand") or [])
    marcas.extend(evidencia.get("specification_brand") or [])
    for categoria_meta in evidencia.get("meta_category") or []:
        partes_meta = [
            x.strip() for x in re.split(r"\s*(?:>|/|»|›)\s*", str(categoria_meta))
            if x.strip() and normalizar_semantica(x) not in nombres_producto
        ]
        if partes_meta:
            rutas.append(partes_meta)
            categorias.extend(partes_meta)
    breadcrumbs = [
        str(x).strip() for x in (evidencia.get("product_breadcrumbs") or [])
        if str(x).strip() and normalizar_semantica(x) not in nombres_producto
    ]
    if breadcrumbs:
        rutas.append(breadcrumbs)
        categorias.extend(breadcrumbs)

    marca = normalizar_semantica(producto.get("marca"))
    marcas_norm = {normalizar_semantica(x) for x in marcas if normalizar_semantica(x)}
    if not marca or marca not in marcas_norm:
        motivos.append("MARCA_SIN_EVIDENCIA_EXPLICITA_EN_FICHA")

    cat1 = normalizar_semantica(producto.get("cat1"))
    cat2 = normalizar_semantica(producto.get("cat2"))
    cats_norm = {normalizar_semantica(x) for x in categorias if normalizar_semantica(x)}
    if cat1 and cat1 in nombres_producto:
        motivos.append("CAT1_ES_NOMBRE_DE_PRODUCTO")
    if cat2 and cat2 in nombres_producto:
        motivos.append("CAT2_ES_NOMBRE_DE_PRODUCTO")
    if not cat1 or cat1 not in cats_norm:
        motivos.append("CAT1_SIN_EVIDENCIA_EN_TAXONOMIA_DE_FICHA")
    if not cat2 or cat2 not in cats_norm:
        motivos.append("CAT2_SIN_EVIDENCIA_EN_TAXONOMIA_DE_FICHA")

    if cat1 and cat2 and cat1 != cat2:
        jerarquia = False
        for ruta in rutas:
            ruta_norm = [normalizar_semantica(x) for x in ruta]
            if cat1 in ruta_norm and cat2 in ruta_norm and ruta_norm.index(cat1) < ruta_norm.index(cat2):
                jerarquia = True
                break
        if not jerarquia:
            motivos.append("CATEGORIAS_SIN_JERARQUIA_DEMOSTRABLE_EN_FICHA")
    return list(dict.fromkeys(motivos))
