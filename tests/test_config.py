"""Actual configuration parsing; no services or identity providers are simulated."""

import unittest
from pathlib import Path

from rev.app_config import GatewaySettings, Settings
from tests.test_business_context import test_directory


class ConfigurationTests(unittest.TestCase):
    def test_local_file_process_precedence_and_private_representation(self):
        with test_directory() as directory:
            path = Path(directory) / ".env"
            path.write_text("REVENUE_DATABASE_URL='postgresql+psycopg://reader:private@localhost/db'\n"
                            "REVENUE_DEV_IDENTITY=1\nREVENUE_DEV_LOGIN_KEY='" + "x" * 32 + "'\n"
                            "REVENUE_DEV_SUBJECT=file-user\n", encoding="utf-8")
            settings = Settings.from_env(path, environ={"REVENUE_DEV_SUBJECT": "process-user"})
            self.assertEqual(settings.dev_subject, "process-user")
            self.assertNotIn("private", repr(settings))
            self.assertNotIn("x" * 32, repr(settings))

    def test_production_does_not_consume_local_file(self):
        with test_directory() as directory:
            path = Path(directory) / ".env"
            path.write_text("REVENUE_DEV_IDENTITY=1\nREVENUE_DEV_LOGIN_KEY='" + "x" * 32 + "'\n"
                            "REVENUE_ENABLE_CONVERSATION=1\n", encoding="utf-8")
            settings = Settings.from_env(path, environ={"REVENUE_ENVIRONMENT": "production",
                "REVENUE_DATABASE_URL": "postgresql+psycopg://localhost/production?sslmode=verify-full",
                "REVENUE_ORIGIN": "https://revenue.internal"})
            self.assertFalse(settings.dev_identity)
            self.assertIsNone(settings.gateway)

    def test_missing_canonical_config_never_falls_back_to_runtime_json(self):
        with self.assertRaisesRegex(ValueError, "PostgreSQL"):
            Settings.from_env(Path(__file__).parent.parent / ".local/absent-config.env", environ={})

    def test_invalid_values_do_not_leak_through_errors(self):
        values = {"REVENUE_DATABASE_URL": "postgresql+psycopg://localhost/db",
                  "REVENUE_ORIGIN": "https://revenue.internal"}
        for key in ("REVENUE_SESSION_SECONDS", "REVENUE_TURN_TIMEOUT_SECONDS", "REVENUE_DEV_IDENTITY"):
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                Settings.from_env("absent.env", environ={**values, key: "private-value"})
            self.assertNotIn("private-value", str(error.exception))

    def test_scoped_credentials_and_endpoint_policy(self):
        values = dict(gateway_url="https://gateway.internal", model_alias="approved-primary",
                      mcp_server_id="approved-doris", model_key="m" * 32, mcp_key="q" * 32,
                      max_output_tokens=4096)
        settings = GatewaySettings(**values)
        self.assertIsNone(settings.reasoning_effort)
        self.assertNotIn("m" * 32, repr(settings))
        for changes in ({"mcp_key": values["model_key"]}, {"gateway_url": "http://gateway.internal"},
                        {"gateway_url": "https://gateway.internal/?token=private"},
                        {"max_output_tokens": 0}):
            with self.subTest(fields=list(changes)), self.assertRaises(ValueError):
                GatewaySettings(**{**values, **changes})

    def test_model_output_budget_is_explicit_and_provider_options_optional(self):
        values = {"REVENUE_DATABASE_URL": "postgresql+psycopg://localhost/db",
            "REVENUE_ORIGIN": "https://revenue.internal", "REVENUE_ENABLE_CONVERSATION": "1",
            "REVENUE_GATEWAY_URL": "https://gateway.internal", "REVENUE_MODEL_ALIAS": "approved-primary",
            "REVENUE_MODEL_KEY": "m" * 32, "REVENUE_MCP_KEY": "q" * 32,
            "REVENUE_MCP_SERVER_ID": "approved-doris"}
        with self.assertRaisesRegex(ValueError, "MAX_OUTPUT_TOKENS"):
            Settings.from_env("absent.env", environ=values)
        settings = Settings.from_env("absent.env", environ={**values, "REVENUE_MODEL_MAX_OUTPUT_TOKENS": "4096"})
        self.assertEqual(settings.gateway.max_output_tokens, 4096)
        self.assertIsNone(settings.gateway.reasoning_effort)
