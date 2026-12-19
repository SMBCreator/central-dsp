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


def _uri_rule(block: str):
    m = re.search(r'request>uri\s+regexp\s+"([^"]+)"\s+"([^"]*)"', block)
    assert m, "лог Caddy должен чистить request>uri (query и путь /rtb/bid/...): токен в URL попадал в access-лог"
    # Go RE2 и Python re совпадают на этом подмножестве; $1$2 -> \g<1>\g<2> (пустая группа = "").
    return m.group(1), re.sub(r"\$(\d)", r"\\g<\1>", m.group(2))


def _logged_uri(uri: str) -> str:
    pattern, repl = _uri_rule(_log_block(CADDYFILE))
    return re.sub(pattern, repl, uri)


def test_access_log_uri_never_keeps_partner_token_in_query_or_path():
    key, token = "Ab1_-Cd2Ef3Gh4Ij5Kl6M7", "T0kEn_Abc-1234567890123456789012"
    assert (len(key), len(token)) == (22, 32)  # token_urlsafe(16) и token_urlsafe(24)
    for uri in (f"/rtb/bid/{key}?token={token}", f"/rtb/bid/{key}?ssp_token={token}&access_token={token}",
                f"/rtb/bid/{key}/{token}", f"/rtb/bid/{token}", f"/rtb/bid/{token}?x=1", f"/rtb/bid/{key}?internal_token={token}"):
        assert token not in _logged_uri(uri), f"токен остался в логе для {uri.replace(token, '<token>')}"


def test_access_log_uri_keeps_endpoint_key_for_diagnostics():
    key = "Ab1_-Cd2Ef3Gh4Ij5Kl6M7"
    assert _logged_uri(f"/rtb/bid/{key}") == f"/rtb/bid/{key}"
    assert _logged_uri(f"/rtb/bid/{key}?a=b") == f"/rtb/bid/{key}"
    assert _logged_uri("/rtb/loss?bid=abc") == "/rtb/loss?bid=abc"  # остальные пути без изменений


def test_access_log_uri_never_keeps_share_token_in_path():
    """F-13: токен публичной ссылки отчёта (share_links.token, token_urlsafe(24)) лежит в пути без авторизации."""
    token = "T0kEn_Abc-1234567890123456789012"
    for uri in (f"/api/share/public/{token}", f"/api/share/public/{token}?hours=24", f"/share/{token}",
                f"/share/{token}/", f"/share/{token}?x=1"):
        assert token not in _logged_uri(uri), f"токен остался в логе для {uri.replace(token, '<token>')}"
    assert _logged_uri(f"/api/share/public/{token}?hours=24") == "/api/share/public/"
    assert _logged_uri("/share/") == "/share/"
    assert _logged_uri("/api/campaigns?x=1") == "/api/campaigns?x=1"  # прочие пути без изменений
