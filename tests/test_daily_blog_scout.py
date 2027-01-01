import importlib.util
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "daily_blog_scout.py"
spec = importlib.util.spec_from_file_location("daily_blog_scout", SCRIPT)
scout = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(scout)


class DailyBlogScoutTests(unittest.TestCase):
    def test_tistory_target_detection(self):
        self.assertTrue(scout.is_tistory_topic({"blog": "티스토리 2호점"}))
        self.assertTrue(scout.is_tistory_topic({"channel": "Naver · Tistory"}))
        self.assertFalse(scout.is_tistory_topic({"blog": "네이버 블로그"}))

    def test_naver_redirect_allowlist_never_accepts_external_hosts(self):
        self.assertEqual(
            scout._normalised_naver_url("http://openapi.naver.com/l?token=abc"),
            "https://openapi.naver.com/l?token=abc",
        )
        self.assertIsNone(scout._normalised_naver_url("https://example.org/post"))
        self.assertIsNone(scout._normalised_naver_url("javascript:alert(1)"))
        self.assertIsNone(scout._normalised_naver_url("https://openapi.naver.com/oauth/authorize"))

    def test_openapi_redirect_resolution_sends_no_naver_credentials(self):
        class FakeResponse:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def geturl(self):
                return "https://blog.naver.com/owner/post-1"

        class FakeOpener:
            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return FakeResponse()

        fake = FakeOpener()
        with patch.object(scout, "build_opener", return_value=fake):
            resolved = scout._resolve_benchmark_link("http://openapi.naver.com/l?token=abc")
        self.assertEqual(resolved, "https://blog.naver.com/owner/post-1")
        self.assertNotIn("x-naver-client-id", {k.lower() for k, _ in fake.request.header_items()})
        self.assertNotIn("x-naver-client-secret", {k.lower() for k, _ in fake.request.header_items()})

    def test_plus_one_gate_requires_verified_evidence(self):
        benchmark = {"url": "https://blog.naver.com/example"}
        demand = {"max_relative_index": 100.0}
        topic = {}
        self.assertEqual(scout._gate_status(benchmark, demand, topic), "pending_plus_one_proof")
        topic["plus_one_proof"] = {
            "status": "verified",
            "kind": "direct_capture",
            "claim": "공식 계산기 결과를 직접 캡처했다",
            "evidence_url": "https://example.test/evidence.png",
        }
        self.assertEqual(scout._gate_status(benchmark, demand, topic), "ready")

    def test_missing_benchmark_or_demand_stays_blocked(self):
        topic = {"plus_one_proof": {
            "status": "verified", "kind": "calculation", "claim": "계산 근거", "evidence_ref": "calc-1"
        }}
        self.assertEqual(scout._gate_status(None, {"max_relative_index": 20}, topic), "pending_benchmark")
        self.assertEqual(scout._gate_status({"url": "https://blog.naver.com/test"}, {"max_relative_index": None}, topic), "pending_demand_evidence")

    def test_success_updates_evidence_counts_but_not_stock_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            topics_path = root / "data/topics.json"
            buffer_path = root / "data/buffer.json"
            topics_path.parent.mkdir()
            topic = {"id": "t1", "blog": "티스토리 2호점", "title": "검색어 테스트"}
            topics_path.write_text(json.dumps({"schema_version": 2, "total": 1, "items": [topic], "topics": []}), encoding="utf-8")
            buffer_path.write_text(json.dumps({
                "draft_bank_count": 0,
                "approved_buffer_count": 0,
                "days_of_runway": 0,
                "fast_follower_total": 0,
                "fast_follower_verified_count": 0,
                "stock_counts_as_of": "2027-01-01T23:00:00+09:00",
            }), encoding="utf-8")
            now = datetime(2027, 1, 2, 3, 30, tzinfo=ZoneInfo("Asia/Seoul"))
            with patch.object(scout, "_blog_result", return_value={"url": "https://blog.naver.com/test", "rank": 1}), patch.object(
                scout, "_datalab_batch", return_value={"0": {
                    "max_relative_index": 100.0,
                    "latest_relative_index": 30.0,
                    "points": [{"period": "2027-01-02", "relative_index": 30.0}],
                }}
            ):
                result = scout.research(topics_path, buffer_path, "id", "secret", now=now)
            updated = json.loads(topics_path.read_text(encoding="utf-8"))
            buffer = json.loads(buffer_path.read_text(encoding="utf-8"))
            self.assertEqual(result["topics_total"], 1)
            self.assertEqual(result["tistory_total"], 1)
            self.assertEqual(updated["items"][0]["fast_follower_evidence"]["gate_status"], "pending_plus_one_proof")
            self.assertEqual(updated["items"][0]["benchmark_url"], "https://blog.naver.com/test")
            self.assertIn("search_demand_evidence", updated["items"][0])
            self.assertEqual(updated["items"][0]["plus_one_differentiator"]["status"], "proof_required")
            self.assertEqual(buffer["fast_follower_total"], 1)
            self.assertEqual(buffer["fast_follower_verified_count"], 0)
            self.assertEqual(buffer["draft_bank_count"], 0)
            self.assertEqual(buffer["approved_buffer_count"], 0)
            self.assertEqual(buffer["stock_counts_as_of"], "2027-01-01T23:00:00+09:00")

    def test_missing_secrets_leave_files_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            topics_path = root / "topics.json"
            buffer_path = root / "buffer.json"
            topics_path.write_text('{"items":[]}', encoding="utf-8")
            buffer_path.write_text('{"draft_bank_count":0}', encoding="utf-8")
            before = (topics_path.read_bytes(), buffer_path.read_bytes())
            with self.assertRaisesRegex(RuntimeError, "Missing NAVER_CLIENT_ID"):
                scout.research(topics_path, buffer_path, "", "")
            self.assertEqual(before, (topics_path.read_bytes(), buffer_path.read_bytes()))

    def test_api_failure_leaves_files_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            topics_path = root / "topics.json"
            buffer_path = root / "buffer.json"
            topics_path.write_text(json.dumps({"items": [{"blog": "티스토리", "title": "test"}], "topics": []}), encoding="utf-8")
            buffer_path.write_text('{"draft_bank_count":0}', encoding="utf-8")
            before = (topics_path.read_bytes(), buffer_path.read_bytes())
            with patch.object(scout, "_blog_result", side_effect=RuntimeError("provider unavailable")):
                with self.assertRaisesRegex(RuntimeError, "provider unavailable"):
                    scout.research(topics_path, buffer_path, "id", "secret")
            self.assertEqual(before, (topics_path.read_bytes(), buffer_path.read_bytes()))


if __name__ == "__main__":
    unittest.main()
