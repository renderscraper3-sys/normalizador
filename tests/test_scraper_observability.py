import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import memoria_evolutiva, procesos, scraper_runner, supabase_sync
from generador.sintetizador import (
    REGLAS_SCRAPER_PROMPT,
    normalizar_pragmas_sqlite_multisentencia,
    compactar_radiografia_para_prompt,
    normalizar_imports_urllib_locales,
    validar_identificadores_python_ascii,
)
from core.scraper_telemetria import (
    cargar_evidencias_html,
    cargar_evidencias_sitemap,
    evaluar_rendimiento_intento,
    reiniciar_historial_urls_para_corrida,
)
from core.semantic_quality import extraer_evidencia_semantica, validar_campos_contra_evidencia
from supervisor.auditor_vivo import diagnosticar_terminales
from supervisor.reparador import (
    probar_extractor_con_evidencia,
    probar_descubrimiento_sitemap_con_evidencia,
)


class ScraperObservabilityTests(unittest.TestCase):
    def test_gemini_radiography_compaction_preserves_product_evidence_and_bounds_noise(self):
        rad = {
            "dominio": "store.example.com",
            "ean_esperado_muestra_1": "4006381333931",
            "ean_ref_presente_html": True,
            "url_muestra_1": "https://store.example.com/product/1",
            "muestras_evidencia": [{
                "url": "https://store.example.com/product/1",
                "h1": ["Auriculares Modelo X"],
                "json_ld": ['{"@type":"Product","name":"Auriculares Modelo X"}'],
                "meta_producto": {"product:brand": "Sony"},
                "itemprop": ["name", "brand", "gtin13"],
                "breadcrumbs": ["Electrónica > Audio"],
                "html_completo": "X" * 50000,
            }],
            "evidencia_estructurada": {
                "https://store.example.com/product/1": {
                    "interpretacion": "product_structured_data",
                    "ean_like_values": ["4006381333931"],
                    "extruct": {"formatos_detectados": ["json-ld"], "productos": [{"name": "Auriculares Modelo X", "brand": "Sony"}]},
                    "scrapling": {"title": "Auriculares", "meta_producto": {"brand": "Sony"}, "nodos_candidatos": ["<span itemprop='brand'>Sony</span>"]},
                    "html_raw": "Y" * 50000,
                }
            },
            "json_ld_blocks": ['{"@type":"Product","name":"Auriculares Modelo X"}'],
            "huella_infraestructura": {"id": "abc123", "senales": ["itemprop:brand", "jsonld:product"], "confianza": "alta"},
            "sitemap_info": {"total_urls_estimadas_sitemap": 1200, "sitemaps_detectados": ["https://store.example.com/sitemap.xml"]},
        }
        compacta = compactar_radiografia_para_prompt(rad)
        self.assertEqual(compacta["ean_esperado_muestra_1"], "4006381333931")
        self.assertTrue(compacta["ean_ref_presente_html"])
        self.assertEqual(compacta["evidencia_estructurada"]["https://store.example.com/product/1"]["extruct"]["productos"][0]["brand"], "Sony")
        self.assertIn("Electrónica > Audio", compacta["muestras_evidencia"][0]["breadcrumbs"])
        serializada = json.dumps(compacta, ensure_ascii=False)
        self.assertNotIn("html_completo", serializada)
        self.assertNotIn("html_raw", serializada)
        self.assertLess(len(serializada), 12000)



    def test_empty_completed_crawl_is_detected_even_with_historical_products(self):
        estado = {
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 12, "urls_visitadas": 100},
            "db_fin": {"productos": 12, "urls_visitadas": 190},
            "http": {"requests": 95, "http_2xx": 92, "http_4xx": 3},
            "progreso_scraper": {"guardadas": 0, "visitadas": 90},
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["productos_delta"], 0)
        self.assertEqual(resultado["urls_delta"], 90)
        self.assertEqual(resultado["anomalia"], "COMPLETED_WITHOUT_PRODUCTS")

    def test_positive_extractor_counter_prevents_false_zero_product_alarm(self):
        estado = {
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 12, "urls_visitadas": 100},
            "db_fin": {"productos": 12, "urls_visitadas": 190},
            "http": {"requests": 95},
            "progreso_scraper": {"guardadas": 17, "visitadas": 90},
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["anomalia"], "")

    def test_intentional_supervisor_interruption_is_not_extraction_failure(self):
        estado = {
            "status": "interrupted",
            "exit_code": 143,
            "db_inicio": {"productos": 5, "urls_visitadas": 30},
            "db_fin": {"productos": 5, "urls_visitadas": 30},
            "http": {"requests": 0},
            "error": "SIGTERM from supervisor",
        }
        resultado = evaluar_rendimiento_intento(estado)
        self.assertEqual(resultado["anomalia"], "")

    def test_runtime_http_failure_is_classified(self):
        estado = {
            "status": "failed",
            "exit_code": 1,
            "db_inicio": {"productos": 0, "urls_visitadas": 0},
            "db_fin": {"productos": 0, "urls_visitadas": 2},
            "http": {"requests": 3, "http_403": 3},
        }
        self.assertEqual(evaluar_rendimiento_intento(estado)["anomalia"], "SCRAPER_EXIT_ERROR")

    def test_visited_history_is_preserved_between_runs_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY, nombre TEXT)")
            conn.execute("INSERT INTO productos VALUES ('4006381333931', 'Producto')")
            conn.execute("CREATE TABLE urls_visitadas (url TEXT PRIMARY KEY)")
            conn.executemany(
                "INSERT INTO urls_visitadas VALUES (?)",
                [("https://store.example.com.ar/cat/a",), ("https://store.example.com.ar/p/a",)],
            )
            conn.commit()
            conn.close()

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SCRAPER_REVISITAR_URLS", None)
                eliminadas = reiniciar_historial_urls_para_corrida(db)

            conn = sqlite3.connect(db)
            productos = conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            visitadas = conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            conn.close()
            self.assertEqual(eliminadas, 0)
            self.assertEqual(productos, 1)
            self.assertEqual(visitadas, 2)

    def test_html_evidence_loader_reads_saved_product_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            intento = Path(tmp) / "telemetria_scrapers" / "run-123" / "store_example_com_ar" / "try-1"
            intento.mkdir(parents=True)
            (intento / "pagina_01.html").write_text(
                "<html><body><h1>Producto real</h1></body></html>",
                encoding="utf-8",
            )
            estado = {
                "domain": "store.example.com.ar",
                "attempt_id": "try-1",
                "started_at": "2026-12-16T00:00:00+00:00",
                "status": "completed",
                "snapshots": [{
                    "file": "pagina_01.html",
                    "url": "https://store.example.com.ar/producto/1",
                    "http_status": 200,
                    "content_type": "text/html",
                    "product_candidate": True,
                    "product_jsonld": 1,
                }],
            }
            (intento / "estado.json").write_text(json.dumps(estado), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-123"}):
                evidencia = cargar_evidencias_html(
                    "store.example.com.ar",
                    base_dir=tmp,
                    max_archivos=2,
                    solo_candidatas_producto=True,
                )
            self.assertEqual(len(evidencia), 1)
            self.assertIn("Producto real", evidencia[0]["html"])
            self.assertTrue(evidencia[0]["product_candidate"])

    def test_sitemap_evidence_loader_reads_saved_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            intento = Path(tmp) / "telemetria_scrapers" / "run-123" / "store_example_com_ar" / "try-1"
            intento.mkdir(parents=True)
            xml = (
                '<s:sitemapindex xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9">'
                '<s:sitemap><s:loc>https://store.example.com.ar/sitemap-products.xml</s:loc></s:sitemap>'
                '</s:sitemapindex>'
            )
            (intento / "sitemap_01.xml").write_text(xml, encoding="utf-8")
            estado = {
                "domain": "store.example.com.ar",
                "attempt_id": "try-1",
                "started_at": "2026-12-16T00:00:00+00:00",
                "status": "completed",
                "snapshots": [{
                    "file": "sitemap_01.xml",
                    "snapshot_kind": "sitemap",
                    "url": "https://store.example.com.ar/sitemap.xml",
                    "http_status": 200,
                    "content_type": "application/xml",
                    "sitemap_type": "sitemapindex",
                    "sitemap_loc_count": 1,
                    "sitemap_child_count": 1,
                    "sitemap_url_count": 0,
                    "sitemap_loc_samples": ["https://store.example.com.ar/sitemap-products.xml"],
                }],
            }
            (intento / "estado.json").write_text(json.dumps(estado), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-123"}):
                evidencia = cargar_evidencias_sitemap(
                    "store.example.com.ar", base_dir=tmp, max_archivos=2
                )
            self.assertEqual(len(evidencia), 1)
            self.assertEqual(evidencia[0]["sitemap_type"], "sitemapindex")
            self.assertIn("sitemap-products.xml", evidencia[0]["xml"])

    def test_sitemap_repair_smoke_test_runs_helper_offline_and_checks_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write(
                    "import re\\n"
                    "def extraer_sitemaps_o_links(xml, base_netloc):\\n"
                    "    return re.findall(r'<loc>(https?://[^<]+)</loc>', xml)\\n"
                )
            evidencia = [{
                "url": "https://www.store.example.com.ar/sitemap.xml",
                "sitemap_type": "sitemapindex",
                "xml": "<sitemapindex><sitemap><loc>https://www.store.example.com.ar/sitemap-products.xml</loc></sitemap></sitemapindex>",
            }]
            resultado = probar_descubrimiento_sitemap_con_evidencia(
                scraper, "store.example.com.ar", evidencia
            )
            self.assertTrue(resultado["evaluado"])
            self.assertTrue(resultado["ok"], resultado["motivo"])
            self.assertEqual(resultado["urls_descubiertas"], 1)

            evidencia[0]["xml"] = "<sitemapindex><sitemap><loc>https://evil.example/sitemap.xml</loc></sitemap></sitemapindex>"
            rechazado = probar_descubrimiento_sitemap_con_evidencia(
                scraper, "store.example.com.ar", evidencia
            )
            self.assertFalse(rechazado["ok"])

    def test_sitemap_evidence_loader_reads_saved_xml(self):
        with tempfile.TemporaryDirectory() as tmp:
            intento = Path(tmp) / "telemetria_scrapers" / "run-123" / "store_example_com_ar" / "try-1"
            intento.mkdir(parents=True)
            xml = (
                '<s:sitemapindex xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9">'
                '<s:sitemap><s:loc>https://store.example.com.ar/sitemap-products.xml</s:loc></s:sitemap>'
                '</s:sitemapindex>'
            )
            (intento / "sitemap_01.xml").write_text(xml, encoding="utf-8")
            estado = {
                "domain": "store.example.com.ar",
                "attempt_id": "try-1",
                "started_at": "2026-12-16T00:00:00+00:00",
                "status": "completed",
                "snapshots": [{
                    "file": "sitemap_01.xml",
                    "snapshot_kind": "sitemap",
                    "url": "https://store.example.com.ar/sitemap.xml",
                    "http_status": 200,
                    "content_type": "application/xml",
                    "sitemap_type": "sitemapindex",
                    "sitemap_loc_count": 1,
                    "sitemap_child_count": 1,
                    "sitemap_url_count": 0,
                    "sitemap_loc_samples": ["https://store.example.com.ar/sitemap-products.xml"],
                }],
            }
            (intento / "estado.json").write_text(json.dumps(estado), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "run-123"}):
                evidencia = cargar_evidencias_sitemap(
                    "store.example.com.ar", base_dir=tmp, max_archivos=2
                )
            self.assertEqual(len(evidencia), 1)
            self.assertEqual(evidencia[0]["sitemap_type"], "sitemapindex")
            self.assertIn("sitemap-products.xml", evidencia[0]["xml"])

    def test_sitemap_repair_smoke_test_runs_helper_offline_and_checks_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write(
                    "import xml.etree.ElementTree as ET\\n"
                    "def extraer_sitemaps_o_links(xml, base_netloc):\\n"
                    "    root = ET.fromstring(xml)\\n"
                    "    return [node.text.strip() for node in root.iter() "
                    "if node.tag.rsplit('}', 1)[-1] == 'loc' and node.text]\\n"
                )
            evidencia = [{
                "url": "https://www.store.example.com.ar/sitemap.xml",
                "sitemap_type": "sitemapindex",
                "xml": "<s:sitemapindex xmlns:s='urn:test'><s:sitemap><s:loc>https://www.store.example.com.ar/sitemap-products.xml</s:loc></s:sitemap></s:sitemapindex>",
            }]
            resultado = probar_descubrimiento_sitemap_con_evidencia(
                scraper, "store.example.com.ar", evidencia
            )
            self.assertTrue(resultado["evaluado"])
            self.assertTrue(resultado["ok"], resultado["motivo"])
            self.assertEqual(resultado["urls_descubiertas"], 1)

            evidencia[0]["xml"] = "<s:sitemapindex xmlns:s='urn:test'><s:sitemap><s:loc>https://evil.example/sitemap.xml</s:loc></s:sitemap></s:sitemapindex>"
            rechazado = probar_descubrimiento_sitemap_con_evidencia(
                scraper, "store.example.com.ar", evidencia
            )
            self.assertFalse(rechazado["ok"])

    def test_parser_smoke_test_requires_a_real_valid_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write(
                    "def extraer_producto(url, html):\n"
                    "    return {'ean': '4006381333931', 'nombre': 'Auriculares Bluetooth Modelo X', "
                    "'marca': 'Sony', 'cat1': 'Electrónica', 'cat2': 'Audio', 'url': url}\n"
                )
            evidencia = [{
                "url": "https://store.example.com.ar/producto/auriculares",
                "html": "<html><h1>Auriculares Bluetooth Modelo X</h1></html>",
                "product_candidate": True,
            }]
            resultado = probar_extractor_con_evidencia(
                scraper,
                "store.example.com.ar",
                evidencia,
            )
            self.assertTrue(resultado["evaluado"])
            self.assertTrue(resultado["ok"])
            self.assertEqual(resultado["productos_validos"], 1)

    def test_auditor_detects_completed_scraper_absent_from_active_pid_map(self):
        estado = {
            "domain": "store.example.com.ar",
            "attempt_id": "try-123",
            "status": "completed",
            "exit_code": 0,
            "db_inicio": {"productos": 8, "urls_visitadas": 20},
            "db_fin": {"productos": 8, "urls_visitadas": 100},
            "http": {"requests": 88, "http_2xx": 86, "http_403": 2},
            "progreso_scraper": {"guardadas": 0, "visitadas": 80},
        }
        stats = {
            "existe": True,
            "total": 8,
            "visitadas": 100,
            "segundos_sin_escribir": 1,
            "marcas_genericas": 0,
        }
        with patch("supervisor.auditor_vivo.ultimo_estado_por_dominio", return_value={
            "store.example.com.ar": estado
        }), patch("supervisor.auditor_vivo.inspeccionar_db_solo_lectura", return_value=stats):
            reporte = diagnosticar_terminales({}, {})
        self.assertEqual(len(reporte), 1)
        self.assertIn("COMPLETED_WITHOUT_PRODUCTS", reporte[0]["anomalia"])
        self.assertEqual(reporte[0]["attempt_id"], "try-123")

    def test_quarantine_is_persisted_and_removes_store_from_execution_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({
                    "scrapers_validados": ["store.example.com.ar"],
                    "cola_ejecucion": ["store.example.com.ar", "other.example.com.ar"],
                    "scrapers_cuarentena": {},
                }, f)
            with patch.object(memoria_evolutiva, "PROGRESO_FILE", path), \
                 patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"), \
                 patch.object(memoria_evolutiva, "guardar_estado_cloud"):
                registro = memoria_evolutiva.marcar_scraper_en_cuarentena(
                    "www.store.example.com.ar",
                    "Dos reparaciones fallidas",
                    {"productos_delta": 0},
                )
                progreso = memoria_evolutiva.cargar_progreso()
            self.assertEqual(registro["motivo"], "Dos reparaciones fallidas")
            self.assertEqual(progreso["cola_ejecucion"], ["other.example.com.ar"])
            self.assertIn("store.example.com.ar", progreso["scrapers_cuarentena"])

    def test_repair_failures_are_persisted_across_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"scrapers_cuarentena": {}, "scrapers_reparaciones": {}}, f)
            with patch.object(memoria_evolutiva, "PROGRESO_FILE", path):
                with patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"):
                    with patch.object(memoria_evolutiva, "guardar_estado_cloud"):
                        primero = memoria_evolutiva.registrar_resultado_reparacion_scraper(
                            "store.example.com.ar", "SIN_PARCHE", "attempt-1", "Gemini no propuso código"
                        )
                        segundo = memoria_evolutiva.registrar_resultado_reparacion_scraper(
                            "store.example.com.ar", "SIN_PARCHE", "attempt-2", "El segundo parche tampoco fue válido"
                        )
            self.assertEqual(primero["fallos_consecutivos"], 1)
            self.assertFalse(primero["cuarentena_recomendada"])
            self.assertEqual(segundo["fallos_consecutivos"], 2)
            self.assertTrue(segundo["cuarentena_recomendada"])

    def test_incremental_sync_defers_active_scraper_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_active_example_com_ar.db")
            sqlite3.connect(db_path).close()
            llamadas = []

            def registrar_sync(path, **kwargs):
                llamadas.append((path, kwargs))
                return 3

            with (
                patch.object(supabase_sync, "OUT_DIR", tmp),
                patch("core.procesos.construir_mapa_slug_a_dominio", return_value={
                    "active_example_com_ar": "active.example.com.ar"
                }),
                patch("core.procesos.obtener_scrapers_activos", return_value={
                    "active.example.com.ar": 12345
                }),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase", side_effect=registrar_sync),
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes", return_value=""),
            ):
                total = supabase_sync.sincronizar_todas_las_dbs(permitir_rotacion=True)

            self.assertEqual(total, 0)
            self.assertEqual(llamadas, [])



    def test_local_urllib_parse_import_is_moved_to_module_scope(self):
        source = """def build_query(url):
    query = urlencode({'url': url})
    from urllib.parse import urlencode
    return query
"""
        normalized = normalizar_imports_urllib_locales(source)
        self.assertIn("from urllib.parse import urlencode", normalized)
        self.assertNotIn("    from urllib.parse import urlencode", normalized)
        namespace = {}
        exec(normalized, namespace)
        self.assertEqual(namespace["build_query"]("https://example.com"), "url=https%3A%2F%2Fexample.com")

    def test_non_ascii_python_identifiers_are_rejected(self):
        source = """def extraer_producto():
    categoría = 1
    return categoría
"""
        with self.assertRaisesRegex(ValueError, "no ASCII"):
            validar_identificadores_python_ascii(source)

    def test_scraper_backup_metadata_is_inferred_from_filename_and_code(self):
        metadata = supabase_sync._inferir_metadatos_scraper(
            "scraper_store_example_com_ar.py",
            """requests.get('https://store.example.com.ar/producto/1')
# wp-content/plugins/woocommerce
""",
        )
        self.assertEqual(metadata["dominio"], "store.example.com.ar")
        self.assertEqual(metadata["plataforma"], "WooCommerce")

    def test_scraper_backup_does_not_guess_ambiguous_domain_without_evidence(self):
        metadata = supabase_sync._inferir_metadatos_scraper(
            "scraper_store_example_com_ar.py",
            "import requests\n",
        )
        self.assertIsNone(metadata["dominio"])
        self.assertIsNone(metadata["plataforma"])

    def test_scraper_generation_requires_incremental_sqlite_commits(self):
        self.assertIn("PRAGMA journal_mode=WAL", REGLAS_SCRAPER_PROMPT)
        self.assertIn("timeout=30.0", REGLAS_SCRAPER_PROMPT)
        self.assertIn("Cada PRAGMA debe ejecutarse en una llamada independiente", REGLAS_SCRAPER_PROMPT)
        self.assertIn("como máximo cada 10 productos", REGLAS_SCRAPER_PROMPT)
        self.assertIn("solo aumenta después de un commit exitoso", REGLAS_SCRAPER_PROMPT)

    def test_generated_multi_pragma_execute_is_split_into_safe_statements(self):
        from generador.sintetizador import normalizar_pragmas_sqlite_multisentencia

        source = "\n".join([
            "def configure(conn):",
            '    conn.execute("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=30000")',
        ])
        normalized = normalizar_pragmas_sqlite_multisentencia(source)
        compile(normalized, "<normalized-scraper>", "exec")
        self.assertEqual(normalized.count("conn.execute("), 3)
        self.assertNotIn("WAL;", normalized)

    def test_multi_pragma_normalizer_leaves_non_pragma_sql_untouched(self):
        source = "conn.execute('SELECT 1; SELECT 2')\n"
        self.assertEqual(
            normalizar_pragmas_sqlite_multisentencia(source),
            source,
        )

    def test_runner_enforces_queue_guard_inside_generated_scraper_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = os.path.join(tmp, "scraper_test.py")
            with open(script, "w", encoding="utf-8") as f:
                script_code = "\n".join([
                    "from collections import deque",
                    "cola = deque()",
                    "cola.extend(['https://store.example.com.ar/p/1', 'https://store.example.com.ar/p/2', "
                    "'https://store.example.com.ar/p/3', 'https://store.example.com.ar/p/4'])",
                    "print('COLA_FINAL', len(cola))",
                ]) + "\n"
                f.write(script_code)
            telemetry = os.path.join(tmp, "telemetria")
            db = os.path.join(tmp, "datos.db")
            env = {
                "SCRAPER_DOMAIN": "store.example.com.ar",
                "SCRAPER_ATTEMPT_ID": "test-queue",
                "SCRAPER_RUN_ID": "unit-test",
                "SCRAPER_TELEMETRY_DIR": telemetry,
                "SCRAPER_DB_PATH": db,
            }
            with (
                patch.dict(os.environ, env),
                patch.object(scraper_runner, "_MAX_COLA_URLS", 3),
                patch.object(scraper_runner.sys, "argv", ["scraper_runner.py", script]),
            ):
                self.assertEqual(scraper_runner.main(), 0)
            self.assertIsNone(scraper_runner._RUTA_EVENTOS_COLA)
            estado = json.loads(Path(telemetry, "estado.json").read_text(encoding="utf-8"))
            self.assertEqual(estado["cola_control"]["limite_por_cola"], 3)
            self.assertEqual(estado["cola_control"]["pendientes_totales"], 3)
            self.assertEqual(estado["cola_control"]["descartadas_por_limite"], 1)

    def test_empty_and_non_url_deques_are_not_misclassified_as_each_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = Path(tmp) / "scraper_test.py"
            scraper.write_text(
                "\n".join([
                    "from collections import deque",
                    "cola_vacia = deque()",
                    "cola_mixta_no_url = deque([1, 2])",
                ]) + "\n",
                encoding="utf-8",
            )
            telemetry = Path(tmp) / "telemetria"
            db = Path(tmp) / "datos.db"
            env = {
                "SCRAPER_DOMAIN": "store.example.com.ar",
                "SCRAPER_ATTEMPT_ID": "test-empty-deques",
                "SCRAPER_RUN_ID": "unit-test",
                "SCRAPER_TELEMETRY_DIR": str(telemetry),
                "SCRAPER_DB_PATH": str(db),
            }
            with (
                patch.dict(os.environ, env),
                patch.object(scraper_runner.sys, "argv", ["scraper_runner.py", str(scraper)]),
            ):
                self.assertEqual(scraper_runner.main(), 0)
            estado = json.loads((telemetry / "estado.json").read_text(encoding="utf-8"))
            resumen = estado["cola_control"]
            self.assertEqual(resumen["deques_observados"], 2)
            self.assertEqual(resumen["deques_vacias"], 1)
            self.assertEqual(resumen["deques_no_url"], 1)
            self.assertEqual(resumen["elementos_no_url_observados"], 2)

    def test_product_candidate_detection_ignores_eans_from_home_and_category_grids(self):
        self.assertFalse(scraper_runner._es_candidata_producto(
            {"h1": "Juguetería y librería online", "ean_like_values": 29},
            "/",
        ))
        self.assertFalse(scraper_runner._es_candidata_producto(
            {"h1": "Mi cuenta", "ean_like_values": 17},
            "/mi-cuenta/",
        ))
        self.assertTrue(scraper_runner._es_candidata_producto(
            {"h1": "Pack Talonario", "ean_like_values": 29},
            "/producto/pack-talonario/",
        ))
        self.assertTrue(scraper_runner._es_candidata_producto(
            {"product_microdata": 1, "h1": "Producto"},
            "/catalogo/item-123/",
        ))

    def test_sitemap_xml_summary_supports_namespaced_loc_elements(self):
        xml = (
            '<s:sitemapindex xmlns:s="http://www.sitemaps.org/schemas/sitemap/0.9">'
            '<s:sitemap><s:loc>https://shop.example/sitemap-products.xml</s:loc></s:sitemap>'
            '<s:sitemap><s:loc>https://shop.example/sitemap-categories.xml.gz</s:loc></sitemap>'
            '</s:sitemapindex>'
        )
        resumen = scraper_runner._resumir_xml_sitemap(xml)
        self.assertEqual(resumen["sitemap_type"], "sitemapindex")
        self.assertEqual(resumen["sitemap_loc_count"], 2)
        self.assertEqual(resumen["sitemap_child_count"], 2)
        self.assertEqual(resumen["sitemap_loc_samples"][0], "https://shop.example/sitemap-products.xml")

    def test_runner_only_instruments_deques_imported_by_generated_scraper(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "dependency_queue_probe.py"
            helper.write_text(
                "import collections\n"
                "dependency_queue = collections.deque()\n",
                encoding="utf-8",
            )
            scraper = Path(tmp) / "scraper_test.py"
            scraper.write_text(
                "import sys\n"
                f"sys.path.insert(0, {tmp!r})\n"
                "from collections import deque\n"
                "import dependency_queue_probe\n"
                "cola = deque()\n"
                "cola.append('https://store.example.com.ar/producto/1')\n",
                encoding="utf-8",
            )
            telemetry = Path(tmp) / "telemetria"
            db = Path(tmp) / "datos.db"
            env = {
                "SCRAPER_DOMAIN": "store.example.com.ar",
                "SCRAPER_ATTEMPT_ID": "test-scoped-deque",
                "SCRAPER_RUN_ID": "unit-test",
                "SCRAPER_TELEMETRY_DIR": str(telemetry),
                "SCRAPER_DB_PATH": str(db),
            }
            with (
                patch.dict(os.environ, env),
                patch.object(scraper_runner.sys, "argv", ["scraper_runner.py", str(scraper)]),
            ):
                self.assertEqual(scraper_runner.main(), 0)
            estado = json.loads((telemetry / "estado.json").read_text(encoding="utf-8"))
            self.assertEqual(estado["cola_control"]["deques_observados"], 1)
            self.assertEqual(estado["cola_control"]["colas_creadas"], 1)
            self.assertEqual(estado["cola_control"]["deques_no_url"], 0)

    def test_queue_event_cap_keeps_aggregated_counts_and_redacted_samples(self):
        old = (
            scraper_runner._RUTA_EVENTOS_COLA,
            scraper_runner._LOCK,
            scraper_runner._EVENTOS_COLA_ESCRITOS,
            scraper_runner._EVENTOS_COLA_OMITIDOS,
            scraper_runner._EVENTOS_COLA_OMITIDOS_RESUMEN,
            scraper_runner._MAX_EVENTOS_COLA,
        )
        with tempfile.TemporaryDirectory() as tmp:
            try:
                scraper_runner._RUTA_EVENTOS_COLA = Path(tmp) / "queue_events.jsonl"
                scraper_runner._LOCK = __import__("threading").Lock()
                scraper_runner._EVENTOS_COLA_ESCRITOS = 1
                scraper_runner._EVENTOS_COLA_OMITIDOS = 0
                scraper_runner._EVENTOS_COLA_OMITIDOS_RESUMEN = {
                    "acciones": {}, "motivos": {}, "tipos_url": {}, "muestras": []
                }
                scraper_runner._MAX_EVENTOS_COLA = 1
                scraper_runner._registrar_evento_cola(
                    "rejected",
                    "https://store.example.com.ar/producto/1?token=secret-value",
                    "cola_llena",
                )
                resumen = scraper_runner._resumen_control_colas()
                self.assertEqual(resumen["eventos_omitidos_por_cap"], 1)
                self.assertEqual(resumen["eventos_omitidos_resumen"]["motivos"]["cola_llena"], 1)
                muestra = resumen["eventos_omitidos_resumen"]["muestras"][0]
                self.assertEqual(muestra["url_type"], "producto_probable")
                self.assertNotIn("secret-value", muestra["url"])
            finally:
                (
                    scraper_runner._RUTA_EVENTOS_COLA,
                    scraper_runner._LOCK,
                    scraper_runner._EVENTOS_COLA_ESCRITOS,
                    scraper_runner._EVENTOS_COLA_OMITIDOS,
                    scraper_runner._EVENTOS_COLA_OMITIDOS_RESUMEN,
                    scraper_runner._MAX_EVENTOS_COLA,
                ) = old

    def test_runner_blocks_external_urls_and_caps_total_unique_urls(self):
        with (
            patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com.ar"),
            patch.object(scraper_runner, "_MAX_URLS_UNICAS_COLA", 3),
        ):
            queue = scraper_runner._BoundedUniqueDeque(maxlen=10)
            queue.append("https://store.example.com.ar/p/1")
            queue.append("https://cdn.store.example.com.ar/p/2")
            queue.append("https://other.example.net/p/3")
            queue.append("https://store.example.com.ar/p/4")
            self.assertEqual(len(queue), 3)
            queue.append("https://store.example.com.ar/p/5")
            summary = queue.resumen_control()
            self.assertEqual(summary["limite_urls_unicas"], 3)
            self.assertEqual(summary["externas_bloqueadas"], 1)
            self.assertEqual(summary["descartadas_por_limite"], 2)

    def test_queue_debug_log_records_accepted_duplicate_and_external_urls(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir, old_lock, old_path = scraper_runner._DIR, scraper_runner._LOCK, scraper_runner._RUTA_EVENTOS_COLA
            scraper_runner._DIR = Path(tmp)
            scraper_runner._LOCK = __import__("threading").Lock()
            scraper_runner._RUTA_EVENTOS_COLA = Path(tmp) / "queue_events.jsonl"
            scraper_runner._EVENTOS_COLA_ESCRITOS = 0
            try:
                with patch.object(scraper_runner, "_HOST_SCRAPER", "store.example.com.ar"):
                    queue = scraper_runner._BoundedUniqueDeque(maxlen=2)
                    queue.append("https://store.example.com.ar/producto/1")
                    queue.append("https://store.example.com.ar/producto/1")
                    queue.append("https://outside.example.net/producto/2")
                    queue.append("https://store.example.com.ar/producto/3")
                rows = [json.loads(line) for line in scraper_runner._RUTA_EVENTOS_COLA.read_text(encoding="utf-8").splitlines()]
                actions = [(row["action"], row["reason"]) for row in rows]
                self.assertIn(("enqueued", "append"), actions)
                self.assertIn(("rejected", "duplicada"), actions)
                self.assertIn(("blocked", "host_externo"), actions)
                self.assertTrue(all(row["event"] == "QUEUE_URL" for row in rows))
                self.assertTrue(any(row["url_type"] == "producto_probable" for row in rows))
            finally:
                scraper_runner._DIR, scraper_runner._LOCK, scraper_runner._RUTA_EVENTOS_COLA = old_dir, old_lock, old_path

    def test_runner_sqlite_connection_enables_wal_and_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "hardened.db")
            conn = scraper_runner._conectar_sqlite_seguro(db)
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            sync = conn.execute("PRAGMA synchronous").fetchone()[0]
            conn.close()
            self.assertEqual(mode.lower(), "wal")
            self.assertEqual(timeout, 30000)
            self.assertEqual(sync, 1)

    def test_runner_queue_guard_caps_deduplicates_and_preserves_priority(self):
        queue = scraper_runner._BoundedUniqueDeque(maxlen=3)
        queue.append("https://store.example.com.ar/producto/1")
        queue.append("https://store.example.com.ar/producto/1#fragment")
        queue.append("https://store.example.com.ar/producto/2")
        queue.append("https://store.example.com.ar/producto/3")
        queue.append("https://store.example.com.ar/producto/4")
        queue.appendleft("https://store.example.com.ar/muestra-prioritaria")
        self.assertEqual(queue.maxlen, 3)
        self.assertEqual(
            list(queue),
            [
                "https://store.example.com.ar/muestra-prioritaria",
                "https://store.example.com.ar/producto/1",
                "https://store.example.com.ar/producto/2",
            ],
        )
        resumen = queue.resumen_control()
        self.assertEqual(resumen["duplicadas_bloqueadas"], 1)
        self.assertEqual(resumen["descartadas_por_limite"], 2)

    def test_prestashop_breadcrumb_and_product_microdata_provide_category_evidence(self):
        html = """
        <html><main>
          <nav class="breadcrumb"><ol>
            <li><a>Inicio</a></li>
            <li><a>Dermocosmética</a></li>
            <li><span>Rostro</span></li>
          </ol></nav>
          <div itemscope itemtype="https://schema.org/Product">
            <meta itemprop="name" content="Crema facial de día">
            <span itemprop="brand">Eucerin</span>
            <meta itemprop="category" content="Dermocosmética > Rostro">
          </div>
        </main></html>
        """
        evidencia = extraer_evidencia_semantica(html)
        producto = {
            "marca": "Eucerin",
            "cat1": "Dermocosmética",
            "cat2": "Rostro",
        }
        self.assertIn("Dermocosmética", evidencia["product_breadcrumbs"])
        self.assertEqual(validar_campos_contra_evidencia(producto, evidencia), [])

    def test_runner_captures_guardadas_from_scraper_progress_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_dir = scraper_runner._DIR
            old_estado = dict(scraper_runner.ESTADO)
            scraper_runner._DIR = Path(tmp)
            scraper_runner.ESTADO.clear()
            salida = io.StringIO()
            try:
                capturador = scraper_runner._CapturadorProgreso(salida)
                capturador.write("[PROGRESO] Visitadas: 82 | Guardadas: 11 | Cola: 9\n")
                self.assertEqual(scraper_runner.ESTADO["progreso_scraper"]["visitadas"], 82)
                self.assertEqual(scraper_runner.ESTADO["progreso_scraper"]["guardadas"], 11)
                self.assertIn("Guardadas: 11", salida.getvalue())
            finally:
                scraper_runner._DIR = old_dir
                scraper_runner.ESTADO.clear()
                scraper_runner.ESTADO.update(old_estado)

    def test_queue_seed_does_not_requeue_quarantined_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            scraper = os.path.join(tmp, "scraper_store_example_com_ar.py")
            with open(scraper, "w", encoding="utf-8") as f:
                f.write("# validated scraper\n")
            progreso = {
                "scrapers_validados": ["store.example.com.ar"],
                "cola_ejecucion": [],
                "saltados": [],
                "descartados_triaje": [],
                "scrapers_cuarentena": {
                    "store.example.com.ar": {"motivo": "no extrae productos"}
                },
            }
            with patch("core.procesos.OUT_DIR", tmp), \
                 patch("core.procesos.cargar_progreso", return_value=progreso), \
                 patch("core.procesos.guardar_progreso") as guardar, \
                 patch("core.procesos.obtener_scrapers_activos", return_value={}), \
                 patch("core.procesos.cargar_mapa_mercados", return_value={"schema_version": 1, "dominios": {}}):
                resultado = procesos.encolar_scrapers_validados_pendientes()
            self.assertEqual(resultado["en_cuarentena"], 1)
            self.assertEqual(resultado["encolados"], 0)
            self.assertEqual(progreso["cola_ejecucion"], [])
            guardar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
