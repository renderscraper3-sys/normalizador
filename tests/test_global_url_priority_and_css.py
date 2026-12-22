import unittest

from core.generation_resilience import construir_feedback_generacion
from core.scraper_runner import _clasificar_url_cola, _es_candidata_producto
from generador.validador import verificar_selectores_css


class ClasificacionGlobalUrlsTests(unittest.TestCase):
    def test_rutas_de_producto_explicitamente_reconocibles_reciben_prioridad(self):
        casos = (
            "https://tienda.example/producto/crema-hidratante",
            "https://tienda.example/product/shampoo-500ml",
            "https://tienda.example/articulo/repuesto-filtro",
            "https://tienda.example/item/sku-publico",
            "https://tienda.example/shop/product/crema",
            "https://tienda.example/tienda/producto/crema",
            "https://tienda.example/p/crema-hidratante/123456",
            "https://tienda.example/p/item-12345",
            "https://tienda.example/p/crema-hidratante/67f3a2b1-6a10-4b14-8c0f-123456789abc",
        )
        for url in casos:
            with self.subTest(url=url):
                self.assertEqual(_clasificar_url_cola(url), "producto_probable")

    def test_rutas_ambiguas_no_reciben_prioridad_de_producto(self):
        casos = {
            "https://tienda.example/p/sucursales-1350": "pagina_institucional",
            "https://tienda.example/p/obras-sociales-1430": "pagina_institucional",
            "https://tienda.example/shop/venta-libre-PC33534": "categoria_probable",
            "https://tienda.example/shop/productos-para-depilacion-PC30486": "categoria_probable",
            "https://tienda.example/p/crema-1350": "ruta_p_ambigua",
            "https://tienda.example/shop/crema-hidratante-natural-para-piel-seca": "ruta_tienda_ambigua",
            "https://tienda.example/crema-hidratante-natural-para-piel-seca-con-vitamina-e": "ruta_raiz_ambigua",
            "https://tienda.example/productos/crema-hidratante": "ruta_productos_ambigua",
        }
        for url, esperado in casos.items():
            with self.subTest(url=url):
                self.assertEqual(_clasificar_url_cola(url), esperado)

    def test_ruta_ambigua_no_se_convierte_en_muestra_por_h1_y_ean_de_grilla(self):
        meta = {"h1": "Sucursal centro", "ean_like_values": 4}
        self.assertFalse(_es_candidata_producto(meta, "/p/sucursales-1350"))
        self.assertFalse(_es_candidata_producto(meta, "/shop/venta-libre-PC33534"))
        self.assertTrue(
            _es_candidata_producto(
                {"h1": "Crema hidratante", "ean_like_values": 1},
                "/p/crema-hidratante/123456",
            )
        )

    def test_evidencia_estructurada_sigue_pudiendo_identificar_ficha_desconocida(self):
        self.assertTrue(
            _es_candidata_producto(
                {"product_jsonld": 1},
                "/ficha/identificador-no-estandar",
            )
        )
        # La ruta no gana prioridad, pero Product JSON-LD sigue siendo evidencia suficiente.
        self.assertTrue(
            _es_candidata_producto(
                {"product_jsonld": 1},
                "/shop/crema-hidratante-natural",
            )
        )


class ValidacionEstaticaSelectoresCssTests(unittest.TestCase):
    def test_selector_css_correcto_y_valor_url_encoded_entre_comillas(self):
        src = '''
soup.select_one("div.producto > span.precio")
soup.select("a[href*='%C3%B3']")
'''
        ok, mensaje = verificar_selectores_css(src)
        self.assertTrue(ok, mensaje)

    def test_rechaza_percent_encoding_en_token_de_clase_css(self):
        src = 'soup.select_one(".caf%C3%B3")'
        ok, mensaje = verificar_selectores_css(src, filename="scraper_generado.py")
        self.assertFalse(ok)
        self.assertIn("CSS_SELECTOR_INVALID", mensaje)
        self.assertIn("scraper_generado.py", mensaje)

    def test_feedback_indica_como_corregir_unicode_sin_reescribir_el_scraper(self):
        feedback = construir_feedback_generacion(
            "CSS_SELECTOR_INVALID: línea 8, selector '.caf%C3%B3': Invalid character '%'"
        )
        self.assertIn("CORRECCIÓN DE SELECTOR CSS", feedback)
        self.assertIn("carácter Unicode literal", feedback)
        self.assertIn("No cambies el resto del extractor", feedback)


if __name__ == "__main__":
    unittest.main()
