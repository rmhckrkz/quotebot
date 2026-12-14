"""Reader for Exclusive Networks (Fortinet) PDF quotations with a COTERM serial schedule."""
from __future__ import annotations

import re
import subprocess
from collections import Counter, defaultdict

from ..models import D, Line, Quote
from ..normalize import model_tokens, parse_date

LINE_RE = re.compile(
    r"^\s*([\d.]+)\s+COTERM\s*:\s*(\S+)\s+(.*?)\s+SAR\s*([\d,]+\.\d\d)\s+SAR\s*([\d,]+\.\d\d)\s*$", re.M)
SERIAL_RE = re.compile(r"^\s*(F[A-Z0-9]{2,}[A-Z0-9]{8,})\s+(FCZ\S+)\s+(.*?)\s+(\d{1,2}-[A-Za-z]{3}-\d{4})\s+(\d{1,2}-[A-Za-z]{3}-\d{4})\s*$")
PKG_RE = re.compile(r"^\s+(FCZ\S+)\s+(.*?)\s+(\d{1,2}-[A-Za-z]{3}-\d{4})\s+(\d{1,2}-[A-Za-z]{3}-\d{4})\s*$")

CONDITION_PATTERNS = {
    r"PARTIAL PO IS NOT ACCEPTED": "Partial PO not accepted",
    r"ANY ORDER CANCELLATION WILL NOT BE ACCEPTED": "Orders cannot be cancelled (support auto-activates)",
    r"SHOULD BE PAID IN A SINGLE PAYMENT": "Multi-year renewal paid in one payment",
    r"NON-CANCELLABLE": "PO is non-cancellable, no force majeure relief",
    r"FULL END USER DETAIL IS REQUIRED": "Full end-user details required on the PO",
}


def pdf_text(path: str) -> str:
    """Layout-preserving text. Pure Python (pdfplumber), so no system tools are needed on the server."""
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return "\n".join((pg.extract_text(layout=True) or "") for pg in pdf.pages)
    except ImportError:
        return subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True, text=True, check=True).stdout


def can_read(path: str) -> bool:
    if not path.lower().endswith(".pdf"):
        return False
    t = pdf_text(path)
    return "Exclusive Network" in t and "COTERM" in t


def _after(label, text):
    m = re.search(label + r"\s*(.+)", text)
    return m.group(1).strip() if m else ""


def read(path: str) -> Quote:
    t = pdf_text(path)
    q = Quote(vendor="Exclusive Networks", source_file=path, reader="exclusive_pdf", currency="SAR")
    q.ref = _after(r"QUOTE REF\.:", t).split()[0]
    q.quote_date = parse_date(_after(r"DATE:", t))
    q.end_customer = _after(r"End-User:", t)
    m = re.search(r"VALIDITY:\s*(\d+)\s*days", t, re.I)
    if m and q.quote_date:
        from datetime import timedelta
        q.valid_until = q.quote_date + timedelta(days=int(m.group(1)))
    m = re.search(r"Sub Total\s+SAR\s*([\d,]+\.\d\d)", t); q.subtotal = D(m.group(1)) if m else None
    m = re.search(r"15% VAT\s+SAR\s*([\d,]+\.\d\d)", t); q.vat = D(m.group(1)) if m else None
    m = re.search(r"\n\s*TOTAL\s+SAR\s*([\d,]+\.\d\d)", t); q.total = D(m.group(1)) if m else None
    m = re.search(r"CURRENCY RATE:\s*(.+)", t)
    if m:
        q.notes.append("Currency rate on quote: " + m.group(1).strip())
    up = t.upper()
    for pat, label in CONDITION_PATTERNS.items():
        if re.search(pat, up):
            q.conditions.append(label)

    # serial schedule per COTERM
    serials, starts, models = defaultdict(list), defaultdict(list), defaultdict(Counter)
    current = None
    for row in t.splitlines():
        h = re.match(r"^\s*COTERM\s*:\s*(\S+)\s*$", row)
        if h:
            current = h.group(1); continue
        if current is None:
            continue
        s = SERIAL_RE.match(row)
        if s:
            serials[current].append(s.group(1))
            starts[current].append(parse_date(s.group(4)))
            for tok in model_tokens(s.group(3)):
                models[current][tok] += 1
            continue
        p = PKG_RE.match(row)
        if p:
            starts[current].append(parse_date(p.group(3)))
            for tok in model_tokens(p.group(2)):
                models[current][tok] += 1

    for i, m in enumerate(LINE_RE.finditer(t), 1):
        qty, cot, desc, unit, ext = m.groups()
        model = models[cot].most_common(1)[0][0] if models[cot] else ""
        until = re.search(r"until\s+(.+?\d{4})", desc)
        ln = Line(sku=f"COTERM-{cot}", contract=cot, description=re.sub(r"\s*\|\s*", " - ", desc.strip(" |")), qty=D(qty),
                  unit_cost=D(unit), product=model, brand="Fortinet", end_customer=q.end_customer,
                  end=parse_date(until.group(1)) if until else None,
                  serials=serials.get(cot, []), line_no=i)
        st = [d for d in starts.get(cot, []) if d]
        if st:
            ln.start = min(st)
            if q.quote_date and ln.start < q.quote_date:
                ln.notes.append(f"Some services start {ln.start:%d-%b-%Y}, before the quote date")
        if "EOS" in desc.upper():
            ln.notes.append("Vendor marks this model End-of-Sale (EOS)")
        q.lines.append(ln)
    return q
