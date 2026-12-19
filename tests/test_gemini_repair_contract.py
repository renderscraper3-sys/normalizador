import unittest
from unittest.mock import patch

from generador.sintetizador import REGLAS_SCRAPER_PROMPT, generar_codigo_scraper
from generador.validador import verificar_contador_productos_unicos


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

    def test_static_validator_accepts_unique_ean_counter_used_by_crawler(self):
        source = """
def contar_productos_unicos(conn):
    return conn.execute("SELECT COUNT(DISTINCT ean) FROM productos").fetchone()[0]

def rastrear(conn, max_productos, cola):
    while cola and (max_productos == 0 or contar_productos_unicos(conn) < max_productos):
        cola.pop()
"""
        ok, reason = verificar_contador_productos_unicos(source)
        self.assertTrue(ok, reason)

    def test_static_validator_rejects_attempt_counter_or_unused_helper(self):
        source = """
def contar_productos_unicos(conn):
    return conn.execute("SELECT COUNT(DISTINCT ean) FROM productos").fetchone()[0]

def rastrear(conn, max_productos, cola, guardadas):
    while cola and guardadas < max_productos:
        cola.pop()
"""
        ok, reason = verificar_contador_productos_unicos(source)
        self.assertFalse(ok)
        self.assertIn("MAX_PRODUCTOS_NO_MIDE_EAN_UNICOS", reason)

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
