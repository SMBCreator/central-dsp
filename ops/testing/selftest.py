"""Самопроверка имитатора SSP против локального мока (без сети и без DSP).

    python ops/testing/selftest.py

Проверяет, что сценарии ловят и хорошее, и плохое поведение: иначе зелёный отчёт ничего не доказывает.
Каждый режим мока ломает ровно одно свойство; тест требует, чтобы сценарий это заметил (FAIL),
а в режиме "ok" — PASS.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_suite  # noqa: E402
from report import CONFIG, FAIL, NOT_TESTED, PASS  # noqa: E402
from scenarios import (Ctx, s_auth, s_cross_partner, s_inactive_partner, s_internal_header,  # noqa: E402
                       s_ip_allowlist, s_malformed, s_no_match, s_qps, s_valid_bid)

TOKEN = "good-token"
ERID = "TESTERID123"
CRID = "cr-1"
# Партнёры мока: key -> (token, роль). C на паузе, D с allowlist, E с qps_limit=3.
PARTNERS = {"KEY": "good-token", "KEYB": "token-b", "KEYC": "token-c", "KEYD": "token-d", "KEYE": "token-e"}
STAND = {"erid": ERID, "creative_id": CRID, "partners": {
    "A": {"endpoint_key": "KEY", "token": "good-token", "status": "testing"},
    "B": {"endpoint_key": "KEYB", "token": "token-b", "status": "testing"},
    "C": {"endpoint_key": "KEYC", "token": "token-c", "status": "paused"},
    "D": {"endpoint_key": "KEYD", "token": "token-d", "status": "testing", "ip_whitelist": ["198.51.100.7/32"]},
    "E": {"endpoint_key": "KEYE", "token": "token-e", "status": "testing", "qps_limit": 3},
}}
# s_qps ждёт 2 с восстановления лимитера — гоняется только в тестах про SSP-08.
ALL_SCENARIOS = (s_valid_bid, s_auth, s_malformed, s_cross_partner, s_inactive_partner, s_internal_header,
                 s_ip_allowlist, s_no_match)


def make_server(mode):
    qps = {"sec": 0, "n": 0, "lock": threading.Lock()}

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
            key = self.path.rsplit("/", 1)[-1]
            if not self.path.startswith("/rtb/bid/") or key not in PARTNERS:
                return self._send(404)
            if key == "KEYC" and mode != "paused_bids":
                return self._send(404)
            tok = self.headers.get("X-CentralDSP-Token")
            internal = mode == "internal_bypass" and self.headers.get("X-CentralDSP-Internal-Check")
            token_ok = tok == PARTNERS[key] or (mode == "cross_token" and tok in PARTNERS.values())
            if not token_ok and mode != "no_auth" and not internal:
                return self._send(403)
            if key == "KEYD" and not (mode == "xff_bypass" and self.headers.get("X-Forwarded-For") == "198.51.100.7"):
                return self._send(403)
            if key == "KEYE" and mode != "no_qps":
                with qps["lock"]:
                    now = int(time.time())
                    if qps["sec"] != now:
                        qps["sec"], qps["n"] = now, 0
                    qps["n"] += 1
                    if qps["n"] > 3:
                        return self._send(429)
            try:
                req = json.loads(raw)
                assert isinstance(req, dict) and isinstance(req["imp"], list) and req["imp"]
            except Exception:
                return self._send(500 if mode == "500_on_garbage" else 400)
            banner = req["imp"][0].get("banner") or {}
            if mode == "no_bid" or (banner.get("w") == 7 and mode != "bid_on_anything"):
                return self._send(204)
            base = "https://dsp.example.com/api/api" if mode == "double_api" else "https://dsp.example.com/api"
            nurl = f"{base}/rtb/win?bid=abc&price=${{AUCTION_PRICE}}"
            if mode == "internal_urls":
                nurl = "http://backend:8000/api/rtb/win?bid=abc"
            price = {"below_floor": 0.05, "inf_price": float("inf")}.get(mode, 2.5)
            erid = "" if mode == "no_erid" else ERID
            bid = {"id": "b1", "impid": req["imp"][0]["id"], "price": price, "nurl": nurl,
                   "crid": "" if mode == "no_crid" else CRID, "adomain": ["example.com"],
                   "adm": f"<img src=\"https://dsp.example.com/api/rtb/imp?bid=abc\"><span>erid: {erid}</span>",
                   "ext": {"erid": erid} if erid else {}}
            rid = "WRONG" if mode == "bad_id" else req["id"]
            self._send(200, {"id": rid, "cur": "RUB", "seatbid": [{"seat": "central-dsp", "bid": [bid]}]})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run(mode, token=TOKEN, key="KEY", stand=STAND, scenarios=ALL_SCENARIOS):
    srv = make_server(mode)
    try:
        ctx = Ctx(f"http://127.0.0.1:{srv.server_port}", key, token, "selftest", 2.0, stand)
        res = {}
        for s in scenarios:
            for r in s(ctx):
                res[r.id] = r.status
        return res
    finally:
        srv.shutdown()
        srv.server_close()


class SelfTest(unittest.TestCase):
    def test_healthy_dsp_passes(self):
        r = run("ok")
        r.update(run("ok", scenarios=(s_qps,)))
        for i in ("SSP-01", "SSP-02", "SSP-03", "SSP-05", "SSP-06", "SSP-07", "SSP-08", "RTB-01", "RTB-02",
                  "RTB-03", "RTB-04", "RTB-07", "RTB-08", "DEP-07", "ORD-02"):
            self.assertEqual(r[i], PASS, i)
        # Без согласованного контракта SSP RTB-09 не может быть PASS.
        self.assertEqual(r["RTB-09"], NOT_TESTED)

    def test_no_bid_is_not_tested_not_pass(self):
        r = run("no_bid")
        self.assertEqual(r["SSP-01"], PASS)
        for i in ("RTB-01", "RTB-07", "RTB-08", "DEP-07", "RTB-09", "ORD-02"):
            self.assertEqual(r[i], NOT_TESTED, i)

    def test_5xx_on_garbage_fails(self):
        r = run("500_on_garbage")
        self.assertEqual(r["RTB-03"], FAIL)
        self.assertEqual(r["RTB-04"], FAIL)

    def test_accepting_without_token_fails(self):
        self.assertEqual(run("no_auth")["SSP-02"], FAIL)

    def test_internal_callback_urls_fail(self):
        self.assertEqual(run("internal_urls")["DEP-07"], FAIL)

    def test_double_api_prefix_fails(self):
        self.assertEqual(run("double_api")["DEP-07"], FAIL)

    def test_invalid_bid_response_fails(self):
        r = run("bad_id")
        self.assertEqual(r["RTB-01"], FAIL)
        self.assertEqual(r["DEP-07"], NOT_TESTED)

    def test_price_below_floor_or_infinite_fails(self):
        self.assertEqual(run("below_floor")["RTB-08"], FAIL)
        self.assertEqual(run("inf_price")["RTB-08"], FAIL)

    def test_missing_crid_fails_contract(self):
        self.assertEqual(run("no_crid")["RTB-09"], FAIL)

    def test_missing_erid_fails(self):
        self.assertEqual(run("no_erid")["ORD-02"], FAIL)

    def test_cross_partner_token_accepted_fails(self):
        self.assertEqual(run("cross_token")["SSP-03"], FAIL)

    def test_paused_partner_bidding_fails(self):
        self.assertEqual(run("paused_bids")["SSP-05"], FAIL)

    def test_internal_header_bypass_fails(self):
        self.assertEqual(run("internal_bypass")["SSP-07"], FAIL)

    def test_xff_spoof_bypass_fails(self):
        self.assertEqual(run("xff_bypass")["SSP-06"], FAIL)

    def test_bid_on_unmatched_request_fails(self):
        self.assertEqual(run("bid_on_anything")["RTB-02"], FAIL)

    def test_missing_qps_limit_fails(self):
        self.assertEqual(run("no_qps", scenarios=(s_qps,))["SSP-08"], FAIL)

    def test_without_stand_file_partner_scenarios_not_tested(self):
        r = run("ok", stand={}, scenarios=ALL_SCENARIOS + (s_qps,))
        for i in ("SSP-03", "SSP-05", "SSP-06", "SSP-08", "ORD-02"):
            self.assertEqual(r[i], NOT_TESTED, i)

    def test_wrong_token_or_key_is_config_not_fail(self):
        self.assertEqual(run("ok", token="bad", scenarios=(s_valid_bid,))["SSP-01"], CONFIG)
        self.assertEqual(run("ok", key="OTHER", scenarios=(s_valid_bid,))["SSP-01"], CONFIG)

    def test_unreachable_host_is_config(self):
        ctx = Ctx("http://127.0.0.1:1", "KEY", TOKEN, "selftest", 0.5)
        self.assertTrue(all(r.status == CONFIG for r in s_valid_bid(ctx)))

    def test_secret_scan(self):
        with tempfile.TemporaryDirectory() as d:
            clean, leaky = Path(d, "clean.log"), Path(d, "leaky.log")
            clean.write_text("bid ok\n")
            leaky.write_text("header X-CentralDSP-Token: good-token-0123\n")
            secrets_ = {"good-token-0123"}
            self.assertEqual(run_suite.scan_for_secrets([], secrets_).status, NOT_TESTED)
            self.assertEqual(run_suite.scan_for_secrets([str(clean)], secrets_).status, PASS)
            res = run_suite.scan_for_secrets([str(clean), str(leaky)], secrets_)
            self.assertEqual(res.status, FAIL)
            self.assertNotIn("good-token-0123", res.detail)
            self.assertEqual(run_suite.scan_for_secrets([str(Path(d, "missing"))], secrets_).status, CONFIG)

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

    def test_seed_guards(self):
        import seed_stand
        os.environ.pop("CENTRALDSP_TEST_MODE", None)
        self.assertEqual(seed_stand.main(["--api-url", "http://127.0.0.1:9", "--allow-host", "127.0.0.1",
                                          "--out", "/tmp/x.json"]), 2)
        os.environ["CENTRALDSP_TEST_MODE"] = "1"
        try:
            self.assertEqual(seed_stand.main(["--api-url", "https://prod.example.com", "--allow-host", "stage",
                                              "--out", "/tmp/x.json"]), 2)
            inside = str(Path(__file__).resolve().parent / "stand.json")
            self.assertEqual(seed_stand.main(["--api-url", "http://127.0.0.1:9", "--allow-host", "127.0.0.1",
                                              "--out", inside]), 2)
        finally:
            os.environ.pop("CENTRALDSP_TEST_MODE", None)

    def test_stand_revoke_detects_lagging_replica(self):
        """SSP-10 на репликах: мгновенный отзыв везде = PASS; отстающая реплика = FAIL."""
        import stand_revoke
        from seed_stand import Api

        def run_revoke(lag_b):
            state = {"revoked_at": None, "tokens": []}

            class FakeApi(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def _send(self, code, obj=None, headers=None):
                    body = json.dumps(obj).encode() if obj is not None else b""
                    self.send_response(code)
                    for k, v in (headers or {}).items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def _route(self):
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    p = self.path
                    if self.command == "POST" and p == "/supply-partners":
                        return self._send(201, {"id": "pid-1", "endpoint_key": "EK"})
                    if self.command == "POST" and p.endswith("/token"):
                        tok = f"tok-{len(state['tokens'])}"
                        state["tokens"].append(tok)
                        return self._send(200, {"token": tok})
                    if self.command == "PATCH":
                        return self._send(200, {})
                    if self.command == "DELETE" and p.endswith("/token"):
                        state["revoked_at"] = time.monotonic()
                        return self._send(204, headers={"X-Bidder-Reload": "complete"})
                    if self.command == "DELETE":
                        return self._send(204)
                    self._send(404)

                do_POST = do_PATCH = do_DELETE = _route

            def bidder_handler(lag):
                class Bidder(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        self.rfile.read(int(self.headers.get("Content-Length") or 0))
                        t = state["revoked_at"]
                        revoked = t is not None and time.monotonic() - t >= lag
                        known = self.headers.get("X-CentralDSP-Token") in state["tokens"]
                        code = 204 if known and not revoked else 403
                        self.send_response(code)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                return Bidder

            servers = [ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (FakeApi, bidder_handler(0.0), bidder_handler(lag_b))]
            for s in servers:
                threading.Thread(target=s.serve_forever, daemon=True).start()
            try:
                api = Api(f"http://127.0.0.1:{servers[0].server_port}")
                bidders = [f"http://127.0.0.1:{s.server_port}" for s in servers[1:]]
                return stand_revoke.measure(api, bidders, "selftest", observe_s=4.0, warmup_s=5.0)
            finally:
                for s in servers:
                    s.shutdown()
                    s.server_close()

        ok = run_revoke(0.0)
        self.assertEqual(ok.status, PASS, ok.detail)
        slow = run_revoke(2.0)  # реплика B ещё 2 с принимает отозванный токен: > REVOKE_DEADLINE_S
        self.assertEqual(slow.status, FAIL, slow.detail)
        self.assertGreater(max(v for v in slow.evidence["seconds_to_reject"].values() if v is not None), 1.0)

    def test_stand_revoke_guards(self):
        import stand_revoke
        os.environ.pop("CENTRALDSP_TEST_MODE", None)
        two = ["--bidder", "http://127.0.0.1:1", "--bidder", "http://127.0.0.1:2", "--run-id", "x"]
        self.assertEqual(stand_revoke.main(["--api-url", "http://127.0.0.1:9", *two]), 2)
        os.environ["CENTRALDSP_TEST_MODE"] = "1"
        try:
            self.assertEqual(stand_revoke.main(["--api-url", "https://prod.example.com", *two]), 2)
            self.assertEqual(stand_revoke.main(["--api-url", "http://127.0.0.1:9", "--bidder", "http://127.0.0.1:1",
                                                "--run-id", "x"]), 2)
            self.assertEqual(stand_revoke.main(["--api-url", "http://127.0.0.1:9", "--bidder", "http://127.0.0.1:1",
                                                "--bidder", "http://203.0.113.5:2", "--run-id", "x"]), 2)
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
