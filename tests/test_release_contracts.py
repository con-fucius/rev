"""Real cryptographic verification, OTel transport failure and PostgreSQL controls.

No IdP, monitoring backend or model integration is claimed by these local tests.
"""
import copy
import json
import logging
import time
import unittest
from pathlib import Path
from uuid import uuid4

import jwt
import sqlglot
from sqlglot import exp
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text

from rev.app_config import Settings
from rev.app_store import Store, StoreError, audit
from rev.business_context import load_package, schema_matches, validate_package
from rev.identity import IdentityVerifier
from rev.observability import Telemetry
from rev.report_query import AnalysisPlan, prepare_analysis
from rev.revenue_app import create_app
from tests.test_business_context import test_directory


class ReleaseContracts(unittest.TestCase):
    def test_recent_stage_observations_are_bounded_and_exclude_exception_content(self):
        telemetry = Telemetry(Settings(database_url="postgresql+psycopg://unused/unused",
            dev_identity=True, dev_login_key="x"*32))
        for _ in range(110):
            with telemetry.span("query"):
                pass
        for _ in range(110):
            with telemetry.span("http"):
                pass
            with telemetry.span("recovery"):
                pass
        self.assertTrue(all(item["stage"] == "query" for item in telemetry.recent()))
        try:
            with telemetry.span("query", "run-correlation"):
                raise ValueError("Sensitive SQL, financial values and credentials")
        except ValueError:
            pass
        recent = telemetry.recent()
        self.assertEqual(len(recent), 30)
        self.assertEqual(recent[-1]["outcome"], "failed")
        self.assertEqual(recent[-1]["run_id"], "run-correlation")
        self.assertNotIn("Sensitive", json.dumps(recent))
        self.assertTrue(all(set(item) == {"stage", "run_id", "outcome", "duration_ms", "finished_at"} for item in recent))

    def test_doris_projection_types_are_verified_without_silent_decimal_truncation(self):
        package,_=load_package()
        columns=package["context"]["columns"]
        rows=[{"Field":name,"Type":spec["type"].lower().replace("datetimev2","datetime")} for name,spec in columns.items()]
        self.assertTrue(schema_matches(columns,rows))
        self.assertFalse(schema_matches(columns,rows[:-1]))
        changed=copy.deepcopy(rows)
        changed[-1]["Type"]="decimal(30,9)"
        self.assertFalse(schema_matches(columns,changed))
        package["context"]["columns"]["net_revenue"]["type"]="DECIMAL(30,9)"
        with self.assertRaisesRegex(ValueError,"unsupported_revenue_semantics"):
            validate_package(package)
    def test_signed_identity_rejects_expiry_wrong_issuer_audience_subject_and_signature(self):
        key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),"kid":"test-key","use":"sig","alg":"RS256"}
        with test_directory() as directory:
            path = Path(directory)/"public-jwks.json"
            path.write_text(json.dumps({"keys":[jwk]}))
            settings = Settings(database_url="postgresql+psycopg://localhost/test",origin="https://revenue.test",
                identity_issuer="https://identity.test",identity_audience="revenue",identity_jwks_path=path,
                allowed_subjects=("authorized-user",))
            verifier = IdentityVerifier(settings)
            claims = {"iss":settings.identity_issuer,"aud":"revenue","sub":"authorized-user","iat":int(time.time()),"exp":int(time.time())+300}
            def token(changes=None):
                return jwt.encode({**claims,**(changes or {})},key,algorithm="RS256",headers={"kid":"test-key"})
            self.assertEqual(verifier.subject({"authorization":"Bearer "+token()}),"authorized-user")
            for changes in ({"iss":"https://wrong.test"},{"aud":"wrong"},{"sub":"other"},{"exp":int(time.time())-10},{"iat":int(time.time())+60}):
                with self.subTest(changes=changes),self.assertRaises(StoreError):
                    verifier.subject({"authorization":"Bearer "+token(changes)})
            pieces = token().split(".")
            pieces[2] = ("A" if pieces[2][0]!="A" else "B")+pieces[2][1:]
            with self.assertRaises(StoreError):
                verifier.subject({"authorization":"Bearer "+".".join(pieces)})
            with self.assertRaises(StoreError):
                verifier.subject({"x-user-id":"authorized-user"})
            path.write_text(json.dumps({"keys":[{**jwk,"d":"private-material"}]}))
            with self.assertRaisesRegex(ValueError,"public keys"):
                IdentityVerifier(settings)

    def test_renamed_columns_and_unverified_load_do_not_inherit_fixture_assumptions(self):
        package,_ = load_package()
        package = copy.deepcopy(package)
        context = package["context"]
        rename = {"revenue_date":"recognition_day","net_revenue":"net_amount","inserted_at":"loaded_at"}
        context["columns"] = {rename.get(k,k):v for k,v in context["columns"].items()}
        context["metric"]["formula"] = "SUM(net_amount)"
        context["binding"] = {"date":"recognition_day","amount":"net_amount","watermark":"loaded_at"}
        context.pop("fixture")
        context["load"] = {"mode":"observed","note":"Completeness is not independently established."}
        package,_ = validate_package(package)
        plan = AnalysisPlan(sql="SELECT SUM(net_amount) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            periods=[{"start":"2026-11-01","end_exclusive":"2026-12-01"}],
            columns=[{"name":"revenue","label":"Revenue","kind":"decimal","unit":"KES"}])
        prepared = prepare_analysis(plan,content={"package":package,"version":"test"})
        self.assertIn("recognition_day >=",prepared["sql"])
        tree = sqlglot.parse_one(prepared["sql"],read="doris")
        self.assertIn("net_amount",{node.this.name for node in tree.find_all(exp.Count) if isinstance(node.this,exp.Column)})
        self.assertIn("loaded_at",{node.this.name for node in tree.find_all(exp.Min) if isinstance(node.this,exp.Column)})
        self.assertIsNone(prepared["expected_source_rows"])
        context = package["context"]
        context["load"]["complete_through"] = "2026-12-03"
        with self.assertRaisesRegex(ValueError,"observed_load"):
            validate_package(package)

    def test_real_export_connection_failure_is_bounded_and_loss_visible(self):
        settings = Settings(database_url="postgresql+psycopg://localhost/test",origin="https://revenue.test",
            otlp_endpoint="https://127.0.0.1:1/v1/traces")
        telemetry = Telemetry(settings)
        began = time.monotonic()
        try:
            for _ in range(600):
                with telemetry.span("model"):
                    pass
            self.assertLess(time.monotonic()-began,1)
            status = telemetry.status()
            self.assertGreater(status["dropped_spans"],0)
            self.assertLessEqual(status["queued_spans"],256)
            self.assertNotIn("prompt",telemetry.prometheus())
            logger = logging.getLogger("agno")
            self.assertTrue(any(isinstance(handler,logging.NullHandler) for handler in logger.handlers))
        finally:
            began = time.monotonic()
            telemetry.shutdown()
            self.assertLess(time.monotonic()-began,3)
        final = telemetry.status()
        self.assertGreater(final["failed_spans"]+final["dropped_spans"]+final["shutdown_unconfirmed_spans"],0)


