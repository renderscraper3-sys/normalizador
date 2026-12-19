from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from config import SENSORES_RADIOGRAFIA_FILE
from core.memoria_evolutiva import LOCK_ESTADO, _leer_o_hidratar_json
from core.supabase_sync import guardar_estado_cloud
from generador.evidencia_html import analizar_html_producto

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
}

DEFAULT_SENSORES: Dict[str, Any] = {
    "version": 3,
    "corridas_analizadas": 0,
    "keywords_nodos": {
        "brand": 10, "marca": 10, "ean": 10, "gtin": 10, "barcode": 9,
        "codigo": 8, "sku": 7, "manufacturer": 8, "fabricante": 8,
        "ficha": 6, "spec": 6, "atributo": 6,
    },
    "keywords_breadcrumbs": {
        "breadcrumb": 10, "migas": 9, "ruta": 8, "path": 7, "category": 7, "categoria": 7,
    },
    "keywords_meta": {
        "title": 8, "brand": 10, "price": 7, "gtin": 10, "ean": 10,
        "sku": 7, "category": 8, "product": 8, "og:": 7,
    },
    "presupuesto_caracteres": {
        "json_ld_max": 1400,
        "max_nodos_clave": 6,
        "ventana_ean_radio": 320,
        "max_links_internos": 20,
    },
    "params_basura_globales": [
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "fbclid", "gclid", "orderby", "order", "dir", "sort", "limit",
        "view", "mode", "filter", "filtro", "color", "talle", "size",
        "min_price", "max_price", "precio_min", "precio_max",
    ],
}


def cargar_sensores_evolutivos() -> Dict[str, Any]:
    with LOCK_ESTADO:
        return _leer_o_hidratar_json(SENSORES_RADIOGRAFIA_FILE, "sensores_radiografia", DEFAULT_SENSORES)


