from __future__ import annotations

import json
import os
import random
import re
import sqlite3
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Set, Tuple
from urllib.parse import quote_plus, unquote, urlparse

import requests

from core.mercados import (
    cargar_mapa_mercados,
    clasificar_dominio,
    registrar_clasificacion_verificada,
    guardar_mapa_mercados,
)

OUTPUT_JSON = "urls_con_ean_verificado.json"
OUTPUT_TXT = "urls_verificadas.txt"
PRINT_LOCK = threading.Lock()

HEADERS_HTTP = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}

MARCAS_PROPIAS_EXCLUIR = {
    "CARREFOUR", "DIA", "DÍA", "GREAT VALUE", "BELL'S", "BELLS",
    "PRIMER PRECIO", "CHECKS", "ARO", "SIN MARCA", "GENERICO",
}

DOMINIOS_IGNORAR = {
    "google.com", "google.com.ar", "duckduckgo.com", "bing.com", "yahoo.com",
    "yimg.com", "mercadolibre.com.ar", "mercadolibre.com", "youtube.com",
    "facebook.com", "instagram.com", "tiktok.com", "wikipedia.org",
    "amazon.com", "ebay.com", "pinterest.com", "preciosclaros.gob.ar",
    "argentina.gob.ar", "vtex.com", "whatsapp.com", "twitter.com", "x.com",
    "linkedin.com", "apple.com", "tiendanube.com", "mitiendanube.com",
}

EXTENSIONES_IGNORAR = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".xml", ".xls", ".xlsx", ".csv")


def localizar_db() -> str:
    candidatos = [
        "analisis_precios_local.db",
        os.path.join("..", "GEMINI- ANALISIS DE PRECIOS", "analisis_precios_local.db"),
    ]
    for ruta in candidatos:
        if os.path.exists(ruta):
            return ruta
    raise FileNotFoundError("No se encontró 'analisis_precios_local.db'.")


def limpiar_netloc(netloc: str) -> str:
    limpio = netloc.strip().lower()
    if ":" in limpio:
        limpio = limpio.split(":")[0]
    return limpio


def extraer_dominio(url: str) -> str:
    try:
        return limpiar_netloc(urlparse(url.strip()).netloc)
    except Exception:
        return ""


def dominio_raiz(netloc: str) -> str:
    limpio = limpiar_netloc(netloc).removeprefix("www.")
    partes = limpio.split(".")
    if len(partes) >= 3 and partes[-2] in {"com", "net", "org", "gob", "edu"}:
        return ".".join(partes[-3:])
    if len(partes) >= 2:
        return ".".join(partes[-2:])
    return limpio


def limpiar_url(url: str) -> str:
    """Elimina fragmentos # y parámetros de tracking innecesarios conservando la ruta real."""
    parsed = urlparse(url.strip())
    if not parsed.scheme.startswith("http") or not parsed.netloc:
        return ""
    netloc = limpiar_netloc(parsed.netloc)
    ruta = parsed.path or "/"
    if parsed.query and not any(
        k in parsed.query.lower() for k in ("utm_", "gclid=", "fbclid=", "srsltid=")
    ):
        return f"{parsed.scheme}://{netloc}{ruta}?{parsed.query}"
    return f"{parsed.scheme}://{netloc}{ruta}"


def es_url_candidata_valida(url: str, excluir_raices: Set[str]) -> bool:
    dom = extraer_dominio(url)
    if not dom or "." not in dom:
        return False
    raiz = dominio_raiz(dom)
    if raiz in excluir_raices or raiz in DOMINIOS_IGNORAR:
        return False
    if not (raiz.endswith(".ar") or raiz.endswith(".com")):
        return False
    path_lower = urlparse(url).path.lower()
    if path_lower in ("", "/") or path_lower.endswith(EXTENSIONES_IGNORAR):
        return False
    return True


