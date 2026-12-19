import unittest
from unittest.mock import Mock, patch

from ops.auditar_productos_semantica import preparar_decision, auditar_pendientes


class SemanticAuditWorkerTests(unittest.TestCase):
    def setUp(self):
        self.product = {
            "ean": "7790000000001",
            "nombre": "Shampoo nutritivo",
            "marca": "Marca Real",
            "cat1": "Cuidado capilar",
            "cat2": "Shampoo",
            "tienda": "tienda_ejemplo_com_ar",
            "url": "https://tienda-ejemplo.com.ar/p/shampoo",
        }

    def test_approved_decision_only_copies_clean_source_fields(self):
        item = preparar_decision(self.product, {"estado": "APROBADO", "motivo": "Coherente"})
        self.assertEqual(item["estado"], "APROBADO")
        self.assertEqual(item["marca_norm"], "Marca Real")
        self.assertEqual(item["norm_cat1"], "Cuidado capilar")
        self.assertEqual(item["norm_cat2"], "Shampoo")
        self.assertEqual(item["dominio"], "tienda-ejemplo.com.ar")
        self.assertEqual(item["expected_source"]["nombre"], "Shampoo nutritivo")

    def test_missing_brand_is_review_not_invented(self):
        product = {**self.product, "marca": ""}
        item = preparar_decision(product, {"estado": "APROBADO"})
        self.assertEqual(item["estado"], "REVISION")
        self.assertEqual(item["marca_norm"], "")

    def test_promotional_category_is_rejected_even_if_gemini_approves(self):
        product = {**self.product, "cat1": "Ofertas de verano"}
        item = preparar_decision(product, {"estado": "APROBADO"})
        self.assertEqual(item["estado"], "RECHAZADO")
        self.assertEqual(item["norm_cat1"], "")

    def test_review_or_rejected_never_populates_normalized_fields(self):
        for state in ("REVISION", "RECHAZADO"):
            item = preparar_decision(self.product, {"estado": state, "motivo": "Insuficiente"})
            self.assertEqual(item["marca_norm"], "")
            self.assertEqual(item["norm_cat1"], "")
            self.assertEqual(item["norm_cat2"], "")

    def test_gemini_failure_does_not_write_anything(self):
        query = Mock()
        query.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = [self.product]
        client = Mock()
        client.table.return_value = query
        with patch("ops.auditar_productos_semantica.auditar_lote_semantico_gemini", return_value=(False, {}, "quota")):
            with self.assertRaisesRegex(RuntimeError, "no se escribió nada"):
                auditar_pendientes(client)
        client.rpc.assert_not_called()

    def test_dry_run_never_calls_rpc(self):
        query = Mock()
        query.select.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value.data = [self.product]
        client = Mock()
        client.table.return_value = query
        decisions = {0: {"estado": "APROBADO", "motivo": "Coherente"}}
        with patch("ops.auditar_productos_semantica.auditar_lote_semantico_gemini", return_value=(True, decisions, "GEMINI_QA_LOTE (modelo-x): APROBADO=1")):
            result = auditar_pendientes(client, dry_run=True)
        self.assertEqual(result["leidos"], 1)
        client.rpc.assert_not_called()


if __name__ == "__main__":
    unittest.main()
