"""End-to-end integration tests across all 7 modules, CLI, and ThreadingHTTPServer API."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from crossborder_duty_recall.api import BorderRecallEngine, create_server, process_api_call
from crossborder_duty_recall.cli import main as cli_main


def _sample_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "sample_data"


class TestEndToEndBorder(unittest.TestCase):
    """Verifies cross-module SQLite WAL state propagation, HTTP API, and CLI workflows."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "e2e.sqlite3"
        self.manifest_dir = Path(self.tmpdir.name) / "manifests"
        self.engine = BorderRecallEngine(
            db_path=self.db_path,
            manifest_dir=self.manifest_dir,
            bootstrap_default_tariff=True,
        )

    def tearDown(self) -> None:
        self.engine.store.close()
        self.tmpdir.cleanup()

    def test_full_pipeline_tariff_publish_propagates_to_cache_and_decision_log(self) -> None:
        feed = json.loads((_sample_dir() / "bonded_catalog_feed.json").read_text(encoding="utf-8"))
        quota_scn = json.loads((_sample_dir() / "quota_exhaustion_scenario.json").read_text(encoding="utf-8"))

        run1 = self.engine.execute_recall(feed)
        ranked_r1 = [item["sku_id"] for item in run1["result"]["ranked_items"]]
        blocked_r1 = [item["sku_id"] for item in run1["result"]["blocked_items"]]
        self.assertIn("SKU-KR-AMPOULE-03", ranked_r1)
        self.assertIn("SKU-JP-FUKUSHIMA-MASK-05", blocked_r1)

        # Warm cache hit on identical request.
        run_warm = self.engine.execute_recall(feed)
        self.assertGreater(run_warm["clearance_stats"]["cache_hits"], 0)

        # Publish updated tariff revision placing SKU-KR-AMPOULE-03 on quarantine hold.
        self.engine.tariff_gate.publish_from_payload(quota_scn["updated_revision"])
        feed_r2 = dict(feed)
        feed_r2["evaluation_date"] = quota_scn["evaluation_date"]
        run2 = self.engine.execute_recall(feed_r2)

        ranked_r2 = [item["sku_id"] for item in run2["result"]["ranked_items"]]
        self.assertNotIn("SKU-KR-AMPOULE-03", ranked_r2)
        self.assertGreater(run2["clearance_stats"]["stale_evictions"], 0)
        self.assertNotEqual(
            run1["clearance_stats"]["active_tariff_revision_hash"],
            run2["clearance_stats"]["active_tariff_revision_hash"],
        )

        diff = self.engine.decision_log.compare_decisions(run1["decision_id"], run2["decision_id"])
        self.assertIn("SKU-KR-AMPOULE-03", diff.newly_blocked_skus)
        self.assertTrue(self.engine.decision_log.verify_integrity().is_intact)

    def test_api_dispatcher_all_endpoints_and_error_handling(self) -> None:
        status, health = process_api_call("GET", "/healthz", None, self.engine)
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["journal_mode"], "wal")

        status, routes = process_api_call("GET", "/routes", None, self.engine)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(routes["routes"]), 6)

        feed = json.loads((_sample_dir() / "bonded_catalog_feed.json").read_text(encoding="utf-8"))
        status, recall_resp = process_api_call("POST", "/api/recall", feed, self.engine)
        self.assertEqual(status, 200)
        self.assertIn("decision_id", recall_resp)

        status, quota_resp = process_api_call(
            "POST",
            "/api/quota/check",
            {
                "buyer_id": "BUYER-API-1",
                "seed_annual_used_cny": "1000.00",
                "shared_duty_total_cny": "10.00",
                "items": [
                    {"sku_id": "S1", "declared_price_cny": "100.00"},
                    {"sku_id": "S2", "declared_price_cny": "100.00"},
                    {"sku_id": "S3", "declared_price_cny": "100.00"},
                ],
            },
            self.engine,
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(quota_resp["duty_allocations"]), 3)

        degraded = json.loads((_sample_dir() / "degraded_border_cases.json").read_text(encoding="utf-8"))
        status, bad_pub = process_api_call(
            "POST", "/api/tariff/publish", degraded["overlapping_tariff_revision"], self.engine
        )
        self.assertEqual(status, 422)
        self.assertEqual(bad_pub["error"], "TariffWindowOverlapError")

        status, decs = process_api_call("GET", "/api/decisions?limit=5", None, self.engine)
        self.assertEqual(status, 200)
        self.assertEqual(decs["count"], 1)
        self.assertTrue(decs["integrity"]["is_intact"])

    def test_live_threading_http_server_healthz_routes_and_recall(self) -> None:
        server = create_server(host="127.0.0.1", port=0, engine=self.engine)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["service"], "crossborder_duty_recall")

            feed = json.loads((_sample_dir() / "bonded_catalog_feed.json").read_text(encoding="utf-8"))
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/recall",
                data=json.dumps(feed).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertGreater(len(body["result"]["ranked_items"]), 0)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_cli_demo_and_degraded_return_valid_json_exit_zero(self) -> None:
        buf_demo = io.StringIO()
        with contextlib.redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_json = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_json["mode"], "demo")
        self.assertTrue(demo_json["ledger_integrity"]["is_intact"])
        self.assertEqual(demo_json["largest_remainder_allocation"]["allocated_sum_cny"], "100.00")

        buf_deg = io.StringIO()
        with contextlib.redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_json = json.loads(buf_deg.getvalue())
        self.assertEqual(deg_json["mode"], "degraded")
        self.assertTrue(deg_json["overlap_window_rejected"])
        self.assertTrue(deg_json["ood_query_rejected"])
        self.assertEqual(deg_json["zero_eligible_metrics"]["status"], "EMPTY_ELIGIBLE")

    def test_cli_stateful_sqlite_wal_publish_recall_quota_decisions(self) -> None:
        cli_db = str(Path(self.tmpdir.name) / "cli_state.sqlite3")
        for argv in (
            ["--db", cli_db, "quota", "--buyer-id", "BUYER-CLI-1", "--seed-used", "500.00"],
            ["--db", cli_db, "publish-tariff", "--file", str(_sample_dir() / "customs_tariff_rules.json")],
            ["--db", cli_db, "recall", "--file", str(_sample_dir() / "bonded_catalog_feed.json")],
            ["--db", cli_db, "decisions", "--limit", "5"],
        ):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIsInstance(parsed, dict)


if __name__ == "__main__":
    unittest.main()