# ==============================================================================
# 1. SELECCIÓN DE EANS DESDE TU BASE LOCAL
# ==============================================================================
def obtener_eans_muestra(
    db_path: str,
    cantidad: int = 35,
    solo_almacen_bebidas: bool = True,
) -> Tuple[List[Dict[str, str]], Set[str]]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    stores_existentes = {
        dominio_raiz(extraer_dominio(r[0]))
        for r in cur.execute("SELECT DISTINCT store_url FROM productos_validos").fetchall()
        if r[0]
    }

    if solo_almacen_bebidas:
        query = """
            SELECT ean, nombre, marca, cat1, cat2, COUNT(DISTINCT store_url) as cadenas
            FROM productos_validos
            WHERE length(ean) = 13
              AND in_stock = 1
              AND marca IS NOT NULL
              AND (cat1 LIKE '%Almac%' OR cat1 LIKE '%ALMAC%' OR cat1 LIKE '%Bebida%' OR cat1 LIKE '%BEBIDA%')
            GROUP BY ean
            HAVING cadenas >= 2
            ORDER BY cadenas DESC, RANDOM()
            LIMIT 1000
        """
    else:
        query = """
            SELECT ean, nombre, marca, cat1, cat2, COUNT(DISTINCT store_url) as cadenas
            FROM productos_validos
            WHERE length(ean) = 13
              AND in_stock = 1
              AND marca IS NOT NULL
            GROUP BY ean
            HAVING cadenas >= 2
            ORDER BY cadenas DESC, RANDOM()
            LIMIT 1000
        """

    filas = cur.execute(query).fetchall()
    conn.close()

    pool: List[Dict[str, str]] = []
    for ean, nombre, marca, cat1, cat2, cadenas in filas:
        c1_clean = cat1.strip()
        if solo_almacen_bebidas and c1_clean.lower() not in {"almacén", "almacen", "bebidas"}:
            continue
        marca_up = marca.strip().upper()
        if any(mp in marca_up for mp in MARCAS_PROPIAS_EXCLUIR):
            continue
        pool.append({
            "ean": ean,
            "nombre": nombre.strip(),
            "marca": marca.strip(),
            "cat1": c1_clean,
            "rubro": f"{c1_clean} > {cat2.strip()}",
        })

    random.shuffle(pool)
    return pool[:cantidad], stores_existentes


# ==============================================================================
# 2. BUSCADOR WEB POR EAN EXACTO (YAHOO AR CON SESIÓN Y FALLBACK)
# ==============================================================================
def crear_sesion_busqueda() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS_HTTP)
    try:
        s.get("https://ar.search.yahoo.com/", timeout=10)
    except Exception:
        pass
    return s


def buscar_urls_por_ean(sesion: requests.Session, ean: str) -> Tuple[List[str], str]:
    """
    Busca el EAN exacto entre comillas en Yahoo AR para obtener todas las páginas
    indexadas que muestran ese código de barras.
    """
    urls_raw: List[str] = []
    consultas = [f'"{ean}"', ean]
    diagnostico = "ERR"

    for q_idx, consulta in enumerate(consultas):
        url_search = f"https://ar.search.yahoo.com/search?p={quote_plus(consulta)}"
        try:
            resp = sesion.get(url_search, timeout=12)
            diagnostico = f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                for enc in re.findall(r"RU=([^/\"'&]+)", resp.text):
                    dec = unquote(enc)
                    if dec.startswith("http"):
                        urls_raw.append(dec)
                for u in re.findall(r'href="(https?://[^"]+)"', resp.text):
                    if "yahoo.com" not in u and "yimg.com" not in u:
                        urls_raw.append(u)
                if urls_raw:
                    break
            elif resp.status_code in (429, 500, 502, 503) and q_idx == 0:
                time.sleep(3.5)
                continue
        except Exception as e:
            diagnostico = f"ERR({type(e).__name__})"

    return urls_raw, f"{diagnostico} ({len(urls_raw)} raw)"


