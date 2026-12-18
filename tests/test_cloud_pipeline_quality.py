import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_cloud_pipeline as cloud_pipeline


class FakeQuery:
    def __init__(self, client):
        self.client = client
        self.payload = None

    def upsert(self, payload, **_kwargs):
        self.payload = payload
        self.client.payloads.append(payload)
        return self

    def execute(self):
        return SimpleNamespace(data=self.payload)


class FakeSupabase:
    def __init__(self):
        self.payloads = []

    def table(self, _name):
        return FakeQuery(self)


def producto(**overrides):
    item = {
        "ean": "4006381333931",
        "nombre_limpio": "Set de arte Kurecolor con lápices",
        "marca": "Kurecolor",
        "cat1": "ARTISTICA",
        "cat2": "LAPICES Y MARCADORES ARTISTICOS",
    }
    item.update(overrides)
    return item


class TestCloudPipelineQualityGateTests(unittest.TestCase):
    def _patch_config(self, fake, decisiones, qa_ok=True, mensaje="GEMINI_QA_LOTE"):
        return (
            patch.object(cloud_pipeline, "SUPABASE_URL", "https://example.supabase.co"),
            patch.object(cloud_pipeline, "SUPABASE_KEY", "server-test-key"),
            patch.object(cloud_pipeline, "create_client", return_value=fake),
            patch.object(
                cloud_pipeline,
                "auditar_lote_semantico_gemini",
                return_value=(qa_ok, decisiones, mensaje),
            ),
        )

    def test_only_semantically_approved_batch_reaches_products_test(self):
        fake = FakeSupabase()
        decisions = {0: {"estado": "APROBADO", "motivo": ""}}
        patches = self._patch_config(fake, decisions)
        with patches[0], patches[1], patches[2], patches[3] as auditor:
            saved = cloud_pipeline.guardar_en_supabase([producto()])

        self.assertEqual(saved, 1)
        self.assertEqual(len(fake.payloads), 1)
        auditor.assert_called_once_with(
            [{
                "ean": "4006381333931",
                "nombre": "Set de arte Kurecolor con lápices",
                "marca": "Kurecolor",
                "cat1": "ARTISTICA",
                "cat2": "LAPICES Y MARCADORES ARTISTICOS",
            }],
            dominio_origen="test_cloud_pipeline",
        )

    def test_rejected_or_reviewed_decision_blocks_the_whole_batch(self):
        for state in ("RECHAZADO", "REVISION"):
            with self.subTest(state=state):
                fake = FakeSupabase()
                decisions = {0: {"estado": state, "motivo": "No hay evidencia suficiente."}}
                patches = self._patch_config(fake, decisions)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaisesRegex(ValueError, "GEMINI_QA_BLOQUEA_UPSERT"):
                        cloud_pipeline.guardar_en_supabase([producto()])
                self.assertEqual(fake.payloads, [])

    def test_unavailable_or_incomplete_gemini_response_fails_closed(self):
        scenarios = [
            (False, {}, "GEMINI_QA_NO_DISPONIBLE"),
            (True, {}, "respuesta incompleta"),
        ]
        for qa_ok, decisions, message in scenarios:
            with self.subTest(qa_ok=qa_ok, message=message):
                fake = FakeSupabase()
                patches = self._patch_config(fake, decisions, qa_ok=qa_ok, mensaje=message)
                with patches[0], patches[1], patches[2], patches[3]:
                    with self.assertRaisesRegex(ValueError, "GEMINI_QA_BLOQUEA_UPSERT"):
                        cloud_pipeline.guardar_en_supabase([producto()])
                self.assertEqual(fake.payloads, [])


if __name__ == "__main__":
    unittest.main()
