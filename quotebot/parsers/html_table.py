"""Generic reader for quotes sent as a table in an email body (HTML or .eml).

Columns are found by header names, so it works for most distributor emails
(Logicom, Ingram, etc.). The buy price column is chosen by priority; columns
named for the end customer are never used as cost.
"""
from __future__ import annotations

import email
import re
from email import policy

from bs4 import BeautifulSoup

from ..models import D, Line, Quote
from ..normalize import parse_date

SKU_COLS = ["product id", "part number", "part no", "item code", "sku", "model"]
SUBSKU_COLS = ["sku id"]
DESC_COLS = ["sku title", "description", "product name", "item", "product"]
QTY_COLS = ["qty", "quantity"]
COST_COLS = ["partner unit price", "reseller price", "reseller unit price", "unit net price",
             "net price", "unit price", "price"]
TERM_COLS = ["term"]
DISC_COLS = ["discount"]

CONDITION_HINTS = [r"make sure", r"education (tenant|pricing)", r"non-?cancel", r"subject to",
                   r"valid (until|till|for)", r"advance payment", r"not accepted"]


def can_read(path: str) -> bool:
    return path.lower().endswith((".html", ".htm", ".eml"))


def _load_html(path: str) -> tuple[str, str]:
    raw = open(path, "rb").read()
    if path.lower().endswith(".eml"):
        msg = email.message_from_bytes(raw, policy=policy.default)
        body = msg.get_body(preferencelist=("html", "plain"))
        content = body.get_content() if body else ""
        return content, str(msg.get("subject", ""))
    return raw.decode("utf-8", "replace"), ""


def _norm(h: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\(.*?\)|\*", "", h)).strip().lower()


def _pick(headers, wanted, exclude=("end customer",)):
    for w in wanted:
        for i, h in enumerate(headers):
            if h == w and not any(x in h for x in exclude):
                return i
    for w in wanted:
        for i, h in enumerate(headers):
            if w in h and not any(x in h for x in exclude):
                return i
    return None


def read(path: str) -> Quote:
    html, subject = _load_html(path)
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    q = Quote(source_file=path, reader="html_table")

    m = re.search(r"Quote Reference:\s*([A-Z0-9\-/]+)", text, re.I); q.ref = m.group(1) if m else ""
    m = re.search(r"Revision:\s*(\w+)", text, re.I); q.revision = m.group(1) if m else ""
    m = re.search(r"Revision Date:\s*([\w\- ]+?\d{4})", text, re.I)
    m2 = re.search(r"Quote Date:\s*([\w\- ]+?\d{4})", text, re.I)
    q.quote_date = parse_date((m or m2).group(1)) if (m or m2) else None
    m = re.search(r"Valid (?:until|till)[:\s]*([\w\- ]+?\d{4})", text, re.I)
    q.valid_until = parse_date(m.group(1)) if m else None
    m = re.search(r"End Customer:\s*([^|]+?)(?:\s*\||$|Revision)", text, re.I)
    q.end_customer = m.group(1).strip() if m else ""
    m = re.search(r"From:\s*.*?@([\w.-]+)", text)
    vendor_meta = soup.find("meta", attrs={"name": "vendor"})
    q.vendor = vendor_meta["content"] if vendor_meta else (m.group(1) if m else "")
    for p in soup.find_all(["p", "div", "span", "li"]):
        if p.find("table"):
            continue
        for sent in re.split(r"(?<=[.!?])\s+|\n", p.get_text(" ", strip=True)):
            sent = re.sub(r"^(hi|dear|hello)\s+\w+,\s*", "", sent.strip(), flags=re.I)
            sent = re.sub(r"^please find (the|attached)? ?quote,?\s*", "", sent, flags=re.I)
            if sent and len(sent) < 250 and any(re.search(h, sent, re.I) for h in CONDITION_HINTS) \
                    and sent not in q.conditions:
                q.conditions.append(sent)

    table = max(soup.find_all("table"), key=lambda t: len(t.find_all("tr")), default=None)
    if table is None:
        raise ValueError("No table found in email")
    rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])] for tr in table.find_all("tr")]
    headers = [_norm(h) for h in rows[0]]
    ix = {k: _pick(headers, v) for k, v in dict(sku=SKU_COLS, sub=SUBSKU_COLS, desc=DESC_COLS, qty=QTY_COLS,
                                                 cost=COST_COLS, term=TERM_COLS, disc=DISC_COLS).items()}
    if ix["sub"] == ix["sku"]:
        ix["sub"] = None
    if "currency" not in q.__dict__ or True:
        cur = re.search(r"\((SAR|USD|AED|EUR)\)", " ".join(rows[0]))
        q.currency = cur.group(1) if cur else "SAR"

    n = 0
    for r in rows[1:]:
        if not any(r):
            continue
        joined = " ".join(r).lower()
        nums = [c for c in r if re.fullmatch(r"[\d,]+\.\d{2}", c.strip())]
        if "total before vat" in joined or joined.strip().startswith("subtotal"):
            q.subtotal = D(nums[-1]) if nums else None; continue
        if re.search(r"\bvat\b", joined) and "including" not in joined:
            q.vat = D(nums[-1]) if nums else None; continue
        if "total including vat" in joined or "grand total" in joined:
            q.total = D(nums[-1]) if nums else None; continue

        def cell(k):
            i = ix[k]
            return r[i] if i is not None and i < len(r) else ""
        sku = cell("sku")
        if not sku and not cell("desc"):
            continue
        if cell("sub"):
            sku = f"{sku}:{cell('sub')}"
        n += 1
        ln = Line(sku=sku, description=cell("desc"), qty=D(cell("qty") or 1),
                  unit_cost=D(cell("cost")) if cell("cost") else None, term=cell("term"),
                  end_customer=q.end_customer, line_no=n)
        if cell("disc"):
            ln.notes.append("Discount: " + cell("disc"))
        q.lines.append(ln)
    return q
