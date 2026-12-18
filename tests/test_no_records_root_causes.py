import os
import sqlite3
import tempfile
import unittest

from core.memoria_evolutiva import clasificar_error_scraping
from generador.validador import (
    MAX_PRODUCTOS_PRUEBA,
    MIN_PRODUCTOS_VALIDACION,
    diagnosticar_extraccion_vacia,
    fusionar_db_prueba_en_final,
    limpiar_historial_visitas_db_prueba,
)
from supervisor.reparador import depurar_db_al_rescatar


class NoRecordsRootCauseTests(unittest.TestCase):
    def test_validation_crawls_extra_rows_to_collect_enough_valid_products(self):
        self.assertEqual(MIN_PRODUCTOS_VALIDACION, 10)
        self.assertGreaterEqual(MAX_PRODUCTOS_PRUEBA, MIN_PRODUCTOS_VALIDACION * 2)

    def test_extractor_failures_have_specific_error_categories(self):
        self.assertEqual(
            clasificar_error_scraping("EXTRACTOR_NO_MATCH: EAN esperado presente"),
            "EXTRACTOR_NO_MATCH",
        )
        self.assertEqual(
            clasificar_error_scraping("ean_esperado_en_html=NO"),
            "SAMPLE_EAN_MISSING",
        )

    def _crear_db(self, ruta, filas, visitadas=()):
        conn = sqlite3.connect(ruta)
        conn.execute(
            "CREATE TABLE productos ("
            "ean TEXT PRIMARY KEY, nombre TEXT, marca TEXT, cat1 TEXT, cat2 TEXT, "
            "precio REAL, url TEXT, scraped_at TEXT, sincronizado_supabase INTEGER DEFAULT 0)"
        )
        conn.execute("CREATE TABLE urls_visitadas (url TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT INTO productos (ean,nombre,marca,cat1,cat2,precio,url,scraped_at,sincronizado_supabase) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            filas,
        )
        conn.executemany("INSERT INTO urls_visitadas (url) VALUES (?)", [(u,) for u in visitadas])
        conn.commit()
        conn.close()

    def test_validated_sample_db_is_merged_not_discarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            final_db = os.path.join(tmp, "datos_store.db")
            test_db = os.path.join(tmp, "test_store.db")
            self._crear_db(
                final_db,
                [("11111111", "Producto anterior", "Marca", "Almacen", "Almacen", 100, "https://s/a", "2026-01-01", 1)],
                ["https://s/a"],
            )
            self._crear_db(
                test_db,
                [
                    ("11111111", "Producto actualizado", "Marca", "Almacen", "Almacen", 120, "https://s/a", "2026-01-02", 1),
                    ("22222222", "Producto nuevo", "Marca", "Almacen", "Almacen", 90, "https://s/b", "2026-01-02", 1),
                ],
                ["https://s/a", "https://s/b"],
            )

            merge = fusionar_db_prueba_en_final(test_db, final_db)

            conn = sqlite3.connect(final_db)
            rows = conn.execute(
                "SELECT ean,nombre,precio,sincronizado_supabase FROM productos ORDER BY ean"
            ).fetchall()
            visits = {r[0] for r in conn.execute("SELECT url FROM urls_visitadas")}
            conn.close()

            self.assertEqual(merge["insertados"], 1)
            self.assertEqual(merge["actualizados"], 1)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0], ("11111111", "Producto actualizado", 120.0, 0))
            # The partial validation run must not contaminate the production crawl frontier.
            self.assertEqual(visits, {"https://s/a"})
            self.assertTrue(os.path.exists(test_db))

    def test_fresh_validation_db_keeps_products_but_resets_partial_visit_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            test_db = os.path.join(tmp, "test_store.db")
            self._crear_db(
                test_db,
                [("11111111", "Producto de muestra", "Marca", "Almacen", "Almacen", 100, "https://s/a", "2026-01-01", 0)],
                ["https://s/a", "https://s/categoria"],
            )
            removed = limpiar_historial_visitas_db_prueba(test_db)
            conn = sqlite3.connect(test_db)
            products = conn.execute("SELECT COUNT(*) FROM productos").fetchone()[0]
            visits = conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0]
            conn.close()

            self.assertEqual(removed, 2)
            self.assertEqual(products, 1)
            self.assertEqual(visits, 0)

    def test_rescue_keeps_visited_urls_that_did_not_yield_a_product(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            self._crear_db(
                db,
                [("11111111", "Producto", "Marca", "Almacen", "Almacen", 100, "https://s/a", "2026-01-01", 0)],
                ["https://s/a", "https://s/categoria-sin-productos"],
            )
            depurar_db_al_rescatar(db, limpiar_visitadas_si_cero=True)
            conn = sqlite3.connect(db)
            visits = {r[0] for r in conn.execute("SELECT url FROM urls_visitadas")}
            conn.close()
            self.assertEqual(
                visits,
                {"https://s/a", "https://s/categoria-sin-productos"},
            )

    def test_zero_rows_can_reset_visited_history_only_when_explicitly_requested(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            self._crear_db(db, [], ["https://s/a", "https://s/b"])
            depurar_db_al_rescatar(db, limpiar_visitadas_si_cero=False)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0], 2)
            conn.close()
            depurar_db_al_rescatar(db, limpiar_visitadas_si_cero=True)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM urls_visitadas").fetchone()[0], 0)
            conn.close()

    def test_empty_extractor_diagnostic_reports_reference_ean_and_product_evidence(self):
        html = (
            '<html><head><title>Producto X</title>'
            '<script type="application/ld+json">{"@type":"Product","gtin13":"4006381333931"}</script>'
            '</head><body><h1>Producto X</h1></body></html>'
        )
        message = diagnosticar_extraccion_vacia(
            "https://store.example/p/producto-x",
            html,
            "4006381333931",
            {"http_status": 200, "content_type": "text/html"},
        )
        self.assertIn("ean_esperado_en_html=SI", message)
        self.assertIn("product_jsonld=1", message)
        self.assertIn("EXTRACTOR_NO_MATCH", message)


if __name__ == "__main__":
    unittest.main()
