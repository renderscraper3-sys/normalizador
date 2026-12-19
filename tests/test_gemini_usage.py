import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import gemini_usage


class GeminiUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = gemini_usage.RUTA_USO
        self.old_events = gemini_usage.RUTA_EVENTOS
        gemini_usage.RUTA_USO = os.path.join(self.tmp.name, "usage.json")
        gemini_usage.RUTA_EVENTOS = os.path.join(self.tmp.name, "requests.jsonl")

    def tearDown(self):
        gemini_usage.RUTA_USO = self.old_path
        gemini_usage.RUTA_EVENTOS = self.old_events
        self.tmp.cleanup()

    def test_groups_keys_by_declared_project_and_reports_percent(self):
        env = {
            "GEMINI_PROJECT_MAP": json.dumps({
                "GEMINI_API_KEY": "project-a",
                "GEMINI_API_KEY_2": "project-a",
            }),
            "GEMINI_RPD_LIMITS": json.dumps({"project-a": {"model-a": 100}}),
        }
        with patch.dict(os.environ, env, clear=True):
            project1 = gemini_usage.registrar_intento(
                "GEMINI_API_KEY", "secret-one", "model-a", motivo="generacion_inicial"
            )
            project2 = gemini_usage.registrar_intento(
                "GEMINI_API_KEY_2", "secret-two", "model-a", motivo="correccion_validacion"
            )
            self.assertEqual(project1, project2)
            gemini_usage.registrar_exito(project1, "model-a", 12, 5)
            report = gemini_usage.obtener_reporte_diario()
            with open(gemini_usage.RUTA_USO, "r", encoding="utf-8") as f:
                saved = json.load(f)
            reasons = saved["days"][gemini_usage.datetime.now(gemini_usage.ZONA_CUOTA).date().isoformat()]["projects"][project1]["model-a"]["by_reason"]

        self.assertEqual(reasons["generacion_inicial"], 1)
        self.assertEqual(reasons["correccion_validacion"], 1)
        self.assertIn("1.0%", report)
        self.assertIn("1/100 RPD estimado", report)
        self.assertIn("12 in / 5 out", report)
        self.assertNotIn("secret-one", report)
        self.assertNotIn("secret-two", report)

    def test_prompt_and_response_logs_are_detailed_but_redact_credentials(self):
        fake_key = "AIza123456789012345678901234567890"
        prompt = f"create scraper with key={fake_key} and Bearer abcdefghijklmnopqrstuvwxyz"
        with patch.dict(os.environ, {"GEMINI_LOG_PROMPTS": "1"}, clear=True):
            project = gemini_usage.registrar_intento(
                "GEMINI_API_KEY", fake_key, "model-a", prompt=prompt
            )
            gemini_usage.registrar_exito(
                project, "model-a", 10, 5, nombre_variable="GEMINI_API_KEY",
                api_key=fake_key, response_text=f"generated {fake_key}",
            )
        with open(gemini_usage.RUTA_EVENTOS, "r", encoding="utf-8") as f:
            events = [json.loads(line) for line in f if line.strip()]
        self.assertIn("[API_KEY_REDACTED]", events[0]["prompt_text"])
        self.assertNotIn(fake_key, json.dumps(events))
        self.assertIn("[API_KEY_REDACTED]", events[1]["response_text"])

    def test_usage_is_split_by_credential_fingerprint(self):
        with patch.dict(os.environ, {}, clear=True):
            gemini_usage.registrar_intento("GEMINI_API_KEY", "credential-a", "model-a")
            gemini_usage.registrar_intento("GEMINI_API_KEY_2", "credential-b", "model-a")
            with open(gemini_usage.RUTA_USO, "r", encoding="utf-8") as f:
                saved = json.load(f)
        day = gemini_usage.datetime.now(gemini_usage.ZONA_CUOTA).date().isoformat()
        projects = saved["days"][day]["projects"]
        key_groups = [next(iter(model["by_key"])) for project in projects.values() for model in project.values()]
        self.assertEqual(len(key_groups), 2)
        self.assertNotEqual(key_groups[0], key_groups[1])

    def test_daily_quota_waits_only_until_midnight_pacific(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 18, 23, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        seconds, kind, reset = gemini_usage.calcular_cooldown_429(
            "429 GenerateRequestsPerDayPerProjectPerModel-FreeTier", ahora=now
        )
        self.assertEqual(seconds, 3600)
        self.assertEqual(kind, "RPD_midnight_pacific")
        self.assertEqual(reset.hour, 0)
        self.assertEqual(reset.day, 19)

    def test_daily_retry_info_is_capped_by_earlier_midnight_reset(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 18, 23, 59, tzinfo=ZoneInfo("America/Los_Angeles"))
        seconds, kind, _reset = gemini_usage.calcular_cooldown_429(
            "429 PerDay quota exceeded RetryInfo {'retryDelay': '3600s'}", ahora=now
        )
        self.assertEqual(seconds, 60)
        self.assertEqual(kind, "RPD_midnight_pacific")

    def test_long_generic_retry_is_capped_by_earlier_midnight(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 18, 23, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        seconds, kind, _reset = gemini_usage.calcular_cooldown_429(
            "429 RESOURCE_EXHAUSTED Please retry in 8h0m0s", ahora=now
        )
        self.assertEqual(seconds, 3600)
        self.assertEqual(kind, "long_retry_capped_at_midnight_pacific")

    def test_per_minute_quota_uses_google_retry_info(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
        seconds, kind, _reset = gemini_usage.calcular_cooldown_429(
            "429 requests per minute RetryInfo {'retryDelay': '125s'}", ahora=now
        )
        self.assertEqual(seconds, 125)
        self.assertEqual(kind, "RetryInfo")

    def test_unmapped_key_does_not_claim_a_quota_percentage(self):
        with patch.dict(os.environ, {}, clear=True):
            project = gemini_usage.registrar_intento("GEMINI_API_KEY", "secret", "model-a")
            report = gemini_usage.obtener_reporte_diario()
        self.assertTrue(project.startswith("sin_asignar:"))
        self.assertIn("N/D", report)
        self.assertIn("límite no configurado", report)


if __name__ == "__main__":
    unittest.main()
