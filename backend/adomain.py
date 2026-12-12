"""adomain в ответе на ставку (OpenRTB `bid.adomain`, находка F-4).

Правило (решение владельца): домен рекламодателя, если он задан; иначе registrable
domain (eTLD+1 по Public Suffix List) ссылки перехода креатива. Если не определить и
так, launch guard не даёт запустить кампанию (`campaigns.compute_diagnostics`).

Единственная реализация на оба биддера: Python-биддер вызывает её напрямую, Go
получает готовое поле `adomain` из фида (`/rtb-feed/campaigns`). Две копии PSL
в разных языках разошлись бы по версиям списка — здесь расходиться нечему.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from urllib.parse import urlsplit

import idna
from publicsuffixlist import PublicSuffixList

_PSL = PublicSuffixList()  # снимок PSL из пакета (ICANN + private), без сети


def effective_adomain(adv_domain: str | None, click_url: str | None) -> str | None:
    """Домен для `bid.adomain` или None, если его не определить."""
    configured = (adv_domain or "").strip()
    if configured:
        return configured
    return registrable_domain(click_url)


@lru_cache(maxsize=4096)
def registrable_domain(url: str | None) -> str | None:
    """eTLD+1 хоста http(s)-ссылки в ASCII (punycode).

    None: не http(s), нет хоста, IP-адрес, одно имя без точки, невалидный IDN,
    хост сам является публичным суффиксом (`co.uk`, `msk.ru`).
    """
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    host = host.rstrip(".")
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    try:
        host = idna.encode(host, uts46=True).decode("ascii")
    except (idna.IDNAError, UnicodeError):
        return None
    if "." not in host:
        return None
    return _PSL.privatesuffix(host)
