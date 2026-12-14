"""Checks a vendor quote against the client request.

Line results:  MATCH, MATCH_BY_DESCRIPTION, QTY_MISMATCH, MISSING, EXTRA, INCLUDED
Issue levels:  BLOCK (needs a decision), WARN (look at it), INFO
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from .models import Line, Quote, Request
from .normalize import model_tokens, same_party, sku_key

VAT_RATE = Decimal("0.15")
UNKNOWN_PARTY = {"not provided", "n/a", "na", "tbd", "-", "none"}
_WORD_STOP = {"for", "and", "the", "with", "plan", "pricing", "license", "licence", "renewal", "year", "users"}


@dataclass
class LineResult:
    status: str
    req: Optional[Line] = None
    quote_lines: list[Line] = field(default_factory=list)
    detail: str = ""


@dataclass
class Issue:
    level: str
    code: str
    message: str
    ref: str = ""


@dataclass
class CheckResult:
    request: Request
    quote: Quote
    lines: list[LineResult] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def blocking(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "BLOCK"]

    @property
    def status(self) -> str:
        return "READY" if not self.blocking else "NEEDS DECISION"

    def matched_quote_lines(self) -> list[Line]:
        out = []
        for r in self.lines:
            if r.status in ("MATCH", "MATCH_BY_DESCRIPTION", "QTY_MISMATCH"):
                out += [q for q in r.quote_lines if (q.unit_cost or 0) > 0]
        return out


def _keys(l: Line) -> set[str]:
    ks = {sku_key(l.sku), sku_key(l.product)}
    if ":" in (l.sku or ""):
        ks.add(sku_key(l.sku.split(":")[0]))
    ks |= model_tokens(" ".join([l.sku, l.product, l.description]))
    return {k for k in ks if len(k) >= 4}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 1 and w not in _WORD_STOP}


def _desc_score(a: Line, b: Line) -> float:
    wa, wb = _words(a.description + " " + a.sku), _words(b.description + " " + b.sku)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _ref(l: Line) -> str:
    return f"Q{l.line_no} {l.sku or l.product}"


def check(req: Request, quote: Quote, today: Optional[date] = None) -> CheckResult:
    today = today or date.today()
    res = CheckResult(req, quote)
    add = lambda lvl, code, msg, ref="": res.issues.append(Issue(lvl, code, msg, ref))
    used: set[int] = set()

    def party_ok(l: Line) -> bool:
        if not req.end_customer or not l.end_customer or l.end_customer.strip().lower() in UNKNOWN_PARTY:
            return True
        return same_party(req.end_customer, l.end_customer, req.end_customer_aliases)

    # ---- line by line -------------------------------------------------------
    for rl in req.lines:
        rk = _keys(rl)
        cands = [q for q in quote.lines if id(q) not in used and rk & _keys(q)]
        how = "MATCH"
        if not cands:
            scored = sorted(((_desc_score(rl, q), q) for q in quote.lines if id(q) not in used),
                            key=lambda x: x[0], reverse=True)
            if scored and scored[0][0] >= 0.4:
                cands, how = [scored[0][1]], "MATCH_BY_DESCRIPTION"
        own = [q for q in cands if party_ok(q)]
        if not own:
            res.lines.append(LineResult("MISSING", rl, [], "Not found in the vendor quote"
                                        + (" for this end customer" if cands else "")))
            add("BLOCK", "MISSING", f"Requested item not quoted: {rl.sku or rl.description} x{rl.qty}", f"R{rl.line_no}")
            continue
        for q in own:
            used.add(id(q))
        charged = [q for q in own if (q.unit_cost or 0) > 0] or own
        qty = sum((q.device_count for q in charged), Decimal("0"))
        detail = ""
        status = how
        if qty != rl.qty:
            status = "QTY_MISMATCH"
            detail = f"Requested {rl.qty}, quoted {qty}"
            add("BLOCK", "QTY", f"{rl.sku or rl.description}: requested {rl.qty}, vendor quoted {qty}", f"R{rl.line_no}")
        if how == "MATCH_BY_DESCRIPTION":
            add("BLOCK", "CONFIRM_ITEM", f"Matched by description only: '{rl.description}' -> "
                f"{charged[0].sku} '{charged[0].description}'. Confirm it is the same product.", f"R{rl.line_no}")
        if rl.end:
            for q in charged:
                if q.end and abs((q.end - rl.end).days) > 31:
                    add("WARN", "PERIOD", f"{q.sku}: coverage ends {q.end:%d-%b-%Y}, request says {rl.end:%d-%b-%Y}", _ref(q))
        if rl.term and any(q.term and q.term.upper() != rl.term.upper() for q in charged):
            add("WARN", "TERM", f"{rl.sku or rl.description}: term differs from request ({rl.term})", f"R{rl.line_no}")
        res.lines.append(LineResult(status, rl, own, detail))

    # ---- quote lines nobody asked for ---------------------------------------
    for q in quote.lines:
        if id(q) in used:
            continue
        wrong = not party_ok(q)
        if (q.unit_cost or 0) == 0:
            res.lines.append(LineResult("INCLUDED", None, [q], "No charge"
                                        + (f"; end customer {q.end_customer}" if wrong else "")))
            if wrong:
                add("WARN", "OTHER_CUSTOMER_ZERO", f"Zero-priced line for another end customer ({q.end_customer})", _ref(q))
            continue
        msg = f"Not in client request: {q.sku} {q.product} x{q.device_count} = {q.ext_cost:,.2f}"
        if wrong:
            msg += f" (end customer on quote: {q.end_customer})"
        res.lines.append(LineResult("EXTRA", None, [q], msg))
        add("BLOCK", "EXTRA_OTHER_CUSTOMER" if wrong else "EXTRA", msg, _ref(q))

    # ---- quote level --------------------------------------------------------
    if quote.valid_until is None:
        add("WARN", "NO_VALIDITY", "Quote has no validity date; ask the vendor to confirm the price is still valid")
    elif quote.valid_until < today:
        add("BLOCK", "EXPIRED", f"Quote/price protection expired on {quote.valid_until:%d-%b-%Y}; request a refreshed quote")
    elif quote.valid_until <= today + timedelta(days=3):
        add("WARN", "EXPIRING", f"Quote expires on {quote.valid_until:%d-%b-%Y}")

    calc = quote.computed_subtotal.quantize(Decimal("0.01"))
    if quote.subtotal is not None and abs(calc - quote.subtotal) > Decimal("1.00"):
        add("BLOCK", "TOTALS", f"Line totals add up to {calc:,.2f} but quote subtotal is {quote.subtotal:,.2f}")
    if quote.subtotal is not None and quote.vat is not None:
        exp = (quote.subtotal * VAT_RATE).quantize(Decimal("0.01"))
        if abs(exp - quote.vat) > Decimal("0.05"):
            add("WARN", "VAT", f"VAT on quote {quote.vat:,.2f} is not 15% of subtotal ({exp:,.2f})")
    if quote.currency.upper() != "SAR":
        add("WARN", "CURRENCY", f"Quote is in {quote.currency}; convert to SAR before pricing")
    if req.end_customer and (not quote.end_customer or quote.end_customer.strip().lower() in UNKNOWN_PARTY):
        add("BLOCK", "END_CUSTOMER", f"Vendor quote does not state the end customer; confirm it is for {req.end_customer}")
    if quote.revision and quote.revision.strip("0") not in ("", "1"):
        add("INFO", "REVISION", f"Revision {quote.revision}: replaces earlier revisions of {quote.ref}")
    if quote.conditions:
        add("BLOCK", "CONDITIONS", "Vendor conditions to accept: " + "; ".join(quote.conditions))
    for q in quote.lines:
        for n in q.notes:
            lvl = "INFO" if "EOS" in n or "Discount" in n else "WARN"
            add(lvl, "LINE_NOTE", n, _ref(q))
        if q.end and q.end < today:
            add("WARN", "ENDED", f"Coverage on this line already ended {q.end:%d-%b-%Y}", _ref(q))
    for n in quote.notes:
        add("INFO", "NOTE", n)
    return res