class ReleasePersistence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Settings.from_env()
        cls.schema = "revenue_release_"+uuid4().hex
        cls.engine = create_engine(cls.base.database_url,hide_parameters=True)
        with cls.engine.begin() as db:
            db.execute(text('CREATE SCHEMA "'+cls.schema+'"'))
        cls.store = Store(cls.base.database_url,testing=True,schema_name=cls.schema)
        cls.store.migrate()

    @classmethod
    def tearDownClass(cls):
        cls.store.engine.dispose()
        with cls.engine.begin() as db:
            db.execute(text('DROP SCHEMA "'+cls.schema+'" CASCADE'))
        cls.engine.dispose()

    def test_service_operations_are_admin_only_bounded_and_content_free(self):
        owner = "private-"+uuid4().hex
        for _ in range(21):
            chat = self.store.create_conversation(owner)
            self.store.submit(owner, chat["id"], str(uuid4()), "CONFIDENTIAL QUESTION",
                release="operations-test", blocked_reason="Queries unavailable",
                traceparent="00-"+"1"*32+"-"+"2"*16+"-01")
        settings = Settings(database_url=self.base.database_url, dev_identity=True,
            dev_subject=owner, dev_login_key="local-test-only-"+"x"*32)
        with TestClient(create_app(settings, self.store), base_url=settings.origin,
                        client=("127.0.0.1", 1234)) as client:
            response = client.post("/auth/development", headers={"Origin": settings.origin,
                "Authorization": "Bearer "+settings.dev_login_key})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(client.get("/api/admin/services").status_code, 403)
        admin = Settings(database_url=self.base.database_url, dev_identity=True,
            dev_subject="operations-admin", dev_login_key="local-test-only-"+"x"*32,
            content_admins=("operations-admin",))
        with TestClient(create_app(admin, self.store), base_url=admin.origin,
                        client=("127.0.0.1", 1234)) as client:
            client.post("/auth/development", headers={"Origin": admin.origin,
                "Authorization": "Bearer "+admin.dev_login_key})
            response = client.get("/api/admin/services")
            self.assertEqual(response.status_code, 200)
            value = response.json()
            self.assertEqual(len(value["recent_runs"]), 20)
            self.assertNotIn("CONFIDENTIAL", response.text)
            self.assertNotIn(owner, response.text)
            self.assertNotIn(admin.dev_login_key, response.text)
            self.assertTrue(all(set(row) == {"id", "state", "created_at", "updated_at", "release",
                "context_version", "error_code", "query_fingerprint", "trace_id"} for row in value["recent_runs"]))
            self.assertTrue(all(row["trace_id"] == "1"*32 for row in value["recent_runs"]))

    def test_scoped_diagnostic_grant_revoke_expiry_and_audit(self):
        subject = "diagnostic-reader"
        chat = self.store.create_conversation("evidence-owner")
        run = self.store.submit("evidence-owner",chat["id"],str(uuid4()),"Private request",release="test",blocked_reason="test")
        settings = Settings(database_url=self.base.database_url,dev_identity=True,dev_subject=subject,
            dev_login_key="local-test-only-"+"x"*32,content_admins=(subject,),diagnostic_users=(subject,))
        with TestClient(create_app(settings,self.store),base_url=settings.origin,client=("127.0.0.1",1234)) as client:
            login = client.post("/auth/development",headers={"Origin":settings.origin,"Authorization":"Bearer "+settings.dev_login_key})
            self.assertEqual(login.status_code,200)
            path = "/api/diagnostics/runs/"+run["id"]
            self.assertEqual(client.get(path).status_code,403)
            self.store.diagnostic_access(subject,run["id"],actor="deployment-operator",seconds=30,reason="Investigate selected run")
            response = client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertNotIn("original_request",response.json())
            self.assertEqual(client.get('/api/runs/'+run['id']).status_code,404)
            self.store.diagnostic_access(subject,run["id"],actor="deployment-operator",seconds=0,reason="Investigation complete")
            self.assertEqual(client.get(path).status_code,403)
            self.store.diagnostic_access(subject,run["id"],actor="deployment-operator",seconds=1,reason="Expiry qualification")
            time.sleep(1.1)
            self.assertEqual(client.get(path).status_code,403)
        with self.store.engine.connect() as db:
            reads = db.execute(select(audit).where(audit.c.action=="diagnostic_accessed",audit.c.resource==run["id"])).all()
            self.assertEqual(len(reads),1)

    def test_actual_sdk_random_trace_flag_is_persisted_without_blocking_acceptance(self):
        settings = Settings(database_url=self.base.database_url,origin="https://revenue.test",
            otlp_endpoint="https://127.0.0.1:1/v1/traces")
        telemetry = Telemetry(settings)
        try:
            chat = self.store.create_conversation("trace-qualification")
            with telemetry.span("queue_accept"):
                carrier = telemetry.carrier()
                run = self.store.submit("trace-qualification",chat["id"],str(uuid4()),"Revenue?",release="test",traceparent=carrier)
            self.assertEqual(run["context"]["traceparent"],carrier)
            self.assertEqual(run["state"],"accepted")
            self.assertIsNone(run["query_fingerprint"])
        finally:
            telemetry.shutdown()

    def test_metrics_are_separately_protected_and_do_not_expose_records(self):
        settings = Settings(database_url=self.base.database_url,origin="https://revenue.test",metrics_key="m"*32)
        with TestClient(create_app(settings,self.store),base_url=settings.origin) as client:
            self.assertEqual(client.get('/metrics').status_code,404)
            response = client.get('/metrics',headers={"Authorization":"Bearer "+settings.metrics_key})
            self.assertEqual(response.status_code,200)
            self.assertIn("revenue_trace_enabled 0",response.text)
            self.assertNotIn("owner",response.text)
            self.assertNotIn("Bearer",response.text)

    def test_verified_upstream_identity_secure_cookie_csrf_and_cross_user_isolation(self):
        key = rsa.generate_private_key(public_exponent=65537,key_size=2048)
        public = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())),"kid":"integration-key","alg":"RS256"}
        with test_directory() as directory:
            path = Path(directory)/"public-jwks.json"
            path.write_text(json.dumps({"keys":[public]}))
            settings = Settings(database_url=self.base.database_url,origin="https://revenue.test",
                identity_issuer="https://identity.test",identity_audience="revenue",identity_jwks_path=path,
                allowed_subjects=("crypto-owner-a","crypto-owner-b"))
            def headers(subject):
                token = jwt.encode({"iss":settings.identity_issuer,"aud":"revenue","sub":subject,
                    "iat":int(time.time()),"exp":int(time.time())+300},key,algorithm="RS256",headers={"kid":"integration-key"})
                return {"Authorization":"Bearer "+token,"Origin":settings.origin}
            with TestClient(create_app(settings,self.store),base_url=settings.origin) as client:
                self.assertEqual(client.get('/api/session',headers={"x-user-id":"crypto-owner-a"}).status_code,401)
                auth = headers("crypto-owner-a")
                response = client.get('/api/session',headers=auth)
                self.assertEqual(response.status_code,200)
                cookie = response.headers['set-cookie']
                self.assertTrue(all(part in cookie for part in ('__Host-revenue_session=','HttpOnly','Secure','SameSite=strict','Path=/')))
                self.assertFalse(response.json()['development'])
                self.assertEqual(client.post('/api/conversations',headers=auth,json={}).status_code,403)
                csrf = response.json()['csrf']
                created = client.post('/api/conversations',headers={**auth,"X-CSRF-Token":csrf},json={})
                self.assertEqual(created.status_code,200)
                chat = created.json()['id']
                other = headers("crypto-owner-b")
                swapped = client.get('/api/session',headers=other)
                self.assertEqual(swapped.json()['subject'],"crypto-owner-b")
                self.assertEqual(client.get('/api/conversations/'+chat,headers=other).status_code,404)
                self.assertEqual(client.post('/auth/development',headers={**other,"X-CSRF-Token":swapped.json()['csrf']}).status_code,404)