# ==============================================================================
# 3. INSPECCIÓN REAL DE CADA URL (VERIFICA EAN EN HTML + PLATAFORMA + UBICACIÓN)
# ==============================================================================
def detectar_plataforma(html_lower: str, headers_lower: str) -> str:
    if "vtex" in headers_lower or "vtexassets.com" in html_lower or "vteximg.com.br" in html_lower or "vtex-" in html_lower:
        return "VTEX"
    if "mitiendanube.com" in html_lower or "tiendanube.com" in html_lower or "d26lpennugtm8s.cloudfront.net" in html_lower:
        return "Tienda Nube"
    if "woocommerce" in html_lower or "wp-content/plugins/woocommerce" in html_lower:
        return "WooCommerce"
    if "cdn.shopify.com" in html_lower or "shopify.theme" in html_lower:
        return "Shopify"
    if "magento_" in html_lower or "mage/cookies" in html_lower or "varien" in html_lower:
        return "Magento"
    if "prestashop" in html_lower:
        return "PrestaShop"
    if "__next_data__" in html_lower or "/_next/static" in html_lower:
        return "Next.js / React"
    return "A medida / Otro"


def analizar_ubicacion_ean(html_raw: str, ean: str) -> List[str]:
    ubicaciones: List[str] = []

    # 1. JSON-LD (Schema.org)
    bloques_jsonld = re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in b for b in bloques_jsonld):
        ubicaciones.append("JSON-LD (Schema.org)")

    # 2. Meta tags
    metas = re.findall(r"<meta[^>]+>", html_raw, flags=re.IGNORECASE)
    if any(ean in m for m in metas):
        ubicaciones.append("Meta tag")

    # 3. Texto visible del DOM (sin scripts ni estilos)
    sin_scripts = re.sub(
        r"<(script|style)[^>]*>.*?</\1>",
        " ",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    texto_visible = re.sub(r"<[^>]+>", " ", sin_scripts)
    if ean in texto_visible:
        ubicaciones.append("Texto visible HTML")

    # 4. Variables / Scripts internos (ej. __STATE__, __NEXT_DATA__, LS.product)
    scripts_todos = re.findall(
        r"<script[^>]*>(.*?)</script>",
        html_raw,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if any(ean in s for s in scripts_todos) and "JSON-LD (Schema.org)" not in ubicaciones:
        ubicaciones.append("Script / Variable JS")

    if not ubicaciones and ean in html_raw:
        ubicaciones.append("Atributo HTML")

    return ubicaciones


def verificar_url_con_ean(
    url: str,
    item_ean: Dict[str, str],
    excluir_raices: Set[str],
) -> Dict[str, Any]:
    resultado: Dict[str, Any] = {
        "url": url,
        "dominio": extraer_dominio(url),
        "dominio_raiz": dominio_raiz(extraer_dominio(url)),
        "ean_buscado": item_ean["ean"],
        "producto_referencia": item_ean["nombre"],
        "rubro": item_ean["rubro"],
        "ean_presente_en_html": False,
        "ubicacion_ean": [],
        "plataforma": "",
        "tiene_precio_visible": False,
        "http_status": 0,
        "mercado": "UNKNOWN",
        "estado_mercado": "REVISION",
        "confianza_mercado": 0.0,
        "fuente_mercado": "sin_evidencia",
        "evidencias_mercado": [],
    }

    try:
        resp = requests.get(url, headers=HEADERS_HTTP, timeout=14)
        resultado["http_status"] = resp.status_code
        url_final = limpiar_url(resp.url) or url
        dom_final = extraer_dominio(url_final)
        raiz_final = dominio_raiz(dom_final)

        if raiz_final in excluir_raices or raiz_final in DOMINIOS_IGNORAR:
            return resultado
        # Revalida el host final después de redirecciones: un .com que redirige
        # a un TLD extranjero no debe entrar en la fuente operativa argentina.
        if not (raiz_final.endswith(".ar") or raiz_final.endswith(".com")):
            return resultado

        resultado["url"] = url_final
        resultado["dominio"] = dom_final
        resultado["dominio_raiz"] = raiz_final

        if resp.status_code != 200:
            return resultado

        html_raw = resp.text
        ean = item_ean["ean"]

        if ean not in html_raw:
            with PRINT_LOCK:
                print(f"  [sin-ean] {dom_final} -> HTTP 200 pero el código {ean} no está en el HTML")
            return resultado

        html_lower = html_raw.lower()
        headers_lower = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()

        ubicaciones = analizar_ubicacion_ean(html_raw, ean)
        plataforma = detectar_plataforma(html_lower, headers_lower)
        tiene_precio = bool(re.search(r"\$\s*\d[\d\.,]*", html_raw)) or ('"price"' in html_lower)
        clasificacion = clasificar_dominio(raiz_final, cargar_mapa_mercados(remoto=True), html_raw)

        resultado["ean_presente_en_html"] = True
        resultado["ubicacion_ean"] = ubicaciones
        resultado["plataforma"] = plataforma
        resultado["tiene_precio_visible"] = tiene_precio
        resultado["mercado"] = clasificacion["mercado"]
        resultado["estado_mercado"] = clasificacion["estado"]
        resultado["confianza_mercado"] = clasificacion["confianza"]
        resultado["fuente_mercado"] = clasificacion["fuente"]
        resultado["evidencias_mercado"] = clasificacion["evidencias"]

        with PRINT_LOCK:
            print(
                f"  [OK EAN] {url_final}\n"
                f"           Tienda: {raiz_final} | Plataforma: {plataforma} | "
                f"EAN en: {', '.join(ubicaciones)} | Precio: {'SÍ' if tiene_precio else 'NO'}"
            )
    except Exception as e:
        with PRINT_LOCK:
            print(f"  [error ] {resultado['dominio']} -> {type(e).__name__}")

    return resultado


def guardar_atomico_texto(ruta_destino: str, contenido: str) -> None:
    tmp_path = f"{ruta_destino}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(contenido)
        f.flush()
        os.fsync(f.fileno())
    for _ in range(10):
        try:
            os.replace(tmp_path, ruta_destino)
            return
        except PermissionError:
            time.sleep(0.25)
    os.replace(tmp_path, ruta_destino)


# ==============================================================================
# 4. ORQUESTACIÓN PRINCIPAL (ACUMULATIVA + ESCRITURA ATÓMICA)
# ==============================================================================
def main() -> None:
    db_path = localizar_db()

    modo_cat = input(
        "¿Qué rubros usar para buscar EANs? [1 = Solo Almacén y Bebidas (default), 2 = Todos]: "
    ).strip()
    solo_ab = modo_cat != "2"

    try:
        cant = int(input("¿Cuántos EANs querés buscar? [default 40]: ").strip() or "40")
    except ValueError:
        cant = 40

    print(f"\n[1/3] Seleccionando {cant} EANs desde '{db_path}'...")
    muestra, ya_conocidos = obtener_eans_muestra(db_path, cant, solo_almacen_bebidas=solo_ab)
    print(f"      Cadenas ya scrapeadas (omitidas): {', '.join(sorted(ya_conocidos))}")

    urls_candidatas: Dict[str, Dict[str, str]] = {}
    sesion = crear_sesion_busqueda()

    print(f"\n[2/3] Buscando {len(muestra)} EANs exactos en la web...")
    for idx, item in enumerate(muestra, 1):
        urls_raw, diag = buscar_urls_por_ean(sesion, item["ean"])
        nuevas_en_paso = 0
        for u_raw in urls_raw:
            u_limpia = limpiar_url(u_raw)
            if not u_limpia or not es_url_candidata_valida(u_limpia, ya_conocidos):
                continue
            if u_limpia not in urls_candidatas:
                urls_candidatas[u_limpia] = item
                nuevas_en_paso += 1

        print(
            f"      ({idx}/{len(muestra)}) [{item['cat1']}] {item['ean']} "
            f"({item['nombre'][:25]}...) | {diag} | +{nuevas_en_paso} URLs (Total: {len(urls_candidatas)})"
        )
        if idx < len(muestra):
            time.sleep(random.uniform(2.0, 3.8))

    print(f"\n[3/3] Entrando a {len(urls_candidatas)} URLs en paralelo para verificar si muestran el EAN...")
    urls_verificadas: List[Dict[str, Any]] = []

    with ThreadPoolExecutor(max_workers=10) as pool:
        futuros = {
            pool.submit(verificar_url_con_ean, url, item, ya_conocidos): url
            for url, item in urls_candidatas.items()
        }
        for fut in as_completed(futuros):
            res = fut.result()
            if res["ean_presente_en_html"]:
                urls_verificadas.append(res)

    # Cargar datos previos de OUTPUT_JSON para acumular sin pisar lo existente
    tiendas_previas_map: Dict[str, Dict[str, Any]] = {}
    urls_previas_map: Dict[str, Dict[str, Any]] = {}
    total_eans_previos = 0
    total_candidatas_previas = 0

    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                data_prev = json.load(f)
            total_eans_previos = int(data_prev.get("total_eans_buscados", 0))
            total_candidatas_previas = int(data_prev.get("total_urls_candidatas_visitadas", 0))
            for u_item in data_prev.get("todas_las_urls_verificadas", []):
                if u_item.get("url"):
                    urls_previas_map[u_item["url"]] = u_item
            for t_item in data_prev.get("tiendas_agrupadas", []):
                if t_item.get("dominio"):
                    tiendas_previas_map[t_item["dominio"]] = t_item
        except Exception as e:
            print(f"[Aviso] No se pudo leer {OUTPUT_JSON} previo ({e}), se creará desde cero.")

    for item in urls_verificadas:
        urls_previas_map[item["url"]] = item

    todas_urls_combinadas = list(urls_previas_map.values())

    por_tienda: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {
            "dominio": "",
            "plataforma": "",
            "cantidad_urls_verificadas": 0,
            "ubicaciones_ean_detectadas": set(),
            "urls_muestra": [],
            "mercado": "UNKNOWN",
            "estado_mercado": "REVISION",
            "confianza_mercado": 0.0,
            "evidencias_mercado": set(),
            "_urls_vistas": set(),
        }
    )

    for dom_prev, t_prev in tiendas_previas_map.items():
        g = por_tienda[dom_prev]
        g["dominio"] = dom_prev
        g["plataforma"] = t_prev.get("plataforma", "")
        g["mercado"] = t_prev.get("mercado", "UNKNOWN")
        g["estado_mercado"] = t_prev.get("estado_mercado", "REVISION")
        g["confianza_mercado"] = float(t_prev.get("confianza_mercado", 0.0) or 0.0)
        g["evidencias_mercado"].update(t_prev.get("evidencias_mercado", []))
        for ub in t_prev.get("ubicaciones_ean_detectadas", []):
            g["ubicaciones_ean_detectadas"].add(ub)
        for m in t_prev.get("urls_muestra", []):
            u_m = m.get("url")
            if u_m and u_m not in g["_urls_vistas"]:
                g["_urls_vistas"].add(u_m)
                g["urls_muestra"].append(m)

    for item in urls_verificadas:
        raiz = item["dominio_raiz"]
        grupo = por_tienda[raiz]
        grupo["dominio"] = raiz
        if item.get("plataforma"):
            grupo["plataforma"] = item["plataforma"]
        if item.get("mercado") and item.get("mercado") != "UNKNOWN":
            grupo["mercado"] = item["mercado"]
            grupo["estado_mercado"] = item.get("estado_mercado", "REVISION")
            grupo["confianza_mercado"] = max(float(grupo.get("confianza_mercado", 0.0)), float(item.get("confianza_mercado", 0.0) or 0.0))
            grupo["evidencias_mercado"].update(item.get("evidencias_mercado", []))
        for ub in item["ubicacion_ean"]:
            grupo["ubicaciones_ean_detectadas"].add(ub)
        if item["url"] not in grupo["_urls_vistas"]:
            grupo["_urls_vistas"].add(item["url"])
            grupo["urls_muestra"].append({
                "url": item["url"],
                "ean": item["ean_buscado"],
                "producto": item["producto_referencia"],
                "rubro": item["rubro"],
                "ubicacion_ean": item["ubicacion_ean"],
                "tiene_precio_visible": item["tiene_precio_visible"],
            })

    tiendas_ordenadas = []
    for raiz, info in por_tienda.items():
        info.pop("_urls_vistas", None)
        info["ubicaciones_ean_detectadas"] = sorted(info["ubicaciones_ean_detectadas"])
        info["evidencias_mercado"] = sorted(info["evidencias_mercado"])
        if info["mercado"] == "UNKNOWN":
            clasif = clasificar_dominio(raiz, cargar_mapa_mercados(remoto=True))
            info["mercado"] = clasif["mercado"]
            info["estado_mercado"] = clasif["estado"]
            info["confianza_mercado"] = clasif["confianza"]
            info["evidencias_mercado"] = clasif["evidencias"]
        info["cantidad_urls_verificadas"] = len(info["urls_muestra"])
        tiendas_ordenadas.append(info)

    tiendas_ordenadas.sort(key=lambda x: x["cantidad_urls_verificadas"], reverse=True)

    mapa_mercados = cargar_mapa_mercados(remoto=True)
    for tienda in tiendas_ordenadas:
        mapa_mercados = registrar_clasificacion_verificada(mapa_mercados, {
            "dominio": tienda["dominio"],
            "mercado": tienda.get("mercado"),
            "confianza": tienda.get("confianza_mercado", 0.0),
            "fuente": tienda.get("fuente_mercado", "registro_verificado"),
            "evidencias": tienda.get("evidencias_mercado", []),
        })
    guardar_mapa_mercados(mapa_mercados, sincronizar_cloud=True)

    salida = {
        "total_eans_buscados": total_eans_previos + len(muestra),
        "total_urls_candidatas_visitadas": total_candidatas_previas + len(urls_candidatas),
        "total_urls_con_ean_verificado": len(todas_urls_combinadas),
        "total_tiendas_distintas": len(tiendas_ordenadas),
        "tiendas_agrupadas": tiendas_ordenadas,
        "todas_las_urls_verificadas": todas_urls_combinadas,
    }

    guardar_atomico_texto(OUTPUT_JSON, json.dumps(salida, ensure_ascii=False, indent=2))
    guardar_atomico_texto(
        OUTPUT_TXT,
        "\n".join(u["url"] for u in todas_urls_combinadas) + ("\n" if todas_urls_combinadas else ""),
    )

    print("\n" + "=" * 82)
    print(
        f"NUEVAS EN ESTA CORRIDA: {len(urls_verificadas)} | "
        f"TOTAL ACUMULADO EN JSON: {len(todas_urls_combinadas)} URLs en {len(tiendas_ordenadas)} tiendas"
    )
    for t in tiendas_ordenadas[:25]:
        print(
            f" - {t['dominio']} | Plataforma: {t['plataforma']} | "
            f"URLs con EAN: {t['cantidad_urls_verificadas']} | Dónde: {', '.join(t['ubicaciones_ean_detectadas'])}"
        )
    print(f"\nArchivos actualizados de forma atómica y acumulativa:\n - {OUTPUT_JSON}\n - {OUTPUT_TXT}")
    print("=" * 82)


if __name__ == "__main__":
    main()
