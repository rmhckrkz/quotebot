"""Adaptive Cards (schema 1.5) that QuoteBot posts in the RFQ thread.

Every button sends {"qb": <action>, "rfq": <id>, "vq": <vendor quote id>} back to the bot.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from ..matcher import CheckResult
from ..models import Request
from ..pricing import EstimateLine, MarginRules

SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
MAX_LINES = 15
MARGIN_MAX_LINES = 40
MAX_DECISIONS = 12


def _card(body: list, actions: Optional[list] = None) -> dict:
    c = {"type": "AdaptiveCard", "$schema": SCHEMA, "version": "1.5", "body": body,
         "msteams": {"width": "Full"}}
    if actions:
        c["actions"] = actions
    return c


def _t(text, **kw) -> dict:
    d = {"type": "TextBlock", "text": str(text), "wrap": True}
    d.update(kw)
    return d


def _submit(title, data, style=None) -> dict:
    a = {"type": "Action.Submit", "title": title, "data": data}
    if style:
        a["style"] = style
    return a


def _money(v) -> str:
    return f"{Decimal(v):,.2f}"


def _header(code: str, title: str, color: str = "Default") -> list:
    return [_t(f"{code} · {title}", weight="Bolder", size="Medium", color=color)]


def _table(headers: list[str], rows: list[list[str]], widths: list) -> dict:
    cols = []
    for i, h in enumerate(headers):
        items = [_t(h, weight="Bolder", size="Small")]
        items += [_t(r[i], size="Small", spacing="Small") for r in rows]
        cols.append({"type": "Column", "width": widths[i], "items": items})
    return {"type": "ColumnSet", "columns": cols}


# ---------------------------------------------------------------- request
def request_card(rfq_id: int, code: str, req: Request, filename: str,
                 confirmed_by: Optional[str] = None, cancelled_by: Optional[str] = None) -> dict:
    rows = [[str(l.line_no), (l.sku or "-"), l.description[:60], f"{l.qty:g}"] for l in req.lines[:MAX_LINES]]
    body = _header(code, "Client request")
    body.append(_t(f"From file: {filename}", isSubtle=True, size="Small", spacing="None"))
    if confirmed_by or cancelled_by:
        body.append({"type": "FactSet", "facts": [{"title": "Client", "value": req.customer or "-"},
                                                 {"title": "End customer", "value": req.end_customer or "-"}]})
    else:
        body += [{"type": "Input.Text", "id": "customer", "label": "Client (Zoho CRM account name)", "value": req.customer},
                 {"type": "Input.Text", "id": "end_customer", "label": "End customer", "value": req.end_customer}]
    body.append(_table(["#", "SKU / model", "Description", "Qty"], rows, ["auto", "stretch", "stretch", "auto"]))
    if len(req.lines) > MAX_LINES:
        body.append(_t(f"+ {len(req.lines) - MAX_LINES} more lines", isSubtle=True, size="Small"))
    for n in req.notes[:5]:
        body.append(_t("Note: " + n, size="Small", isSubtle=True))
    if confirmed_by:
        body.append(_t(f"✅ Confirmed by {confirmed_by}. Waiting for the vendor quote: drop the quote file in this thread.",
                       color="Good", size="Small"))
        return _card(body)
    if cancelled_by:
        body.append(_t(f"Cancelled by {cancelled_by}.", color="Attention", size="Small"))
        return _card(body)
    body.append(_t("Check the lines the bot understood. Edit the client name if needed, then confirm.", size="Small"))
    return _card(body, [_submit("Confirm request", {"qb": "confirm_request", "rfq": rfq_id}, "positive"),
                        _submit("Cancel RFQ", {"qb": "cancel_rfq", "rfq": rfq_id}, "destructive")])


# ---------------------------------------------------------------- check
STATUS_ICON = {"MATCH": "✅", "INCLUDED": "▫️", "MATCH_BY_DESCRIPTION": "🟡", "QTY_MISMATCH": "❌",
               "MISSING": "❌", "EXTRA": "❌"}


def check_card(rfq_id: int, vq_id: int, code: str, res: CheckResult, report_url: str,
               decided_by: Optional[str] = None, decision_text: str = "", error: str = "") -> dict:
    q = res.quote
    counts: dict[str, int] = {}
    for lr in res.lines:
        counts[lr.status] = counts.get(lr.status, 0) + 1
    ok = res.status == "READY"
    body = _header(code, f"Vendor quote check: {'READY' if ok else 'NEEDS DECISION'}",
                   "Good" if ok else "Attention")
    body.append({"type": "FactSet", "facts": [
        {"title": "Vendor", "value": q.vendor or "-"},
        {"title": "Quote", "value": f"{q.ref}" + (f" rev {q.revision}" if q.revision else "")},
        {"title": "Valid until", "value": f"{q.valid_until:%d-%b-%Y}" if q.valid_until else "not stated"},
        {"title": "Quote total (excl. VAT)", "value": f"{_money(q.subtotal)} {q.currency}" if q.subtotal is not None else "-"},
        {"title": "Lines", "value": " · ".join(f"{STATUS_ICON.get(k, '')} {k.replace('_', ' ').lower()} {v}"
                                               for k, v in counts.items())}]})
    blocks = res.blocking
    warns = [i for i in res.issues if i.level == "WARN"]
    if decided_by:
        body.append(_t(f"✅ {decision_text} by {decided_by}.", color="Good", size="Small"))
        return _card(body, [{"type": "Action.OpenUrl", "title": "Open full check (Excel)", "url": report_url}])
    if error:
        body.append(_t(error, color="Attention", weight="Bolder", size="Small"))
    if blocks:
        body.append(_t(f"Decisions needed ({len(blocks)})", weight="Bolder", spacing="Medium"))
        for i, iss in enumerate(blocks[:MAX_DECISIONS]):
            extra_no = None
            if iss.code.startswith("EXTRA") and iss.ref.startswith("Q"):
                extra_no = iss.ref[1:].split()[0]
            body.append(_t(("❌ " if iss.code != "CONDITIONS" else "⚠️ ") + iss.message, size="Small"))
            if extra_no:
                body.append({"type": "Input.ChoiceSet", "id": f"extra_{extra_no}", "value": "exclude",
                             "choices": [{"title": "Leave out of estimate", "value": "exclude"},
                                         {"title": "Include in estimate", "value": "include"}]})
            else:
                body.append({"type": "Input.Toggle", "id": f"ack_{i}", "title": "Checked / accepted",
                             "value": "false", "valueOn": "true", "valueOff": "false"})
        if len(blocks) > MAX_DECISIONS:
            body.append(_t(f"+ {len(blocks) - MAX_DECISIONS} more in the Excel report", size="Small", isSubtle=True))
    if warns:
        body.append(_t(f"Warnings ({len(warns)})", weight="Bolder", spacing="Medium"))
        for w in warns[:6]:
            body.append(_t("• " + w.message, size="Small", isSubtle=True))
        if len(warns) > 6:
            body.append(_t(f"+ {len(warns) - 6} more in the Excel report", size="Small", isSubtle=True))
    data = {"rfq": rfq_id, "vq": vq_id}
    return _card(body, [
        _submit("Continue to margin", {**data, "qb": "check_continue"}, "positive"),
        _submit("Request revised quote", {**data, "qb": "request_revision"}),
        {"type": "Action.OpenUrl", "title": "Open full check (Excel)", "url": report_url}])


# ---------------------------------------------------------------- margin
def margin_card(rfq_id: int, vq_id: int, code: str, est: list[EstimateLine], tot: dict, rules: MarginRules,
                default_pct: Decimal, approved_by: Optional[str] = None, result_text: str = "",
                error: str = "", floors: Optional[dict] = None) -> dict:
    floors = floors or {}
    body = _header(code, "Margin and draft estimate")
    body.append(_t(f"Mode: {rules.mode} "
                   + ("(price = cost × (1 + %))" if rules.mode == "markup" else "(price = cost ÷ (1 − %))")
                   + f" · rounding: {rules.rounding} · VAT 15%", size="Small", isSubtle=True))
    below = [e for e in est if e.source.line_no in floors and e.pct < floors[e.source.line_no]]
    if not approved_by:
        body.append(_t("Procurement can approve when every line is at or above the rule %. "
                       "A lower margin needs a manager to approve.", size="Small", isSubtle=True, spacing="None"))
        if below:
            body.append(_t(f"{len(below)} line(s) below the rule %: manager approval needed.",
                           color="Warning", size="Small", weight="Bolder"))
    if approved_by:
        rows = [[str(i + 1), e.item, f"{e.qty:g}", _money(e.rate), _money(e.amount)]
                for i, e in enumerate(est[:MARGIN_MAX_LINES])]
        body.append(_table(["#", "Item", "Qty", "Rate", "Amount"], rows, ["auto", "stretch", "auto", "auto", "auto"]))
    else:
        body.append({"type": "Input.Number", "id": "pct_all", "label": "Margin % for all lines",
                     "value": float(default_pct), "min": 0, "max": 95})
        if len(est) <= MARGIN_MAX_LINES:
            body.append(_t("Change a single line (leave as is to use the % above):", size="Small", spacing="Medium"))
            for e in est:
                fl = floors.get(e.source.line_no)
                note = f" · rule {fl:g}%" if fl is not None else ""
                if fl is not None and e.pct < fl:
                    note += " · below rule"
                body.append({"type": "ColumnSet", "columns": [
                    {"type": "Column", "width": "stretch", "verticalContentAlignment": "Center", "items": [
                        _t(f"{e.item} · qty {e.qty:g} · cost {_money(e.unit_cost)} → {_money(e.rate)}{note}",
                           size="Small", color="Warning" if fl is not None and e.pct < fl else "Default")]},
                    {"type": "Column", "width": "90px", "items": [
                        {"type": "Input.Number", "id": f"pct_{e.source.line_no}", "value": float(e.pct), "min": 0, "max": 95}]}]})
        else:
            body.append(_t(f"{len(est)} lines: per-line changes are in the Excel report.", size="Small", isSubtle=True))
    body.append({"type": "FactSet", "spacing": "Medium", "facts": [
        {"title": "Vendor cost", "value": _money(tot["cost"])},
        {"title": "Price (excl. VAT)", "value": _money(tot["subtotal"])},
        {"title": "VAT 15%", "value": _money(tot["vat"])},
        {"title": "Total", "value": _money(tot["total"])},
        {"title": "Profit", "value": f"{_money(tot['profit'])} ({tot['margin_pct']}% of price)"}]})
    if error:
        body.append(_t(error, color="Attention", weight="Bolder", size="Small"))
    if approved_by:
        body.append(_t(f"✅ Approved by {approved_by}. {result_text}", color="Good", size="Small"))
        return _card(body)
    data = {"rfq": rfq_id, "vq": vq_id}
    return _card(body, [_submit("Recalculate", {**data, "qb": "margin_recalc"}),
                        _submit("Approve and create Zoho draft", {**data, "qb": "margin_approve"}, "positive")])


# ---------------------------------------------------------------- misc
def help_text() -> str:
    return ("**QuoteBot** works one thread per RFQ.\n\n"
            "1. Mention **@QuoteBot**, write *new RFQ* and attach the client request (in a channel, start a new post per RFQ; in a chat, one RFQ runs at a time).\n"
            "2. Check the lines and confirm.\n"
            "3. When the vendor quote arrives, drop the file in the same thread. The bot checks it against the request.\n"
            "4. Decide on the flagged items, set the margin and approve. The bot creates the draft estimate in Zoho.\n\n"
            "Commands: **status 12** · **pending** · **cancel** · **margin rules** · **team** · **help**")


# ---------------------------------------------------------------- CRM account choice
def account_choice_card(rfq_id: int, code: str, typed: str, accounts: list[dict],
                        chosen: Optional[str] = None, chosen_by: Optional[str] = None) -> dict:
    body = _header(code, "Which CRM account?")
    if chosen:
        body.append(_t(f"Client set to **{chosen}** by {chosen_by}.", color="Good"))
        return _card(body)
    body.append(_t(f"{len(accounts)} Zoho CRM accounts match \"{typed}\". Pick the client for this RFQ:", size="Small"))
    actions = []
    for a in accounts[:8]:
        extra = " · ".join(x for x in (a.get("Billing_City") or "", a.get("Account_Number") or "",
                                       (a.get("Owner") or {}).get("name", "")) if x)
        body.append(_t(f"**{a.get('Account_Name', '')}**" + (f"  ({extra})" if extra else ""), size="Small",
                       spacing="Small"))
        actions.append(_submit(a.get("Account_Name", "")[:40],
                               {"qb": "pick_account", "rfq": rfq_id, "acc": a["id"], "name": a.get("Account_Name", "")}))
    if len(accounts) > 8:
        body.append(_t(f"... and {len(accounts) - 8} more. Type a longer name on the request card to narrow it down.",
                       size="Small", isSubtle=True))
    body.append(_t("None of these? Correct the client name on the request card and press Confirm again.",
                   size="Small", isSubtle=True))
    return _card(body, actions)


# ---------------------------------------------------------------- missing Books customer
def missing_customer_card(rfq_id: int, code: str, account: str, done: Optional[str] = None) -> dict:
    body = _header(code, "Customer missing in Zoho Books", color="Warning")
    body.append(_t(f"CRM account **{account}** has no Zoho Books customer yet, so the estimate cannot be created "
                   "for it. What should I do?", size="Small"))
    if done:
        body.append(_t(done, color="Good"))
        return _card(body)
    return _card(body, [
        _submit("Create it from CRM now", {"qb": "create_customer", "rfq": rfq_id}, "positive"),
        _submit("I'll create it myself", {"qb": "customer_myself", "rfq": rfq_id})])
