import unittest

from supervisor.reparador import smoke_test_aprobado


class RepairSmokeGateTests(unittest.TestCase):
    def test_only_evaluated_positive_product_result_is_accepted(self):
        self.assertTrue(smoke_test_aprobado({
            "evaluado": True, "ok": True, "productos_validos": 1
        }))

    def test_zero_products_is_never_verified(self):
        self.assertFalse(smoke_test_aprobado({
            "evaluado": True, "ok": False, "productos_validos": 0
        }))

    def test_non_evaluable_smoke_test_is_never_verified(self):
        self.assertFalse(smoke_test_aprobado({
            "evaluado": False, "ok": None, "productos_validos": 0
        }))

    def test_missing_or_malformed_result_is_rejected(self):
        self.assertFalse(smoke_test_aprobado({}))
        self.assertFalse(smoke_test_aprobado(None))
        self.assertFalse(smoke_test_aprobado({
            "evaluado": True, "ok": True, "productos_validos": 0
        }))


if __name__ == "__main__":
    unittest.main()
