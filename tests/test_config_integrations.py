import unittest

from config import resolver_supabase_key


class SupabaseCredentialPriorityTests(unittest.TestCase):
    def test_explicit_service_role_key_takes_precedence_over_legacy_key(self):
        env = {
            "SUPABASE_SERVICE_ROLE_KEY": "service-role-secret",
            "SUPABASE_KEY": "anon-key",
        }
        self.assertEqual(resolver_supabase_key(env), "service-role-secret")

    def test_legacy_key_is_used_only_as_fallback(self):
        self.assertEqual(
            resolver_supabase_key({"SUPABASE_KEY": "legacy-server-key"}),
            "legacy-server-key",
        )

    def test_missing_credentials_return_empty_string(self):
        self.assertEqual(resolver_supabase_key({}), "")


if __name__ == "__main__":
    unittest.main()
