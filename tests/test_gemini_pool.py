import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from core import gemini_pool, gemini_usage


class GeminiPoolResilienceTests(unittest.TestCase):
    def setUp(self):
        self._old_rotation = gemini_pool._INDICE_ROTACION_KEYS
        gemini_pool._INDICE_ROTACION_KEYS = 0
        self._old_path = gemini_pool._RUTA_ESTADO_COOLDOWN
        self._old_usage_path = gemini_usage.RUTA_USO
        self._old_events_path = gemini_usage.RUTA_EVENTOS
        self._old_cooldowns = dict(gemini_pool._COOLDOWNS)
        self._old_loaded = gemini_pool._ESTADO_CARGADO
        self._old_state = dict(gemini_pool._ESTADO_GEMINI)
        self._old_logs = set(gemini_pool._LOGS_COOLDOWN_EMITIDOS)
        self._old_cache = dict(gemini_pool._CACHE_RESPUESTAS)
        self._old_stats = dict(gemini_pool._STATS_TOKENS)
        self._tmp = tempfile.TemporaryDirectory()
        gemini_pool._RUTA_ESTADO_COOLDOWN = os.path.join(self._tmp.name, "cooldowns.json")
        # Las pruebas mockean la API, por lo que sus contadores nunca deben
        # contaminar el archivo de consumo real del runner.
        gemini_usage.RUTA_USO = os.path.join(self._tmp.name, "usage.json")
        gemini_usage.RUTA_EVENTOS = os.path.join(self._tmp.name, "requests.jsonl")
        gemini_pool._COOLDOWNS.clear()
        gemini_pool._ESTADO_CARGADO = False
        gemini_pool._ESTADO_GEMINI.update({
            "bloqueado": False,
            "degradado": False,
            "errores_429": 0,
            "ultimo_modelo_limitado": "",
            "ultimo_error": "",
            "retry_until_epoch": 0.0,
        })
        gemini_pool._LOGS_COOLDOWN_EMITIDOS.clear()
        gemini_pool._CACHE_RESPUESTAS.clear()
        gemini_pool._STATS_TOKENS.update({
            "llamadas": 0, "cache_hits": 0, "tokens_in": 0, "tokens_out": 0
        })

    def tearDown(self):
        gemini_pool._RUTA_ESTADO_COOLDOWN = self._old_path
        gemini_usage.RUTA_USO = self._old_usage_path
        gemini_usage.RUTA_EVENTOS = self._old_events_path
        gemini_pool._INDICE_ROTACION_KEYS = self._old_rotation
        gemini_pool._COOLDOWNS.clear()
        gemini_pool._COOLDOWNS.update(self._old_cooldowns)
        gemini_pool._ESTADO_CARGADO = self._old_loaded
        gemini_pool._ESTADO_GEMINI.update(self._old_state)
        gemini_pool._LOGS_COOLDOWN_EMITIDOS.clear()
        gemini_pool._LOGS_COOLDOWN_EMITIDOS.update(self._old_logs)
        gemini_pool._CACHE_RESPUESTAS.clear()
        gemini_pool._CACHE_RESPUESTAS.update(self._old_cache)
        gemini_pool._STATS_TOKENS.update(self._old_stats)
        self._tmp.cleanup()

    def test_sdk_hidden_retries_and_continuations_are_disabled(self):
        fake_client = MagicMock()
        fake_client.models.generate_content.return_value.text = "generated"
        with patch.object(gemini_pool.genai, "Client", return_value=fake_client) as client_ctor, patch.object(
            gemini_pool, "_registrar_uso"
        ):
            result = gemini_pool._llamar_sync(
                "api-secret", "model-a", "prompt", proyecto="project-a",
                nombre_variable="GEMINI_API_KEY", motivo="generacion_inicial",
                inicio=time.perf_counter(),
            )
        self.assertEqual(result, "generated")
        http_options = client_ctor.call_args.kwargs["http_options"]
        self.assertEqual(http_options.retry_options.attempts, 1)
        config = fake_client.models.generate_content.call_args.kwargs["config"]
        self.assertFalse(config.automatic_continuation)

    def test_api_key_diagnostics_never_expose_values_and_detect_duplicates(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "secret-one",
            "GEMINI_API_KEY_2": "secret-one",
            "GEMINI_API_KEY_3": "secret-three",
            "GEMINI_API_KEYS": "",
        }, clear=True):
            self.assertEqual(len(gemini_pool.descubrir_api_keys()), 2)
            diagnostic = gemini_pool.obtener_diagnostico_api_keys()

        self.assertEqual(diagnostic["claves_unicas"], 2)
        self.assertEqual(diagnostic["valores_duplicados"], 1)
        self.assertIn("GEMINI_API_KEY_2", diagnostic["variables_presentes"])
        self.assertNotIn("secret-one", json.dumps(diagnostic))
        self.assertNotIn("secret-three", json.dumps(diagnostic))

    def test_retry_delay_parser_reads_google_retry_info(self):
        text = (
            "RESOURCE_EXHAUSTED {'details': [{'@type': 'RetryInfo', "
            "'retryDelay': '23385s'}]}"
        )
        self.assertEqual(gemini_pool._extraer_retry_delay_segundos(text), 23385)

    def test_daily_quota_cooldown_is_persisted_and_prevents_second_request(self):
        error = RuntimeError(
            "429 RESOURCE_EXHAUSTED Please retry in 6h27m45.0s. "
            "{'retryDelay': '23265s'}"
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "key-one"}, clear=True), \
             patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a"]), \
             patch.object(gemini_pool, "_llamar_sync", side_effect=error) as call:
            with self.assertRaisesRegex(RuntimeError, "GEMINI_COOLDOWN_ACTIVO"):
                gemini_pool.consultar_gemini_con_pool("prompt-a")

            self.assertEqual(call.call_count, 1)
            with open(gemini_pool._RUTA_ESTADO_COOLDOWN, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["cooldowns"]), 1)
            persisted_text = json.dumps(saved)
            self.assertNotIn("key-one", persisted_text)

            # Simula un proceso nuevo después de restaurar la caché de Actions.
            gemini_pool._COOLDOWNS.clear()
            gemini_pool._ESTADO_CARGADO = False
            gemini_pool._ESTADO_GEMINI.update({
                "bloqueado": False, "degradado": False, "ultimo_error": "",
                "retry_until_epoch": 0.0,
            })
            persisted_health = gemini_pool.obtener_estado_integracion_gemini()
            self.assertTrue(persisted_health["bloqueado"])
            self.assertTrue(persisted_health["degradado"])
            with self.assertRaisesRegex(RuntimeError, "GEMINI_COOLDOWN_ACTIVO"):
                gemini_pool.consultar_gemini_con_pool("prompt-b")
            self.assertEqual(call.call_count, 1)
            health = gemini_pool.obtener_estado_integracion_gemini()
            self.assertTrue(health["bloqueado"])
            self.assertTrue(health["degradado"])

    def test_missing_api_keys_marks_gemini_integration_degraded(self):
        with patch.dict(os.environ, {"GEMINI_API_KEYS": ""}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "No se detectó"):
                gemini_pool.consultar_gemini_con_pool("prompt-empty")
        health = gemini_pool.obtener_estado_integracion_gemini()
        self.assertTrue(health["degradado"])
        self.assertIn("No hay claves", health["ultimo_error"])

    def test_quota_on_one_model_falls_back_to_an_available_model(self):
        error = RuntimeError(
            "429 RESOURCE_EXHAUSTED Please retry in 1h0m0s. "
            "{'retryDelay': '3600s'}"
        )
        with patch.dict(os.environ, {"GEMINI_API_KEY": "key-one"}, clear=True), \
             patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a", "model-b"]), \
             patch.object(gemini_pool, "_llamar_sync", side_effect=[error, "approved"]) as call:
            text, label = gemini_pool.consultar_gemini_con_pool(
                "prompt-c", clave_cache="fallback-test"
            )

        self.assertEqual(text, "approved")
        self.assertIn("model-b", label)
        self.assertEqual(call.call_count, 2)

    def test_expired_pool_cooldown_clears_stale_blocked_health(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "key-one"}, clear=True), \
             patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a", "model-b"]):
            gemini_pool._COOLDOWNS[gemini_pool._id_cooldown("key-one", "model-a")] = time.time() + 3600
            gemini_pool._COOLDOWNS[gemini_pool._id_cooldown("key-one", "model-b")] = time.time() + 3600
            blocked = gemini_pool.obtener_estado_integracion_gemini()
            self.assertTrue(blocked["bloqueado"])
            self.assertTrue(blocked["degradado"])

            gemini_pool._COOLDOWNS[gemini_pool._id_cooldown("key-one", "model-b")] = time.time() - 1
            recovered = gemini_pool.obtener_estado_integracion_gemini()
            self.assertFalse(recovered["bloqueado"])
            self.assertFalse(recovered["degradado"])

    def test_successful_gemini_request_clears_previous_degraded_state(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "key-one"}, clear=True), \
             patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a"]), \
             patch.object(gemini_pool, "_llamar_sync", return_value="ok"):
            gemini_pool._ESTADO_GEMINI["degradado"] = True
            gemini_pool._ESTADO_GEMINI["bloqueado"] = True
            gemini_pool._ESTADO_GEMINI["ultimo_error"] = "previous quota exhaustion"
            result, _label = gemini_pool.consultar_gemini_con_pool(
                "prompt-recovery", clave_cache="recovery-test"
            )
            self.assertEqual(result, "ok")
            health = gemini_pool.obtener_estado_integracion_gemini()
            self.assertFalse(health["degradado"])
            self.assertFalse(health["bloqueado"])
            self.assertEqual(health["ultimo_error"], "")

    def test_second_distinct_key_is_used_when_first_key_model_is_in_cooldown(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "key-one",
            "GEMINI_API_KEY_2": "key-two",
        }, clear=True), \
             patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a"]), \
             patch.object(gemini_pool, "_llamar_sync", return_value="ok") as call:
            gemini_pool._COOLDOWNS[gemini_pool._id_cooldown("key-one", "model-a")] = time.time() + 3600
            result, label = gemini_pool.consultar_gemini_con_pool(
                "prompt-d", clave_cache="second-key-test"
            )

        self.assertEqual(result, "ok")
        self.assertIn("Key #2/2", label)
        self.assertEqual(call.call_args.args[0], "key-two")


    def test_key_rotation_is_persisted_between_requests(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "key-one", "GEMINI_API_KEY_2": "key-two",
            "GEMINI_API_KEY_3": "key-three",
        }, clear=True), patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a"]), patch.object(
            gemini_pool, "_llamar_sync", return_value="ok"
        ):
            _first, label1 = gemini_pool.consultar_gemini_con_pool("prompt-rotation-1", clave_cache="rotation-1")
            _second, label2 = gemini_pool.consultar_gemini_con_pool("prompt-rotation-2", clave_cache="rotation-2")
        self.assertIn("Key #1/3", label1)
        self.assertIn("Key #2/3", label2)
        with open(gemini_pool._RUTA_ESTADO_COOLDOWN, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(saved["rotation_index"], 2)

    def test_project_mapped_keys_share_the_same_cooldown_identity(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "key-one",
            "GEMINI_API_KEY_2": "key-two",
            "GEMINI_PROJECT_MAP": json.dumps({
                "GEMINI_API_KEY": "project-shared",
                "GEMINI_API_KEY_2": "project-shared",
            }),
        }, clear=True):
            self.assertEqual(
                gemini_pool._id_cooldown("key-one", "model-a", "GEMINI_API_KEY"),
                gemini_pool._id_cooldown("key-two", "model-a", "GEMINI_API_KEY_2"),
            )

    def test_default_request_budget_stays_at_four_with_six_keys(self):
        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "key-one", "GEMINI_API_KEY_2": "key-two",
            "GEMINI_API_KEY_3": "key-three", "GEMINI_API_KEY_4": "key-four",
            "GEMINI_API_KEY_5": "key-five", "GEMINI_API_KEY_6": "key-six",
        }, clear=True), patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a", "model-b"]), patch.object(
            gemini_pool, "_llamar_sync", side_effect=RuntimeError("429 RESOURCE_EXHAUSTED RetryInfo {'retryDelay': '60s'}")
        ) as call:
            with self.assertRaises(RuntimeError):
                gemini_pool.consultar_gemini_con_pool("prompt-six-keys")
        self.assertEqual(call.call_count, 4)

    def test_request_budget_tries_all_primary_keys_before_model_fallback(self):
        error = RuntimeError("429 RESOURCE_EXHAUSTED Please retry in 1h0m0s. {'retryDelay': '3600s'}")
        calls = []

        def fake_call(api_key, modelo, *_args, **_kwargs):
            calls.append((api_key, modelo))
            raise error

        with patch.dict(os.environ, {
            "GEMINI_API_KEY": "key-one",
            "GEMINI_API_KEY_2": "key-two",
            "GEMINI_API_KEY_3": "key-three",
        }, clear=True):
            with patch.object(gemini_pool, "MODELOS_OPERATIVOS", ["model-a", "model-b"]), patch.object(
                gemini_pool, "_llamar_sync", side_effect=fake_call
            ):
                with self.assertRaises(RuntimeError):
                    gemini_pool.consultar_gemini_con_pool(
                        "prompt-budget", motivo="generacion_inicial"
                    )
    
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[:3], [
            ("key-one", "model-a"),
            ("key-two", "model-a"),
            ("key-three", "model-a"),
        ])
        self.assertEqual(calls[3], ("key-one", "model-b"))


if __name__ == "__main__":
    unittest.main()