def guardar_sensores_evolutivos(sensores: Dict[str, Any], sync_nube: bool = True) -> None:
    import os
    ruta_tmp = SENSORES_RADIOGRAFIA_FILE + ".tmp"
    with LOCK_ESTADO:
        with open(ruta_tmp, "w", encoding="utf-8") as f:
            json.dump(sensores, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(ruta_tmp, SENSORES_RADIOGRAFIA_FILE)
    if sync_nube:
        guardar_estado_cloud("sensores_radiografia", sensores)


def registrar_fallo_sensor(plataforma: str, error_key: str, detalle: str = "") -> None:
    """Ajusta de forma acotada los sensores de radiografía según fallos comprobados."""
    sensores = cargar_sensores_evolutivos()
    sensores.setdefault("aprendizaje_fallos", {})
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    fila = sensores["aprendizaje_fallos"].setdefault(plat, {})
    fila[error_key] = int(fila.get(error_key, 0)) + 1
    fila["ultima_vez"] = datetime.now(timezone.utc).isoformat()
    if detalle:
        fila["ultimo_detalle"] = str(detalle)[:220]

    nodos = sensores.setdefault("keywords_nodos", {})
    metas = sensores.setdefault("keywords_meta", {})
    presupuesto = sensores.setdefault("presupuesto_caracteres", {})
    if error_key == "MISSING_BRAND":
        for k in ("brand", "marca", "manufacturer", "fabricante"):
            nodos[k] = min(20, int(nodos.get(k, 10)) + 1)
        presupuesto["max_nodos_clave"] = min(12, int(presupuesto.get("max_nodos_clave", 6)) + 1)
    elif error_key == "EAN_NOT_FOUND":
        for k in ("ean", "gtin", "barcode", "codigo"):
            nodos[k] = min(20, int(nodos.get(k, 10)) + 1)
        presupuesto["ventana_ean_radio"] = min(600, int(presupuesto.get("ventana_ean_radio", 320)) + 80)
    elif error_key == "BAD_CATEGORY":
        for k in ("category", "categoria"):
            metas[k] = min(20, int(metas.get(k, 8)) + 1)
        for k in ("breadcrumb", "migas", "ruta", "category", "categoria"):
            sensores.setdefault("keywords_breadcrumbs", {})[k] = min(
                20, int(sensores["keywords_breadcrumbs"].get(k, 7)) + 1
            )
    elif error_key in ("PAGINATION", "ZERO_SAVED", "STAGNATION"):
        presupuesto["max_links_internos"] = min(40, int(presupuesto.get("max_links_internos", 20)) + 5)
        if error_key == "ZERO_SAVED":
            presupuesto["ventana_ean_radio"] = min(600, int(presupuesto.get("ventana_ean_radio", 320)) + 40)

    sensores["version"] = 3
    guardar_sensores_evolutivos(sensores, sync_nube=True)


def registrar_exito_sensor(plataforma: str, fuentes: List[str]) -> None:
    sensores = cargar_sensores_evolutivos()
    plat = (plataforma or "GENERAL").strip() or "GENERAL"
    obs = sensores.setdefault("fuentes_exitosas_por_plataforma", {}).setdefault(plat, {})
    for fuente in fuentes:
        if fuente:
            obs[fuente] = int(obs.get(fuente, 0)) + 1
    guardar_sensores_evolutivos(sensores, sync_nube=True)


def _compactar_espacios(texto: str) -> str:
    return re.sub(r"\s+", " ", texto).strip()


def _resumir_html_muestra(url: str, html: str) -> Dict[str, Any]:
    """Resume evidencia estructural de una ficha sin enviar HTML completo a Gemini."""
    soup = BeautifulSoup(html or "", "html.parser")
    h1 = [_compactar_espacios(x.get_text(" ", strip=True))[:140] for x in soup.find_all("h1")[:2]]
    json_ld = []
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)})[:3]:
        raw = _compactar_espacios(tag.string or tag.get_text() or "")
        if raw:
            json_ld.append(raw[:1800])
    meta = {}
    for tag in soup.find_all("meta"):
        key = tag.get("property") or tag.get("name") or tag.get("itemprop")
        value = tag.get("content")
        if key and value and any(x in str(key).lower() for x in ("product", "brand", "price", "gtin", "ean", "sku", "category", "og:")):
            meta[str(key)[:80]] = _compactar_espacios(str(value))[:160]
        if len(meta) >= 24:
            break
    itemprops = sorted({
        str(tag.get("itemprop")).strip().lower()
        for tag in soup.find_all(attrs={"itemprop": True})
        if str(tag.get("itemprop")).strip()
    })[:30]
    data_attrs = sorted({
        str(attr).lower()
        for tag in soup.find_all(True)
        for attr in tag.attrs
        if str(attr).lower().startswith("data-")
        and any(x in str(attr).lower() for x in ("product", "brand", "price", "ean", "gtin", "sku", "variant"))
    })[:30]
    class_signals = sorted({
        str(cls).lower()
        for tag in soup.find_all(True)
        for cls in (tag.get("class") or [])
        if any(x in str(cls).lower() for x in ("product", "detail", "breadcrumb", "price", "brand", "sku", "catalog"))
    })[:30]
    asset_signals = []
    for tag in soup.find_all("script", src=True) + soup.find_all("link", href=True):
        asset = str(tag.get("src") or tag.get("href") or "").lower()
        for marker in ("wp-content", "woocommerce", "prestashop", "shopify", "tiendanube", "magento", "requirejs", "vtex"):
            if marker in asset and marker not in asset_signals:
                asset_signals.append(marker)
    crumbs = []
    for tag in soup.find_all(lambda t: t.name in ("nav", "ol", "ul", "div") and any(
        x in " ".join(t.get("class") or []).lower() + " " + str(t.get("id") or "").lower()
        for x in ("breadcrumb", "breadcrumbs", "migas", "product-path")
    ))[:2]:
        value = _compactar_espacios(tag.get_text(" > ", strip=True))
        if value:
            crumbs.append(value[:240])
    return {
        "url": url, "h1": h1, "json_ld": json_ld, "meta_producto": meta,
        "itemprop": itemprops, "data_atributos": data_attrs,
        "clases_producto": class_signals, "assets_cms": asset_signals,
        "breadcrumbs": crumbs,
    }


