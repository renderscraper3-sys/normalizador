import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from core.scraper_telemetria import reiniciar_historial_urls_para_corrida
from generador.sintetizador import parsear_respuesta_delimitada


class RevisitHistoryTests(unittest.TestCase):
    def test_preserves_visited_urls_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "store.db")
            conn = sqlite3.connect(path)
            conn.execute("create table urls_visitadas (url text primary key)")
            conn.executemany("insert into urls_visitadas(url) values (?)", [("https://shop.test/a",), ("https://shop.test/b",)])
            conn.commit()
            conn.close()

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SCRAPER_REVISITAR_URLS", None)
                self.assertEqual(reiniciar_historial_urls_para_corrida(path), 0)

            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("select count(*) from urls_visitadas").fetchone()[0], 2)
            conn.close()

    def test_full_refresh_requires_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "store.db")
            conn = sqlite3.connect(path)
            conn.execute("create table urls_visitadas (url text primary key)")
            conn.executemany("insert into urls_visitadas(url) values (?)", [("https://shop.test/a",), ("https://shop.test/b",)])
            conn.commit()
            conn.close()

            with patch.dict(os.environ, {"SCRAPER_REVISITAR_URLS": "1"}):
                self.assertEqual(reiniciar_historial_urls_para_corrida(path), 2)

            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("select count(*) from urls_visitadas").fetchone()[0], 0)
            conn.close()

    def test_rejects_undefined_andstr_annotation_from_gemini(self):
        response = """===ESTRATEGIA===
test
===ANALISIS===
test
===CODIGO===
def descubrir_sitemaps(session, base_url: andstr = "https://shop.test"):
    return []
"""
        with self.assertRaisesRegex(ValueError, "andstr"):
            parsear_respuesta_delimitada(response)


if __name__ == "__main__":
    unittest.main()
