import unittest

from core.pipeline_continuation import continuacion_elegible


class ContinuationGateTests(unittest.TestCase):
    def test_dispatch_requires_pending_work_and_continue_flag(self):
        self.assertFalse(continuacion_elegible({"continuar": False, "pendientes": 10}, ahora=100))
        self.assertFalse(continuacion_elegible({"continuar": True, "pendientes": 0}, ahora=100))
        self.assertTrue(continuacion_elegible({"continuar": True, "pendientes": 1}, ahora=100))

    def test_future_retry_epoch_blocks_dispatch(self):
        estado = {"continuar": True, "pendientes": 10, "retry_after_epoch": 200}
        self.assertFalse(continuacion_elegible(estado, ahora=199))
        self.assertTrue(continuacion_elegible(estado, ahora=200))
        self.assertTrue(continuacion_elegible(estado, ahora=201))

    def test_legacy_positive_retry_seconds_blocks_conservatively(self):
        self.assertFalse(continuacion_elegible({
            "continuar": True, "pendientes": 10, "retry_after_seconds": 900
        }, ahora=100))
        self.assertTrue(continuacion_elegible({
            "continuar": True, "pendientes": 10, "retry_after_seconds": 0
        }, ahora=100))

    def test_invalid_manifest_is_rejected(self):
        self.assertFalse(continuacion_elegible(None, ahora=100))
        self.assertFalse(continuacion_elegible({"continuar": True, "pendientes": "bad"}, ahora=100))
        self.assertFalse(continuacion_elegible({"continuar": True, "pendientes": 2, "retry_after_epoch": "bad"}, ahora=100))


if __name__ == "__main__":
    unittest.main()
