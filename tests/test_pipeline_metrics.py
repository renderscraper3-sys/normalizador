import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import metricas_corrida, memoria_evolutiva
from supervisor.reparador import _validar_seguridad


class PipelineMetricsTests(unittest.TestCase):
    def test_metrics_are_persisted_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                metricas_corrida.incrementar_metricas_corrida(
                    "gemini",
                    {"llamadas": 2, "cache_hits": 1, "tokens_in": 120, "tokens_out": 40},
                )
                metricas_corrida.incrementar_metricas_corrida(
                    "supabase",
                    {"filas_subidas": 7, "filas_repetidas": 3, "lotes_enviados": 2},
                )
                metricas = metricas_corrida.obtener_metricas_corrida()
            self.assertEqual(metricas["gemini"]["llamadas"], 2)
            self.assertEqual(metricas["gemini"]["tokens_in"], 120)
            self.assertEqual(metricas["supabase"]["filas_subidas"], 7)
            self.assertEqual(metricas["supabase"]["filas_repetidas"], 3)

    def test_repair_reservation_blocks_same_patch_and_caps_per_store(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "metrics.json")
            with patch.object(metricas_corrida, "METRICS_FILE", path):
                self.assertTrue(metricas_corrida.reservar_reparacion_guardian("store.example", "same"))
                self.assertFalse(metricas_corrida.reservar_reparacion_guardian("store.example", "same"))
                self.assertTrue(metricas_corrida.reservar_reparacion_guardian("store.example", "new"))
                self.assertFalse(metricas_corrida.reservar_reparacion_guardian("store.example", "third"))

    def test_legacy_completed_list_is_migrated_to_validated_scrapers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "progreso.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(
                    {"completados": ["old-store.example"], "cola_ejecucion": ["queued.example"]},
                    f,
                )
            with (
                patch.object(memoria_evolutiva, "PROGRESO_FILE", path),
                patch.object(memoria_evolutiva, "sincronizar_aprendizaje_desde_cloud"),
                patch.object(memoria_evolutiva, "guardar_estado_cloud"),
            ):
                progreso = memoria_evolutiva.cargar_progreso()
            self.assertEqual(progreso["scrapers_validados"], ["old-store.example"])
            self.assertEqual(progreso["completados"], [])
            self.assertEqual(progreso["cola_ejecucion"], ["queued.example"])

    def test_ai_cannot_patch_core_files(self):
        ok, message = _validar_seguridad("generador/validador.py", "x" * 200)
        self.assertFalse(ok)
        self.assertIn("AUTO_PATCH_BLOCKED", message)


if __name__ == "__main__":
    unittest.main()
