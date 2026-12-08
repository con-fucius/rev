"""Actual configuration parsing; no services or identity providers are simulated."""

import unittest
import re
from pathlib import Path

from rev.app_config import GatewaySettings, Settings
from tests.test_business_context import test_directory


class ConfigurationTests(unittest.TestCase):
    def test_split_model_endpoint_preserves_gateway_and_validates_api_base(self):
        values = dict(gateway_url="https://mcp-gateway.internal", model_alias="approved-qwen",
            mcp_server_id="approved-doris", model_key="m"*32, mcp_key="q"*32, max_output_tokens=4096)
        self.assertEqual(GatewaySettings(**values).model_base_url, "https://mcp-gateway.internal/v1")
        for base in ("https://mlops.internal", "https://mlops.internal/v1", "https://mlops.internal/v1/"):
            settings = GatewaySettings(**values, model_url=base)
            self.assertEqual(settings.model_base_url, "https://mlops.internal/v1")
            self.assertEqual(settings.connection()["gateway_url"], values["gateway_url"])
            self.assertEqual(settings.connection()["model_url"], base)
        self.assertEqual(GatewaySettings(**values, model_url="https://mlops.internal/qwen/v1").model_base_url,
                         "https://mlops.internal/qwen/v1")
        self.assertEqual(GatewaySettings(**values, model_url="http://mlops.internal/v1").model_base_url,
                         "http://mlops.internal/v1")
        for base in ("https://user:secret@mlops.internal/v1",
                     "https://mlops.internal/v1?key=private", "https://mlops.internal/v1/chat/completions"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                GatewaySettings(**values, model_url=base)

    def test_deployment_template_covers_every_application_setting(self):
        root = Path(__file__).resolve().parent.parent
        required = set(re.findall(r'"(REVENUE_[A-Z_]+)"', (root / 'rev/app_config.py').read_text()))
        entries = re.findall(r'^(REVENUE_[A-Z_]+)=', (root / 'deploy/app.env.example').read_text(), re.MULTILINE)
        self.assertEqual(set(entries), required)
        self.assertEqual(len(entries), len(set(entries)))

    def test_internal_hosts_are_explicit_and_otel_bearer_cannot_inject_headers(self):
        base = dict(database_url="postgresql+psycopg://localhost/db", dev_identity=True, dev_login_key="x"*32)
        self.assertEqual(Settings(**base, internal_hosts=("app", "rev.rev.svc.cluster.local")).internal_hosts[0], "app")
        for host in ("*", "*.example.com", "https://app", "app:8080", "app/path"):
            with self.assertRaises(ValueError):
                Settings(**base, internal_hosts=(host,))
        for token in ("header\r\ninjection", "token,other=secret", "Bearer two"):
            with self.assertRaises(ValueError):
                Settings(**base, otlp_auth=token)

    def test_development_proxy_is_private_explicit_and_not_valid_for_internal_identity(self):
        settings = Settings(database_url="postgresql+psycopg://localhost/db", dev_identity=True,
            dev_login_key="x"*32, dev_proxy_ip="172.20.0.1")
        self.assertEqual(settings.dev_proxy_ip, "172.20.0.1")
        for address in ("8.8.8.8", "0.0.0.0", "224.0.0.1", "bad-address"):
            with self.assertRaises(ValueError):
                Settings(database_url="postgresql+psycopg://localhost/db", dev_identity=True,
                    dev_login_key="x"*32, dev_proxy_ip=address)
        with self.assertRaises(ValueError):
            Settings(database_url="postgresql+psycopg://localhost/db?sslmode=verify-full",
                environment="uat", origin="https://revenue.example", dev_proxy_ip="172.20.0.1")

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

    def test_model_budgets_have_defaults_and_provider_options_are_optional(self):
        values = {"REVENUE_DATABASE_URL": "postgresql+psycopg://localhost/db",
            "REVENUE_ORIGIN": "https://revenue.internal", "REVENUE_ENABLE_CONVERSATION": "1",
            "REVENUE_GATEWAY_URL": "https://gateway.internal", "REVENUE_MODEL_ALIAS": "approved-primary",
            "REVENUE_MODEL_KEY": "m" * 32, "REVENUE_MCP_KEY": "q" * 32,
            "REVENUE_MCP_SERVER_ID": "approved-doris"}
        defaults = Settings.from_env("absent.env", environ=values)
        self.assertEqual(defaults.gateway.max_output_tokens, 4096)
        self.assertEqual(defaults.gateway.max_input_bytes, 64000)
        self.assertEqual(defaults.gateway.max_input_tokens, 0)
        self.assertIsNone(defaults.gateway.reasoning_effort)
        settings = Settings.from_env("absent.env", environ={**values, "REVENUE_MODEL_MAX_OUTPUT_TOKENS": "4096"})
        self.assertEqual(settings.gateway.max_output_tokens, 4096)
        self.assertIsNone(settings.gateway.reasoning_effort)
        blank = Settings.from_env("absent.env", environ={**values, "REVENUE_MODEL_MAX_OUTPUT_TOKENS": "",
            "REVENUE_MODEL_MAX_INPUT_TOKENS": "", "REVENUE_MODEL_MAX_INPUT_BYTES": ""})
        self.assertEqual(blank.gateway.max_output_tokens, defaults.gateway.max_output_tokens)
        self.assertEqual(blank.gateway.max_input_bytes, defaults.gateway.max_input_bytes)
        for value in ("-1", "not-a-number", "0"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Settings.from_env("absent.env", environ={**values, "REVENUE_MODEL_MAX_INPUT_BYTES": value})
