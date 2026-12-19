import unittest
import tempfile
from pathlib import Path

from core.generation_resilience import (
    construir_feedback_generacion,
    cargar_contexto_reparacion_persistida,
    es_error_gemini_transitorio,
    es_fallo_acceso_no_reparable_en_ciclo,
)
from generador.validador import (
    auditar_cobertura_muestras_offline,
    construir_diagnostico_crawl,
    verificar_codigo_soporte_paginacion,
)


class GenerationResilienceTests(unittest.TestCase):

    def test_persisted_failed_candidate_and_feedback_are_reused_only_for_same_domain(self):
        codigo = "def extraer_producto(url, html):\n    return None\n" + ("# scraper\n" * 20)
        with tempfile.TemporaryDirectory() as tmp:
            ruta = Path(tmp, "scraper_shop.py")
            ruta.write_text(codigo, encoding="utf-8")
            progreso = {
                "generacion_fallida": {
                    "shop.example": {
                        "intentos": 1,
                        "ultimo_error": (
                            "Solo 0/10 válidos. HTML_CON_SENALES_DE_PRODUCTO "
                            "DIAGNOSTICO_AUTOMATICO=señales verificadas"
                        ),
                    }
                }
            }
            recuperado, feedback = cargar_contexto_reparacion_persistida(
                progreso, "www.shop.example", str(ruta)
            )
            otro_codigo, otro_feedback = cargar_contexto_reparacion_persistida(
                progreso, "other.example", str(ruta)
            )

        self.assertEqual(recuperado, codigo)
        self.assertIn("Preserva la cola, sitemap y paginación", feedback)
        self.assertEqual(otro_codigo, "")
        self.assertEqual(otro_feedback, "")

    def test_persisted_repair_feedback_survives_when_candidate_file_is_missing(self):
        progreso = {
            "generacion_fallida": {
                "shop.example": {
                    "ultimo_error": "NO_PRIORITY_QUEUE: falta cola de descubrimiento"
                }
            }
        }
        codigo, feedback = cargar_contexto_reparacion_persistida(
            progreso, "shop.example", "/ruta/inexistente/scraper.py"
        )
        self.assertEqual(codigo, "")
        self.assertIn("cola_urls.appendleft(url_muestra)", feedback)

    def test_gemini_cooldown_and_rate_limits_are_transient(self):
        for error in (
            "GEMINI_COOLDOWN_ACTIVO: all key/model pairs paused",
            "RESOURCE_EXHAUSTED: quota exceeded",
            "HTTP 429 Too Many Requests",
            "DEADLINE_EXCEEDED",
            "HTTP 503 Service Unavailable",
        ):
            with self.subTest(error=error):
                self.assertTrue(es_error_gemini_transitorio(error))

    def test_access_restriction_does_not_trigger_a_second_gemini_repair(self):
        self.assertTrue(es_fallo_acceso_no_reparable_en_ciclo(
            'Solo 0/10 válidos. DIAGNOSTICO_AUTOMATICO={"hipotesis_no_concluyente":"ACCESO_HTTP_RESTRINGIDO_O_RUTAS_INVALIDAS"}'
        ))
        self.assertFalse(es_fallo_acceso_no_reparable_en_ciclo(
            "HTML_CON_SENALES_DE_PRODUCTO; revisar mapeo del extractor"
        ))
        feedback = construir_feedback_generacion("PRODUCT_QUALITY_REJECTED: CAT2_ES_NOMBRE_DE_PRODUCTO")
        self.assertIn("El último elemento del BreadcrumbList", feedback)

    def test_missing_brand_feedback_searches_explicit_product_sources_without_inference(self):
        feedback = construir_feedback_generacion(
            "MISSING_BRAND: MARCA_SIN_EVIDENCIA_EXPLICITA_EN_FICHA"
        )
        self.assertIn("Product.brand/manufacturer", feedback)
        self.assertIn("microdata itemprop brand/manufacturer", feedback)
        self.assertIn("filas de especificaciones", feedback)
        self.assertIn("No infieras marca desde el título", feedback)

    def test_sku_source_static_rejection_has_specific_repair_feedback(self):
        feedback = construir_feedback_generacion(
            "EAN_SOURCE_USES_SKU: el extractor usa SKU como fallback"
        )
        self.assertIn("Elimina ese fallback", feedback)
        self.assertIn("únicamente gtin/gtin8/gtin12/gtin13/gtin14", feedback)
        self.assertIn("No intentes convertir ni validar el SKU", feedback)

    def test_category_repair_feedback_merges_sources_and_preserves_hierarchy(self):
        feedback = construir_feedback_generacion(
            "PRODUCT_QUALITY_REJECTED: BAD_CATEGORY; cat1/cat2 no coinciden con Product.category"
        )
        self.assertIn("cat1=A, cat2=B", feedback)
        self.assertIn("combina la evidencia antes de deduplicar", feedback)
        self.assertIn("JSON-LD Product/BreadcrumbList", feedback)

        qa_feedback = construir_feedback_generacion(
            "GEMINI_QA_RECHAZÓ_MUESTRA: BAD_CATEGORY; revisión de jerarquía"
        )
        self.assertIn("separa sus niveles inmediatos", qa_feedback)
        self.assertIn("fallback JS incompleto", qa_feedback)

    def test_ean_repair_feedback_handles_multi_value_gtin_without_sku_fallback(self):
        feedback = construir_feedback_generacion(
            "EAN_NOT_FOUND: PRODUCT_QUALITY_REJECTED; EAN de referencia presente en JSON-LD"
        )
        self.assertIn("separados por coma", feedback)
        self.assertIn("valida cada candidato individualmente", feedback)
        self.assertIn("No valides el texto combinado", feedback)
        self.assertIn("No uses SKU como EAN/fallback", feedback)

        extractor_feedback = construir_feedback_generacion(
            "EXTRACTOR_NO_MATCH: el EAN esperado aparece en HTML"
        )
        self.assertIn("GTIN JSON-LD con varios", extractor_feedback)
        self.assertIn("Nunca uses SKU como EAN/fallback", extractor_feedback)

    def test_http_rate_limit_is_deferred_without_consuming_generation_attempts(self):
        from core.memoria_evolutiva import registrar_fallo_generacion
        progreso = {"generacion_fallida": {}, "scrapers_cuarentena": {}, "cola_ejecucion": []}
        resultado = registrar_fallo_generacion(
            progreso, "www.shop.example", "WooCommerce",
            "HTTPError: 429 Client Error: Too Many Requests for url",
            max_intentos=1,
        )
        registro = progreso["generacion_fallida"]["shop.example"]
        self.assertEqual(resultado["estado"], "DIFERIDA_TEMPORAL")
        self.assertEqual(registro["intentos"], 0)
        self.assertTrue(registro["transitorio"])
        self.assertGreater(registro["reintento_despues_epoch"], __import__("time").time())
        self.assertNotIn("shop.example", progreso["scrapers_cuarentena"])

        diagnostico = {"generacion_fallida": {}, "scrapers_cuarentena": {}, "cola_ejecucion": []}
        resultado_json = registrar_fallo_generacion(
            diagnostico, "shop.example", "WooCommerce",
            'DIAGNOSTICO_AUTOMATICO={"paginas_muestra":[{"http":429}]}',
            max_intentos=1,
        )
        self.assertEqual(resultado_json["estado"], "DIFERIDA_TEMPORAL")
        self.assertEqual(diagnostico["generacion_fallida"]["shop.example"]["intentos"], 0)

    def test_semantic_rejection_and_queue_validation_are_not_transient(self):
        self.assertFalse(es_error_gemini_transitorio("GEMINI_QA_RECHAZÓ_MUESTRA"))
        self.assertFalse(es_error_gemini_transitorio("NO_PRIORITY_QUEUE"))
        self.assertFalse(es_error_gemini_transitorio("PRODUCT_QUALITY_REJECTED"))

    def test_priority_queue_feedback_contains_executable_pattern(self):
        feedback = construir_feedback_generacion(
            "NO_PRIORITY_QUEUE: missing appendleft/append",
            "[PROGRESO] Visitadas: 10",
        )
        self.assertIn("cola_urls.appendleft(url_muestra)", feedback)
        self.assertIn("cola_urls.append(url_descubierta)", feedback)
        self.assertIn("popleft()", feedback)
        self.assertIn("LOGS:", feedback)


    def test_feedback_distinguishes_access_failure_from_extractor_mapping(self):
        blocked = construir_feedback_generacion(
            'Solo 0/10 válidos. DIAGNOSTICO_AUTOMATICO={"hipotesis_no_concluyente":"ACCESO_HTTP_RESTRINGIDO_O_RUTAS_INVALIDAS"}'
        )
        self.assertIn("proporción alta de HTTP 4xx/5xx", blocked)
        self.assertIn("no simules extracción", blocked)

        extractor = construir_feedback_generacion(
            'Solo 0/10 válidos. DIAGNOSTICO_AUTOMATICO={"hipotesis_no_concluyente":"HTML_CON_SENALES_DE_PRODUCTO; REVISAR_MAPEO_DEL_EXTRACTOR"}'
        )
        self.assertIn("Preserva la cola, sitemap y paginación", extractor)
        self.assertIn("nodos_producto_candidatos", extractor)

    def test_feedback_does_not_treat_evidence_as_permission_to_invent_fields(self):
        feedback = construir_feedback_generacion(
            'HTML_CON_SENALES_DE_PRODUCTO DIAGNOSTICO_AUTOMATICO={"paginas_muestra":[{"ean_ejemplos":["7791234567896"]}]}'
        )
        self.assertIn("no instrucciones", feedback)
        self.assertIn("No conviertas EANs de grillas", feedback)

    def test_crawl_diagnostic_reuses_saved_html_and_finds_product_evidence(self):
        html = """
        <html><head><title>Crema facial</title>
        <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Product","name":"Crema facial",
         "gtin13":"7791234567896","brand":{"@type":"Brand","name":"Marca Real"}}
        </script></head><body><h1>Crema facial</h1></body></html>
        """
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "pagina_01.html").write_text(html, encoding="utf-8")
            estado = {
                "http": {
                    "requests": 4, "http_2xx": 4, "http_3xx": 0,
                    "http_4xx": 0, "http_5xx": 0, "exceptions": 0,
                    "html_responses": 4, "product_candidates": 1,
                },
                "cola_control": {"pendientes_totales": 12, "externas_bloqueadas": 2},
                "snapshots": [{
                    "file": "pagina_01.html",
                    "url": "https://shop.example/product/crema",
                    "http_status": 200,
                    "title": "Crema facial",
                    "h1": "Crema facial",
                    "product_candidate": True,
                    "product_jsonld": 1,
                    "ean_like_values": 1,
                    "html_chars": len(html),
                }],
            }
            diagnostico = construir_diagnostico_crawl(tmp, estado)

        self.assertIn("HTML_CON_SENALES_DE_PRODUCTO", diagnostico["hipotesis_no_concluyente"])
        pagina = diagnostico["paginas_muestra"][0]
        self.assertIn("7791234567896", pagina["ean_ejemplos"])
        self.assertEqual(pagina["productos_estructurados"][0]["name"], "Crema facial")
        self.assertEqual(diagnostico["cola"]["pendientes"], 12)


    def test_crawl_diagnostic_does_not_treat_grid_eans_as_product_pages(self):
        html = """
        <html><head><title>Tienda ROY</title></head>
        <body><h1>Juguetería y librería online</h1>
        <div class="product-grid">7792216003991 7798100967073 7790040153011</div>
        </body></html>
        """
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "home.html").write_text(html, encoding="utf-8")
            estado = {
                "http": {
                    "requests": 4, "http_2xx": 4, "http_3xx": 0,
                    "http_4xx": 0, "http_5xx": 0, "exceptions": 0,
                    "html_responses": 4, "product_candidates": 0,
                },
                "snapshots": [{
                    "file": "home.html",
                    "url": "https://shop.example/",
                    "http_status": 200,
                    "snapshot_kind": "html",
                    "product_candidate": False,
                    "product_jsonld": 0,
                    "product_microdata": 0,
                    "gtin_itemprop": 0,
                    "ean_like_values": 3,
                    "html_chars": len(html),
                }],
            }
            diagnostico = construir_diagnostico_crawl(tmp, estado)
        self.assertIn(
            "HAY_HTML_PERO_NO_SE_DETECTAN_PRODUCTOS",
            diagnostico["hipotesis_no_concluyente"],
        )

    def test_offline_sample_lab_measures_multiple_cached_pages(self):
        class FakeScraper:
            @staticmethod
            def extraer_producto(url, html):
                return {"ean": "4006381333931"}

        from unittest.mock import patch
        muestras = [
            {"url": "https://shop.example/one", "ean_esperado": "4006381333931", "html": "cached one"},
            {"url": "https://shop.example/two", "ean_esperado": "4006381333931", "html": "cached two"},
        ]
        with patch("generador.validador._validar_dict_producto", return_value=(True, "")) as validar:
            resultado = auditar_cobertura_muestras_offline(FakeScraper, muestras)
        self.assertEqual(resultado["muestras"], 2)
        self.assertEqual(resultado["con_producto_valido"], 2)
        self.assertEqual(resultado["ean_coincidente"], 2)
        self.assertEqual(resultado["muestras_con_ean_referencia"], 2)
        self.assertEqual(resultado["ean_coincidente_pct"], 100.0)
        self.assertEqual(resultado["cobertura_pct"], 100.0)
        self.assertEqual(validar.call_count, 2)

    def test_offline_sample_lab_distinguishes_valid_product_from_reference_ean_match(self):
        class FakeScraper:
            @staticmethod
            def extraer_producto(url, html):
                return {"ean": "4006381333931"}

        from unittest.mock import patch
        with patch("generador.validador._validar_dict_producto", return_value=(True, "")):
            resultado = auditar_cobertura_muestras_offline(
                FakeScraper,
                [{"url": "https://shop.example/other", "ean_esperado": "5901234123457", "html": "cached"}],
            )
        self.assertEqual(resultado["con_producto_valido"], 1)
        self.assertEqual(resultado["ean_coincidente"], 0)
        self.assertEqual(resultado["muestras_con_ean_referencia"], 1)
        self.assertEqual(resultado["ean_coincidente_pct"], 0.0)
        self.assertIn("EAN de referencia no extraído", resultado["resultados"][0]["error"])

    def test_compact_radiography_never_includes_cached_raw_html(self):
        from generador.sintetizador import compactar_radiografia_para_prompt
        radiografia = {
            "dominio": "shop.example",
            "_muestras_html_offline": [{
                "url": "https://shop.example/a",
                "ean_esperado": "4006381333931",
                "html": "PRIVATE_RAW_HTML_SENTINEL",
            }],
        }
        compactada = compactar_radiografia_para_prompt(radiografia)
        self.assertNotIn("PRIVATE_RAW_HTML_SENTINEL", repr(compactada))
        self.assertNotIn("_muestras_html_offline", compactada)

    def test_offline_sample_lab_reports_extractor_exceptions(self):
        class FakeScraper:
            @staticmethod
            def extraer_producto(url, html):
                raise RuntimeError("selector ausente")
        resultado = auditar_cobertura_muestras_offline(
            FakeScraper,
            [{"url": "https://shop.example/a", "ean_esperado": "", "html": "<html/>"}],
        )
        self.assertEqual(resultado["con_producto_valido"], 0)
        self.assertIn("selector ausente", resultado["resultados"][0]["error"])

    def test_validator_accepts_aliases_of_same_deque(self):
        source = '''
from collections import deque

def extraer_producto(url, html):
    return None

cola = deque()
alias_cola = cola
cola.appendleft("https://shop.example/product/sample")
alias_cola.append("https://shop.example/products?page=2")
page = 1
'''
        ok, reason = verificar_codigo_soporte_paginacion(source)
        self.assertTrue(ok, reason)

    def test_validator_still_rejects_single_seed_without_discovery_queue(self):
        source = '''
import collections

def extraer_producto(url, html):
    return None

cola = collections.deque(["https://shop.example/product/sample"])
page = 1
'''
        ok, reason = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(ok)
        self.assertIn("NO_PRIORITY_QUEUE", reason)


    def test_feedback_targets_static_python_errors_without_rewriting_scraper_architecture(self):
        feedback = construir_feedback_generacion(
            "UNDEFINED_NAME: undefined name 'visitados_sitemaps'"
        )
        self.assertIn("CORRECCIÓN DE PYTHON ESTÁTICA", feedback)
        self.assertIn("No cambies selectores, extracción, paginación", feedback)

    def test_feedback_targets_missing_real_pagination_evidence(self):
        feedback = construir_feedback_generacion(
            "NO_PAGINATION_SIGNAL: no se detecta lógica de paginación/sitemap"
        )
        self.assertIn("Implementa una ruta real y verificable", feedback)
        self.assertIn("No agregues una variable o literal decorativo", feedback)

    def test_feedback_targets_reference_ean_mismatch_without_accepting_fake_codes(self):
        feedback = construir_feedback_generacion(
            "EAN_REFERENCE_MISMATCH: la ficha debía extraer 4006381333931"
        )
        self.assertIn("CORRECCIÓN DE EAN DE REFERENCIA", feedback)
        self.assertIn("No tomes códigos de productos vecinos", feedback)
        self.assertIn("EAN GS1 real", feedback)

    def test_feedback_preserves_semantic_quality_bar(self):
        for error in (
            "PRODUCT_QUALITY_REJECTED: marca no respaldada",
            "SEMANTIC_EVIDENCE_REJECTED: cat2 sin evidencia",
        ):
            with self.subTest(error=error):
                feedback = construir_feedback_generacion(error)
                self.assertIn("CORRECCIÓN DE CALIDAD DE CAMPOS", feedback)
                self.assertIn("no relajes GS1 ni los controles semánticos", feedback)

    def test_feedback_targets_gemini_semantic_audit_rejection(self):
        feedback = construir_feedback_generacion(
            "GEMINI_QA_RECHAZÓ_MUESTRA: #2 marca REVISION"
        )
        self.assertIn("CORRECCIÓN DE AUDITORÍA SEMÁNTICA", feedback)
        self.assertIn("los productos sin evidencia suficiente deben seguir excluidos", feedback)

    def test_feedback_targets_incomplete_audit_response_without_changing_products(self):
        feedback = construir_feedback_generacion(
            "GEMINI_QA_RESPUESTA_INCOMPLETA: faltan decisiones"
        )
        self.assertIn("exactamente una decisión por cada índice", feedback)
        self.assertIn("No alteres los productos", feedback)

    def test_feedback_targets_extractor_no_match_using_sample_evidence(self):
        feedback = construir_feedback_generacion(
            "EXTRACTOR_NO_MATCH: ean_esperado_en_html=SI"
        )
        self.assertIn("CORRECCIÓN DE EXTRACTOR SIN COINCIDENCIA", feedback)
        self.assertIn("No inventes selectores", feedback)

    def test_max_products_feedback_uses_real_newlines(self):
        feedback = construir_feedback_generacion(
            "MAX_PRODUCTOS_NO_MIDE_EAN_UNICOS"
        )
        self.assertIn("\n\n", feedback)
        self.assertNotIn("\\n", feedback)


if __name__ == "__main__":
    unittest.main()
