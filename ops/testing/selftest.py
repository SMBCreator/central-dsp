"""Самопроверка имитатора SSP против локального мока (без сети и без DSP).

    python ops/testing/selftest.py

Проверяет, что сценарии ловят и хорошее, и плохое поведение: иначе зелёный отчёт ничего не доказывает.
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_suite  # noqa: E402
from report import CONFIG, FAIL, NOT_TESTED, PASS  # noqa: E402
from scenarios import Ctx, s_auth, s_malformed, s_valid_bid  # noqa: E402

TOKEN = "good-token"


def make_server(mode):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj=None):
            body = json.dumps(obj).encode() if obj is not None else b""
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.path != "/rtb/bid/KEY":
                return self._send(404)
            if self.headers.get("X-CentralDSP-Token") != TOKEN and mode != "no_auth":
                return self._send(403)
            try:
                req = json.loads(raw)
                assert isinstance(req, dict) and isinstance(req["imp"], list) and req["imp"]
            except Exception:
                return self._send(500 if mode == "500_on_garbage" else 400)
            if mode == "no_bid":
                return self._send(204)
            nurl = "https://dsp.example.com/api/rtb/win?bid=abc&price=${AUCTION_PRICE}"
            if mode == "internal_urls":
                nurl = "http://backend:8000/api/rtb/win?bid=abc"
            bid = {"id": "b1", "impid": req["imp"][0]["id"], "price": 2.5, "nurl": nurl,
                   "adm": "<img src=\"https://dsp.example.com/api/rtb/imp?bid=abc\">"}
            rid = "WRONG" if mode == "bad_id" else req["id"]
            self._send(200, {"id": rid, "cur": "RUB", "seatbid": [{"bid": [bid]}]})

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(mode, token=TOKEN, key="KEY"):
    srv = make_server(mode)
    try:
        ctx = Ctx(f"http://127.0.0.1:{srv.server_port}", key, token, "selftest", 2.0)
        res = {}
        for s in (s_valid_bid, s_auth, s_malformed):
            for r in s(ctx):
                res[r.id] = r.status
        return res
    finally:
        srv.shutdown()
        srv.server_close()


class SelfTest(unittest.TestCase):
    def test_healthy_dsp_passes(self):
        r = run("ok")
        for i in ("SSP-01", "SSP-02", "RTB-01", "RTB-03", "RTB-04", "RTB-07", "RTB-08", "DEP-07"):
            self.assertEqual(r[i], PASS, i)

    def test_no_bid_is_not_tested_not_pass(self):
        r = run("no_bid")
        self.assertEqual(r["SSP-01"], PASS)
        for i in ("RTB-01", "RTB-07", "RTB-08", "DEP-07"):
            self.assertEqual(r[i], NOT_TESTED, i)

    def test_5xx_on_garbage_fails(self):
        r = run("500_on_garbage")
        self.assertEqual(r["RTB-03"], FAIL)
        self.assertEqual(r["RTB-04"], FAIL)

    def test_accepting_without_token_fails(self):
        self.assertEqual(run("no_auth")["SSP-02"], FAIL)

    def test_internal_callback_urls_fail(self):
        self.assertEqual(run("internal_urls")["DEP-07"], FAIL)

    def test_invalid_bid_response_fails(self):
        r = run("bad_id")
        self.assertEqual(r["RTB-01"], FAIL)
        self.assertEqual(r["DEP-07"], NOT_TESTED)

    def test_wrong_token_or_key_is_config_not_fail(self):
        self.assertEqual(run("ok", token="bad")["SSP-01"], CONFIG)
        self.assertEqual(run("ok", key="OTHER")["SSP-01"], CONFIG)

    def test_unreachable_host_is_config(self):
        ctx = Ctx("http://127.0.0.1:1", "KEY", TOKEN, "selftest", 0.5)
        self.assertTrue(all(r.status == CONFIG for r in s_valid_bid(ctx)))

    def test_guards_block_without_test_mode_and_wrong_host(self):
        args = ["--base-url", "http://127.0.0.1:9", "--endpoint-key", "K", "--token", "t",
                "--allow-host", "127.0.0.1"]
        os.environ.pop("CENTRALDSP_TEST_MODE", None)
        self.assertEqual(run_suite.main(args), 2)
        os.environ["CENTRALDSP_TEST_MODE"] = "1"
        try:
            bad = ["--base-url", "https://prod.example.com", "--endpoint-key", "K", "--token", "t",
                   "--allow-host", "stage.example.com"]
            self.assertEqual(run_suite.main(bad), 2)
        finally:
            os.environ.pop("CENTRALDSP_TEST_MODE", None)

    def test_audit_parser_reads_ids(self):
        audit = Path(__file__).resolve().parents[2] / "docs" / "audit" / "pre_ssp_test_audit.md"
        if not audit.is_file():
            self.skipTest("audit file not found")
        ids = dict(run_suite.audit_ids(audit))
        self.assertGreater(len(ids), 150)
        from scenarios import IMPLEMENTED_IDS
        self.assertTrue(IMPLEMENTED_IDS <= set(ids), IMPLEMENTED_IDS - set(ids))


if __name__ == "__main__":
    unittest.main()
