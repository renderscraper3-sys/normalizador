import unittest
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
