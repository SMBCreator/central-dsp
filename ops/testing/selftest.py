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

    # --- env_check: ENV-01..05 (хорошая фикстура = PASS, каждое нарушение = FAIL) ---------------------------
    @staticmethod
    def _compose_cfg():
        proj = "centraldsp-ci-stand-42"
        return {
            "name": proj,
            "volumes": {"postgres_data": {"name": f"{proj}_postgres_data"}, "uploads_data": {"name": f"{proj}_uploads_data"}},
            "networks": {"centraldsp": {"name": f"{proj}-network"}},
            "services": {
                "postgres": {"environment": {"POSTGRES_DB": "centraldsp_ci_stand"},
                             "ports": [{"host_ip": "127.0.0.1", "published": "15432", "target": 5432}],
                             "volumes": [{"type": "volume", "source": "postgres_data"}]},
                "bidder-go": {"ports": [{"host_ip": "127.0.0.1", "published": "18090-18091", "target": 8090}]},
                "backend": {"volumes": [{"type": "volume", "source": "uploads_data"}]},
            },
        }

    def test_env01_isolation_good_and_each_violation(self):
        import copy
        import env_check
        good = self._compose_cfg()
        self.assertEqual(env_check.check_env01(good).status, PASS)

        def broken(mutate):
            c = copy.deepcopy(good)
            mutate(c)
            return env_check.check_env01(c)

        cases = {
            "prod project name": lambda c: c.update(name="centraldsp"),
            "volume outside project": lambda c: c["volumes"]["postgres_data"].update(name="centraldsp_postgres_data"),
            "network outside project": lambda c: c["networks"]["centraldsp"].update(name="centraldsp_default"),
            "external network": lambda c: c["networks"]["centraldsp"].update(external=True),
            "external volume": lambda c: c["volumes"]["uploads_data"].update(external=True),
            "production DB name": lambda c: c["services"]["postgres"]["environment"].update(POSTGRES_DB="centraldsp"),
            "public port": lambda c: c["services"]["bidder-go"]["ports"].append({"host_ip": "0.0.0.0", "published": "8090"}),
            "bind mount": lambda c: c["services"]["backend"]["volumes"].append({"type": "bind", "source": "/srv/app"}),
            "container_name": lambda c: c["services"]["backend"].update(container_name="backend"),
        }
        for label, mutate in cases.items():
            self.assertEqual(broken(mutate).status, FAIL, label)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(env_check.check_env01(good, d).status, PASS)
            Path(d, ".env").write_text("X=1\n")
            self.assertEqual(env_check.check_env01(good, d).status, FAIL)

    def test_env02_real_stand_env_passes_and_violations_fail(self):
        import env_check
        root = Path(__file__).resolve().parents[2]
        stand = env_check.parse_env((root / "ops/tests/stand.env").read_text())
        example = (root / ".env.example").read_text()
        res = env_check.check_env02(stand, example)
        self.assertEqual(res.status, PASS, res.detail)
        self.assertNotIn(stand["SESSION_SECRET"], json.dumps(res.__dict__, ensure_ascii=False))  # значения не утекают
        bad_marker = dict(stand, SESSION_SECRET="real-looking-secret-value-0123456789abcdefghij")
        short = dict(stand, CRON_SECRET="not-a-secret")
        same = dict(stand, CRON_SECRET=stand["SESSION_SECRET"])
        from_example = dict(stand, POSTGRES_PASSWORD="not-a-secret-" + "x" * 30)
        for label, env, ex in (("no marker", bad_marker, example), ("short", short, example), ("duplicate", same, example),
                               ("equals example", from_example, "POSTGRES_PASSWORD=" + from_example["POSTGRES_PASSWORD"] + "\n")):
            self.assertEqual(env_check.check_env02(env, ex).status, FAIL, label)
        self.assertEqual(env_check.check_env02({"APP_ENV": "dev"}, example).status, NOT_TESTED)

    def test_env03_every_entity_carries_run_id(self):
        import env_check
        ok_rows = [("advertisers", "cdsp-test ci1 adv"), ("users", "stand-admin-ci1@stand.centraldsp.dev"),
                   ("supply_partners", "cdsp-test ci1r ssp10-replicas")]
        self.assertEqual(env_check.check_env03(ok_rows, "ci1").status, PASS)
        self.assertEqual(env_check.check_env03(ok_rows + [("campaigns", "Рабочая кампания")], "ci1").status, FAIL)
        self.assertEqual(env_check.check_env03(ok_rows, "ci2").status, FAIL)  # чужой run_id
        self.assertEqual(env_check.check_env03([], "ci1").status, NOT_TESTED)
        self.assertEqual(env_check.check_env03(ok_rows, "").status, NOT_TESTED)

    def test_env04_no_external_integrations_and_names_only(self):
        import env_check
        clean = {"APP_ENV": True, "ORD_OZON_API_KEY": False, "SMTP_HOST": False, "ALERT_WEBHOOK_SECRET": False,
                 "RTB_API_TOKEN": True, "EVENT_TOKEN_SECRET": True}
        self.assertEqual(env_check.check_env04(clean).status, PASS)
        for name in ("ORD_OZON_API_KEY", "SMTP_HOST", "SMTP_PASSWORD", "AI_GATEWAY_API_KEY", "STRIPE_SECRET_KEY",
                     "ALERT_WEBHOOK_SECRET", "SENTRY_DSN", "YOOKASSA_SHOP_ID"):
            res = env_check.check_env04(dict(clean, **{name: True}))
            self.assertEqual(res.status, FAIL, name)
            self.assertIn(name, res.detail)
        self.assertEqual(env_check.check_env04({}).status, NOT_TESTED)

    def test_env05_report_reproducibility(self):
        import env_check
        good = {"commit_sha": "a" * 40, "images": {"backend": "sha256:" + "b" * 64}}
        self.assertEqual(env_check.check_env05(good).status, PASS)
        for bad in ({}, {"commit_sha": "abc", "images": good["images"]}, {"commit_sha": "a" * 40, "images": {}},
                    {"commit_sha": "a" * 40, "images": {"backend": "latest"}}):
            self.assertEqual(env_check.check_env05(bad).status, FAIL)

    def test_env_check_cli_guard_rejects_non_stand_dsn(self):
        import env_check
        self.assertEqual(env_check.main(["--dsn", "postgresql://u@db.example.com/centraldsp", "--run-id", "x"]), 2)
        self.assertEqual(env_check.main(["--dsn", "postgresql://u@127.0.0.1/centraldsp", "--run-id", "x"]), 2)

    def test_stand_targeting_guards_and_isolation_contract(self):
        import stand_targeting
        base = ["--api-url", "http://127.0.0.1:9", "--bidder", "http://127.0.0.1:1", "--bidder", "http://127.0.0.1:2",
                "--dsn", "postgresql://u@127.0.0.1/db_stand", "--admin-email", "a@b", "--admin-password", "x", "--run-id", "x"]
        keep = {k: os.environ.pop(k, None) for k in ("CENTRALDSP_TEST_MODE", "CDSP_STAND_TEST0", "RTB_API_TOKEN")}
        try:
            self.assertEqual(stand_targeting.main(base), 2)                      # нет TEST_MODE
            os.environ["CENTRALDSP_TEST_MODE"] = "1"
            self.assertEqual(stand_targeting.main(base), 2)                      # нет CDSP_STAND_TEST0 (бюджет идёт на test=0)
            os.environ["CDSP_STAND_TEST0"] = "1"
            self.assertEqual(stand_targeting.main(base), 2)                      # нет RTB_API_TOKEN
            os.environ["RTB_API_TOKEN"] = "t"
            bad_dsn = [a if not a.startswith("postgresql") else "postgresql://u@127.0.0.1/centraldsp" for a in base]
            self.assertEqual(stand_targeting.main(bad_dsn), 2)                   # БД без stand
            remote = [a if a != "http://127.0.0.1:2" else "http://203.0.113.5:2" for a in base]
            self.assertEqual(stand_targeting.main(remote), 2)                    # не loopback
            one = ["--api-url", "http://127.0.0.1:9", "--bidder", "http://127.0.0.1:1", *base[6:]]
            self.assertEqual(stand_targeting.main(one), 2)                       # одна реплика
        finally:
            for k, v in keep.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v
        # Изоляция: домен запуска уникален, страна сценария не RU (RU занята основной кампанией стенда).
        self.assertNotEqual(stand_targeting.ISOLATED_COUNTRY, "RU")
        self.assertEqual(stand_targeting.PROPAGATION_DEADLINE_S, 35.0)           # 30 с тикер фида + 5 с запас: не ослаблять

    def test_tgt02_dates_follow_moscow_day_with_negative_control(self):
        import stand_targeting as st
        from datetime import datetime, timezone

        def mismatches(plan, feed_today):
            return [label for label, fields, expect in plan
                    if (expect == "bid") != st.feed_window_open(fields.get("start_date", st.BASE_START),
                                                                fields.get("end_date", st.BASE_END), feed_today)]

        # 22:30 UTC 10.03 = 01:30 МСК 11.03: даты UTC и МСК расходятся (окно 21:00-24:00 UTC).
        now = datetime(2026, 3, 10, 22, 30, tzinfo=timezone.utc)
        msk, utc = st.msk_today(now), now.date()
        self.assertEqual((msk.isoformat(), utc.isoformat()), ("2026-03-11", "2026-03-10"))
        self.assertEqual(mismatches(st.tgt02_plan(msk), msk), [])             # план по МСК совпадает с правилом фида
        bad = mismatches(st.tgt02_plan(utc), msk)                             # негативный контроль: расчёт по UTC
        self.assertIn("end_date=сегодня МСК", bad)                            # end_date=сегодня(UTC)=вчера МСК: фид даёт no-bid
        self.assertIn("start_date=end_date=сегодня МСК", bad)
        # Вне окна расхождения оба расчёта совпадают.
        noon = datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)
        self.assertEqual(st.msk_today(noon), noon.date())

    def test_caddy_controls_differ_from_production_and_detector_finds_tokens(self):
        import stand_caddy
        prod = (Path(__file__).resolve().parents[2] / "Caddyfile").read_text()
        nostrip, nolog = stand_caddy.make_controls(prod)
        act = lambda t: "\n".join(ln for ln in t.splitlines() if not ln.lstrip().startswith("#"))  # noqa: E731
        self.assertNotIn("request_header -X-CentralDSP", act(nostrip))
        self.assertIn("request_header -X-CentralDSP-Internal-Check", act(prod))
        self.assertIn("format filter", act(nostrip))
        self.assertNotIn("format filter", act(nolog))
        self.assertIn("format json", act(nolog))
        self.assertIn("request_header -X-CentralDSP-Internal-Check", act(nolog))
        # Если боевой файл потерял правило, контроль не должен молча совпасть с ним.
        with self.assertRaises(ValueError):
            stand_caddy.make_controls(prod.replace("request_header -X-CentralDSP-Skip-Token", "# x"))
        with self.assertRaises(ValueError):
            stand_caddy.make_controls(prod.replace("format filter", "format console"))
        secrets_ = {"partner-token": "tok-abcdef0123456789", "rtb-api-token": "rtb-secret-0123456789"}
        clean = json.dumps({"logger": "http.log.access.log0", "request": {"uri": "/rtb/bid/k", "headers": {
            "X-Stand-Vector": ["header"], "X-Centraldsp-Token": ["REDACTED"]}}})
        leaky = json.dumps({"logger": "http.log.access.log0", "request": {"uri": "/rtb/bid/k?token=tok-abcdef0123456789",
                                                                          "headers": {"X-Stand-Vector": ["query"]}}})
        self.assertEqual(stand_caddy.leak_counts(clean, secrets_), {})
        found = stand_caddy.leak_counts(clean + "\n" + leaky + "\n", secrets_)
        self.assertEqual(found, {"query": {"partner-token": 1}})
        self.assertNotIn("tok-abcdef0123456789", json.dumps(found))
        self.assertEqual(stand_caddy.leak_counts("not json rtb-secret-0123456789", secrets_), {"?": {"rtb-api-token": 1}})

    def test_mon11_14_judges_pass_good_and_fail_each_violation(self):
        from decimal import Decimal as D
        from money_judges import (judge_late_win, judge_loss_control, judge_loss_release, judge_race,
                                  judge_ttl_release)
        r = D("0.05")
        good = dict(reserve=r, res0=D("1"), res_bid=D("1.05"), res_after=D("1"), av0=D("100"), av_after=D("100"),
                    pending_after=False, spend_n=0)
        self.assertTrue(judge_loss_release(**good))
        for bad in ({"res_after": D("1.05")},            # резерв не вернулся
                    {"res_after": D("0.95")},            # вернулся дважды
                    {"av_after": D("99.95")},            # avail не восстановлен
                    {"pending_after": True},             # бид остался в pending:bids
                    {"spend_n": 1},                      # loss привёл к списанию
                    {"res_bid": D("1.5")}):              # резерв не на цену ставки
            self.assertFalse(judge_loss_release(**{**good, **bad}), bad)
        self.assertTrue(judge_loss_control(reserve=r, res0=D("1"), res_bid=D("1.05"), pending_bid=True))
        self.assertFalse(judge_loss_control(reserve=r, res0=D("1"), res_bid=D("1"), pending_bid=True))
        self.assertFalse(judge_loss_control(reserve=r, res0=D("1"), res_bid=D("1.05"), pending_bid=False))
        spends = {"a": (1, D("0.03")), "b": (0, D("0"))}
        race = dict(spends=spends, res0=D("1"), res1=D("1"), avail_delta=D("0.03"), ledger_delta=D("0.03"))
        self.assertTrue(judge_race(**race))
        self.assertFalse(judge_race(**{**race, "spends": {**spends, "c": (2, D("0.06"))}}))      # двойное списание
        self.assertFalse(judge_race(**{**race, "res1": D("1.05")}))                              # резерв завис
        self.assertFalse(judge_race(**{**race, "avail_delta": D("0.06")}))                       # avail расходится с ledger
        ttl = dict(ttl_set=90.0, released_in=95, pending_after=False, expired_metric_delta=1)
        self.assertTrue(judge_ttl_release(**ttl))
        self.assertTrue(judge_ttl_release(**{**ttl, "expired_metric_delta": None}))
        for bad in ({"ttl_set": 600.0}, {"ttl_set": None}, {"released_in": 150}, {"pending_after": True},
                    {"expired_metric_delta": 0}):
            self.assertFalse(judge_ttl_release(**{**ttl, **bad}), bad)
        late = dict(spend=(1, D("0.03")), cost=D("0.03"), res0=D("1"), res1=D("1"), avail_delta=D("0.03"),
                    ledger_delta=D("0.03"))
        self.assertTrue(judge_late_win(**late))
        for bad in ({"spend": (2, D("0.06"))}, {"spend": (0, D("0"))}, {"res1": D("-0.03")},
                    {"avail_delta": D("0"), "ledger_delta": D("0.03")}, {"spend": (1, D("0.3"))}):
            self.assertFalse(judge_late_win(**{**late, **bad}), bad)

    def test_stand_caddy_guard(self):
        import stand_caddy
        a = stand_caddy.argparse.Namespace(proxy="http://127.0.0.1:18080", ctl_nostrip="http://127.0.0.1:18081",
                                           ctl_nolog="http://example.com:18082")
        old = dict(os.environ)
        try:
            os.environ["CENTRALDSP_TEST_MODE"] = "1"
            os.environ["COMPOSE_PROJECT_NAME"] = "centraldsp-ci-stand-1"
            self.assertIn("loopback", stand_caddy.guard(a))
            a.ctl_nolog = "http://127.0.0.1:18082"
            self.assertIsNone(stand_caddy.guard(a))
            os.environ["COMPOSE_PROJECT_NAME"] = "centraldsp"
            self.assertIn("COMPOSE_PROJECT_NAME", stand_caddy.guard(a))
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_sta_judges_pass_good_and_fail_each_violation(self):
        from decimal import Decimal as D
        from sta_judges import judge_outage, judge_restart, judge_three_way
        ids = [f"b{i}" for i in range(30)]
        rows = {b: 1 for b in ids}
        good = dict(sent_ids=ids, rows_by_id=rows, stats_bids_delta=30, backlog_seen=12)
        self.assertEqual(judge_restart(**good)[0], True)
        self.assertFalse(judge_restart(**{**good, "rows_by_id": {k: v for k, v in rows.items() if k != "b3"}})[0])   # потеря
        self.assertFalse(judge_restart(**{**good, "rows_by_id": {**rows, "b4": 2}})[0])                            # дубль
        self.assertFalse(judge_restart(**{**good, "rows_by_id": {**rows, "zz": 1}})[0])                            # лишняя строка
        self.assertFalse(judge_restart(**{**good, "stats_bids_delta": 31})[0])                                     # счётчик задвоен
        self.assertFalse(judge_restart(**{**good, "stats_bids_delta": 29})[0])                                     # счётчик недобран
        self.assertFalse(judge_restart(**{**good, "sent_ids": ids + ["b0"]})[0])                                   # повтор id в отправленных
        self.assertIsNone(judge_restart(**{**good, "backlog_seen": 0})[0])                                         # перезапуск не под нагрузкой
        self.assertIsNone(judge_restart(**{**good, "sent_ids": ids[:5]})[0])
        out = dict(sent_ids=ids, rows_by_id=rows, stats_bids_delta=30, db_was_down=True, xlen_growth=30)
        self.assertEqual(judge_outage(**out)[0], True)
        self.assertIsNone(judge_outage(**{**out, "db_was_down": False})[0])                                        # контроль простоя
        self.assertFalse(judge_outage(**{**out, "xlen_growth": 10})[0])                                            # backlog не сохранён
        self.assertFalse(judge_outage(**{**out, "rows_by_id": {k: v for k, v in rows.items() if k != "b9"}})[0])
        self.assertFalse(judge_outage(**{**out, "rows_by_id": {**rows, "b9": 2}})[0])
        m = dict(purchase_sim=D("0.45"), ledger=D("0.45"), net_stats=D("0.45"), admin_api=D("0.45"),
                 client_api=D("0.585"), mult=D("1.3"))
        self.assertTrue(judge_three_way(**m)[0])
        for bad in ({"ledger": D("0.44")}, {"net_stats": D("0.46")}, {"admin_api": D("0.585")},
                    {"client_api": D("0.45")},                    # наценка не применена: клиент видит закупку
                    {"client_api": D("0.6")},                     # наценка больше
                    {"client_api": D("0.45") * D("1.3") * D("1.3")}):  # наценка применена дважды
            self.assertFalse(judge_three_way(**{**m, **bad})[0], bad)

    def test_audit_parser_reads_ids(self):
        audit = Path(__file__).resolve().parents[2] / "docs" / "audit" / "pre_ssp_test_audit.md"
        if not audit.is_file():
            self.skipTest("audit file not found")
        ids = dict(run_suite.audit_ids(audit))
        self.assertGreater(len(ids), 150)
        from scenarios import IMPLEMENTED_IDS
        self.assertTrue(IMPLEMENTED_IDS <= set(ids), IMPLEMENTED_IDS - set(ids))


