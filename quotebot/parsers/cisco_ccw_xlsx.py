"""Reader for Cisco CCW renewal quotes exported to Excel by distributors (e.g. Westcon).

Layout: header block (Date, Quote Number, Price Protection Expiry Date, Currency,
Distributor) then a table whose header row starts with 'SKU' / 'Product Number',
one row per instance, and a footer with 'Total <CCY>', '15% VAT', 'Total Price'.
Rows are grouped into one line per (end customer, SKU, product, dates, price).
"""
from __future__ import annotations

from collections import OrderedDict
from decimal import Decimal

import openpyxl

from ..models import D, Line, Quote
from ..normalize import parse_date


def can_read(path: str) -> bool:
    if not path.lower().endswith((".xlsx", ".xlsm")):
        return False
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    text = " ".join(str(c) for row in ws.iter_rows(max_row=15, values_only=True) for c in row if c)
    return "Product Number" in text and "Quote Number" in text


SERVICE_LEVELS = {"SNT": "SNTC 8x5xNBD support renewal", "SSTC": "Software subscription renewal (SSTC)"}


def _service_label(level) -> str:
    level = str(level or "").strip()
    return SERVICE_LEVELS.get(level, f"Service renewal ({level})" if level else "Renewal")


def _find(ws, label):
    for row in ws.iter_rows(max_row=12):
        for c in row:
            if isinstance(c.value, str) and c.value.strip().lower() == label.lower():
                nxt = ws.cell(row=c.row, column=c.column + 1).value
                return nxt
    return None


def read(path: str) -> Quote:
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.worksheets[0]
    q = Quote(vendor=str(_find(ws, "Distributor Name") or "Cisco distributor"),
              ref=str(_find(ws, "Quote Number") or ""),
              quote_date=parse_date(_find(ws, "Date")),
              valid_until=parse_date(_find(ws, "Price Protection Expiry Date")),
              currency=str(_find(ws, "Quote Currency") or "SAR"),
              source_file=path, reader="cisco_ccw_xlsx")
    status = _find(ws, "Quote Status")
    if status:
        q.notes.append(f"Quote status in file: {status}")

    # header row
    hdr_row, cols = None, {}
    for row in ws.iter_rows():
        vals = [str(c.value).strip() if c.value is not None else "" for c in row]
        if "SKU" in vals and "Product Number" in vals:
            hdr_row = row[0].row
            cols = {v: i for i, v in enumerate(vals) if v}
            break
    if hdr_row is None:
        raise ValueError("Cisco CCW header row not found")

    def g(vals, name):
        i = cols.get(name)
        return vals[i] if i is not None and i < len(vals) else None

    groups: "OrderedDict[tuple, Line]" = OrderedDict()
    for r in ws.iter_rows(min_row=hdr_row + 1, values_only=True):
        r = list(r)
        texts = [str(x).strip() for x in r if x not in (None, "")]
        if not texts:
            continue
        label = texts[0].lower()
        if label.startswith("total") and "vat" not in label and "price" not in label:
            q.subtotal = D(texts[1]).quantize(Decimal('0.01')); continue
        if "vat" in label:
            q.vat = D(texts[1]).quantize(Decimal('0.01')); continue
        if label.startswith("total price"):
            q.total = D(texts[1]).quantize(Decimal('0.01')); continue

        sku = g(r, "SKU") or ""
        product = g(r, "Product Number") or ""
        if not sku and not product:
            continue
        qty = D(g(r, "Quantity") or 1)
        net = D(g(r, "Extended Net Price") or 0)
        lp = D(g(r, "Prorated List Price") or 0)
        disc = D(g(r, "Total Discounts") or 0)
        start, end = parse_date(g(r, "Start Date")), parse_date(g(r, "End Date"))
        ec = str(g(r, "End Customer Name") or g(r, "End Customer GU Name") or "").strip()
        key = (ec.upper(), sku, product, start, end, lp, disc)
        ln = groups.get(key)
        if ln is None:
            ln = Line(sku=str(sku), product=str(product), qty=D(0), unit_cost=D(0), brand="Cisco",
                      description=_service_label(g(r, "Service Level")),
                      end_customer=ec, start=start, end=end, discount=disc, list_price=lp)
            if not sku:
                ln.notes.append("Row has no SKU in the vendor file")
            ln._net = D(0)  # type: ignore[attr-defined]
            groups[key] = ln
        ln.qty += qty
        ln._net += net  # type: ignore[attr-defined]
        inst = g(r, "Instance Number")
        if inst:
            ln.instances.append(str(inst))
        ser = g(r, "PAK/Serial Number")
        if ser:
            ln.serials.append(str(ser))

    for i, ln in enumerate(groups.values(), 1):
        net = getattr(ln, "_net", None)
        if net is not None and ln.qty:
            ln.unit_cost = (net / ln.qty).quantize(Decimal("0.0001"))
        ln.line_no = i
        q.lines.append(ln)

    ecs = {l.end_customer for l in q.lines if l.end_customer}
    q.end_customer = "; ".join(sorted(ecs))
    return q
