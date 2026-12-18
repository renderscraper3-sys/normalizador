import unittest

from core.generation_resilience import (
    construir_feedback_generacion,
    es_error_gemini_transitorio,
)
from generador.validador import verificar_codigo_soporte_paginacion


class GenerationResilienceTests(unittest.TestCase):
    def test_gemini_cooldown_and_rate_limits_are_transient(self):
        for error in (
            "GEMINI_COOLDOWN_ACTIVO: all key/model pairs paused",
            "RESOURCE_EXHAUSTED: quota exceeded",
            "HTTP 429 Too Many Requests",
            "DEADLINE_EXCEEDED",
            "HTTP 503 Service Unavailable",
        ):
            with self.subTest(error=error):
                self.assertTrue(es_error_gemini_transitorio(error))

    def test_semantic_rejection_and_queue_validation_are_not_transient(self):
        self.assertFalse(es_error_gemini_transitorio("GEMINI_QA_RECHAZÓ_MUESTRA"))
        self.assertFalse(es_error_gemini_transitorio("NO_PRIORITY_QUEUE"))
        self.assertFalse(es_error_gemini_transitorio("PRODUCT_QUALITY_REJECTED"))

    def test_priority_queue_feedback_contains_executable_pattern(self):
        feedback = construir_feedback_generacion(
            "NO_PRIORITY_QUEUE: missing appendleft/append",
            "[PROGRESO] Visitadas: 10",
        )
        self.assertIn("cola_urls.appendleft(url_muestra)", feedback)
        self.assertIn("cola_urls.append(url_descubierta)", feedback)
        self.assertIn("popleft()", feedback)
        self.assertIn("LOGS:", feedback)

    def test_validator_accepts_aliases_of_same_deque(self):
        source = '''
from collections import deque

def extraer_producto(url, html):
    return None

cola = deque()
alias_cola = cola
cola.appendleft("https://shop.example/product/sample")
alias_cola.append("https://shop.example/products?page=2")
page = 1
'''
        ok, reason = verificar_codigo_soporte_paginacion(source)
        self.assertTrue(ok, reason)

    def test_validator_still_rejects_single_seed_without_discovery_queue(self):
        source = '''
import collections

def extraer_producto(url, html):
    return None

cola = collections.deque(["https://shop.example/product/sample"])
page = 1
'''
        ok, reason = verificar_codigo_soporte_paginacion(source)
        self.assertFalse(ok)
        self.assertIn("NO_PRIORITY_QUEUE", reason)


if __name__ == "__main__":
    unittest.main()
