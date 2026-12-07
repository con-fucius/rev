import unittest
import asyncio
from datetime import datetime, timezone

from rev.sql_policy import QueryPolicy, QueryRejected
from rev.report_query import AnalysisPlan, prepare_analysis, call_query, ReportFailure


class QueryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = QueryPolicy("fixture", "reporting", "IFRS_DASH")

    def test_approved_aggregate_cte_and_window(self):
        self.policy.validate("WITH x AS (SELECT day_id, SUM(amount) AS revenue FROM "
                             "fixture.reporting.IFRS_DASH GROUP BY day_id) "
                             "SELECT day_id, revenue, ROW_NUMBER() OVER (ORDER BY revenue) FROM x")

    def test_rejects_dangerous_and_out_of_scope_queries(self):
        cases = [
            "DELETE FROM fixture.reporting.IFRS_DASH",
            "SELECT amount FROM fixture.reporting.IFRS_DASH; DROP TABLE fixture.reporting.IFRS_DASH",
            "SELECT * FROM fixture.reporting.IFRS_DASH",
            "SELECT amount FROM fixture.reporting.other",
            "SELECT amount FROM fixture.reporting.IFRS_DASH JOIN fixture.reporting.secret ON 1=1",
            "SELECT SLEEP(1) FROM fixture.reporting.IFRS_DASH",
            "SELECT amount FROM fixture.reporting.IFRS_DASH INTO OUTFILE '/tmp/output'",
            "SELECT amount FROM fixture.reporting.IFRS_DASH UNION SELECT amount FROM fixture.reporting.secret",
            "SELECT amount FROM fixture.reporting.IFRS_DASH /*!50000 INTO OUTFILE '/tmp/output' */",
            "SELECT attacker.NOW() FROM fixture.reporting.IFRS_DASH",
            "SELECT attacker.UNIX_TIMESTAMP() FROM fixture.reporting.IFRS_DASH",
        ]
        for sql in cases:
            with self.subTest(sql=sql), self.assertRaises(QueryRejected):
                self.policy.validate(sql)

    def test_count_star_and_subqueries(self):
        self.policy.validate("SELECT COUNT(*) FROM (SELECT amount FROM fixture.reporting.IFRS_DASH) x")

    def test_compound_predicates_do_not_bypass_function_or_object_checks(self):
        self.policy.validate("SELECT SUM(amount) FROM fixture.reporting.IFRS_DASH "
                             "WHERE day_id >= CAST('2026-11-01' AS DATE) "
                             "AND day_id < CAST('2026-12-01' AS DATE) AND (amount > 0 OR amount < 0)")
        for sql in [
            "SELECT amount FROM fixture.reporting.IFRS_DASH WHERE amount > 0 OR SLEEP(1)=0",
            "SELECT amount FROM fixture.reporting.IFRS_DASH WHERE amount > 0 AND "
            "EXISTS(SELECT amount FROM fixture.reporting.secret)",
        ]:
            with self.subTest(sql=sql), self.assertRaises(QueryRejected):
                self.policy.validate(sql)


