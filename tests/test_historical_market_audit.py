import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from ops.auditoria_historica_mercados import auditar_bases_locales, auditar_supabase, _bucket


class HistoricalMarketAuditTests(unittest.TestCase):
    def _crear_db(self, path, filas, sidecar=False):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE productos (ean TEXT, url TEXT)")
        conn.executemany("INSERT INTO productos VALUES (?, ?)", filas)
        if sidecar:
            conn.execute("""
                CREATE TABLE observaciones_mercado_pendientes (
                    ean TEXT, mercado TEXT, dominio_origen TEXT,
                    payload_json TEXT, estado TEXT, actualizado_en TEXT
                )
            """)
            conn.execute(
                "INSERT INTO observaciones_mercado_pendientes VALUES (?, ?, ?, ?, ?, ?)",
                ("7790000000001", "CL", "tienda.cl", "{}", "PENDIENTE", "2026-12-15T00:00:00Z"),
            )
        conn.commit()
        conn.close()

    def test_market_bucket_keeps_unknown_separate_from_international(self):
        self.assertEqual(_bucket({"mercado": "AR"}), "AR")
        self.assertEqual(_bucket({"mercado": "CL"}), "INTERNATIONAL")
        self.assertEqual(_bucket({"mercado": "UNKNOWN"}), "UNKNOWN")

    def test_reads_local_databases_without_changing_their_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            ar_db = os.path.join(tmp, "datos_tienda_com_ar.db")
            cl_db = os.path.join(tmp, "datos_tienda_cl.db")
            unknown_db = os.path.join(tmp, "datos_tienda_global_com.db")

            self._crear_db(ar_db, [
                ("7790000000001", "https://tienda.com.ar/p/1"),
                ("7790000000002", "https://tienda.com.ar/p/2"),
            ], sidecar=True)
            self._crear_db(cl_db, [
                ("7790000000001", "https://tienda.cl/p/1"),
            ])
            self._crear_db(unknown_db, [
                ("7790000000003", "https://tienda-global.com/p/3"),
            ])

            paths = [ar_db, cl_db, unknown_db]
            esquemas_antes = {}
            for path in paths:
                conn = sqlite3.connect(path)
                esquemas_antes[path] = conn.execute(
                    "PRAGMA table_info(productos)"
                ).fetchall()
                conn.close()

            slug_map = {
                "tienda_com_ar": "tienda.com.ar",
                "tienda_cl": "tienda.cl",
                "tienda_global_com": "tienda-global.com",
            }
            reporte = auditar_bases_locales(paths, slug_map, {"schema_version": 1, "dominios": {}})

            self.assertEqual(
                reporte["filas_producto_por_mercado"],
                {"AR": 2, "INTERNATIONAL": 1, "UNKNOWN": 1},
            )
            self.assertEqual(reporte["eans_unicos_por_mercado"]["AR"], 2)
            self.assertEqual(reporte["eans_unicos_por_mercado"]["INTERNATIONAL"], 1)
            self.assertEqual(reporte["eans_observados_en_mas_de_un_mercado"], 1)
            self.assertEqual(
                reporte["observaciones_sidecar_por_mercado_y_estado"],
                [{"mercado": "CL", "estado": "PENDIENTE", "cantidad": 1}],
            )
            self.assertEqual(reporte["errores"], [])

            for path in paths:
                conn = sqlite3.connect(path)
                esquema_despues = conn.execute("PRAGMA table_info(productos)").fetchall()
                tablas = {
                    row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                conn.close()
                self.assertEqual(esquemas_antes[path], esquema_despues)
                self.assertIn("productos", tablas)



class FakeAuditQuery:
    def __init__(self, table_name, rows):
        self.table_name = table_name
        self.rows = rows

    def select(self, *args, **kwargs):
        return self

    def order(self, *args, **kwargs):
        return self

    def range(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def execute(self):
        if self.table_name == "productos":
            return SimpleNamespace(data=self.rows, count=len(self.rows))
        return SimpleNamespace(data=[], count=0)


class FakeAuditSupabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, table_name):
        return FakeAuditQuery(table_name, self.rows)


class SupabaseCandidateBreakdownTests(unittest.TestCase):
    def test_candidate_eans_are_counted_by_unknown_store_without_exposing_eans(self):
        rows = [
            {"ean": "EAN-1", "tienda": "unknown-shop.com", "url": "https://unknown-shop.com/p/1"},
            {"ean": "EAN-1", "tienda": "unknown-shop.com", "url": "https://unknown-shop.com/p/2"},
            {"ean": "EAN-2", "tienda": "unknown-shop.com", "url": "https://unknown-shop.com/p/3"},
            {"ean": "EAN-1", "tienda": "local-shop.com.ar", "url": "https://local-shop.com.ar/p/4"},
        ]
        reporte = auditar_supabase(
            FakeAuditSupabase(rows),
            mapa_slugs={},
            mapa_mercados={"schema_version": 1, "dominios": {}},
            eans_locales_ar={"EAN-1"},
            page_size=20,
        )

        self.assertEqual(reporte["filas_no_ar_con_contraparte_local_ar"]["UNKNOWN"], 2)
        self.assertEqual(reporte["eans_no_ar_con_contraparte_local_ar"]["UNKNOWN"], 1)
        por_dominio = {
            item["dominio"]: item for item in reporte["dominios_con_registros"]
        }
        self.assertEqual(
            por_dominio["unknown-shop.com"]["filas_no_ar_con_contraparte_local_ar"], 2
        )
        self.assertEqual(
            por_dominio["unknown-shop.com"]["eans_no_ar_con_contraparte_local_ar"], 1
        )
        self.assertEqual(
            por_dominio["local-shop.com.ar"]["eans_no_ar_con_contraparte_local_ar"], 0
        )
        self.assertNotIn("EAN-1", str(reporte))
        self.assertNotIn("EAN-2", str(reporte))


if __name__ == "__main__":
    unittest.main()