def _construir_huella_infraestructura(muestras_html: List[Tuple[str, str]]) -> Dict[str, Any]:
    """Firma agnóstica de plataforma basada en señales repetidas entre fichas."""
    conteo: Dict[str, int] = {}
    for url, html in muestras_html:
        resumen = _resumir_html_muestra(url, html)
        senales = set()
        for bloque in resumen["json_ld"]:
            tipos = re.findall(r'"@type"\s*:\s*(?:\[([^\]]+)\]|"([^"]+)")', bloque)
            for grupo in tipos:
                valor = " ".join(grupo).strip().strip('"').lower()
                for parte in re.split(r'[,"]+', valor):
                    if parte.strip():
                        senales.add("jsonld:" + parte.strip())
        senales.update("itemprop:" + x for x in resumen["itemprop"])
        senales.update("data:" + x for x in resumen["data_atributos"])
        senales.update("class:" + x for x in resumen["clases_producto"])
        senales.update("asset:" + x for x in resumen["assets_cms"])
        senales.update("meta:" + x.lower() for x in resumen["meta_producto"])
        for senal in senales:
            conteo[senal] = conteo.get(senal, 0) + 1
    total = max(1, len(muestras_html))
    umbral = max(1, (total + 1) // 2)
    estables = sorted(s for s, n in conteo.items() if n >= umbral)[:32]
    if len(estables) < 2:
        return {"id": "", "senales": estables, "muestras": total, "confianza": "baja"}
    huella = hashlib.sha256("|".join(estables).encode("utf-8")).hexdigest()[:20]
    return {
        "id": huella, "senales": estables, "muestras": total,
        "confianza": "alta" if len(estables) >= 5 else "media",
    }


def obtener_pistas_sitemap(base_url: str) -> Dict[str, Any]:
    sitemaps: List[str] = []
    muestras_urls: List[str] = []
    total_locs = 0

    try:
        r_rob = requests.get(f"{base_url}/robots.txt", headers=HEADERS_HTTP, timeout=7)
        if r_rob.status_code == 200:
            for line in r_rob.text.splitlines():
                if line.lower().startswith("sitemap:"):
                    sm = line.split(":", 1)[1].strip()
                    if sm not in sitemaps:
                        sitemaps.append(sm)
    except Exception:
        pass

    if not sitemaps:
        sitemaps.append(f"{base_url}/sitemap.xml")

    for sm_url in sitemaps[:2]:
        try:
            r_sm = requests.get(sm_url, headers=HEADERS_HTTP, timeout=8)
            if r_sm.status_code == 200 and "<loc>" in r_sm.text:
                locs = re.findall(r"<loc>\s*(.*?)\s*</loc>", r_sm.text, flags=re.IGNORECASE)
                total_locs += len(locs)
                for loc in locs[:30]:
                    loc = loc.strip()
                    if loc.endswith(".xml") and loc not in sitemaps:
                        sitemaps.append(loc)
                    elif len(muestras_urls) < 10:
                        muestras_urls.append(loc)
        except Exception:
            continue

    return {
        "sitemaps_detectados": sitemaps[:4],
        "urls_ejemplo_sitemap": muestras_urls[:10],
        "total_urls_estimadas_sitemap": total_locs,
    }


def extraer_radiografia_pagina(tienda: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    sensores = cargar_sensores_evolutivos()
    pres = sensores["presupuesto_caracteres"]
    kw_nodos = sorted(sensores["keywords_nodos"].items(), key=lambda x: x[1], reverse=True)
    kw_bread = sorted(sensores["keywords_breadcrumbs"].items(), key=lambda x: x[1], reverse=True)
    kw_meta = [k for k, _ in sorted(sensores["keywords_meta"].items(), key=lambda x: x[1], reverse=True)]

    muestras = tienda.get("urls_muestra") or []
    if not muestras:
        raise ValueError(f"La tienda {tienda.get('dominio')} no tiene urls_muestra.")

    primera = muestras[0]
    resp = None
    html_raw = ""
    muestras_probadas: List[Dict[str, Any]] = []
    html_muestras: Dict[str, str] = {}

    # Si la primera URL candidata no contiene su EAN, probamos otras fichas conocidas
    # antes de concluir que la tienda no permite extraer productos.
    for indice, candidata in enumerate(muestras[:4]):
        url_candidata = str(candidata.get("url") or "").strip()
        ean_candidato = re.sub(r"\D", "", str(candidata.get("ean") or ""))
        if not url_candidata:
            continue
        try:
            respuesta = requests.get(
                url_candidata,
                headers=HEADERS_HTTP,
                timeout=15 if indice == 0 else 8,
            )
            respuesta.raise_for_status()
            html_candidato = respuesta.text or ""
            html_muestras[url_candidata] = html_candidato
            ean_presente = bool(
                ean_candidato and re.search(
                    r"(?<!\d)" + re.escape(ean_candidato) + r"(?!\d)",
                    html_candidato,
                )
            )
            soup_candidata = BeautifulSoup(html_candidato, "html.parser")
            h1_tag = soup_candidata.find("h1")
            h1_candidata = _compactar_espacios(
                h1_tag.get_text(" ", strip=True)
            ) if h1_tag else ""
            muestras_probadas.append({
                "url": url_candidata,
                "ean_esperado": ean_candidato,
                "http_status": int(respuesta.status_code),
                "content_type": str(respuesta.headers.get("Content-Type") or "")[:100],
                "html_chars": len(html_candidato),
                "ean_presente_html": ean_presente,
                "h1": h1_candidata[:120],
            })
            if resp is None:
                primera, resp, html_raw = candidata, respuesta, html_candidato
            if ean_presente:
                primera, resp, html_raw = candidata, respuesta, html_candidato
                break
        except Exception as exc:
            muestras_probadas.append({
                "url": url_candidata,
                "ean_esperado": ean_candidato,
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            })

    if resp is None:
        detalle = " | ".join(
            f"{m.get('url', '')}: {m.get('error', 'sin respuesta')}"
            for m in muestras_probadas
        )
        raise RuntimeError(
            f"No se pudo descargar ninguna URL de muestra. {detalle[:500]}"
        )

    # Completar hasta cinco fichas de muestra. Esta evidencia guía la generación,
    # pero nunca sustituye la validación real de los productos.
    host_muestra = urlparse(str(primera["url"])).netloc.lower()
    for candidata in muestras[:6]:
        url_extra = str(candidata.get("url") or "").strip()
        if not url_extra or url_extra in html_muestras or urlparse(url_extra).netloc.lower() != host_muestra:
            continue
        try:
            extra = requests.get(url_extra, headers=HEADERS_HTTP, timeout=7)
            extra.raise_for_status()
            html_muestras[url_extra] = extra.text or ""
        except Exception as exc:
            muestras_probadas.append({
                "url": url_extra,
                "ean_esperado": re.sub(r"\D", "", str(candidata.get("ean") or "")),
                "error": f"{type(exc).__name__}: {str(exc)[:100]}",
            })

    url_muestra = str(primera["url"])
    ean_ref = str(primera.get("ean") or "")
    parsed = urlparse(url_muestra)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    soup = BeautifulSoup(html_raw, "html.parser")
    muestras_evidencia = [
        _resumir_html_muestra(url, html_muestras[url])
        for url in list(html_muestras)[:5]
    ]
    huella_infraestructura = _construir_huella_infraestructura([
        (url, html_muestras[url]) for url in list(html_muestras)[:5]
    ])

    json_ld_list: List[str] = []
    max_jld = int(pres.get("json_ld_max", 1400))
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        txt = _compactar_espacios(tag.string or tag.get_text() or "")
        if txt:
            json_ld_list.append(txt[:max_jld])
        if len(json_ld_list) >= 2:
            break

    metas: Dict[str, str] = {}
    for m in soup.find_all("meta"):
        clave = m.get("property") or m.get("name") or m.get("itemprop")
        contenido = m.get("content")
        if clave and contenido and any(k in str(clave).lower() for k in kw_meta):
            metas[str(clave)] = _compactar_espacios(str(contenido))[:140]

    breadcrumbs_html: List[str] = []
    lista_kw_bread = [k for k, _ in kw_bread]
    for el in soup.find_all(
        lambda t: t.name in ("nav", "ol", "ul", "div")
        and any(
            kw in " ".join(t.get("class") or []).lower() + " " + str(t.get("id") or "").lower()
            for kw in lista_kw_bread
        )
    ):
        bloque = _compactar_espacios(str(el))
        if 20 < len(bloque) < 1400:
            breadcrumbs_html.append(bloque[:1200])
            break

    h1_list = [_compactar_espacios(h.get_text(" ", strip=True)) for h in soup.find_all("h1")[:2]]

    candidatos_nodos: List[Tuple[int, str]] = []
    for el in soup.find_all(lambda t: t.name in ("span", "div", "p", "li", "td", "dd", "a", "img")):
        firma = (
            " ".join(el.get("class") or []).lower()
            + " " + str(el.get("id") or "").lower()
            + " " + str(el.get("itemprop") or "").lower()
            + " " + " ".join(str(k).lower() for k in el.attrs.keys() if str(k).startswith("data-"))
        )
        peso = sum(p for kw, p in kw_nodos if kw in firma)
        if peso > 0:
            s = _compactar_espacios(str(el))
            if len(s) < 340:
                candidatos_nodos.append((peso, s))

    candidatos_nodos.sort(key=lambda x: x[0], reverse=True)
    nodos_clave: List[str] = []
    max_nodos = int(pres.get("max_nodos_clave", 6))
    for _, s in candidatos_nodos:
        if s not in nodos_clave:
            nodos_clave.append(s)
        if len(nodos_clave) >= max_nodos:
            break

    ventanas_ean: List[str] = []
    radio_ean = int(pres.get("ventana_ean_radio", 320))
    for match in re.finditer(re.escape(ean_ref), html_raw):
        ini = max(0, match.start() - radio_ean)
        fin = min(len(html_raw), match.end() + radio_ean)
        ventanas_ean.append(_compactar_espacios(html_raw[ini:fin]))
        if len(ventanas_ean) >= 2:
            break

    links_internos: List[str] = []
    max_links = int(pres.get("max_links_internos", 20))
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"].strip()).split("#")[0]
        if urlparse(href).netloc == parsed.netloc and href != url_muestra:
            if href not in links_internos and not any(
                x in href.lower() for x in ("login", "cuenta", "cart", "carrito", "contacto", "ayuda", "mailto:", "tel:")
            ):
                links_internos.append(href)
        if len(links_internos) >= max_links:
            break

    # Extruct descubre Product JSON-LD/Microdata; Scrapling analiza DOM, metas y nodos
    # candidatos. Ambos trabajan sobre HTML ya descargado: no duplican requests.
    evidencia_estructurada = {}
    for url_evidencia, html_evidencia in list(html_muestras.items())[:5]:
        evidencia_estructurada[url_evidencia] = analizar_html_producto(
            url_evidencia, html_evidencia
        )

    radiografia = {
        "dominio": tienda["dominio"],
        "base_url": base_url,
        "plataforma_detectada": tienda.get("plataforma", "Desconocida"),
        "url_muestra_1": url_muestra,
        "todas_urls_muestra_conocidas": [m["url"] for m in muestras[:6]],
        "ean_esperado_muestra_1": ean_ref,
        "producto_referencia": primera.get("producto", ""),
        "http_status": int(resp.status_code),
        "content_type": str(resp.headers.get("Content-Type") or "")[:100],
        "url_final": str(resp.url),
        "html_chars": len(html_raw),
        "ean_ref_presente_html": bool(
            ean_ref and re.search(
                r"(?<!\d)" + re.escape(re.sub(r"\D", "", ean_ref)) + r"(?!\d)",
                html_raw,
            )
        ),
        "muestras_probadas": muestras_probadas[:6],
        "muestras_evidencia": muestras_evidencia,
        "evidencia_estructurada": evidencia_estructurada,
        "huella_infraestructura": huella_infraestructura,
        "h1": h1_list,
        "meta_tags": metas,
        "json_ld_blocks": json_ld_list,
        "breadcrumbs_html": breadcrumbs_html,
        "nodos_marca_ean_html": nodos_clave,
        "contexto_codigo_alrededor_ean": ventanas_ean,
        "links_internos_muestra": links_internos,
        "sitemap_info": obtener_pistas_sitemap(base_url),
        # Uso interno exclusivo del laboratorio offline; el compactador de Gemini
        # no incluye esta clave y el HTML nunca forma parte del prompt.
        "_muestras_html_offline": [
            {
                "url": str(muestra.get("url") or ""),
                "ean_esperado": re.sub(r"\\D", "", str(muestra.get("ean") or "")),
                "html": html_muestras[str(muestra.get("url") or "")],
            }
            for muestra in muestras[:6]
            if str(muestra.get("url") or "") in html_muestras
        ],
    }
    return url_muestra, html_raw, radiografia