import unittest

from generador.validador import verificar_nombres_no_definidos, verificar_fuente_ean_segura


class VerificarNombresNoDefinidosTests(unittest.TestCase):
    def test_detecta_funcion_mal_escrita_aunque_este_en_rama_condicional(self):
        codigo = """
def extraer_eans_texto(texto):
    return set()

def extraer_producto(html):
    eans = set()
    if not eans:
        eans.update(extreer_eans_texto(html))
    return eans
"""
        ok, mensaje = verificar_nombres_no_definidos(codigo, "scraper_generado.py")
        self.assertFalse(ok)
        self.assertIn("undefined name", mensaje.lower())
        self.assertIn("extreer_eans_texto", mensaje)

    def test_rechaza_sku_como_fallback_de_gtin(self):
        codigo = """
def extraer_producto(url, html):
    gtin = item.get("sku") or item.get("gtin13")
    return {"ean": gtin}
"""
        ok, mensaje = verificar_fuente_ean_segura(codigo, "scraper_sku.py")
        self.assertFalse(ok)
        self.assertIn("EAN_SOURCE_USES_SKU", mensaje)

    def test_rechaza_alias_sku_asignado_antes_del_ean(self):
        codigo = """
def extraer_producto(url, html):
    codigo = item.get("sku")
    ean = codigo
    return {"ean": ean}
"""
        ok, mensaje = verificar_fuente_ean_segura(codigo, "scraper_alias.py")
        self.assertFalse(ok)
        self.assertIn("EAN_SOURCE_USES_SKU", mensaje)

    def test_acepta_gtin_explicito_aunque_el_producto_tenga_sku_aparte(self):
        codigo = """
def extraer_producto(url, html):
    sku = item.get("sku")
    ean = item.get("gtin") or item.get("gtin13")
    return {"ean": ean, "sku": sku}
"""
        ok, mensaje = verificar_fuente_ean_segura(codigo, "scraper_gtin.py")
        self.assertTrue(ok, mensaje)

    def test_acepta_funcion_local_importada_y_builtin(self):
        codigo = """
import re

def extraer_eans_texto(texto):
    return set(re.findall(r"\\d+", texto))

def extraer_producto(html):
    eans = extraer_eans_texto(html)
    return list(sorted(eans))
"""
        ok, mensaje = verificar_nombres_no_definidos(codigo, "scraper_valido.py")
        self.assertTrue(ok, mensaje)


if __name__ == "__main__":
    unittest.main()
