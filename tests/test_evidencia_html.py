import unittest

from generador.evidencia_html import analizar_html_producto


class EvidenciaHtmlTests(unittest.TestCase):
    def test_extrae_product_jsonld_y_ean_sin_inventar_datos(self):
        html = """
        <html><head><title>Crema facial</title>
        <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Product","name":"Crema facial",
         "gtin13":"7791234567896","brand":{"@type":"Brand","name":"Marca Real"},
         "offers":{"@type":"Offer","price":"12500","priceCurrency":"ARS"}}
        </script></head><body><h1>Crema facial</h1>
        <div class="product-detail" data-product-id="42">Crema facial</div></body></html>
        """
        result = analizar_html_producto("https://tienda.example/producto/1", html)
        self.assertEqual(result["interpretacion"], "product_structured_data", msg=str(result["extruct"]))
        self.assertIn("7791234567896", result["ean_like_values"])
        productos = result["extruct"]["productos"]
        self.assertTrue(productos)
        self.assertEqual(productos[0]["name"], "Crema facial")
        self.assertEqual(productos[0]["brand"]["name"], "Marca Real")
        self.assertEqual(result["scrapling"]["title"], "Crema facial")

    def test_senala_ean_sin_jsonld_y_no_crea_producto(self):
        html = "<html><body><h1>Artículo</h1><p>EAN 7791234567896</p></body></html>"
        result = analizar_html_producto("https://tienda.example/a", html)
        self.assertEqual(result["interpretacion"], "ean_without_product_jsonld")
        self.assertEqual(result["extruct"]["productos"], [])

    def test_html_vacio_es_seguro(self):
        result = analizar_html_producto("https://tienda.example/a", "")
        self.assertEqual(result["html_chars"], 0)
        self.assertEqual(result["ean_like_values"], [])
        self.assertEqual(result["interpretacion"], "no_strong_product_signal")


if __name__ == "__main__":
    unittest.main()
