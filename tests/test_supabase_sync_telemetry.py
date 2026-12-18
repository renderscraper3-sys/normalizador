import os
import sqlite3
import tempfile
import unittest

from core import supabase_sync
from core.metricas_corrida import _metricas_vacias


class SupabaseSyncTelemetryTests(unittest.TestCase):
    def test_read_only_pending_counter_counts_unsynced_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_store.db")
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE productos (ean TEXT, nombre TEXT, marca TEXT, "
                "cat1 TEXT, cat2 TEXT, precio REAL, url TEXT, scraped_at TEXT, "
                "sincronizado_supabase INTEGER DEFAULT 0)"
            )
            conn.executemany(
                "INSERT INTO productos (ean, sincronizado_supabase) VALUES (?, ?)",
                [("1", 0), ("2", 1), ("3", 0)],
            )
            conn.commit()
            conn.close()
            self.assertEqual(supabase_sync._contar_pendientes_locales(db), 2)

    def test_read_only_pending_counter_treats_legacy_rows_as_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "datos_legacy.db")
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE productos (ean TEXT PRIMARY KEY)")
            conn.executemany(
                "INSERT INTO productos (ean) VALUES (?)",
                [("1",), ("2",)],
            )
            conn.commit()
            conn.close()
            self.assertEqual(supabase_sync._contar_pendientes_locales(db), 2)

    def test_metrics_schema_separates_inserts_updates_and_deferred_rows(self):
        supabase = _metricas_vacias()["supabase"]
        for key in (
            "filas_subidas",
            "filas_actualizadas",
            "filas_repetidas",
            "filas_existentes_otros",
            "filas_marcadas_sincronizadas",
            "filas_rechazadas_calidad",
            "filas_mercado_desconocido",
            "filas_fuera_ar",
            "lotes_enviados",
        ):
            self.assertIn(key, supabase)


if __name__ == "__main__":
    unittest.main()
