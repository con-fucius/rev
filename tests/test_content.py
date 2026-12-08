"""Content validation and real PostgreSQL/ASGI authorization; no model is simulated."""

import copy
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text, update

from rev.app_config import Settings
from rev.app_store import Store, StoreError, audit, content_versions
from rev.business_context import configured_package, load_package, validate_package
from rev.report_query import AnalysisPlan, prepare_analysis
from rev.revenue_app import create_app


class ContentValidation(unittest.TestCase):
    def test_configured_source_uses_live_schema_without_fictional_load_or_categories(self):
        table = {'catalog': 'internal', 'database': 'company', 'name': 'daily'}
        rows = [{'Field': 'id_date', 'Type': 'int'}, {'Field': 'ds_pay_type', 'Type': 'text'},
                {'Field': 'revn_type', 'Type': 'text'}, {'Field': 'revn_sub_type', 'Type': 'text'},
                {'Field': 'net_revenue', 'Type': 'decimal(38,7)'}, {'Field': 'inserted_at', 'Type': 'datetimev2(6)'}]
        package = configured_package(table, rows)
        context = package['context']
        self.assertEqual(context['date_encoding'], 'yyyymmdd')
        self.assertEqual(context['binding'], {'date': 'id_date', 'amount': 'net_revenue', 'watermark': 'inserted_at'})
        self.assertEqual(context['load']['mode'], 'observed')
        self.assertNotIn('fixture', context)
        self.assertNotIn('watermark', context['load'])
        self.assertNotIn('values', context['columns']['revn_type'])
        self.assertFalse(context['synthetic'])
        self.assertEqual(context['metric']['formula'], 'SUM(net_revenue)')
        self.assertEqual(context['version'], configured_package(table, rows)['context']['version'])
        renamed = [{'Field': 'calendar', 'Type': 'date'}, {'Field': 'amount', 'Type': 'decimal(38,7)'},
                   {'Field': 'loaded', 'Type': 'datetimev2(6)'}]
        binding = {'date': 'calendar', 'amount': 'amount', 'watermark': 'loaded'}
        other = configured_package({**table, 'name': 'another'}, renamed, binding=binding)
        self.assertEqual(other['context']['date_encoding'], 'date')
        self.assertNotEqual(other['context']['version'], context['version'])
        with self.assertRaises(ValueError):
            configured_package(table, rows+[rows[0]])
        with self.assertRaises(ValueError):
            configured_package(table, rows, date_encoding='epoch')

    def test_integer_calendar_binding_is_explicit_and_physical_filters_remain_numeric(self):
        package, _ = load_package()
        context = package['context']
        context['table'].update(database='date_binding_test', name='renamed_daily')
        context['columns'] = {'report_key': {'type': 'INT'}, 'amount_value': {'type': 'DECIMAL(38,7)'},
                              'load_mark': {'type': 'DATETIMEV2(6)'}}
        context['binding'] = {'date': 'report_key', 'amount': 'amount_value', 'watermark': 'load_mark'}
        context['metric']['formula'] = 'SUM(amount_value)'
        with self.assertRaisesRegex(ValueError, 'unsupported_revenue_semantics'):
            validate_package(package)
        context['date_encoding'] = 'yyyymmdd'
        package, version = validate_package(package)
        plan = AnalysisPlan.model_validate({'sql': 'SELECT report_key AS revenue_date, SUM(amount_value) AS net_revenue '
            'FROM internal.date_binding_test.renamed_daily GROUP BY report_key ORDER BY revenue_date',
            'periods': [{'start': '2026-12-15', 'end_exclusive': '2027-01-15'}],
            'columns': [{'name': 'revenue_date', 'label': 'Day', 'kind': 'date'},
                        {'name': 'net_revenue', 'label': 'Revenue', 'kind': 'decimal', 'unit': 'KES'}]})
        result = prepare_analysis(plan, content={'package': package, 'version': version})
        self.assertIn('report_key >= 20261215', result['sql'])
        self.assertIn('report_key < 20270115', result['sql'])
        self.assertIn('STR_TO_DATE', result['sql'])
        self.assertIn('__ra_bad_dates', result['sql'])
        self.assertEqual(result['date_encoding'], 'yyyymmdd')
        context = package['context']
        for invalid in ('epoch', 'YYYYMMDD', 'guess'):
            context['date_encoding'] = invalid
            with self.assertRaisesRegex(ValueError, 'unsupported_date_encoding'):
                validate_package(package)

    def test_supporting_text_character_byte_and_control_limits(self):
        package, _ = load_package()
        package["supporting_text"] = "x" * 12_000
        validate_package(package)
        package["supporting_text"] += "x"
        with self.assertRaises(ValueError):
            validate_package(package)
        package["supporting_text"] = "\U0001f4c4" * 7000
        with self.assertRaisesRegex(ValueError, "content_size_exceeded"):
            validate_package(package)
        for control in ("\x00", "\x01", "\x0b", "\x7f"):
            package["supporting_text"] = "Business guidance" + control
            with self.subTest(control=repr(control)), self.assertRaisesRegex(ValueError, "invalid_supporting_text"):
                validate_package(package)
        package["supporting_text"] = "# Guidance\r\n\tRevenue definitions: \u00e9, \u6c34.\n"
        validate_package(package)

    def test_invalid_reference_calculations_credentials_and_size_are_rejected(self):
        original, _ = load_package()
        for change in ("sum", "credentials", "size", "field", "complete", "fiscal", "period"):
            package = copy.deepcopy(original)
            if change == "sum":
                package["reference_cases"]["cases"][0]["expected_sum"] = "999"
            elif change == "credentials":
                package["supporting_text"] = "Bearer " + "canary_not_a_real_key_" * 3
            elif change == "size":
                package["supporting_text"] = "x" * 32_001
            elif change == "field":
                package["context"]["execute_script"] = "arbitrary.py"
            elif change == "complete":
                package["reference_cases"]["cases"][4]["complete"] = True
            elif change == "fiscal":
                package["reference_cases"]["cases"][6]["expected_fiscal_year_start"] = "2026-01-01"
            else:
                package["reference_cases"]["cases"][7]["expected_end_exclusive"] = "2026-12-05"
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_package(package)


