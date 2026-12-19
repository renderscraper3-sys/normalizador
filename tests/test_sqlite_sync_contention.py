import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core import supabase_sync


class SqliteSyncContentionTests(unittest.TestCase):
    def test_upsert_confirmation_accepts_only_returned_rows(self):
        respuesta = SimpleNamespace(data=[{"ean": "4006381333931"}, {"ean": "4006381333948"}])
        self.assertEqual(
            supabase_sync._contar_filas_upsert_confirmadas(respuesta, 2, "productos"),
            2,
        )

    def test_upsert_confirmation_rejects_silent_zero_row_write(self):
        respuesta = SimpleNamespace(data=[])
        with self.assertRaisesRegex(RuntimeError, "UPSERT_NO_CONFIRMADO"):
            supabase_sync._contar_filas_upsert_confirmadas(respuesta, 2, "productos")
    def setUp(self):
        self._old_health = {
            key: (list(value) if isinstance(value, list) else value)
            for key, value in supabase_sync._ESTADO_INTEGRACION_SUPABASE.items()
        }

    def tearDown(self):
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.clear()
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update(self._old_health)

    def test_sync_connection_uses_explicit_busy_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sync.db")
            conn = supabase_sync._conectar_sqlite_sync(path)
            try:
                timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(timeout, 30000)
            finally:
                conn.close()

    def test_same_database_path_reuses_one_process_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "datos_store.db")
            equivalent = os.path.join(tmp, ".", "datos_store.db")
            self.assertIs(
                supabase_sync._obtener_lock_sync_db(path),
                supabase_sync._obtener_lock_sync_db(equivalent),
            )

    def test_live_scraper_database_is_synced_incrementally_without_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_slug = "store_active_com_ar"
            completed_slug = "store_done_com_ar"
            open(os.path.join(tmp, f"datos_{active_slug}.db"), "wb").close()
            open(os.path.join(tmp, f"datos_{completed_slug}.db"), "wb").close()

            with (
                patch.object(supabase_sync, "OUT_DIR", tmp),
                patch(
                    "core.procesos.construir_mapa_slug_a_dominio",
                    return_value={
                        active_slug: "store-active.com.ar",
                        completed_slug: "store-done.com.ar",
                    },
                ),
                patch(
                    "core.procesos.obtener_scrapers_activos",
                    return_value={"store-active.com.ar": 12345},
                ),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase") as sync_db,
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes"),
            ):
                supabase_sync.sincronizar_todas_las_dbs(permitir_rotacion=True, max_lotes_por_sync=20)

            # The live scraper owns its SQLite file. Only the completed DB is synced.
            self.assertEqual(sync_db.call_count, 1)
            llamadas = {
                os.path.basename(call.args[0]): call.kwargs
                for call in sync_db.call_args_list
            }
            self.assertNotIn(f"datos_{active_slug}.db", llamadas)
            self.assertTrue(llamadas[f"datos_{completed_slug}.db"]["permitir_rotacion"])
            self.assertEqual(llamadas[f"datos_{completed_slug}.db"]["max_lotes_por_sync"], 20)


    def test_sync_fails_closed_when_active_process_state_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "datos_store_active_com_ar.db")
            sqlite3.connect(db_path).close()
            with (
                patch.object(supabase_sync, "OUT_DIR", tmp),
                patch(
                    "core.procesos.construir_mapa_slug_a_dominio",
                    side_effect=RuntimeError("registry unavailable"),
                ),
                patch(
                    "core.procesos.obtener_scrapers_activos",
                    side_effect=RuntimeError("registry unavailable"),
                ),
                patch.object(supabase_sync, "sincronizar_db_sqlite_a_supabase") as sync_db,
                patch.object(supabase_sync, "exportar_observaciones_mercado_pendientes"),
            ):
                total = supabase_sync.sincronizar_todas_las_dbs()

            self.assertEqual(total, 0)
            sync_db.assert_not_called()

    def test_sqlite_lock_error_is_not_misreported_as_remote_supabase_failure(self):
        supabase_sync._ESTADO_INTEGRACION_SUPABASE.update({
            "error_configuracion": False,
            "error_observaciones": False,
            "error_productos": False,
            "error_estado": False,
            "error_respaldo": False,
            "error_sqlite": False,
            "errores": [],
        })
        supabase_sync._registrar_error_integracion_supabase(
            "error_sqlite", sqlite3.OperationalError("database is locked")
        )
        health = supabase_sync.obtener_estado_integracion_supabase()

        self.assertTrue(health["saludable"])
        self.assertFalse(health["sqlite_saludable"])
        self.assertTrue(health["error_sqlite"])


if __name__ == "__main__":
    unittest.main()
