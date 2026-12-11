"""F-4: bid.adomain — домен рекламодателя, иначе registrable domain ссылки перехода.

Векторы общие с Go (bidder-go/internal/rtb/testdata/adomain_cases.json): Go кладёт в
ставку поле фида `adomain`, которое вычисляет этот же effective_adomain.
"""

import json
from pathlib import Path

import pytest

from adomain import effective_adomain, registrable_domain

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "bidder-go/internal/rtb/testdata/adomain_cases.json").read_text()
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_effective_adomain_vectors(case):
    assert effective_adomain(case["adv_domain"], case["click_url"]) == case["expected"]


def test_registrable_domain_rejects_garbage_without_raising():
    for url in ("http://[::1", "https://exa mple.com/", "https://" + "a" * 300 + ".ru/", "\x00", "ftp://example.ru/"):
        assert registrable_domain(url) is None
