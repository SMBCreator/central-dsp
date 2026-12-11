"""SSP-09 (pre_ssp_test_audit): токены SSP не попадают в логи.

Caddy в access-логе (format json) пишет все заголовки запроса; по умолчанию он
скрывает только Cookie/Authorization. SSP шлёт открытый токен в
X-CentralDSP-Token (legacy X-SSP-Token) — на локальном стенде через production
Caddyfile run_suite --scan-file нашёл 32 копии токенов в логе Caddy.
Ключи заголовков в логе Caddy канонизированы Go: X-Centraldsp-Token.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = (ROOT / "Caddyfile").read_text()
SECRET_HEADERS = ("X-Centraldsp-Token", "X-Ssp-Token", "X-Centraldsp-Internal-Check")


def _active(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def _log_block(text: str) -> str:
    body = _active(text)
    m = re.search(r"^\s*log\s*\{", body, re.M)
    assert m, "в Caddyfile нет блока log"
    depth = 0
    for j in range(m.end() - 1, len(body)):
        depth += {"{": 1, "}": -1}.get(body[j], 0)
        if depth == 0:
            return body[m.start():j + 1]
    raise AssertionError("незакрытый блок log")


def test_access_log_deletes_secret_headers():
    block = _log_block(CADDYFILE)
    assert re.search(r"format\s+filter\b", block), "access-лог должен идти через format filter"
    assert re.search(r"wrap\s+json\b", block), "формат лога остаётся json (wrap json)"
    for h in SECRET_HEADERS:
        assert re.search(rf"request>headers>{re.escape(h)}\s+delete\b", block), f"лог Caddy должен удалять {h}"
