import unittest

from core.semantic_quality import extraer_evidencia_semantica, validar_categoria_comercial
from core.validacion_producto import validar_producto_catalogo, validar_producto_ingesta


class SeasonalCategoryTests(unittest.TestCase):
    def test_rejects_seasonal_and_campaign_labels(self):
        for value in ("Temporada de verano", "Invierno", "Sale", "Colección Primavera", "Black Friday"):
            with self.subTest(value=value):
                self.assertTrue(validar_categoria_comercial(value))

    def test_allows_commercial_categories(self):
        for value in ("Cuidado capilar", "Electrodomésticos de cocina", "Galletitas"):
            with self.subTest(value=value):
                self.assertEqual(validar_categoria_comercial(value), [])

    def test_ingestion_rejects_seasonal_category_but_keeps_missing_categories_for_normalization(self):
        base = {"ean":"4006381333931","nombre":"Shampoo nutritivo de prueba","precio":100}
        ok, reasons = validar_producto_ingesta({**base,"cat1":"Temporada de verano"})
        self.assertFalse(ok)
        self.assertTrue(any("TEMPORAL" in x for x in reasons))
        ok, reasons = validar_producto_ingesta(base)
        self.assertTrue(ok, reasons)

    def test_catalogue_validation_rejects_seasonal_category(self):
        row = {
            "ean":"4006381333931","nombre":"Shampoo nutritivo de prueba",
            "marca":"Marca Real","cat1":"Temporada de verano","cat2":"Shampoo",
            "url":"https://shop.example/producto"
        }
        ok, reasons = validar_producto_catalogo(row)
        self.assertFalse(ok)
        self.assertTrue(any("TEMPORAL" in x for x in reasons))


class ProductPageEvidenceTests(unittest.TestCase):
    def test_extracts_product_brand_and_breadcrumb_but_not_global_navigation(self):
        html = """
        <html><body>
          <nav><a>Temporada de verano</a><a>Ofertas</a></nav>
          <ol class="breadcrumb"><li>Inicio</li><li>Cuidado capilar</li><li>Shampoo</li></ol>
          <main>
            <h1>Shampoo nutritivo</h1>
            <script type="application/ld+json">
              {"@type":"Product","name":"Shampoo nutritivo","brand":{"@type":"Brand","name":"Marca Real"},"category":"Cuidado capilar > Shampoo","gtin13":"4006381333931"}
            </script>
          </main>
        </body></html>
        """
        evidence = extraer_evidencia_semantica(html)
        self.assertEqual(evidence["jsonld_products"][0]["brand"], "Marca Real")
        self.assertEqual(evidence["jsonld_products"][0]["category"], "Cuidado capilar > Shampoo")
        self.assertIn("Cuidado capilar", evidence["product_breadcrumbs"])
        self.assertNotIn("Temporada de verano", evidence["product_breadcrumbs"])


if __name__ == "__main__":
    unittest.main()
