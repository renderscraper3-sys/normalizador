import unittest

from core.scraper_telemetria import reconciliar_anomalia_con_delta_sqlite


class AuditorSqliteReconciliationTests(unittest.TestCase):
    def test_real_sqlite_products_suppress_zero_product_false_positives(self):
        self.assertEqual(reconciliar_anomalia_con_delta_sqlite("COMPLETED_WITHOUT_PRODUCTS", 21), "")
        self.assertEqual(reconciliar_anomalia_con_delta_sqlite("FINISHED_WITHOUT_PRODUCTS", 1), "")

    def test_zero_delta_preserves_anomaly(self):
        self.assertEqual(reconciliar_anomalia_con_delta_sqlite("COMPLETED_WITHOUT_PRODUCTS", 0), "COMPLETED_WITHOUT_PRODUCTS")

    def test_other_anomalies_are_not_suppressed(self):
        self.assertEqual(reconciliar_anomalia_con_delta_sqlite("SCRAPER_EXIT_ERROR", 21), "SCRAPER_EXIT_ERROR")
        self.assertEqual(reconciliar_anomalia_con_delta_sqlite("VERY_LOW_PRODUCT_YIELD", 2), "VERY_LOW_PRODUCT_YIELD")


if __name__ == "__main__":
    unittest.main()
