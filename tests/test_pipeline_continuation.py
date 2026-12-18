import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.pipeline_continuation import escribir_estado_continuacion, reencolar_activos_al_final


class PipelineContinuationTests(unittest.TestCase):
    def test_pending_queue_enables_next_workflow(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "12345", "GITHUB_RUN_NUMBER": "7"}):
                estado = escribir_estado_continuacion(
                    pendientes=204,
                    motivo="Fin de ventana cloud",
                    ruta=str(path),
                )

            guardado = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(estado["continuar"])
            self.assertTrue(guardado["continuar"])
            self.assertEqual(guardado["pendientes"], 204)
            self.assertEqual(guardado["run_id"], "12345")
            self.assertEqual(guardado["run_number"], "7")
            self.assertEqual(guardado["motivo"], "Fin de ventana cloud")
            self.assertTrue(guardado["generado_en_utc"])

    def test_empty_queue_does_not_enable_next_workflow(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=0,
                motivo="Cola finalizada",
                ruta=str(path),
            )

            guardado = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(estado["continuar"])
            self.assertFalse(guardado["continuar"])
            self.assertEqual(guardado["pendientes"], 0)


    def test_generation_backlog_is_counted_with_scraping_queue(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=3,
                pendientes_generacion=548,
                pendientes_scraping=3,
                motivo="Corte durante generación",
                ruta=str(path),
            )
            self.assertTrue(estado["continuar"])
            self.assertEqual(estado["pendientes"], 551)
            self.assertEqual(estado["pendientes_generacion"], 548)
            self.assertEqual(estado["pendientes_scraping"], 3)

    def test_supervisor_close_preserves_generation_backlog(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion=8,
                pendientes_scraping=0,
                ruta=str(path),
            )
            estado = escribir_estado_continuacion(
                pendientes=3,
                motivo="Cierre limpio",
                ruta=str(path),
            )
            self.assertEqual(estado["pendientes"], 11)
            self.assertEqual(estado["pendientes_generacion"], 8)
            self.assertEqual(estado["pendientes_scraping"], 3)


    def test_generation_pause_is_preserved_when_supervisor_adds_scraping_pending(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            paused = escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion=420,
                pendientes_scraping=0,
                continuar=False,
                retry_after_epoch=2000000000,
                motivo="Gemini cooldown",
                ruta=str(path),
            )
            self.assertFalse(paused["continuar"])
            self.assertEqual(paused["pendientes_generacion"], 420)
            self.assertGreater(paused["retry_after_epoch"], 0)

            supervisor = escribir_estado_continuacion(
                pendientes=7,
                pendientes_generacion=None,
                pendientes_scraping=7,
                motivo="Cierre limpio",
                ruta=str(path),
            )
            self.assertTrue(supervisor["continuar"])
            self.assertEqual(supervisor["pendientes_generacion"], 420)
            self.assertEqual(supervisor["pendientes_scraping"], 7)

    def test_generation_only_backlog_stays_paused_after_supervisor_close(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion=420,
                pendientes_scraping=0,
                continuar=False,
                retry_after_epoch=2000000000,
                ruta=str(path),
            )
            supervisor = escribir_estado_continuacion(
                pendientes=0,
                pendientes_generacion=None,
                pendientes_scraping=0,
                motivo="Cierre limpio",
                ruta=str(path),
            )
            self.assertFalse(supervisor["continuar"])
            self.assertEqual(supervisor["pendientes"], 420)
            self.assertEqual(supervisor["retry_after_epoch"], 2000000000)

    def test_paused_scrapers_move_behind_stores_waiting_for_a_slot(self):
        cola = [
            "tuchanguito.com.ar",
            "farmaciasocial.com.ar",
            "puntofarma.com.ar",
            "tiendaroy.com.ar",
        ]
        activos = ["tuchanguito.com.ar", "farmaciasocial.com.ar"]
        self.assertEqual(
            reencolar_activos_al_final(cola, activos),
            [
                "puntofarma.com.ar",
                "tiendaroy.com.ar",
                "tuchanguito.com.ar",
                "farmaciasocial.com.ar",
            ],
        )

    def test_rotation_deduplicates_and_preserves_pending_order(self):
        self.assertEqual(
            reencolar_activos_al_final(
                ["store-a", "store-b", "store-a", "store-c"],
                ["store-c", "store-d", "store-c"],
            ),
            ["store-a", "store-b", "store-c", "store-d"],
        )

    def test_negative_pending_count_is_clamped_to_zero(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "pipeline_continuation.json"
            estado = escribir_estado_continuacion(
                pendientes=-5,
                ruta=str(path),
            )
            self.assertFalse(estado["continuar"])
            self.assertEqual(estado["pendientes"], 0)


if __name__ == "__main__":
    unittest.main()
