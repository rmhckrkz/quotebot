"""Excel check report: the file QuoteBot posts into the RFQ thread.

Sheets: Summary (status + decisions needed), Check (line by line),
Estimate (what will go to Zoho; margin cells are editable and prices are formulas).
"""
from __future__ import annotations

from datetime import date

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .matcher import CheckResult
from .pricing import EstimateLine, MarginRules

RED, AMBER, GREEN, GRAY, BLUE = "FDE2E1", "FFF2CC", "E2EFDA", "F2F2F2", "DDEBF7"
STATUS_FILL = {"MATCH": GREEN, "INCLUDED": GRAY, "MATCH_BY_DESCRIPTION": AMBER,
               "QTY_MISMATCH": RED, "MISSING": RED, "EXTRA": RED}
LEVEL_FILL = {"BLOCK": RED, "WARN": AMBER, "INFO": GRAY}
HEAD = Font(bold=True, color="FFFFFF")
HEAD_FILL = PatternFill("solid", fgColor="404040")
THIN = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
WRAP = Alignment(wrap_text=True, vertical="top")
MONEY = '#,##0.00'


def _fill(c):
    return PatternFill("solid", fgColor=c)


def _table(ws, row, headers, widths=None):
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=row, column=i, value=h)
        c.font, c.fill, c.border, c.alignment = HEAD, HEAD_FILL, THIN, WRAP
    if widths:
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w


