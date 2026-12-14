"""JSON round-trip for Quote / Request / CheckResult so they can be stored in the database."""
from __future__ import annotations

import dataclasses
import json
from datetime import date
from decimal import Decimal

from .models import Line, Quote, Request
from .normalize import parse_date


def _default(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, date):
        return o.isoformat()
    raise TypeError(type(o))


def dumps(obj) -> str:
    return json.dumps(dataclasses.asdict(obj), default=_default)


def _line(d: dict) -> Line:
    d = dict(d)
    for k in ("qty", "unit_cost", "discount", "list_price"):
        if d.get(k) is not None:
            d[k] = Decimal(str(d[k]))
    for k in ("start", "end"):
        d[k] = parse_date(d.get(k))
    return Line(**{k: v for k, v in d.items() if k in Line.__dataclass_fields__})


def quote_from_json(s: str) -> Quote:
    d = json.loads(s)
    d["lines"] = [_line(x) for x in d.get("lines", [])]
    for k in ("subtotal", "vat", "total"):
        if d.get(k) is not None:
            d[k] = Decimal(str(d[k]))
    for k in ("quote_date", "valid_until"):
        d[k] = parse_date(d.get(k))
    return Quote(**{k: v for k, v in d.items() if k in Quote.__dataclass_fields__})


def request_from_json(s: str) -> Request:
    d = json.loads(s)
    d["lines"] = [_line(x) for x in d.get("lines", [])]
    return Request(**{k: v for k, v in d.items() if k in Request.__dataclass_fields__})
