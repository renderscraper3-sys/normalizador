import unittest
from unittest.mock import call, patch

import generar_scrapers_no_vtex as worker


class WorkerShutdownTests(unittest.TestCase):
    def setUp(self):
        worker._EVENTO_CIERRE_SOLICITADO.clear()

    def tearDown(self):
        worker._EVENTO_CIERRE_SOLICITADO.clear()

    def test_sigterm_only_sets_cooperative_shutdown_event(self):
        worker._solicitar_cierre(15, None)
        self.assertTrue(worker._EVENTO_CIERRE_SOLICITADO.is_set())

    def test_shutdown_check_observes_signal_without_waiting_for_deadline(self):
        worker._EVENTO_CIERRE_SOLICITADO.set()
        with patch.object(worker, "debe_iniciar_cierre_limpio", return_value=False):
            self.assertTrue(worker._debe_cerrar_worker())


    def test_cooperative_shutdown_persists_in_safe_order(self):
        orden = []
        with patch.object(worker, "guardar_progreso", side_effect=lambda *a, **k: orden.append("progreso")), \
             patch.object(worker, "_registrar_pendientes_generacion", side_effect=lambda *a, **k: orden.append("manifiesto")), \
             patch.object(worker, "guardar_reporte", side_effect=lambda *a, **k: orden.append("reporte")), \
             patch.object(worker, "respaldar_scrapers_generados_cloud", side_effect=lambda: orden.append("scrapers")), \
             patch.object(worker, "respaldar_todos_los_estados_cloud", side_effect=lambda: orden.append("estados")):
            worker._persistir_cierre_worker({}, [], 4, "test")

        self.assertEqual(
            orden,
            ["progreso", "manifiesto", "reporte", "scrapers", "estados"],
        )


if __name__ == "__main__":
    unittest.main()