class GeneratedAnalysisTests(unittest.TestCase):
    def plan(self, sql, **changes):
        values = dict(sql=sql, periods=[{"start":"2026-10-01","end_exclusive":"2026-12-01"}],
                      columns=[{"name":"revenue","label":"Revenue","kind":"decimal","unit":"KES"}])
        values.update(changes)
        return AnalysisPlan(**values)

    def test_resolves_cte_and_preserves_numeric_sort(self):
        p = prepare_analysis(self.plan("WITH totals AS (SELECT revn_type AS service, SUM(net_revenue) AS revenue "
            "FROM internal.revenue_dev.IFRS_DASH GROUP BY revn_type) SELECT revenue AS revenue FROM totals ORDER BY revenue DESC"))
        self.assertIn("__ra_source AS", p["sql"])
        self.assertIn("ORDER BY CAST(a.revenue AS DECIMAL(38, 7)) DESC", p["sql"])
        self.assertEqual(p["expected_source_rows"], 61*12)

    def test_numeric_transport_does_not_depend_on_business_alias_masking(self):
        p = prepare_analysis(self.plan(
            "SELECT revn_type AS service, SUM(net_revenue) AS mobile_revenue "
            "FROM internal.revenue_dev.IFRS_DASH GROUP BY revn_type", columns=[
                {"name":"service","label":"Service","kind":"text"},
                {"name":"mobile_revenue","label":"Mobile revenue","kind":"decimal","unit":"KES"}]))
        self.assertEqual(p["wire_columns"], ["service", "__ra_value_1"])
        self.assertIn("a.mobile_revenue AS __ra_value_1", p["sql"])
        self.assertEqual(p["columns"][1]["name"], "mobile_revenue")

    def test_rejects_unknown_columns_approximate_money_and_scope_escape(self):
        for sql in [
            "SELECT SUM(profit) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            "SELECT CAST(SUM(net_revenue) AS DOUBLE) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            "SELECT CAST(SUM(net_revenue) AS DECIMAL(30,2)) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            "SELECT ROUND(SUM(net_revenue),2) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            "SELECT COALESCE(SUM(net_revenue),0) AS revenue FROM internal.revenue_dev.IFRS_DASH",
            "SELECT SUM(net_revenue) AS revenue FROM internal.revenue_dev.secret",
            "SELECT SUM(net_revenue) AS revenue FROM internal.revenue_dev.IFRS_DASH; DELETE FROM x",
            "SELECT SUM(net_revenue) AS different_alias FROM internal.revenue_dev.IFRS_DASH",
        ]:
            with self.subTest(sql=sql), self.assertRaises(QueryRejected):
                prepare_analysis(self.plan(sql))

    def test_date_union_bound_and_overlapping_coverage(self):
        sql="SELECT SUM(net_revenue) AS revenue FROM internal.revenue_dev.IFRS_DASH"
        p=prepare_analysis(self.plan(sql,periods=[{"start":"2026-11-01","end_exclusive":"2026-12-01"},
                                               {"start":"2026-11-15","end_exclusive":"2026-12-01"}]))
        self.assertEqual(p["expected_source_rows"],360)
        with self.assertRaises(QueryRejected):
            prepare_analysis(self.plan(sql,periods=[{"start":"2025-01-01","end_exclusive":"2026-01-01"},
                                                   {"start":"2026-01-01","end_exclusive":"2026-02-01"}]))

    def test_absolute_expiry_cannot_be_bypassed_by_query_predicates(self):
        deadline = datetime(2026, 1, 1, 0, 0, 12, tzinfo=timezone.utc).timestamp()
        p = prepare_analysis(self.plan(
            "SELECT SUM(a.net_revenue) AS revenue FROM internal.revenue_dev.IFRS_DASH a "
            "JOIN internal.revenue_dev.IFRS_DASH b ON a.revenue_date=b.revenue_date WHERE 1=1 OR 2=2"),
            execution_deadline=deadline)
        self.assertEqual(p["executor_limits"]["source_expires_at_utc"], "2026-01-01 00:00:00.000000")
        self.assertIn("UNIX_TIMESTAMP(NOW(6)) < 1767225600.000000", p["sql"])
        self.assertEqual(p["sql"].count("internal.revenue_dev.IFRS_DASH"), 1)
        self.assertIn("__ra_expired", p["sql"])

    def test_insufficient_client_budget_is_rejected_before_network_dispatch(self):
        with self.assertRaises(ReportFailure) as raised:
            asyncio.run(call_query("SELECT 1", max_rows=1, gateway_url="http://127.0.0.1:9",
                                   server_id="qualification", api_key="x"*32, timeout_seconds=39))
        self.assertEqual(raised.exception.code, "query_budget_too_short")
        self.assertFalse(raised.exception.uncertain)

    def test_untrusted_retry_diagnostics_never_invent_a_count(self):
        for value in (None, -1, 3, True, "1"):
            self.assertIsNone(ReportFailure("execution_uncertain", uncertain=True, retry_count=value).retry_count)
        self.assertEqual(ReportFailure("execution_uncertain", uncertain=True, retry_count=1).retry_count, 1)


if __name__ == "__main__":
    unittest.main()
