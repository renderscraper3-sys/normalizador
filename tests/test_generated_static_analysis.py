import unittest

from generador.validador import verificar_nombres_no_definidos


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