class ContentIntegration(unittest.TestCase):
    def setUp(self):
        self.base = Settings.from_env()
        self.schema = "revenue_content_test_" + uuid4().hex
        self.engine = create_engine(self.base.database_url, hide_parameters=True)
        with self.engine.begin() as db:
            db.execute(text('CREATE SCHEMA "' + self.schema + '"'))
        self.store = Store(self.base.database_url, testing=True, schema_name=self.schema)
        self.store.migrate()
        self.seed = self.store.content()
        self.owner = "content-admin"

    def tearDown(self):
        self.store.engine.dispose()
        with self.engine.begin() as db:
            db.execute(text('DROP SCHEMA "' + self.schema + '" CASCADE'))
        self.engine.dispose()

    def package(self, note="Approved synthetic development guidance."):
        package = copy.deepcopy(self.seed["package"])
        package["supporting_text"] = note
        return package

    def test_supporting_markdown_roundtrip_activation_and_structured_contract(self):
        material = "# Approved knowledge\n\nRevenue context: \u00e9, \u6c34.\n|Term|Meaning|\n|---|---|\n|Reversal|Reduces revenue|\n<script>not executable</script>"
        package = self.package(material)
        version = self.store.import_content(self.owner, package)
        saved = self.store.content(version)["package"]
        self.assertEqual(saved["supporting_text"], material)
        self.assertEqual(saved["context"], self.seed["package"]["context"])
        self.assertEqual(saved["reference_cases"], self.seed["package"]["reference_cases"])
        self.assertEqual(self.store.content()["version"], self.seed["version"])
        self.store.activate_content(self.owner, version, self.seed["version"])
        self.assertEqual(self.store.content()["package"]["supporting_text"], material)
        self.store.activate_content(self.owner, self.seed["version"], version)
        self.assertEqual(self.store.content()["package"], self.seed["package"])

    def test_import_is_deduplicated_persistent_and_does_not_activate(self):
        version = self.store.import_content(self.owner, self.package())
        self.assertEqual(version, self.store.import_content(self.owner, self.package()))
        self.assertEqual(self.store.content()["version"], self.seed["version"])
        other = Store(self.base.database_url, testing=True, schema_name=self.schema)
        try:
            self.assertEqual(other.content(version)["package"], self.package())
            other.migrate()
            self.assertEqual(other.content()["version"], self.seed["version"])
        finally:
            other.engine.dispose()
        with self.store.engine.connect() as db:
            self.assertEqual(len(db.execute(select(audit).where(audit.c.action == "content_imported")).all()), 1)
        changed = self.package()
        changed["context"]["table"]["database"] = "other_database"
        with self.assertRaisesRegex(ValueError, "deployment_contract"):
            self.store.import_content(self.owner, changed)

    def test_concurrent_activation_conflicts_and_rollback_restores_existing_version(self):
        versions = [self.store.import_content(self.owner, self.package(note)) for note in ("First.", "Second.")]
        def activate(version):
            try:
                return self.store.activate_content(self.owner, version, self.seed["version"])
            except StoreError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(activate, versions))
        self.assertEqual(outcomes.count("content_activation_conflict"), 1)
        active = self.store.content()["version"]
        self.store.activate_content(self.owner, self.seed["version"], active)
        self.assertEqual(self.store.content()["package"], self.seed["package"])
        self.assertFalse(self.store.queries_enabled())

    def test_active_content_remains_selectable_after_more_than_one_hundred_imports(self):
        # Make the active record strictly older, independent of second-resolution ties.
        with self.store.engine.begin() as db:
            db.execute(update(content_versions).values(created_at=content_versions.c.created_at - 10))
        for number in range(101):
            self.store.import_content(self.owner, self.package(f"Publication {number}."))
        listed = self.store.list_content()
        self.assertEqual(listed["active"], self.seed["version"])
        self.assertEqual(len(listed["versions"]), 101)
        self.assertIn(self.seed["version"], {v["version"] for v in listed["versions"]})
        latest = listed["versions"][0]["version"]
        self.store.activate_content(self.owner, latest, self.seed["version"])
        self.assertEqual(len(self.store.list_content()["versions"]), 100)

    def test_accepted_run_and_clarification_keep_their_version_after_activation(self):
        chat = self.store.create_conversation(self.owner)
        run = self.store.submit(self.owner, chat["id"], str(uuid4()), "Compare months", release="test")
        asked = self.store.ask_clarification(self.owner, run["id"], "Which months?", "period", [], allow_free_text=True)
        changed = self.store.import_content(self.owner, self.package())
        self.store.activate_content(self.owner, changed, self.seed["version"])
        continued = self.store.clarify(self.owner, run["id"], asked["clarification"]["id"], "October and November", asked["revision"])
        self.assertEqual(continued["context_version"], self.seed["version"])
        plan = AnalysisPlan(sql="SELECT SUM(net_revenue) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            periods=[{"start":"2026-11-01","end_exclusive":"2026-12-01"}],
            columns=[{"name":"revenue","label":"Revenue","kind":"decimal","unit":"KES"}])
        prepared = prepare_analysis(plan, content=self.store.content(continued["context_version"]))
        self.assertEqual(prepared["context_version"], self.seed["version"])
        self.store.stop(self.owner, run["id"])
        next_run = self.store.submit(self.owner, chat["id"], str(uuid4()), "New question", release="test")
        self.assertEqual(next_run["context_version"], changed)
        self.assertNotIn("period", next_run["context"])
        # Duplicate acceptance retains the original version after publication.
        again = self.store.submit(self.owner, chat["id"], run["request_id"], run["original_request"], release="test")
        self.assertEqual(again["context_version"], run["context_version"])

    def test_modified_database_payload_is_not_silently_used(self):
        with self.store.engine.begin() as db:
            db.execute(update(content_versions).where(content_versions.c.version == self.seed["version"])
                       .values(package=self.package("Unexpected mutation.")))
        with self.assertRaisesRegex(StoreError, "content_integrity_failure"):
            self.store.content()

    def test_late_enable_cannot_override_a_new_disable(self):
        revision = self.store.query_control()["revision"]
        self.store.set_queries_enabled(self.owner, False)
        with self.assertRaisesRegex(StoreError, "query_control_conflict"):
            self.store.set_queries_enabled(self.owner, True, expected_revision=revision)
        current = self.store.query_control()
        self.assertFalse(current["enabled"])
        enabled = self.store.set_queries_enabled(self.owner, True, expected_revision=current["revision"])
        self.assertTrue(enabled["enabled"])
        self.assertGreater(enabled["revision"], current["revision"])

    def client(self, subject):
        settings = Settings(database_url=self.base.database_url, dev_identity=True, dev_subject=subject,
            dev_login_key="content-test-only-" + "x" * 32, content_admins=(self.owner,))
        client = TestClient(create_app(settings, self.store), base_url=settings.origin, client=("127.0.0.1",1234))
        login = client.post("/auth/development", headers={"Origin":settings.origin,"Authorization":"Bearer " + settings.dev_login_key})
        return client, {"Origin":settings.origin,"X-CSRF-Token":login.json()["csrf"]}

    def test_admin_role_csrf_publication_export_rollback_and_query_control(self):
        ordinary, headers = self.client("ordinary-user")
        try:
            self.assertFalse(ordinary.get("/api/session").json()["content_admin"])
            for path in ("/admin", "/api/admin/content", "/api/admin/content/" + self.seed["version"],
                         "/api/admin/content/" + self.seed["version"] + "/export", "/api/admin/query-control"):
                self.assertEqual(ordinary.get(path).status_code, 403)
            self.assertEqual(ordinary.post("/api/admin/content", headers=headers, json={"package":self.package()}).status_code,403)
            self.assertEqual(ordinary.post("/api/admin/content/activate", headers=headers,
                json={"version":self.seed["version"],"expected_active":self.seed["version"]}).status_code,403)
            self.assertEqual(ordinary.post("/api/admin/query-control", headers=headers,json={"enabled":False}).status_code,403)
        finally:
            ordinary.close()
        admin, headers = self.client(self.owner)
        try:
            self.assertEqual(admin.get("/admin").status_code,200)
            self.assertEqual(admin.post("/api/admin/content", headers={"Origin":self.base.origin}, json={"package":self.package()}).status_code,403)
            imported = admin.post("/api/admin/content", headers=headers, json={"package":self.package()})
            self.assertEqual(imported.status_code,200)
            version = imported.json()["version"]
            self.assertEqual(admin.get("/api/admin/content/" + version + "/export").json(),self.package())
            self.assertEqual(admin.post("/api/admin/content/activate", headers=headers,
                json={"version":version,"expected_active":self.seed["version"]}).status_code,200)
            self.assertEqual(admin.post("/api/admin/content/activate", headers=headers,
                json={"version":self.seed["version"],"expected_active":self.seed["version"]}).status_code,409)
            admin.post("/api/admin/content/activate", headers=headers, json={"version":self.seed["version"],"expected_active":version})
            self.assertEqual(admin.post("/api/admin/query-control", headers=headers, json={"enabled":True}).status_code,422)
            self.assertEqual(admin.post("/api/admin/query-control", headers=headers,
                json={"enabled":True,"expected_revision":self.store.query_control()["revision"]}).status_code,503)
            self.assertEqual(admin.post("/api/admin/query-control", headers=headers, json={"enabled":False}).status_code,200)
            run = admin.post("/api/conversations", headers=headers, json={}).json()
            blocked = admin.post("/api/conversations/" + run["id"] + "/runs", headers=headers,
                json={"request_id":str(uuid4()),"message":"Revenue?"}).json()
            self.assertEqual(blocked["context_version"],self.seed["version"])
        finally:
            admin.close()