def write_report(path: str, res: CheckResult, est: list[EstimateLine], rules: MarginRules,
                 today: date | None = None) -> str:
    today = today or date.today()
    q, r = res.quote, res.request
    wb = Workbook()

    # ---- Summary ----
    ws = wb.active
    ws.title = "Summary"
    ws.column_dimensions["A"].width = 26
    ws.column_dimensions["B"].width = 95
    ws["A1"] = f"Quote check - {r.rfq_id}"
    ws["A1"].font = Font(bold=True, size=14)
    st = ws["A2"]
    st.value = f"Status: {res.status}"
    st.font = Font(bold=True, size=12, color="C00000" if res.blocking else "375623")
    info = [("Client (Zoho account)", r.customer), ("End customer (request)", r.end_customer),
            ("Vendor", q.vendor), ("Vendor quote", f"{q.ref}" + (f" rev {q.revision}" if q.revision else "")),
            ("Quote date", f"{q.quote_date:%d-%b-%Y}" if q.quote_date else "-"),
            ("Valid until", f"{q.valid_until:%d-%b-%Y}" if q.valid_until else "not stated"),
            ("End customer (quote)", q.end_customer or "-"), ("Currency", q.currency),
            ("Quote subtotal / VAT / total",
             " / ".join(f"{v:,.2f}" if v is not None else "-" for v in (q.subtotal, q.vat, q.total))),
            ("Checked on", f"{today:%d-%b-%Y}"), ("Source file", q.source_file.split("/")[-1])]
    for i, (k, v) in enumerate(info, 4):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws.cell(row=i, column=2, value=v)
    row = 4 + len(info) + 1
    ws.cell(row=row, column=1, value="Decisions and warnings").font = Font(bold=True, size=12)
    row += 1
    _table(ws, row, ["Level", "Issue"])
    order = {"BLOCK": 0, "WARN": 1, "INFO": 2}
    for iss in sorted(res.issues, key=lambda x: order[x.level]):
        row += 1
        a = ws.cell(row=row, column=1, value=iss.level + (f"  ({iss.ref})" if iss.ref else ""))
        b = ws.cell(row=row, column=2, value=iss.message)
        for c in (a, b):
            c.fill, c.border, c.alignment = _fill(LEVEL_FILL[iss.level]), THIN, WRAP

    # ---- Check ----
    ws = wb.create_sheet("Check")
    _table(ws, 1, ["Status", "Req #", "Requested item", "Req qty", "Quote #", "Quoted SKU / product",
                   "End customer on quote", "Quoted qty", "Unit cost", "Line cost", "Coverage", "Note"],
           [20, 7, 36, 9, 9, 34, 30, 10, 13, 14, 24, 50])
    row = 1
    for lr in res.lines:
        qls = lr.quote_lines or [None]
        for j, ql in enumerate(qls):
            row += 1
            vals = [lr.status if j == 0 else "",
                    lr.req.line_no if lr.req and j == 0 else "",
                    (f"{lr.req.sku} {lr.req.description}".strip() if lr.req and j == 0 else ""),
                    float(lr.req.qty) if lr.req and j == 0 else "",
                    ql.line_no if ql else "",
                    f"{ql.sku} / {ql.product}".strip(" /") if ql else "",
                    ql.end_customer if ql else "",
                    float(ql.device_count) if ql else "",
                    float(ql.unit_cost or 0) if ql else "",
                    float(ql.ext_cost) if ql else "",
                    (f"{ql.start:%d-%b-%Y} to {ql.end:%d-%b-%Y}" if ql and ql.start and ql.end
                     else (f"until {ql.end:%d-%b-%Y}" if ql and ql.end else "")),
                    lr.detail if j == 0 else ""]
            for i, v in enumerate(vals, 1):
                c = ws.cell(row=row, column=i, value=v)
                c.border, c.alignment = THIN, WRAP
                c.fill = _fill(STATUS_FILL.get(lr.status, "FFFFFF"))
                if i in (9, 10):
                    c.number_format = MONEY
    ws.freeze_panes = "A2"

    # ---- Estimate ----
    ws = wb.create_sheet("Estimate")
    ws["A1"] = "Draft estimate lines for Zoho (edit Margin % to reprice)"
    ws["A1"].font = Font(bold=True, size=12)
    ws["A2"] = (f"Pricing mode: {rules.mode} "
                + ("(price = cost x (1 + margin%))" if rules.mode == "markup" else "(price = cost / (1 - margin%))")
                + f"; rounding: {rules.rounding}; VAT 15%")
    _table(ws, 4, ["#", "Item", "Description (goes to Zoho)", "Qty", "Unit cost", "Margin %", "Rate",
                   "Amount", "Cost total", "Profit"], [5, 26, 70, 8, 14, 10, 14, 15, 15, 14])
    r0 = 5
    for i, e in enumerate(est):
        rr = r0 + i
        price = (f"=ROUND(E{rr}*(1+F{rr}),2)" if rules.mode == "markup" else f"=ROUND(E{rr}/(1-F{rr}),2)")
        if rules.rounding in ("whole", "up_whole"):
            fn = "ROUND" if rules.rounding == "whole" else "ROUNDUP"
            price = price.replace("ROUND(", f"{fn}(").replace(",2)", ",0)")
        vals = [i + 1, e.item, e.description, float(e.qty), float(e.unit_cost), float(e.pct) / 100, price,
                f"=ROUND(G{rr}*D{rr},2)", f"=ROUND(E{rr}*D{rr},2)", f"=H{rr}-I{rr}"]
        for j, v in enumerate(vals, 1):
            c = ws.cell(row=rr, column=j, value=v)
            c.border, c.alignment = THIN, WRAP
            if j in (5, 7, 8, 9, 10):
                c.number_format = MONEY
            if j == 6:
                c.number_format = "0.0%"
                c.fill = _fill(BLUE)
    last = r0 + len(est) - 1
    tr = last + 2
    rng = lambda col: f"{col}{r0}:{col}{last}" if est else f"{col}{r0}:{col}{r0}"
    for k, (label, formula) in enumerate([("Subtotal", f"=SUM({rng('H')})"), ("VAT 15%", f"=ROUND(H{tr}*0.15,2)"),
                                          ("Total", f"=H{tr}+H{tr + 1}"), ("Vendor cost", f"=SUM({rng('I')})"),
                                          ("Profit", f"=H{tr}-H{tr + 3}"),
                                          ("Margin on price", f"=IF(H{tr}=0,0,H{tr + 4}/H{tr})")]):
        ws.cell(row=tr + k, column=7, value=label).font = Font(bold=True)
        c = ws.cell(row=tr + k, column=8, value=formula)
        c.number_format = "0.0%" if label == "Margin on price" else MONEY
        c.font = Font(bold=True)
    if any(lr.status == "EXTRA" for lr in res.lines):
        ws.cell(row=tr + 7, column=3,
                value="Lines marked EXTRA in the Check sheet are left out until someone approves them.").font = Font(italic=True)
    for sh in wb.worksheets:
        sh.page_setup.orientation = "landscape"
        sh.page_setup.fitToWidth, sh.page_setup.fitToHeight = 1, 0
        sh.sheet_properties.pageSetUpPr.fitToPage = True
    wb.save(path)
    return path
