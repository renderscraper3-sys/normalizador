import copy
import json
import os
import tempfile
import unittest
import sqlite3
from unittest.mock import patch

from core.memoria_evolutiva import (
    _fusionar_memorias, clasificar_error_scraping, registrar_error_recurrente,
    registrar_fallo_generacion, limpiar_fallo_generacion, cargar_progreso,
    _reabrir_fallos_recuperables,
)
from core import memoria_evolutiva
from generador import radiografia
from generador.sintetizador import REGLAS_SCRAPER_PROMPT, construir_contexto_memoria_compacto
from generador.triaje import normalizar_tiendas_entrada
from generador.validador import (
    auditar_db_prueba, eliminar_archivo_seguro, validar_ean_gs1, verificar_soporte_paginacion,
)


class EvolutionLearningTests(unittest.TestCase):
    def test_merge_keeps_existing_platform_patterns(self):
        local = {
            "version": 2,
            "total_exitos": 4,
            "plataformas": {
                "Shopify": {
                    "exitos": 2,
                    "patrones": [
                        {"dominio_origen": "a.example", "fecha": "2026-01-01", "estrategia": "A", "score": 90}
                    ],
                }
            },
            "anti_patrones": {},
            "patrones_globales": [],
            "reglas_evolutivas_globales": [],
        }
        remote = {
            "plataformas": {
                "Shopify": {
                    "exitos": 5,
                    "patrones": [
                        {"dominio_origen": "b.example", "fecha": "2026-01-02", "estrategia": "B", "score": 95}
                    ],
                }
            }
        }
        merged = _fusionar_memorias(local, remote)
        self.assertEqual(merged["plataformas"]["Shopify"]["exitos"], 5)
        domains = {p["dominio_origen"] for p in merged["plataformas"]["Shopify"]["patrones"]}
        self.assertEqual(domains, {"a.example", "b.example"})
        self.assertEqual(merged["version"], 3)

    def test_infrastructure_fingerprint_is_stable_across_sample_order(self):
        html_a = """<html><head><meta property="og:type" content="product">
        <script type="application/ld+json">{"@type":"Product"}</script>
        <link href="/wp-content/themes/shop/style.css"></head>
        <body><div class="product-detail"><span itemprop="brand">Marca A</span></div></body></html>"""
        html_b = """<html><head><meta property="og:type" content="product">
        <script type="application/ld+json">{"@type":"Product"}</script>
        <link href="/wp-content/themes/shop/style.css"></head>
        <body><div class="product-detail"><span itemprop="brand">Marca B</span></div></body></html>"""
        firma_1 = radiografia._construir_huella_infraestructura([
            ("https://a.example/p1", html_a), ("https://a.example/p2", html_b)
        ])
        firma_2 = radiografia._construir_huella_infraestructura([
            ("https://b.example/p2", html_b), ("https://b.example/p1", html_a)
        ])
        self.assertTrue(firma_1["id"])
        self.assertEqual(firma_1["id"], firma_2["id"])
        self.assertIn("asset:wp-content", firma_1["senales"])

    def test_similar_infrastructure_patterns_are_retrieved_across_platforms(self):
        memoria = {
            "version": 3,
            "plataformas": {},
            "infraestructuras": {
                "shop-theme-fingerprint": {
                    "exitos": 2,
                    "senales": [
                        "jsonld:product", "itemprop:brand", "class:product-detail",
                        "asset:shopify",
                    ],
                    "patrones": [{
                        "dominio_origen": "shop.example",
                        "estrategia": "JSON-LD Product.brand",
                        "score": 110,
                        "infraestructura_id": "shop-theme-fingerprint",
                    }],
                }
            },
            "patrones_globales": [],
            "anti_patrones": {},
            "reglas_evolutivas_globales": [],
            "errores_recurrentes": [],
        }
        huella_actual = {
            "id": "prestashop-theme-fingerprint",
            "senales": [
                "jsonld:product", "itemprop:brand", "class:product-detail",
                "data:product-id",
            ],
            "confianza": "media",
        }
        with (
            patch("generador.sintetizador.cargar_memoria_patrones", return_value=memoria),
            patch("generador.sintetizador.cargar_sensores_evolutivos", return_value={}),
        ):
            contexto = construir_contexto_memoria_compacto("PrestaShop", {
                "huella_infraestructura": huella_actual
            })
        self.assertIn("shop.example", contexto)
        self.assertIn("compatibilidad_infraestructura=0.6", contexto)

    def test_infrastructure_patterns_merge_across_platforms(self):
        merged = _fusionar_memorias(
            {"infraestructuras": {"abc": {"exitos": 1, "senales": ["itemprop:brand"], "patrones": []}}},
            {"infraestructuras": {"abc": {"exitos": 2, "senales": ["asset:shopify"], "patrones": [
                {"dominio_origen": "shop.example", "estrategia": "JSON-LD", "score": 120, "plataforma_origen": "Shopify"}
            ]}}},
        )
        bucket = merged["infraestructuras"]["abc"]
        self.assertEqual(bucket["exitos"], 2)
        self.assertEqual(set(bucket["senales"]), {"itemprop:brand", "asset:shopify"})
        self.assertEqual(bucket["patrones"][0]["plataforma_origen"], "Shopify")

    def test_generation_failures_are_deferred_then_quarantined_without_blocking_batch(self):
        progreso = {"generacion_fallida": {}, "scrapers_cuarentena": {}, "cola_ejecucion": ["a.example", "b.example"]}
        first = registrar_fallo_generacion(progreso, "www.a.example", "Shopify", "timeout")
        second = registrar_fallo_generacion(progreso, "a.example", "Shopify", "no products")
        self.assertEqual(first["estado"], "DIFERIDA")
        self.assertEqual(second["intentos"], 2)
        self.assertIn("a.example", progreso["generacion_fallida"])
        third = registrar_fallo_generacion(progreso, "a.example", "Shopify", "again")
        self.assertEqual(third["estado"], "CUARENTENA")
        self.assertNotIn("a.example", progreso["generacion_fallida"])
        self.assertNotIn("a.example", progreso["cola_ejecucion"])
        self.assertIn("a.example", progreso["scrapers_cuarentena"])
        limpiar_fallo_generacion(progreso, "b.example")

    def test_legacy_guardian_quarantines_are_reopened_once_after_engine_upgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            legacy = {
                "scrapers_validados": ["good.example"],
                "scrapers_cuarentena": {
                    "old-failure.example": {
                        "motivo": "Se agotó el límite de reparaciones del Guardián para esta tienda.",
                        "detalles": {"clave_error": "INSUFFICIENT_PRODUCTS"},
                        "actualizado_en": "2026-12-18T08:00:00Z",
                    },
                    "new-quarantine.example": {
                        "motivo": "Generación fallida en varios workflows; requiere nueva evidencia.",
                        "intentos_generacion": 3,
                    },
                },
                "generacion_fallida": {},
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(legacy, f)
            with (
                patch.object(memoria_evolutiva, "PROGRESO_FILE", path),
                patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"),
                patch.object(memoria_evolutiva, "guardar_estado_cloud") as guardar_cloud,
            ):
                progreso = cargar_progreso()
                progreso_2 = cargar_progreso()
            self.assertNotIn("old-failure.example", progreso["scrapers_cuarentena"])
            self.assertEqual(progreso["generacion_fallida"]["old-failure.example"]["intentos"], 0)
            self.assertIn("new-quarantine.example", progreso["scrapers_cuarentena"])
            self.assertNotIn("old-failure.example", progreso_2["scrapers_cuarentena"])
            guardar_cloud.assert_called_once()

    def test_reopens_only_gemini_cooldown_and_priority_queue_failures_once(self):
        progreso = {
            "generacion_fallida": {
                "queue.example": {
                    "dominio": "queue.example", "intentos": 2,
                    "ultimo_error": "NO_PRIORITY_QUEUE: missing appendleft/append",
                },
                "gemini.example": {
                    "dominio": "gemini.example", "intentos": 2,
                    "ultimo_error": "Fallo temporal de API Gemini: GEMINI_COOLDOWN_ACTIVO",
                },
                "permanent.example": {
                    "dominio": "permanent.example", "intentos": 2,
                    "ultimo_error": "EXTRACTOR_NO_MATCH: no product node",
                },
            },
            "scrapers_cuarentena": {
                "quarantined-queue.example": {
                    "ultimo_error": "NO_PRIORITY_QUEUE: no appendleft",
                    "intentos_generacion": 3,
                },
                "quarantined-gemini.example": {
                    "ultimo_error": "Fallo temporal de API Gemini: RESOURCE_EXHAUSTED",
                    "intentos_generacion": 3,
                },
                "quarantined-quality.example": {
                    "ultimo_error": "GEMINI_QA_RECHAZÓ_MUESTRA",
                    "intentos_generacion": 3,
                },
            },
        }

        reabiertos = _reabrir_fallos_recuperables(progreso)
        self.assertEqual(
            set(reabiertos),
            {
                "queue.example", "gemini.example",
                "quarantined-queue.example", "quarantined-gemini.example",
            },
        )
        self.assertEqual(progreso["generacion_fallida"]["queue.example"]["intentos"], 0)
        self.assertEqual(progreso["generacion_fallida"]["gemini.example"]["intentos"], 0)
        self.assertEqual(
            progreso["generacion_fallida"]["quarantined-gemini.example"]["intentos"], 0
        )
        self.assertEqual(
            progreso["generacion_fallida"]["quarantined-queue.example"]["reabierto_por_version"], 2
        )
        self.assertIn("permanent.example", progreso["generacion_fallida"])
        self.assertIn("quarantined-quality.example", progreso["scrapers_cuarentena"])

        progreso["generacion_fallida"]["queue.example"]["intentos"] = 1
        self.assertEqual(_reabrir_fallos_recuperables(progreso), [])
        self.assertEqual(progreso["generacion_fallida"]["queue.example"]["intentos"], 1)

    def test_reopened_failure_keeps_one_time_migration_marker_until_quarantine(self):
        progreso = {
            "generacion_fallida": {
                "queue.example": {
                    "intentos": 0,
                    "ultimo_error": "NO_PRIORITY_QUEUE",
                    "reabierto_por_version": 2,
                }
            },
            "scrapers_cuarentena": {},
            "cola_ejecucion": ["queue.example"],
        }
        registrar_fallo_generacion(progreso, "queue.example", "Shopify", "NO_PRIORITY_QUEUE")
        self.assertEqual(progreso["generacion_fallida"]["queue.example"]["intentos"], 1)
        self.assertEqual(
            progreso["generacion_fallida"]["queue.example"]["reabierto_por_version"], 2
        )
        registrar_fallo_generacion(progreso, "queue.example", "Shopify", "NO_PRIORITY_QUEUE")
        registro = registrar_fallo_generacion(
            progreso, "queue.example", "Shopify", "NO_PRIORITY_QUEUE"
        )
        self.assertEqual(registro["estado"], "CUARENTENA")
        self.assertEqual(
            progreso["scrapers_cuarentena"]["queue.example"]["reabierto_por_version"], 2
        )

    def test_validation_cleanup_removes_sqlite_wal_sidecars(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "test_store.db")
            paths = [db, db + "-wal", db + "-shm", db + "-journal"]
            for path in paths:
                with open(path, "w", encoding="utf-8") as f:
                    f.write("test")
            eliminar_archivo_seguro(db)
            self.assertTrue(all(not os.path.exists(path) for path in paths))

    def test_repeated_failure_taxonomy(self):
        self.assertEqual(
            clasificar_error_scraping("No separa cola entre fichas (appendleft) y paginación (append)"),
            "PRIORITY_QUEUE",
        )
        self.assertEqual(clasificar_error_scraping("Categoría basura en url_muestra_1"), "BAD_CATEGORY")
        self.assertEqual(clasificar_error_scraping("Falta soporte de paginación"), "PAGINATION")
        self.assertEqual(
            clasificar_error_scraping("Solo 1/10 válidos. SQLite: 1 filas (1 válidas)."),
            "INSUFFICIENT_PRODUCTS",
        )
        self.assertEqual(clasificar_error_scraping("SQLite: 1 filas (1 válidas)"), "OTHER")
        self.assertEqual(
            clasificar_error_scraping("sqlite3.OperationalError: database is locked"),
            "SQLITE_LOCK",
        )

    def test_vtex_is_archived_but_not_returned_to_scraping(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = os.path.join(tmp, "urls_vtex_analisis.json")
            data = {
                "tiendas_agrupadas": [
                    {
                        "dominio": "tienda-vtex.example",
                        "plataforma": "VTEX",
                        "urls_muestra": [{"url": "https://tienda-vtex.example/producto/a", "ean": "4006381333931"}],
                    },
                    {
                        "dominio": "tienda-shopify.example",
                        "plataforma": "Shopify",
                        "urls_muestra": [{"url": "https://tienda-shopify.example/p/a", "ean": "4006381333931"}],
                    },
                ],
                "urls": [
                    {"url": "https://otra-vtex.example/p/b", "ean": "4006381333931", "plataforma": "VTEX"}
                ],
            }
            with patch("generador.triaje.VTEX_ARCHIVE_FILE", archive), patch("generador.triaje.guardar_estado_cloud") as guardar_cloud:
                activas = normalizar_tiendas_entrada(data)
            self.assertEqual([t["dominio"] for t in activas], ["tienda-shopify.example"])
            with open(archive, "r", encoding="utf-8") as f:
                guardado = json.load(f)
            guardar_cloud.assert_called_once_with("urls_vtex_analisis", guardado)
            self.assertFalse(guardado["usable_en_scraping"])
            self.assertEqual(guardado["total_tiendas"], 1)
            self.assertEqual(guardado["total_registros"], 1)
            self.assertIn(
                "https://tienda-vtex.example/producto/a",
                guardado["tiendas_agrupadas"][0]["urls_muestra"][0]["url"],
            )

    def test_validator_uses_ast_and_requires_executable_queue_calls(self):
        good = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    cola = deque()
    cola.appendleft('/producto/1')
    cola.append('/categoria?page=2')
"""
        bad = """
def extraer_producto(url, html):
    return None
# deque.appendleft and append are mentioned only in this comment.
def recorrer():
    cola = []
    cola.append('/categoria?page=2')
"""
        split_queues = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    fichas = deque()
    enlaces = deque()
    fichas.appendleft('/producto/1')
    enlaces.append('/categoria?page=2')
"""
        attribute_only = """
from collections import deque
def extraer_producto(url, html):
    return None
def recorrer():
    cola = deque()
    alta_prioridad = cola.appendleft
    paginacion = cola.append
"""
        with tempfile.TemporaryDirectory() as tmp:
            good_path = os.path.join(tmp, "good.py")
            bad_path = os.path.join(tmp, "bad.py")
            split_path = os.path.join(tmp, "split.py")
            attribute_path = os.path.join(tmp, "attribute_only.py")
            with open(good_path, "w", encoding="utf-8") as f:
                f.write(good)
            with open(bad_path, "w", encoding="utf-8") as f:
                f.write(bad)
            with open(split_path, "w", encoding="utf-8") as f:
                f.write(split_queues)
            with open(attribute_path, "w", encoding="utf-8") as f:
                f.write(attribute_only)
            self.assertTrue(verificar_soporte_paginacion(good_path)[0])
            for path in (bad_path, split_path, attribute_path):
                ok, message = verificar_soporte_paginacion(path)
                self.assertFalse(ok)
                self.assertIn("NO_PRIORITY_QUEUE", message)

    def test_gs1_validation(self):
        self.assertEqual(validar_ean_gs1("4006381333931"), "4006381333931")
        self.assertIsNone(validar_ean_gs1("4006381333932"))

    def test_validator_never_falls_back_to_another_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            other_db = os.path.join(tmp, "other.db")
            missing_db = os.path.join(tmp, "expected.db")
            conn = sqlite3.connect(other_db)
            conn.execute(
                "CREATE TABLE productos (ean TEXT, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, precio REAL, url TEXT)"
            )
            conn.commit()
            conn.close()
            count, rows, diag = auditar_db_prueba(missing_db, 0)
            self.assertEqual(count, 0)
            self.assertEqual(rows, [])
            self.assertIn("No se creó el SQLite de prueba", diag)


    def test_prevention_is_persisted_in_error_memory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "memoria_patrones.json")
            with patch.object(memoria_evolutiva, "MEMORIA_PATRONES_FILE", path):
                with patch.object(memoria_evolutiva, "cargar_estado_cloud", return_value=None):
                    with patch.object(memoria_evolutiva, "guardar_estado_cloud"):
                        key = registrar_error_recurrente(
                            "Shopify", "tienda.example",
                            "No separa cola entre fichas (appendleft) y paginación (append)",
                            prevencion="Revisar estructura de deque en crawler.",
                        )
            self.assertEqual(key, "PRIORITY_QUEUE")
            with open(path, "r", encoding="utf-8") as f:
                memory = json.load(f)
            item = memory["errores_recurrentes"][0]
            self.assertIn("appendleft()", item["prevencion"])
            self.assertIn("append()", item["prevencion"])
            self.assertEqual(item["dominios"], ["tienda.example"])

    def test_sensor_weights_adapt_after_brand_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sensores.json")
            with patch.object(radiografia, "SENSORES_RADIOGRAFIA_FILE", path):
                with patch.object(radiografia, "_leer_o_hidratar_json", return_value=copy.deepcopy(radiografia.DEFAULT_SENSORES)):
                    with patch.object(radiografia, "guardar_estado_cloud"):
                        before = copy.deepcopy(radiografia.DEFAULT_SENSORES)
                        radiografia.registrar_fallo_sensor("Shopify", "MISSING_BRAND", "marca vacía")
            with open(path, "r", encoding="utf-8") as f:
                updated = json.load(f)
            self.assertGreater(updated["keywords_nodos"]["brand"], before["keywords_nodos"]["brand"])
            self.assertGreater(
                updated["presupuesto_caracteres"]["max_nodos_clave"],
                before["presupuesto_caracteres"]["max_nodos_clave"],
            )

    def test_sitemap_prompt_supports_namespaced_xml(self):
        self.assertIn("xml.etree.ElementTree", REGLAS_SCRAPER_PROMPT)
        self.assertIn("prefijos XML opcionales", REGLAS_SCRAPER_PROMPT)
        self.assertIn("tag.rsplit('}', 1)[-1]", REGLAS_SCRAPER_PROMPT)
        bloque_sitemap = REGLAS_SCRAPER_PROMPT.split("4. SITEMAPS Y PAGINACIÓN:", 1)[1].split("5. VELOCIDAD AIMD:", 1)[0]
        self.assertIn("nunca procesar sitemaps con", bloque_sitemap)


if __name__ == "__main__":
    unittest.main()
