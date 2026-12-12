"""SSP-07 (pre_ssp_test_audit): внутренний обход биддера не должен быть доступен снаружи.

bidder-go пропускает IP allowlist и сверку токена партнёра, если в запросе есть
X-CentralDSP-Internal-Check с RTB_API_TOKEN (+ X-CentralDSP-Skip-Token: 1) — так ходит
автопроверка ssp_check.py, но НАПРЯМУЮ на bidder-go:8090, мимо Caddy. Значит, на
публичном входе эти заголовки обязаны срезаться: иначе утечка одного секрета
открывает endpoint любого SSP в обход allowlist и токена. Воспроизведено на
локальном стенде через этот Caddyfile: с настоящим секретом снаружи -> 200.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = (ROOT / "Caddyfile").read_text()
SSP_CHECK = (ROOT / "backend" / "ssp_check.py").read_text()
INTERNAL_HEADERS = ("X-CentralDSP-Internal-Check", "X-CentralDSP-Skip-Token")


def _site_block(text: str) -> str:
    """Тело публичного site-блока {$DOMAIN} { ... } (без закомментированных строк)."""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    body = "\n".join(lines)
    start = body.index("{$DOMAIN} {")
    depth, i = 0, body.index("{", start + len("{$DOMAIN}"))
    for j in range(i, len(body)):
        depth += {"{": 1, "}": -1}.get(body[j], 0)
        if depth == 0:
            return body[i:j + 1]
    raise AssertionError("незакрытый site-блок {$DOMAIN}")


def test_public_site_strips_internal_bypass_headers():
    site = _site_block(CADDYFILE)
    for h in INTERNAL_HEADERS:
        assert re.search(rf"^\s*request_header\s+-{re.escape(h)}\s*$", site, re.M), (
            f"Caddyfile: публичный сайт должен срезать {h} (request_header -{h})")


def test_internal_check_goes_direct_not_through_public_proxy():
    # Срезать заголовки безопасно, только пока автопроверка ходит на bidder напрямую.
    m = re.search(r'BIDDER_URL\s*=\s*os\.environ\.get\("BIDDER_URL",\s*"([^"]+)"\)', SSP_CHECK)
    assert m and m.group(1).startswith("http://bidder-go:"), "ssp_check должен ходить на bidder-go напрямую"