class ZapVerdictTests(unittest.TestCase):
    """ACC-10: вердикт обязан падать на High, исключённом маршруте, POST, пустом прогоне и без hook."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(Path(__file__).resolve().parent / "zap"))
        import verdict
        cls.v = verdict
        cls.patterns = verdict.load_patterns(Path(__file__).resolve().parent / "zap" / "excluded_routes.txt")
        cls.allowed = verdict.load_allowed(Path(__file__).resolve().parent / "zap" / "allowed_findings.txt")

    PAGE = "http://ci-stand.local:18080/campaigns"

    def run_eval(self, risk="1", requests=(("GET", "/a", 200),), marker=True, exit_code=2, require_ok=(),
                 rule="1", urls=("u",), cap=0):
        report = {"site": [{"alerts": [{"pluginid": rule, "riskcode": risk, "name": "x",
                                        "instances": [{"uri": u} for u in urls]}]}]}
        hook = {"excluded": self.patterns, "seeds": ["/a"], "post_form": "false",
                "max_alerts_per_rule": cap} if marker else None
        return self.v.evaluate(report, hook, list(requests), self.patterns, exit_code, list(require_ok), self.allowed)

    def test_clean_run_passes_and_counts_levels(self):
        result = self.run_eval()
        self.assertEqual(result["status"], "PASS", result["problems"])
        self.assertEqual(result["counts"]["Low"], 1)

    def test_only_allowed_medium_passes(self):
        urls = (self.PAGE, "http://ci-stand.local:18080/", "http://ci-stand.local:18080/rtb-test", "http://ci-stand.local:18080/api")
        result = self.run_eval(risk="2", rule="10038", urls=urls)
        self.assertEqual(result["status"], "PASS", result["problems"])
        self.assertTrue(result["alerts"][0]["allowed"])

    def test_new_medium_fails(self):
        for name, kwargs in {
            "new_rule": {"rule": "10202", "urls": (self.PAGE,)},
            "allowed_rule_on_api": {"rule": "10038", "urls": (self.PAGE, "http://ci-stand.local:18080/api/users")},
            "allowed_rule_on_api_root": {"rule": "10038", "urls": ("http://ci-stand.local:18080/api/",)},
            "allowed_rule_other_host": {"rule": "10038", "urls": ("http://evil.example/",)},
            "no_instances": {"rule": "10038", "urls": ()},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.run_eval(risk="2", **kwargs)["status"], "FAIL")

    def test_high_is_never_allowed(self):
        self.assertEqual(self.run_eval(risk="3", rule="10038", urls=(self.PAGE,))["status"], "FAIL")

    def test_allowlist_entry_needs_reason_and_finding(self):
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "allowed.txt"
            bad.write_text("10038 :: .* :: причина\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.v.load_allowed(bad)

    def test_bad_data_fails(self):
        for name, kwargs in {
            "high": {"risk": "3"},
            "excluded": {"requests": [("GET", "/a", 200), ("GET", "/api/rtb/win?bid=1", 200)]},
            "cron": {"requests": [("GET", "/a", 200), ("GET", "/api/cron/reset-daily", 404)]},
            "optout": {"requests": [("GET", "/a", 200), ("GET", "/sync/optout", 200)]},
            "post": {"requests": [("GET", "/a", 200), ("POST", "/api/users", 201)]},
            "delete": {"requests": [("GET", "/a", 200), ("DELETE", "/api/campaigns/1", 200)]},
            "seed_missed": {"requests": [("GET", "/b", 200)]},
            "empty_log": {"requests": []},
            "no_hook": {"marker": False},
            "capped_report": {"cap": 10},
            "zap_fail": {"exit_code": 1},
            "zap_error": {"exit_code": 3},
            "no_session": {"require_ok": ["/api/auth/me"]},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.run_eval(**kwargs)["status"], "FAIL")

    def test_allowed_routes_are_not_excluded(self):
        for path in ("/api/users", "/api/users/me/markup", "/api/auth/me", "/api/billing/summary", "/rtb-test"):
            with self.subTest(path):
                self.assertEqual(self.run_eval(requests=[("GET", "/a", 200), ("GET", path, 200)])["status"], "PASS")


class SchedulerJudgeTests(unittest.TestCase):
    """SCH-02 и поздний burl: судьи обязаны падать на двойном запуске и двойных деньгах."""

    def test_single_run(self):
        from sched_judges import judge_single_run
        good = {"runs_delta": 1, "executions": 1, "contenders": 2}
        self.assertEqual(judge_single_run(**good), [])
        for bad in ({"runs_delta": 2}, {"executions": 2}, {"executions": 0}, {"contenders": 1}):
            with self.subTest(bad):
                self.assertTrue(judge_single_run(**{**good, **bad}))

    def test_held_and_expired(self):
        from sched_judges import judge_expired, judge_held_without_scheduler
        held = {"still_pending": True, "expired_events": 0, "reserve_held": "0.05", "cost": "0.05"}
        self.assertEqual(judge_held_without_scheduler(**held), [])
        for bad in ({"still_pending": False}, {"expired_events": 1}, {"reserve_held": "0"}):
            with self.subTest(bad):
                self.assertTrue(judge_held_without_scheduler(**{**held, **bad}))
        expired = {"pending": False, "expired_events": 1, "spend_n": 0, "reserve_left": "0"}
        self.assertEqual(judge_expired(**expired), [])
        for bad in ({"pending": True}, {"expired_events": 0}, {"spend_n": 1}, {"reserve_left": "0.05"}):
            with self.subTest(bad):
                self.assertTrue(judge_expired(**{**expired, **bad}))

    def test_late_burl(self):
        from sched_judges import judge_late_burl
        good = {"codes": [200, 200], "late": True, "spend_n": 1, "spend": "0.03", "cost": "0.03", "billable_late": 1,
                "ledger_delta": "0.03", "avail_delta": "-0.03", "reserve_left": "0"}
        self.assertEqual(judge_late_burl(**good), [])
        for bad in ({"late": False}, {"spend_n": 2, "spend": "0.06"}, {"spend_n": 0, "spend": "0"}, {"billable_late": 0},
                    {"ledger_delta": "0.06"}, {"avail_delta": "0"}, {"reserve_left": "-0.05"}, {"codes": [200, 500]}):
            with self.subTest(bad):
                self.assertTrue(judge_late_burl(**{**good, **bad}))


if __name__ == "__main__":
    unittest.main()
