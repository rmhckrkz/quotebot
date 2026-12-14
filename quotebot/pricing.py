"""Margin rules and selling-price calculation.

mode 'markup': price = cost x (1 + pct)       cost 100 @ 20% -> 120
mode 'margin': price = cost / (1 - pct)       cost 100 @ 20% -> 125
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Optional

from .matcher import CheckResult
from .models import Line

VAT = Decimal("0.15")


@dataclass
class MarginRules:
    default_pct: Decimal = Decimal("15")
    mode: str = "markup"                 # markup | margin
    rounding: str = "cent"               # cent | whole | up_whole
    by_brand: dict[str, Decimal] = field(default_factory=dict)
    by_vendor: dict[str, Decimal] = field(default_factory=dict)

    def pct_for(self, line: Line, vendor: str) -> Decimal:
        for k, v in self.by_vendor.items():
            if k.lower() in (vendor or "").lower():
                return Decimal(str(v))
        if line.brand and line.brand in self.by_brand:
            return Decimal(str(self.by_brand[line.brand]))
        return Decimal(str(self.default_pct))


def sell_price(cost: Decimal, pct: Decimal, mode: str, rounding: str = "cent") -> Decimal:
    p = Decimal(pct) / 100
    if mode == "margin":
        if p >= 1:
            raise ValueError("Margin must be below 100%")
        price = cost / (1 - p)
    else:
        price = cost * (1 + p)
    if rounding == "whole":
        return price.quantize(Decimal("1"), ROUND_HALF_UP)
    if rounding == "up_whole":
        return price.quantize(Decimal("1"), ROUND_CEILING)
    return price.quantize(Decimal("0.01"), ROUND_HALF_UP)


@dataclass
class EstimateLine:
    item: str
    description: str
    qty: Decimal
    unit_cost: Decimal
    pct: Decimal
    rate: Decimal
    source: Line

    @property
    def amount(self) -> Decimal:
        return (self.rate * self.qty).quantize(Decimal("0.01"))

    @property
    def cost_total(self) -> Decimal:
        return (self.unit_cost * self.qty).quantize(Decimal("0.01"))


def zoho_description(l: Line) -> str:
    parts = []
    if l.contract:
        model = l.product.replace("FORTIGATE", "FortiGate-") if l.product else ""
        parts.append(f"{model} x{len(l.serials)} units - {l.description}".strip(" -"))
        parts.append(f"Contract {l.contract}")
    else:
        parts.append(" - ".join(x for x in [l.product if l.product != l.sku else "", l.description] if x))
    if l.start and l.end:
        parts.append(f"Coverage {l.start:%d-%b-%Y} to {l.end:%d-%b-%Y}")
    elif l.end:
        parts.append(f"Coverage until {l.end:%d-%b-%Y}")
    if l.term:
        parts.append(f"Term {l.term}")
    return " | ".join(p for p in parts if p)


def build_estimate(result: CheckResult, rules: MarginRules,
                   overrides: Optional[dict[int, Decimal]] = None,
                   include_extra: bool | set[int] = False) -> list[EstimateLine]:
    """include_extra: True = all EXTRA lines, a set = only those quote line numbers."""
    overrides = overrides or {}
    lines = result.matched_quote_lines()
    for r in result.lines:
        if r.status == "EXTRA":
            q = r.quote_lines[0]
            if include_extra is True or (isinstance(include_extra, set) and q.line_no in include_extra):
                lines.append(q)
    out = []
    for l in lines:
        pct = Decimal(str(overrides.get(l.line_no, rules.pct_for(l, result.quote.vendor))))
        cost = l.unit_cost or Decimal("0")
        out.append(EstimateLine(item=l.sku or l.product, description=zoho_description(l), qty=l.qty,
                                unit_cost=cost, pct=pct, rate=sell_price(cost, pct, rules.mode, rules.rounding),
                                source=l))
    return out


def totals(est: list[EstimateLine]) -> dict[str, Decimal]:
    sub = sum((e.amount for e in est), Decimal("0"))
    cost = sum((e.cost_total for e in est), Decimal("0"))
    vat = (sub * VAT).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return {"cost": cost, "subtotal": sub, "vat": vat, "total": sub + vat, "profit": sub - cost,
            "margin_pct": ((sub - cost) / sub * 100).quantize(Decimal("0.01")) if sub else Decimal("0")}
