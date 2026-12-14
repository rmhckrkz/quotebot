"""SKU, name and date normalization helpers."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

from dateutil import parser as dparser

_DASHES = dict.fromkeys(map(ord, "‐‑‒–—−"), "-")


def sku_key(value: str) -> str:
    """Canonical form of a part number so different spellings line up.

    'c9200-48p-e=' -> 'C920048PE', 'FortiGate-40F' -> 'FORTIGATE40F'.
    """
    if not value:
        return ""
    v = str(value).translate(_DASHES).upper().strip()
    v = v.rstrip("=")                       # Cisco spare suffix
    v = re.sub(r"[\s\-_/.:]", "", v)
    return v


MODEL_RE = re.compile(r"\b(FortiGate|FortiSwitch|FortiAP|FG|FGT)[- ]?(\d{2,4}[A-Z]{0,2})\b", re.I)


def model_tokens(text: str) -> set[str]:
    """Pull product model tokens out of free text (e.g. 'FortiGate-601E')."""
    out = set()
    for m in MODEL_RE.finditer(text or ""):
        out.add("FORTIGATE" + m.group(2).upper())
    return out


_STOP = {"company", "co", "ltd", "llc", "holding", "holdings", "group", "markets", "market",
         "the", "corp", "corporation", "est", "establishment", "trading", "inc", "al", "el"}


def name_core(name: str) -> str:
    words = re.split(r"[^a-z0-9]+", (name or "").lower())
    return "".join(w for w in words if w and w not in _STOP)


def same_party(a: str, b: str, aliases: Optional[list[str]] = None) -> bool:
    """Loose company-name comparison: 'Al-Othaim' ~ 'ABDULLAH ALOTHAIM MARKETS'."""
    cands = [a] + list(aliases or [])
    sb = re.sub(r"[^a-z0-9]", "", (b or "").lower())
    for c in cands:
        core = name_core(c)
        if core and (core in sb or name_core(b) in re.sub(r"[^a-z0-9]", "", c.lower())):
            return True
    return False


def parse_date(value) -> Optional[date]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    s = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", s)
    try:
        return dparser.parse(s, dayfirst=True, fuzzy=True).date()
    except (ValueError, OverflowError):
        return None


MONEY_RE = re.compile(r"(?:SAR|USD|\$)?\s*([\d,]+\.\d{2}|[\d,]+)")


def money(text: str):
    from .models import D
    m = MONEY_RE.search(text or "")
    return D(m.group(1)) if m else None
