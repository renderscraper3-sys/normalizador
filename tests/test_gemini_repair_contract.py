import unittest
from unittest.mock import patch

from generador.sintetizador import REGLAS_SCRAPER_PROMPT, generar_codigo_scraper


class GeminiScraperRepairContractTests(unittest.TestCase):
    def test_prompt_requires_unique_committed_eans_not_write_attempts(self):
        self.assertIn("COUNT(DISTINCT ean)", REGLAS_SCRAPER_PROMPT)
        self.assertIn("INSERT OR REPLACE no demuestra una fila nueva", REGLAS_SCRAPER_PROMPT)
        self.assertIn("actualizaciones y repetidos", REGLAS_SCRAPER_PROMPT)

    def test_prompt_requires_bounded_recursive_sitemap_indexes(self):
        self.assertIn("recorrido RECURSIVO de sitemapindex", REGLAS_SCRAPER_PROMPT)
        self.assertIn("profundidad máxima 4", REGLAS_SCRAPER_PROMPT)
        self.assertIn("máximo 40 archivos sitemap", REGLAS_SCRAPER_PROMPT)
        self.assertIn("No filtrar únicamente URLs que contengan literalmente", REGLAS_SCRAPER_PROMPT)

    def test_correction_prompt_receives_previous_code_as_repair_base(self):
        previous = (
            "def recorrer_sitemaps():\n"
            "    return ['https://tienda.example/sitemap-productos.xml']\n"
            "def extraer_producto(url, html):\n"
            "    return None\n"
        )
        response = (
            "===ESTRATEGIA===\nReparación mínima\n"
            "===ANALISIS===\nSe preserva el rastreo y se corrige el contador.\n"
            "===CODIGO===\n"
            "def extraer_producto(url, html):\n    return None\n"
        )
        with patch(
            "generador.sintetizador.construir_contexto_memoria_compacto",
            return_value="",
        ), patch(
            "generador.sintetizador.consultar_gemini_con_pool",
            return_value=(response, "gemini-test"),
        ) as llamada:
            generar_codigo_scraper(
                {"dominio": "tienda.example", "plataforma_detectada": "WooCommerce"},
                feedback_error="MAX_PRODUCTOS_CONTADOR_DUPLICADO",
                motivo="correccion_validacion",
                codigo_anterior=previous,
            )
        prompt = llamada.call_args.kwargs["prompt"]
        self.assertIn("BASE DE REPARACIÓN", prompt)
        self.assertIn("reparación mínima y localizada", prompt)
        self.assertIn("def recorrer_sitemaps()", prompt)
        self.assertIn("MAX_PRODUCTOS_CONTADOR_DUPLICADO", prompt)
        self.assertIn("no autoriza a reemplazar el scraper entero", prompt)


if __name__ == "__main__":
    unittest.main()
