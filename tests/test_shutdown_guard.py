import unittest
from unittest.mock import patch

import core.procesos as procesos
from core import supabase_sync


class ShutdownGuardTests(unittest.TestCase):
    def setUp(self):
        procesos._CIERRE_EN_CURSO.clear()

    def tearDown(self):
        procesos._CIERRE_EN_CURSO.clear()

    def test_lanzar_scraper_is_blocked_during_shutdown(self):
        procesos.activar_modo_cierre()
        with patch.object(procesos, "obtener_scrapers_activos") as activos:
            self.assertFalse(procesos.lanzar_scraper_dominio("tienda.example"))
            activos.assert_not_called()

    def test_queue_manager_does_not_start_pending_scrapers_during_shutdown(self):
        procesos.activar_modo_cierre()
        with patch.object(procesos, "obtener_scrapers_activos", return_value={"activo.example": 123}) as activos:
            resultado = procesos.gestionar_cola_slots()
        self.assertEqual(resultado, {"activo.example": 123})
        activos.assert_called_once_with()

    def test_repeated_store_rotation_is_skipped_during_shutdown(self):
        procesos.activar_modo_cierre()
        # No debe consultar/alterar progreso, detener procesos ni liberar slots.
        with patch.object(procesos, "construir_mapa_slug_a_dominio") as mapa, \
             patch.object(procesos, "detener_scraper_dominio") as detener, \
             patch.object(procesos, "gestionar_cola_slots") as gestionar:
            supabase_sync._rotar_tienda_repetida("tienda_example", 300)
        mapa.assert_not_called()
        detener.assert_not_called()
        gestionar.assert_not_called()


if __name__ == "__main__":
    unittest.main()
