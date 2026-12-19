import importlib
import os
import unittest
from unittest.mock import patch

from core import tiempo_cloud


class CloudDeadlineTests(unittest.TestCase):
    def test_deadline_epoch_survives_supervisor_module_reload(self):
        original_epoch = tiempo_cloud._INICIO_PIPELINE_EPOCH
        try:
            with patch.dict(os.environ, {"PIPELINE_START_EPOCH": "1000"}):
                with patch("core.tiempo_cloud.time.time", return_value=1600):
                    importlib.reload(tiempo_cloud)
                    self.assertEqual(tiempo_cloud.segundos_transcurridos(), 600)

                # Simula os.execv: mismo entorno, mismo epoch, pero proceso reimportado.
                with patch("core.tiempo_cloud.time.time", return_value=2200):
                    importlib.reload(tiempo_cloud)
                    self.assertEqual(tiempo_cloud.segundos_transcurridos(), 1200)
                    self.assertEqual(os.environ["PIPELINE_START_EPOCH"], "1000")
        finally:
            tiempo_cloud._INICIO_PIPELINE_EPOCH = original_epoch


    def test_close_watchdog_is_longer_than_configured_close_margin(self):
        with patch("core.tiempo_cloud.MARGEN_CIERRE_SEG", 120):
            self.assertEqual(tiempo_cloud.timeout_fusible_cierre_seg(), 300)

        with patch("core.tiempo_cloud.MARGEN_CIERRE_SEG", 240):
            self.assertEqual(tiempo_cloud.timeout_fusible_cierre_seg(), 420)

    def test_close_watchdog_has_a_five_minute_minimum(self):
        with patch("core.tiempo_cloud.MARGEN_CIERRE_SEG", 0):
            self.assertEqual(tiempo_cloud.timeout_fusible_cierre_seg(), 300)


    def test_twenty_minute_run_starts_shutdown_with_six_minutes_remaining(self):
        with patch("core.tiempo_cloud.MAX_RUNTIME_MIN", 20):
            with patch("core.tiempo_cloud.MARGEN_CIERRE_SEG", 360):
                with patch.object(tiempo_cloud, "_INICIO_PIPELINE_EPOCH", 1000):
                    with patch("core.tiempo_cloud.time.time", return_value=1000 + 14 * 60):
                        self.assertTrue(tiempo_cloud.debe_iniciar_cierre_limpio())
                        self.assertEqual(tiempo_cloud.segundos_restantes(), 360)


if __name__ == "__main__":
    unittest.main()
