"""Real local PostgreSQL + ASGI integration. No model, gateway or Doris is simulated."""

import os
import asyncio
import unittest
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text, update

from rev.app_config import Settings
from rev.app_store import Store, StoreError, audit, controls, conversations, runs, sessions, now
from rev.revenue_app import create_app

ROOT = Path(__file__).resolve().parent.parent


class PostgreSQLIntegration(unittest.TestCase):
    def test_internal_metrics_hostname_does_not_grant_user_access(self):
        settings = Settings(database_url=self.url, dev_identity=True, dev_subject=self.owner,
            dev_login_key="local-test-key-"+"a"*32, internal_hosts=("app",), metrics_key="m"*32)
        with TestClient(create_app(settings, self.store), base_url="http://app",
                        client=("172.20.0.2", 1234)) as client:
            self.assertEqual(client.get('/metrics').status_code, 404)
            self.assertEqual(client.get('/metrics', headers={'Authorization':'Bearer '+settings.metrics_key}).status_code, 200)
            self.assertEqual(client.get('/api/session').status_code, 403)
            self.assertEqual(client.post('/auth/development', headers={'Origin':settings.origin,
                'Authorization':'Bearer '+settings.dev_login_key}).status_code, 403)
            self.assertEqual(client.get('/metrics', headers={'Host':'untrusted',
                'Authorization':'Bearer '+settings.metrics_key}).status_code, 400)

    def test_local_docker_peer_requires_exact_address_key_and_origin(self):
        settings = Settings(database_url=self.url, dev_identity=True, dev_subject=self.owner,
            dev_login_key="local-test-key-"+"a"*32, dev_proxy_ip="172.20.0.1")
        auth = {"Origin": settings.origin, "Authorization": "Bearer "+settings.dev_login_key}
        with TestClient(create_app(settings, self.store), base_url=settings.origin,
                        client=("172.20.0.2", 1234)) as client:
            self.assertEqual(client.post('/auth/development', headers={**auth,
                'X-Forwarded-For':'127.0.0.1'}).status_code, 403)
        with TestClient(create_app(settings, self.store), base_url=settings.origin,
                        client=("172.20.0.1", 1234)) as client:
            self.assertEqual(client.post('/auth/development', headers=auth).status_code, 200)
            self.assertEqual(client.get('/api/session').status_code, 200)
            self.assertEqual(client.post('/auth/development', headers={**auth,
                'Authorization':'Bearer invalid'}).status_code, 401)
            self.assertEqual(client.post('/auth/development', headers={**auth,
                'Origin':'http://wrong-origin'}).status_code, 403)

    @classmethod
    def setUpClass(cls):
        if not (ROOT / ".env").is_file() and not os.getenv("REVENUE_DATABASE_URL"):
            raise unittest.SkipTest("Real PostgreSQL test configuration unavailable; no integration claim")
        cls.url = Settings.from_env().database_url
        cls.schema_name = "revenue_test_" + uuid4().hex
        cls.admin = create_engine(cls.url, hide_parameters=True, connect_args={"connect_timeout": 3})
        with cls.admin.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{cls.schema_name}"'))
        cls.store = Store(cls.url, testing=True, schema_name=cls.schema_name)
        cls.store.migrate()

    @classmethod
    def tearDownClass(cls):
        cls.store.engine.dispose()
        with cls.admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{cls.schema_name}" CASCADE'))
        cls.admin.dispose()

    def setUp(self):
        self.owner = "test-" + uuid4().hex
        self.chat = self.store.create_conversation(self.owner)
        self.settings = Settings(database_url=self.url, dev_identity=True, dev_subject=self.owner,
                                 dev_login_key="local-test-key-" + "a" * 32)
        self.client = TestClient(create_app(self.settings, self.store),
                                 base_url=self.settings.origin, client=("127.0.0.1", 12345))
        with self.store.engine.begin() as db:
            db.execute(update(controls).values(queries_enabled=False))

    def tearDown(self):
        self.client.close()

    def submit(self, **kwargs):
        return self.store.submit(self.owner, self.chat["id"], str(uuid4()), "Revenue for November?",
                                 release="test-release", context_version="test-context", **kwargs)

    def enable_dispatch_for_ledger_test(self):
        with self.store.engine.begin() as db:
            db.execute(update(controls).values(queries_enabled=True))

    def login(self):
        response = self.client.post("/auth/development", headers={"Origin": self.settings.origin,
            "Authorization": "Bearer " + self.settings.dev_login_key})
        self.assertEqual(response.status_code, 200, response.text)
        self.csrf = response.json()["csrf"]
        return {"Origin": self.settings.origin, "X-CSRF-Token": self.csrf}

    def result(self, **changes):
        return {"columns": ["service", "revenue"], "column_types": ["text", "decimal"],
                "rows": [["mobile_money", "123456789.1234567"]], "complete": True,
                "context_version": "test-context", "watermark": "2026-12-04T04:00:00+03:00",
                "currency": "KES", "period": "2026-11-01 through 2026-11-30",
                "execution_evidence": {"sql": "SELECT 1"}, **changes}

    def test_distinct_queries_preserve_earlier_results_when_later_execution_is_uncertain(self):
        self.enable_dispatch_for_ledger_test()
        run = self.submit()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        first = self.store.save_result(self.owner, run["id"], self.result())
        self.store.dispatch(self.owner, run["id"], "SELECT 2", first["revision"])
        uncertain = self.store.query_failed(self.owner, run["id"], "execution_uncertain", uncertain=True)
        self.assertIsNone(uncertain["result"])
        self.assertEqual(len(uncertain["context"]["prior_results"]), 1)
        self.login()
        metadata = self.client.get("/api/runs/" + run["id"]).json()
        self.assertNotIn("context", metadata)
        self.assertEqual(len(metadata["results"]), 1)
        self.assertNotIn("rows", metadata["results"][0])
        self.assertNotIn("execution_evidence", metadata["results"][0])
        page = self.client.get("/api/runs/" + run["id"] + "/result?analysis=0").json()
        self.assertEqual(page["rows"], self.result()["rows"])
        self.assertEqual(self.client.get("/api/runs/" + run["id"] + "/result?analysis=1").status_code, 422)
        with self.assertRaises(StoreError):
            self.submit()

    def test_query_limit_duplicate_guard_and_bound_multi_result_answer(self):
        self.enable_dispatch_for_ledger_test()
        run = self.submit()
        for number in range(1, 4):
            self.store.dispatch(self.owner, run["id"], f"SELECT {number}", run["revision"])
            data = self.result(rows=[["voice", f"{number}.1250000"]], column_units=["", "KES"],
                               execution_evidence={"sql": f"SELECT {number}"})
            run = self.store.save_result(self.owner, run["id"], data)
            with self.assertRaisesRegex(StoreError, "analysis_already_dispatched"):
                self.store.dispatch(self.owner, run["id"], f"SELECT {number}", run["revision"])
        with self.assertRaisesRegex(StoreError, "analysis_limit_reached"):
            self.store.dispatch(self.owner, run["id"], "SELECT 4", run["revision"])
        with self.assertRaises(ValueError):
            self.store.answer(self.owner, run["id"], "Revenue was 999.", kind="answer")
        self.assertEqual(self.store.run(self.owner, run["id"])["state"], "result_saved")
        answered = self.store.answer(self.owner, run["id"], "First: {{1:0:revenue}}. Last: {{3:0:revenue}}.", kind="answer")
        self.assertEqual(answered["state"], "completed")
        self.assertIn("KES 1.13", answered["answer"])
        self.assertIn("KES 3.13", answered["answer"])
        self.login()
        self.assertEqual(self.client.get("/api/runs/" + run["id"] + "/result?analysis=1").json()["rows"][0][1], "2.1250000")
        self.assertIn("2.1250000", self.client.get("/api/runs/" + run["id"] + "/export?analysis=1").text)

    def test_grounded_follow_up_reuses_owned_saved_evidence_without_dispatch(self):
        self.enable_dispatch_for_ledger_test()
        first = self.submit()
        self.store.dispatch(self.owner, first["id"], "SELECT 1", first["revision"])
        self.store.save_result(self.owner, first["id"], self.result(report_context={"periods": []}, column_units=["", "KES"]))
        self.store.present_result(self.owner, first["id"])
        with self.store.engine.begin() as db:
            db.execute(update(conversations).where(conversations.c.id == self.chat["id"]).values(context={}))
        follow = self.submit()
        answered = self.store.answer(self.owner, follow["id"], "Saved revenue: {{previous:1:0:revenue}}.", kind="answer")
        self.assertIn("KES 123,456,789.12", answered["answer"])
        self.assertIn("no new database query", answered["answer"])
        self.assertIsNone(answered["query_fingerprint"])
        other = self.store.create_conversation(self.owner)
        other_run = self.store.submit(self.owner, other["id"], str(uuid4()), "Hello", release="test-release", context_version="test-context")
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == other_run["id"]).values(context={"last_result_run": first["id"]}))
        with self.assertRaisesRegex(StoreError, "saved_context_mismatch"):
            self.store.answer(self.owner, other_run["id"], "{{previous:1:0:revenue}}", kind="answer")

    def test_stop_answer_preparation_preserves_saved_result(self):
        self.enable_dispatch_for_ledger_test()
        run = self.submit()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        self.store.save_result(self.owner, run["id"], self.result())
        stopped = self.store.stop(self.owner, run["id"])
        self.assertEqual(stopped["state"], "completed")
        self.assertEqual(stopped["result"]["rows"], self.result()["rows"])
        self.assertIn("preparation stopped", stopped["answer"])

    def test_real_database_role_and_transaction_rollback(self):
        with self.store.engine.connect() as db:
            self.assertFalse(db.execute(text("SELECT rolsuper FROM pg_roles WHERE rolname=current_user")).scalar_one())
        with self.assertRaises(StoreError):
            self.store.submit("other", self.chat["id"], str(uuid4()), "Hello", release="x", context_version="v")
        self.assertEqual(len(self.store.conversation(self.owner, self.chat["id"])["runs"]), 0)

    def test_concurrent_duplicate_submission_and_payload_conflict(self):
        request_id = str(uuid4())

        def send(_):
            return self.store.submit(self.owner, self.chat["id"], request_id, "Original request",
                                     release="test", context_version="test")
        with ThreadPoolExecutor(max_workers=6) as executor:
            rows = list(executor.map(send, range(12)))
        self.assertEqual(len({r["id"] for r in rows}), 1)
        self.assertEqual(len(self.store.conversation(self.owner, self.chat["id"])["runs"]), 1)
        with self.assertRaisesRegex(StoreError, "idempotency_conflict"):
            self.store.submit(self.owner, self.chat["id"], request_id, "Changed request",
                               release="test", context_version="test")

    def test_one_active_turn_but_other_conversations_independent(self):
        self.submit()
        with self.assertRaisesRegex(StoreError, "conversation_busy"):
            self.submit()
        other = self.store.create_conversation(self.owner)
        self.store.submit(self.owner, other["id"], str(uuid4()), "Independent", release="r", context_version="c")

    def test_owner_request_collision_across_chats_has_one_winner(self):
        other = self.store.create_conversation(self.owner)
        request_id = str(uuid4())

        def send(chat_id):
            try:
                return self.store.submit(self.owner, chat_id, request_id, "Same ID",
                                         release="r", context_version="c")["state"]
            except StoreError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(send, [self.chat["id"], other["id"]]))
        self.assertCountEqual(results, ["accepted", "idempotency_conflict"])

    def test_clarification_consumed_once_preserves_original_and_context(self):
        run = self.submit()
        choices = [{"value": "november", "label": "November", "aliases": ["Use November please"]},
                   {"value": "october", "label": "October"}]
        asked = self.store.ask_clarification(self.owner, run["id"], "Which month?", "period", choices)
        resolved = self.store.clarify(self.owner, run["id"], asked["clarification"]["id"],
                                      "Use November please", asked["revision"])
        self.assertEqual(resolved["original_request"], run["original_request"])
        self.assertEqual(resolved["context"]["period"], "november")
        with self.assertRaisesRegex(StoreError, "stale_run"):
            self.store.clarify(self.owner, run["id"], asked["clarification"]["id"], "October", asked["revision"])
        self.store.stop(self.owner, run["id"])
        followup = self.submit()
        self.assertEqual(followup["context"]["period"], "november")

    def test_pre_dispatch_disable_and_durable_audit(self):
        run = self.submit()
        with self.assertRaisesRegex(StoreError, "queries_disabled"):
            self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])

        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        with self.store.engine.connect() as db:
            record = db.execute(select(audit).where(audit.c.action == "dispatching",
                                                     audit.c.resource == run["id"])).mappings().one()
            self.assertEqual(record["owner"], self.owner)
        with self.assertRaises(StoreError):
            self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])

    def test_executor_certainty_preserves_conversation_isolation(self):
        self.enable_dispatch_for_ledger_test()
        first = self.submit()
        self.store.dispatch(self.owner, first["id"], "SELECT 1", first["revision"])
        denied = self.store.query_failed(self.owner, first["id"], "gateway_rejected", uncertain=False)
        self.assertEqual((denied["state"], denied["error_code"]), ("failed", "gateway_rejected"))
        second = self.submit()
        self.store.dispatch(self.owner, second["id"], "SELECT 1", second["revision"])
        uncertain = self.store.query_failed(self.owner, second["id"], "execution_uncertain", uncertain=True)
        self.assertEqual(uncertain["state"], "uncertain")
        with self.assertRaises(StoreError):
            self.submit()
        other = self.store.create_conversation(self.owner)
        self.store.submit(self.owner, other["id"], str(uuid4()), "Another report", release="test", context_version="test")

    def test_free_text_clarification_is_bounded_and_consumed_once(self):
        run = self.submit()
        paused = self.store.ask_clarification(self.owner, run["id"], "Which months?", "analysis_answer", [], allow_free_text=True)
        with self.assertRaises(StoreError):
            self.store.clarify(self.owner, run["id"], paused["clarification"]["id"], " ", paused["revision"])
        ready = self.store.clarify(self.owner, run["id"], paused["clarification"]["id"], "October and November 2026", paused["revision"])
        self.assertEqual(ready["clarification"]["answer"], "October and November 2026")
        self.assertEqual(ready["original_request"], run["original_request"])
        with self.assertRaises(StoreError):
            self.store.clarify(self.owner, run["id"], paused["clarification"]["id"], "Different months", ready["revision"])

    def test_reported_executor_retry_is_private_durable_evidence(self):
        self.enable_dispatch_for_ledger_test()
        run = self.submit()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        with self.assertRaises(ValueError):
            self.store.query_failed(self.owner, run["id"], "execution_uncertain", uncertain=True, retry_count=3)
        self.assertEqual(self.store.run(self.owner, run["id"])["state"], "dispatching")
        self.store.query_failed(self.owner, run["id"], "execution_uncertain", uncertain=True, retry_count=1)
        with self.store.engine.connect() as db:
            record = db.execute(select(audit).where(audit.c.resource == run["id"],
                audit.c.action == "executor_retry_reported")).mappings().one()
            self.assertEqual(record["details"]["retry_count"], 1)
        with self.assertRaises(StoreError):
            self.store.run("other-owner", run["id"])

    def test_query_admission_budget_failure_never_dispatches(self):
        run = self.submit()
        failed = self.store.reject_pending(self.owner, run["id"], "insufficient_query_budget")
        self.assertEqual(failed["state"], "failed")
        self.assertIsNone(failed["query_fingerprint"])
        self.assertIn("No SQL was dispatched", failed["message"])

    def test_executor_deadline_evidence_is_committed_before_dispatch(self):
        self.enable_dispatch_for_ledger_test()
        run = self.submit()
        limits = {"source_expires_at_utc": "2000-01-01 00:00:00.000000", "database_timeout_seconds": 10,
                  "mcp_attempt_timeout_seconds": 12, "mcp_max_attempts": 3}
        with self.assertRaisesRegex(StoreError, "query_start_window_expired"):
            self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"], executor_limits=limits)
        self.assertIsNone(self.store.run(self.owner, run["id"])["query_fingerprint"])
        limits["source_expires_at_utc"] = (datetime.now(timezone.utc) + timedelta(seconds=25)).strftime("%Y-%m-%d %H:%M:%S.%f")
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"], executor_limits=limits)
        with self.store.engine.connect() as db:
            record = db.execute(select(audit).where(audit.c.resource == run["id"],
                audit.c.action == "executor_limits_recorded")).mappings().one()
            self.assertEqual(record["details"], limits)

    def test_conversation_configuration_requires_a_usable_query_budget(self):
        from dataclasses import replace
        from rev.revenue_agent import create_runtime

        with self.assertRaisesRegex(ValueError, "40-second query envelope"):
            create_runtime(replace(self.settings, turn_timeout_seconds=39), self.store, {})

    def test_restart_never_replays_sent_work_and_result_survives_new_store(self):
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        new = Store(self.url, testing=True, schema_name=self.schema_name)
        try:
            new.reconcile_native(self.owner, run["id"], {"id": run["id"],
                "session_id": run["conversation_id"], "user_id": self.owner, "status": "failed"})
            self.assertEqual(new.run(self.owner, run["id"])["state"], "uncertain")
            self.assertEqual(new.stop(self.owner, run["id"])["state"], "stopping")
            new.save_result(self.owner, run["id"], self.result())
            self.assertEqual(new.present_result(self.owner, run["id"])["state"], "completed")
            self.assertEqual(self.store.run(self.owner, run["id"])["result"]["rows"][0][1], "123456789.1234567")
        finally:
            new.engine.dispose()

    def test_bad_evidence_never_becomes_saved_and_partial_is_labeled(self):
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        for value in [1.2, "NaN", "Infinity", True]:
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                self.store.save_result(self.owner, run["id"], self.result(rows=[["mobile_money", value]]))
        with self.assertRaisesRegex(StoreError, "context_version_mismatch"):
            self.store.save_result(self.owner, run["id"], self.result(context_version="new-context"))
        with self.assertRaisesRegex(StoreError, "query_evidence_mismatch"):
            self.store.save_result(self.owner, run["id"], self.result(execution_evidence={"sql": "SELECT 2"}))
        with self.assertRaisesRegex(ValueError, "Executed SQL evidence"):
            self.store.save_result(self.owner, run["id"], self.result(execution_evidence={}))
        self.store.save_result(self.owner, run["id"], self.result(complete=False))
        shown = self.store.present_result(self.owner, run["id"])
        self.assertIn("Incomplete", shown["answer"])

    def test_native_projection_preserves_live_work_and_requires_saved_financial_evidence(self):
        # Native status inputs are explicit ledger tests. The real native process
        # and crash integration is qualified separately, with actual services.
        run = self.submit()
        job = {"id": run["id"], "session_id": self.chat["id"], "user_id": self.owner}
        for status in ("queued", "running", "paused"):
            self.assertEqual(self.store.reconcile_native(self.owner, run["id"],
                             {**job, "status": status})["revision"], run["revision"])
        for change in ({"id": str(uuid4())}, {"session_id": str(uuid4())}, {"user_id": "other"}):
            with self.assertRaisesRegex(StoreError, "native_job_mismatch"):
                self.store.reconcile_native(self.owner, run["id"], {**job, "status": "failed", **change})
        failed = self.store.reconcile_native(self.owner, run["id"], {**job, "status": "completed"})
        self.assertEqual(failed["state"], "failed")  # A tool error can leave native COMPLETED.
        unavailable = self.submit()
        model_error = self.store.reconcile_native(self.owner, unavailable["id"],
            {**job, "id": unavailable["id"], "status": "failed", "error": "ServiceUnavailableError"})
        self.assertEqual(model_error["error_code"], "model_unavailable")
        self.assertIsNone(model_error["query_fingerprint"])
        self.assertIn("No revenue query was sent", model_error["message"])
        sent = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, sent["id"], "SELECT 1", sent["revision"])
        state = self.store.reconcile_native(self.owner, sent["id"],
            {**job, "id": sent["id"], "status": "cancelled"})
        self.assertEqual(state["state"], "uncertain")  # Native cancel does not confirm Doris stopped.
        self.assertEqual(self.store.reconcile_native(self.owner, sent["id"],
            {**job, "id": sent["id"], "status": "failed"})["revision"], state["revision"])

    def test_deadline_includes_queue_wait_and_never_claims_external_cancellation(self):
        run = self.submit()
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == run["id"]).values(execution_accepted_at=now() - 121))
        state = self.store.expire(self.owner, run["id"], 120)
        self.assertEqual((state["state"], state["error_code"]), ("failed", "turn_deadline_exceeded"))
        sent = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, sent["id"], "SELECT 1", sent["revision"])
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == sent["id"]).values(execution_accepted_at=now() - 121))
        uncertain = self.store.expire(self.owner, sent["id"], 120)
        self.assertEqual(uncertain["state"], "uncertain")
        self.assertEqual(self.store.expire(self.owner, sent["id"], 120)["revision"], uncertain["revision"])

    def test_clarification_wait_is_not_execution_and_answer_gets_fresh_budget(self):
        run = self.submit()
        asked = self.store.ask_clarification(self.owner, run["id"], "Which period?", "period", [
            {"label": "October", "value": "october"}, {"label": "November", "value": "november"}])
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == run["id"]).values(execution_accepted_at=now() - 1000))
        self.assertEqual(self.store.expire(self.owner, run["id"], 120)["state"], "clarifying")
        ready = self.store.clarify(self.owner, run["id"], asked["clarification"]["id"], "November", asked["revision"])
        self.assertGreaterEqual(ready["execution_accepted_at"], now() - 1)
        self.assertEqual(self.store.expire(self.owner, run["id"], 120)["state"], "ready")

    def test_deadline_preserves_saved_result_and_dispatch_rejects_expired_work(self):
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == run["id"]).values(execution_accepted_at=now() - 121))
        with self.assertRaisesRegex(StoreError, "turn_deadline_exceeded"):
            self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        self.store.expire(self.owner, run["id"], 120)
        saved = self.submit()
        self.store.dispatch(self.owner, saved["id"], "SELECT 1", saved["revision"])
        self.store.save_result(self.owner, saved["id"], self.result())
        with self.store.engine.begin() as db:
            db.execute(update(runs).where(runs.c.id == saved["id"]).values(execution_accepted_at=now() - 121))
        self.assertEqual(self.store.expire(self.owner, saved["id"], 120)["state"], "completed")

    def test_version_one_migration_preserves_history_and_requires_explicit_upgrade(self):
        old_schema = "revenue_migration_" + uuid4().hex
        with self.admin.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{old_schema}"'))
        old = Store(self.url, testing=True, schema_name=old_schema)
        try:
            old.migrate()
            chat = old.create_conversation(self.owner)
            run = old.submit(self.owner, chat["id"], str(uuid4()), "Saved request", release="old", context_version="old")
            with old.engine.begin() as db:
                db.execute(text("ALTER TABLE revenue_runs DROP COLUMN execution_accepted_at"))
                db.execute(text("UPDATE revenue_schema SET version=1"))
            with self.assertRaisesRegex(RuntimeError, "migration"):
                old.ping()
            old.migrate()
            old.migrate()  # Explicit migration is repeatable.
            restored = old.run(self.owner, run["id"])
            self.assertEqual(restored["original_request"], "Saved request")
            self.assertEqual(restored["execution_accepted_at"], run["created_at"])
        finally:
            old.engine.dispose()
            with self.admin.begin() as db:
                db.execute(text(f'DROP SCHEMA "{old_schema}" CASCADE'))

    def test_native_queued_cancellation_is_durable_private_and_does_not_dispatch(self):
        from agno.db.postgres import PostgresDb
        from rev.native_runtime import NativeRuntime, RevenueAgent, provision_native

        # Real native PostgreSQL queue/persistence. The worker is deliberately
        # not started: cancelling unclaimed work requires no inference provider.
        database = PostgresDb(db_engine=self.store.engine, db_schema=self.schema_name, create_schema=False)
        provision_native(database)
        agent = RevenueAgent(ledger=self.store, db=database, id="queued-control-test", telemetry=False)
        runtime = NativeRuntime(agent, release="test-release", context_version="test-context")
        run = self.submit()

        async def verify():
            await runtime._ensure_ticket(run)
            self.assertEqual(database.get_job(run["id"])["status"], "queued")
            with self.assertRaisesRegex(StoreError, "not_found"):
                await runtime.cancel("another-owner", run["id"])
            self.assertEqual(database.get_job(run["id"])["status"], "queued")
            state = await runtime.cancel(self.owner, run["id"])
            native = database.get_job(run["id"])
            self.assertEqual(state["state"], "cancelled")
            self.assertEqual((native["status"], native["attempt"]), ("cancelled", 0))
            self.assertIsNone(state["query_fingerprint"])
            # Repeating the original HTTP request identifier cannot create more work.
            duplicate = self.store.submit(self.owner, self.chat["id"], run["request_id"], run["original_request"],
                                          release="test-release", context_version="test-context")
            self.assertEqual(duplicate["id"], run["id"])
            self.assertEqual(duplicate["state"], "cancelled")

        asyncio.run(verify())

    def test_native_unavailable_dependencies_reject_before_inference_and_keep_clarification(self):
        from agno.db.postgres import PostgresDb
        from agno.exceptions import RunCancelledException
        from rev.native_runtime import NativeRuntime, RevenueAgent, provision_native

        database = PostgresDb(db_engine=self.store.engine, db_schema=self.schema_name, create_schema=False)
        provision_native(database)
        agent = RevenueAgent(ledger=self.store, db=database, id="outage-control-test", telemetry=False)
        runtime = NativeRuntime(agent, release="test-release", context_version="test-context")
        self.enable_dispatch_for_ledger_test()
        run = self.submit()

        async def verify():
            with self.assertRaises(RunCancelledException):
                await agent.arun("Revenue?", run_id=run["id"], session_id=self.chat["id"], user_id=self.owner)
            rejected = self.store.run(self.owner, run["id"])
            self.assertEqual(rejected["error_code"], "query_dependencies_unqualified")
            self.assertIsNone(rejected["query_fingerprint"])
            other = self.submit()
            asked = self.store.ask_clarification(self.owner, other["id"], "Which months?", "period", [], allow_free_text=True)
            with self.assertRaisesRegex(StoreError, "query_dependencies_unqualified"):
                await runtime.clarify(self.owner, other["id"], asked["clarification"]["id"], "October and November", asked["revision"])
            self.assertFalse(self.store.run(self.owner, other["id"])["clarification"]["consumed"])
            self.assertIsNone(database.get_job(other["id"]))
            runtime.ready = True
            self.store.set_queries_enabled(self.owner, False)
            with self.assertRaisesRegex(StoreError, "query_dependencies_unqualified"):
                await runtime.clarify(self.owner, other["id"], asked["clarification"]["id"], "October and November", asked["revision"])
            self.assertFalse(self.store.run(self.owner, other["id"])["clarification"]["consumed"])

        asyncio.run(verify())

    def test_auth_csrf_expiry_and_no_browser_identity(self):
        self.assertEqual(self.client.get("/api/conversations").status_code, 401)
        headers = self.login()
        self.assertEqual(self.client.post("/api/conversations", json={}, headers={"Origin": self.settings.origin}).status_code, 403)
        self.assertEqual(self.client.post("/api/conversations", json={}, headers={**headers, "Origin": "https://evil.invalid"}).status_code, 403)
        response = self.client.post("/api/conversations", json={"owner": "admin"}, headers=headers)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("admin", response.text)
        with self.store.engine.begin() as db:
            db.execute(update(sessions).where(sessions.c.owner == self.owner).values(expires_at=0))
        self.assertEqual(self.client.get("/api/conversations").status_code, 401)

    def test_cross_owner_every_resource_and_private_event_stream(self):
        headers = self.login()
        other = self.store.create_conversation("someone-else")
        run = self.store.submit("someone-else", other["id"], str(uuid4()), "Private request",
                                release="r", context_version="c", blocked_reason="Not connected")
        paths = [f"/api/conversations/{other['id']}", *[
            f"/api/runs/{run['id']}{suffix}" for suffix in ("", "/result", "/export", "/events")]]
        for path in paths:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("Private request", response.text)
        self.assertEqual(self.client.post(f"/api/runs/{run['id']}/stop", headers=headers).status_code, 404)
        self.assertEqual(self.client.post(f"/api/runs/{run['id']}/clarification", headers=headers, json={
            "clarification_id": str(uuid4()), "answer": "yes", "revision": 0}).status_code, 404)
        with self.store.engine.connect() as db:
            denied = db.execute(select(audit).where(audit.c.owner == self.owner,
                                                    audit.c.action == "access_denied")).mappings().all()
        self.assertGreaterEqual(len(denied), len(paths) + 2)
        self.assertTrue(all(r["details"]["code"] == "not_found" for r in denied))
        self.assertTrue(all(len(r["resource"]) == 64 for r in denied))

    def test_blocked_submission_dedup_refresh_events_and_history(self):
        headers = self.login()
        body = {"request_id": str(uuid4()), "message": "<script>alert('data')</script>"}
        url = f"/api/conversations/{self.chat['id']}/runs"
        run = self.client.post(url, json=body, headers=headers).json()
        self.assertEqual(run["state"], "blocked")
        self.assertIsNone(run["answer"])
        self.assertEqual(self.client.post(url, json=body, headers=headers).json()["id"], run["id"])
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}").json()["id"], run["id"])
        stream = self.client.get(f"/api/runs/{run['id']}/events")
        self.assertIn("event: status", stream.text)
        replay = self.client.get(f"/api/runs/{run['id']}/events", headers={"Last-Event-ID": "0"})
        self.assertNotIn("event: status", replay.text)
        self.assertIn("event: snapshot", replay.text)
        self.assertEqual(len(self.store.conversation(self.owner, self.chat["id"])["runs"]), 1)

    def test_export_escapes_formula_cells_and_includes_completeness(self):
        self.login()
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        self.store.save_result(self.owner, run["id"], self.result(rows=[["=HYPERLINK(\"evil\")", "-123.0000000"]], complete=False))
        response = self.client.get(f"/api/runs/{run['id']}/export")
        self.assertEqual(response.status_code, 200)
        self.assertIn("INCOMPLETE", response.text)
        self.assertIn("'=HYPERLINK", response.text)
        self.assertIn("'-123.0000000", response.text)

    def test_web_liveness_readiness_security_headers_no_debug_routes(self):
        self.assertEqual(self.client.get("/health/live").status_code, 200)
        ready = self.client.get("/health/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.json()["persistence"], "available")
        self.assertEqual(ready.json()["query_execution"], "unqualified")
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        for path in ("/docs", "/redoc", "/openapi.json", "/agents"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.get("/admin").status_code, 401)
        self.assertEqual(self.client.get("/api/session", headers={"Host": "evil.invalid"}).status_code, 400)

    def test_thirty_daily_rows_paginate_without_new_dispatch_and_chart_uses_all_rows(self):
        self.login()
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        rows = [[(date(2026, 11, 1) + timedelta(days=i)).isoformat(), f"{i + 1}.1234567"] for i in range(30)]
        evidence = self.result(columns=["revenue_date", "net_revenue"], column_types=["date", "decimal"],
                               rows=rows, execution_evidence={"sql": "SELECT 1", "rows": rows})
        self.store.save_result(self.owner, run["id"], evidence)
        self.store.present_result(self.owner, run["id"])
        original_revision = self.store.run(self.owner, run["id"])["revision"]
        for offset in (0, 10, 20):
            response = self.client.get(f"/api/runs/{run['id']}/result?offset={offset}&limit=10")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rows"], rows[offset:offset + 10])
            self.assertEqual(response.json()["total_rows"], 30)
            self.assertNotIn("execution_evidence", response.json())
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/result?limit=30").json()["rows"], rows)
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/result?limit=100").json()["rows"], rows)
        chart = self.client.get(f"/api/runs/{run['id']}/daily-series").json()
        self.assertEqual(len(chart["points"]), 30)
        self.assertEqual(chart["points"][-1]["value"], "30.1234567")
        snapshot = self.client.get(f"/api/runs/{run['id']}").json()
        self.assertNotIn("rows", snapshot["result"])
        self.assertNotIn("execution_evidence", snapshot["result"])
        headers = {"Origin": self.settings.origin, "X-CSRF-Token": self.csrf}
        duplicate = self.client.post(f"/api/conversations/{self.chat['id']}/runs", headers=headers,
            json={"request_id": run["request_id"], "message": run["original_request"]}).json()
        self.assertEqual(duplicate["id"], run["id"])
        self.assertNotIn("execution_evidence", duplicate["result"])
        stopped = self.client.post(f"/api/runs/{run['id']}/stop", headers=headers).json()
        self.assertNotIn("rows", stopped["result"])
        self.assertNotIn("execution_evidence", stopped["result"])
        self.assertNotIn('"execution_evidence"', self.client.get(f"/api/runs/{run['id']}/events").text)
        self.assertEqual(self.store.run(self.owner, run["id"])["revision"], original_revision)
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/result?limit=1001").status_code, 422)
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/result?offset=-1").status_code, 422)

    def test_partial_daily_results_have_no_chart_and_chart_enforces_ownership(self):
        self.login()
        run = self.submit()
        self.enable_dispatch_for_ledger_test()
        self.store.dispatch(self.owner, run["id"], "SELECT 1", run["revision"])
        self.store.save_result(self.owner, run["id"], self.result(complete=False))
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/daily-series").status_code, 409)
        token, _ = self.store.new_session("different-owner", 3600)
        from rev.revenue_app import COOKIE
        self.client.cookies.clear()
        self.client.cookies.set(COOKIE, token)
        self.assertEqual(self.client.get(f"/api/runs/{run['id']}/daily-series").status_code, 404)

    def test_production_refuses_development_login_and_config_has_no_secrets_repr(self):
        with self.assertRaises(ValueError):
            Settings(database_url=self.url, environment="production", dev_identity=True,
                     dev_login_key="x" * 40, origin="https://internal.example")
        self.assertNotIn(self.settings.dev_login_key, repr(self.settings))
        from sqlalchemy.engine import make_url
        production_url = make_url(self.url).update_query_dict({"sslmode":"verify-full"}).render_as_string(hide_password=False)
        production = Settings(database_url=production_url, environment="production", origin="https://internal.example")
        with TestClient(create_app(production, self.store), base_url=production.origin) as client:
            response = client.post("/auth/development", headers={"Origin": production.origin})
            self.assertEqual(response.status_code, 404)
            self.assertEqual(client.get("/api/conversations").status_code, 503)

    def test_chunked_and_declared_body_limits_and_approved_turn_cap(self):
        headers = self.login()
        for body in (b"x" * 40_001, iter([b"x" * 20_000, b"x" * 20_001])):
            response = self.client.post("/api/conversations", content=body, headers=headers)
            self.assertEqual(response.status_code, 413, response.text)
        self.assertEqual(self.settings.turn_timeout_seconds, 120)
        with self.assertRaises(ValueError):
            Settings(database_url=self.url, dev_identity=True, dev_login_key="k" * 40,
                     turn_timeout_seconds=121)


if __name__ == "__main__":
    unittest.main()
