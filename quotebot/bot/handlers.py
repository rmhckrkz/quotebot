"""The RFQ workflow, independent of the Teams SDK.

The SDK glue (app.py) wraps each incoming Teams activity in a `Turn`; tests use a fake Turn.
RFQ status: AWAITING_REQUEST -> REQUEST_REVIEW -> AWAITING_QUOTE -> QUOTE_CHECK -> MARGIN -> DRAFT_CREATED
            (CANCELLED at any point)
"""
from __future__ import annotations

import logging
import os
import html
import re
import unicodedata
import secrets
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Optional, Protocol

from ..matcher import check
from ..models import Request
from ..parsers import UnknownFormat, read_quote
from ..pricing import MarginRules, build_estimate, totals
from ..report import write_report
from ..requests import load_request
from ..serialize import dumps, quote_from_json, request_from_json
from . import cards
from .config import Config
from .store import Rfq, Store, StoredFile, VendorQuote

log = logging.getLogger("quotebot")


@dataclass
class InFile:
    name: str
    content: bytes


class Turn(Protocol):
    conversation_id: str          # the RFQ thread
    conversation_ref: dict
    user_id: str                  # AAD object id
    user_name: str
    text: str
    value: Optional[dict]         # card submit data
    reply_to_id: Optional[str]    # id of the card that was clicked

    async def files(self) -> list[InFile]: ...
    async def send_text(self, text: str) -> str: ...
    async def send_card(self, card: dict) -> str: ...
    async def update_card(self, activity_id: str, card: dict) -> None: ...


KNOWN_EXT = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".xlsx", ".xlsm", ".xls", ".docx", ".eml",
             ".msg", ".html", ".htm", ".txt", ".csv", ".yaml", ".yml")


def sniff_ext(b: bytes) -> str:
    """File extension from the first bytes, for files that arrive without a usable name."""
    if b.startswith(b"%PDF"):
        return ".pdf"
    if b.startswith(b"\x89PNG"):
        return ".png"
    if b.startswith(b"\xff\xd8"):
        return ".jpg"
    if b.startswith(b"GIF8"):
        return ".gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return ".webp"
    if b.startswith(b"PK"):
        head = b[:4000]
        if b"word/" in head:
            return ".docx"
        return ".xlsx"
    if b.startswith(b"\xd0\xcf\x11\xe0"):
        return ".msg"
    txt = b[:2000].decode("utf-8", "ignore").lower()
    if "<html" in txt or "<table" in txt:
        return ".html"
    if re.search(r"^(from|subject|received|mime-version):", txt, re.M):
        return ".eml"
    return ".txt"


class _ReplyTo:
    """Same turn, but card updates go to another card (the margin card instead of the button's card)."""
    def __init__(self, t, card_id):
        self._t, self.reply_to_id = t, card_id

    def __getattr__(self, k):
        return getattr(self._t, k)


class Bot:
    def __init__(self, cfg: Config, store: Store, extractor=None, zoho=None, today: Callable[[], date] = date.today):
        self.cfg, self.store, self.ai, self.zoho, self.today = cfg, store, extractor, zoho, today
        os.makedirs(cfg.files_dir, exist_ok=True)

    # ------------------------------------------------------------ entry
    async def on_message(self, t: Turn):
        if t.value and t.value.get("qb"):
            return await self.on_action(t)
        text = re.sub(r"<at>.*?</at>", "", t.text or "").strip()
        low = text.lower()
        if low in ("help", "?", "hi", "hello"):
            return await t.send_text(cards.help_text())
        if low.startswith("status"):
            return await self.cmd_status(t, text[6:].strip())
        if low.startswith("pending"):
            return await self.cmd_pending(t)
        if low.startswith("team"):
            return await self.cmd_team(t, text[4:].strip())
        if low.startswith("margin rules"):
            return await self.cmd_margin_rules(t, text[12:].strip())

        files = await t.files()
        with self.store.session() as s:
            rfq = self.store.rfq_by_conversation(s, t.conversation_id)
            if low in ("cancel", "cancel rfq") and not files:
                if rfq is None:
                    return await t.send_text("There is no open RFQ here.")
                return await self.act_cancel(t, s, rfq, {})
            if files:
                if rfq is None:
                    rfq = self.store.new_rfq(s, t.conversation_id, t.conversation_ref, t.user_name, t.user_id)
                    rfq.status = "AWAITING_REQUEST"
                    self.store.log(s, rfq, t.user_name, "rfq_created")
                    s.commit()
                if rfq.status in ("AWAITING_REQUEST", "REQUEST_REVIEW"):
                    return await self.handle_request_file(t, s, rfq, files[0])
                if rfq.status in ("CANCELLED",):
                    return await t.send_text(f"{rfq.code} is cancelled. Start a new post for a new RFQ.")
                return await self.handle_quote_file(t, s, rfq, files[0])
            if "new rfq" in low or low.startswith("rfq"):
                if rfq is None:
                    rfq = self.store.new_rfq(s, t.conversation_id, t.conversation_ref, t.user_name, t.user_id)
                    rfq.status = "AWAITING_REQUEST"
                    self.store.log(s, rfq, t.user_name, "rfq_created")
                    s.commit()
                    return await t.send_text(f"**{rfq.code}** opened. Attach the client request "
                                             "(email, PDF, Excel, Word or a screenshot) in this thread.")
                return await t.send_text(f"This thread is already **{rfq.code}** ({rfq.status}).")
            if rfq:
                return await t.send_text(f"This thread is **{rfq.code}**, status {rfq.status}. "
                                         "Drop a file here, or type *help*.")
            return await t.send_text(cards.help_text())

    async def on_action(self, t: Turn):
        v = t.value or {}
        act = v.get("qb")
        handler = {"confirm_request": self.act_confirm_request, "cancel_rfq": self.act_cancel,
                   "check_continue": self.act_check_continue, "request_revision": self.act_request_revision,
                   "margin_recalc": self.act_margin_recalc, "margin_approve": self.act_margin_approve,
                   "pick_account": self.act_pick_account, "create_customer": self.act_create_customer,
                   "customer_myself": self.act_customer_myself}.get(act)
        if not handler:
            return await t.send_text("Unknown action.")
        with self.store.session() as s:
            rfq = s.get(Rfq, int(v.get("rfq", 0)))
            if not rfq:
                return await t.send_text("RFQ not found.")
            return await handler(t, s, rfq, v)

    # ------------------------------------------------------------ files
    def save_file(self, s, rfq: Optional[Rfq], kind: str, name: str, content: bytes, user: str) -> StoredFile:
        safe = re.sub(r"[^\w.\- ]", "_", name)[:150] or "file"
        if not safe.lower().endswith(KNOWN_EXT):
            safe += sniff_ext(content)     # pasted images and some Teams files arrive as "file0" with no extension
        token = secrets.token_urlsafe(24)
        folder = os.path.join(self.cfg.files_dir, rfq.code if rfq else "misc")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{token[:8]}_{safe}")
        with open(path, "wb") as f:
            f.write(content)
        sf = StoredFile(rfq_id=rfq.id if rfq else None, kind=kind, filename=safe, path=path, token=token,
                        uploaded_by=user, content=content)
        s.add(sf)
        s.flush()
        return sf

    def file_url(self, sf: StoredFile) -> str:
        return f"{self.cfg.public_base_url}/files/{sf.token}/{sf.filename}"

    # ------------------------------------------------------------ request
    async def handle_request_file(self, t: Turn, s, rfq: Rfq, f: InFile):
        sf = self.save_file(s, rfq, "request", f.name, f.content, t.user_name)
        try:
            if sf.path.lower().endswith((".yaml", ".yml")):
                req = load_request(sf.path)
            elif self.ai:
                await t.send_text(f"Reading the client request ({f.name})...")
                req = await self.ai.extract_request(sf.path)
            else:
                s.commit()
                return await t.send_text("I can't read this file type yet: the AI reader is not connected "
                                         "(ANTHROPIC_API_KEY is missing).")
        except Exception as e:  # noqa: BLE001
            log.exception("request extraction failed")
            s.commit()
            return await t.send_text(f"Could not read the client request: {e}")
        req.rfq_id = rfq.code
        req.source_file = sf.filename
        rfq.request_json = dumps(req)
        rfq.customer, rfq.end_customer = req.customer, req.end_customer
        rfq.status = "REQUEST_REVIEW"
        self.store.log(s, rfq, t.user_name, "request_read", file=sf.filename, lines=len(req.lines))
        card_id = await t.send_card(cards.request_card(rfq.id, rfq.code, req, sf.filename))
        rfq.request_card_id = card_id
        s.commit()

    async def act_confirm_request(self, t: Turn, s, rfq: Rfq, v: dict):
        if rfq.status != "REQUEST_REVIEW" or not rfq.request_json:
            return await t.send_text(f"{rfq.code} is not waiting for request confirmation ({rfq.status}).")
        req = request_from_json(rfq.request_json)
        if not req.lines:
            return await t.send_text(f"{rfq.code} has no lines to confirm. Send the request again as a file "
                                     "(PDF, Excel, Word, email or screenshot), or type *cancel*.")
        req.customer = (v.get("customer") or req.customer).strip()
        req.end_customer = (v.get("end_customer") or "").strip()
        if not req.customer:
            return await t.send_text(f"{rfq.code}: type the client name on the card, then press Confirm.")
        rfq.request_card_id = t.reply_to_id or rfq.request_card_id
        if self.zoho and self.cfg.crm_enabled:
            try:
                accounts = await self.zoho.search_accounts(req.customer)
            except Exception as e:  # noqa: BLE001
                log.exception("crm account search failed")
                return await t.send_text(f"{rfq.code}: could not search Zoho CRM accounts: {e}")
            if not accounts:
                return await t.send_text(f"{rfq.code}: no Zoho CRM account matches \"{req.customer}\". Correct the "
                                         "client name on the request card (or add the account in CRM) and press "
                                         "Confirm again.")
            if len(accounts) > 1:
                rfq.request_json = dumps(req)
                rfq.margin = {**(rfq.margin or {}), "pending_end_customer": req.end_customer}
                s.commit()
                return await t.send_card(cards.account_choice_card(rfq.id, rfq.code, req.customer, accounts))
            req.customer = accounts[0].get("Account_Name") or req.customer
            rfq.margin = {**(rfq.margin or {}), "zoho_progress": {"account_id": accounts[0]["id"],
                                                                  "account_name": req.customer}}
        return await self._finish_confirm(t, s, rfq, req)

    async def act_pick_account(self, t: Turn, s, rfq: Rfq, v: dict):
        if rfq.status != "REQUEST_REVIEW" or not rfq.request_json:
            return await t.send_text(f"{rfq.code} is not waiting for a client choice ({rfq.status}).")
        req = request_from_json(rfq.request_json)
        req.customer = v.get("name") or req.customer
        meta = dict(rfq.margin or {})
        req.end_customer = meta.pop("pending_end_customer", "") or req.end_customer
        meta["zoho_progress"] = {"account_id": v.get("acc"), "account_name": req.customer}
        rfq.margin = meta
        await t.update_card(t.reply_to_id, cards.account_choice_card(rfq.id, rfq.code, "", [], chosen=req.customer,
                                                                      chosen_by=t.user_name))
        return await self._finish_confirm(t, s, rfq, req)

    async def _finish_confirm(self, t: Turn, s, rfq: Rfq, req):
        req.end_customer = req.end_customer or req.customer
        rfq.request_json = dumps(req)
        rfq.customer, rfq.end_customer, rfq.status = req.customer, req.end_customer, "AWAITING_QUOTE"
        self.store.log(s, rfq, t.user_name, "request_confirmed", customer=req.customer)
        s.commit()
        await t.update_card(rfq.request_card_id,
                            cards.request_card(rfq.id, rfq.code, req, req.source_file, confirmed_by=t.user_name))

    async def act_cancel(self, t: Turn, s, rfq: Rfq, v: dict):
        rfq.status = "CANCELLED"
        self.store.log(s, rfq, t.user_name, "cancelled")
        s.commit()
        if rfq.request_json:
            req = request_from_json(rfq.request_json)
            await t.update_card(t.reply_to_id or rfq.request_card_id,
                                cards.request_card(rfq.id, rfq.code, req, req.source_file, cancelled_by=t.user_name))
        else:
            await t.send_text(f"{rfq.code} cancelled by {t.user_name}.")

    # ------------------------------------------------------------ quote
    async def handle_quote_file(self, t: Turn, s, rfq: Rfq, f: InFile):
        if not rfq.request_json:
            return await t.send_text("Attach the client request first.")
        if rfq.status == "REQUEST_REVIEW":
            return await t.send_text("Please confirm the client request card first.")
        req = request_from_json(rfq.request_json)
        sf = self.save_file(s, rfq, "quote", f.name, f.content, t.user_name)
        try:
            try:
                quote = read_quote(sf.path)
            except UnknownFormat:
                if not self.ai:
                    s.commit()
                    return await t.send_text("This quote format has no fixed reader and the AI reader "
                                             "is not connected yet.")
                await t.send_text(f"Reading the vendor quote ({f.name}) with the AI reader...")
                quote = await self.ai.extract_quote(sf.path)
        except Exception as e:  # noqa: BLE001
            log.exception("quote read failed")
            s.commit()
            return await t.send_text(f"Could not read the vendor quote: {e}")
        quote.source_file = sf.filename
        for old in rfq.quotes:
            if old.status == "ACTIVE":
                old.status = "SUPERSEDED"
        vq = VendorQuote(rfq_id=rfq.id, file_id=sf.id, vendor=quote.vendor, ref=quote.ref, quote_json=dumps(quote))
        s.add(vq)
        s.flush()
        res = check(req, quote, self.today())
        rules = self.rules()
        est = build_estimate(res, rules)
        rep = self._write_report(s, rfq, res, est, rules)
        rfq.status = "QUOTE_CHECK"
        self.store.log(s, rfq, t.user_name, "quote_checked", vendor=quote.vendor, ref=quote.ref,
                       status=res.status, blocking=len(res.blocking))
        vq.check_card_id = await t.send_card(cards.check_card(rfq.id, vq.id, rfq.code, res, self.file_url(rep)))
        s.commit()

    def _write_report(self, s, rfq, res, est, rules) -> StoredFile:
        token = secrets.token_urlsafe(24)
        ref = re.sub(r"[^\w-]", "", res.quote.ref or "quote")[:30]
        name = f"{rfq.code}_check_{ref}.xlsx"
        folder = os.path.join(self.cfg.files_dir, rfq.code)
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{token[:8]}_{name}")
        write_report(path, res, est, rules, today=self.today())
        with open(path, "rb") as fh:
            data = fh.read()
        sf = StoredFile(rfq_id=rfq.id, kind="report", filename=name, path=path, token=token, uploaded_by="QuoteBot",
                        content=data)
        s.add(sf)
        s.flush()
        return sf

    def _load(self, s, rfq: Rfq, vq_id) -> tuple[VendorQuote, Any]:
        vq = s.get(VendorQuote, int(vq_id))
        req = request_from_json(rfq.request_json)
        quote = quote_from_json(vq.quote_json)
        return vq, check(req, quote, self.today())

    async def act_check_continue(self, t: Turn, s, rfq: Rfq, v: dict):
        vq, res = self._load(s, rfq, v.get("vq"))
        if vq.status != "ACTIVE":
            return await t.send_text("A newer vendor quote was posted in this thread; use its card.")
        blocks = res.blocking[:cards.MAX_DECISIONS]
        missing = [i for i, iss in enumerate(blocks)
                   if not iss.code.startswith("EXTRA") and str(v.get(f"ack_{i}", "false")).lower() != "true"]
        rep = s.query(StoredFile).filter_by(rfq_id=rfq.id, kind="report").order_by(StoredFile.id.desc()).first()
        url = self.file_url(rep) if rep else ""
        if missing:
            return await t.update_card(t.reply_to_id or vq.check_card_id, cards.check_card(
                rfq.id, vq.id, rfq.code, res, url,
                error=f"Tick all {len(missing)} remaining items, or click 'Request revised quote'."))
        include = {int(k.split("_")[1]) for k, val in v.items() if k.startswith("extra_") and val == "include"}
        vq.decisions = {"include_extra": sorted(include), "accepted_by": t.user_name,
                        "accepted": [b.message for b in blocks if not b.code.startswith("EXTRA")]}
        rfq.status = "MARGIN"
        self.store.log(s, rfq, t.user_name, "check_accepted", include_extra=sorted(include))
        await t.update_card(t.reply_to_id or vq.check_card_id, cards.check_card(
            rfq.id, vq.id, rfq.code, res, url, decided_by=t.user_name,
            decision_text="Checked items accepted" + (f", {len(include)} extra line(s) included" if include else "")))
        rules = self.rules()
        est = build_estimate(res, rules, include_extra=include)
        vq.margin_card_id = await t.send_card(cards.margin_card(rfq.id, vq.id, rfq.code, est, totals(est), rules,
                                                                rules.default_pct,
                                                                floors={e.source.line_no: e.pct for e in est}))
        s.commit()

    async def act_request_revision(self, t: Turn, s, rfq: Rfq, v: dict):
        vq = s.get(VendorQuote, int(v.get("vq")))
        rfq.status = "AWAITING_QUOTE"
        self.store.log(s, rfq, t.user_name, "revision_requested", vendor=vq.vendor, ref=vq.ref)
        s.commit()
        await t.send_text(f"{t.user_name} asked for a revised quote from **{vq.vendor}** ({vq.ref}). "
                          "Drop the revised quote in this thread when it arrives.")

    # ------------------------------------------------------------ margin
    def rules(self) -> MarginRules:
        r = self.store.get_setting("margin_rules")
        return MarginRules(default_pct=Decimal(str(r.get("default_pct", "15"))), mode=r.get("mode", "markup"),
                           rounding=r.get("rounding", "cent"),
                           by_brand={k: Decimal(str(x)) for k, x in r.get("by_brand", {}).items()},
                           by_vendor={k: Decimal(str(x)) for k, x in r.get("by_vendor", {}).items()})

    @staticmethod
    def _pct(raw) -> Optional[Decimal]:
        if raw in (None, ""):
            return None
        try:
            d = Decimal(str(raw))
        except InvalidOperation:
            return None
        return d.quantize(Decimal(1)) if d == d.to_integral_value() else d.normalize()

    def _estimate_from_inputs(self, res, vq: VendorQuote, v: dict):
        rules = self.rules()
        include = set((vq.decisions or {}).get("include_extra", []))
        base = build_estimate(res, rules, include_extra=include)
        pct_all = self._pct(v.get("pct_all"))
        if pct_all is None:
            pct_all = rules.default_pct
        prev_raw = (vq.decisions or {}).get("pct_all")
        prev_all = self._pct(prev_raw) if prev_raw is not None else rules.default_pct
        overrides = {}
        for e in base:
            lp = self._pct(v.get(f"pct_{e.source.line_no}"))
            if lp is None:
                overrides[e.source.line_no] = pct_all if pct_all != prev_all else e.pct
            elif pct_all != prev_all and lp == prev_all:
                overrides[e.source.line_no] = pct_all          # line was following the overall %
            else:
                overrides[e.source.line_no] = lp
        rules.default_pct = pct_all
        est = build_estimate(res, rules, overrides=overrides, include_extra=include)
        return rules, est, pct_all

    async def act_margin_recalc(self, t: Turn, s, rfq: Rfq, v: dict):
        vq, res = self._load(s, rfq, v.get("vq"))
        rules, est, pct_all = self._estimate_from_inputs(res, vq, v)
        vq.decisions = {**(vq.decisions or {}), "pct_all": str(pct_all),
                        "overrides": {str(e.source.line_no): str(e.pct) for e in est}}
        s.commit()
        await t.update_card(t.reply_to_id or vq.margin_card_id,
                            cards.margin_card(rfq.id, vq.id, rfq.code, est, totals(est), rules, pct_all,
                                              floors=self.floors(res, vq)))

    # ------------------------------------------------------------ roles
    @staticmethod
    def _norm(x: str) -> str:
        # Teams names can carry non-breaking or zero-width spaces and HTML entities; compare letters only.
        x = unicodedata.normalize("NFKC", html.unescape(x or ""))
        x = re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", x)
        return " ".join(x.split()).casefold()

    def _people(self, key: str) -> list[str]:
        extra = self.cfg.approvers if key == "approvers" else self.cfg.procurement
        return [self._norm(a) for a in (self.store.get_setting(key) or []) + extra if self._norm(a)]

    def _in(self, t: Turn, people: list[str]) -> bool:
        return self._norm(t.user_id) in people or self._norm(t.user_name) in people

    def is_manager(self, t: Turn) -> bool:
        managers = self._people("approvers")
        if not managers and not self._people("procurement"):
            return True            # nobody configured yet: everyone may approve
        return self._in(t, managers)

    def is_procurement(self, t: Turn) -> bool:
        return self._in(t, self._people("procurement"))

    def is_approver(self, t: Turn) -> bool:   # may change rules / team
        return self.is_manager(t)

    def floors(self, res, vq: VendorQuote) -> dict[int, Decimal]:
        """The rule % for each estimate line, before anyone overrides it."""
        rules = self.rules()
        include = set((vq.decisions or {}).get("include_extra", []))
        return {e.source.line_no: e.pct for e in build_estimate(res, rules, include_extra=include)}

    async def act_create_customer(self, t: Turn, s, rfq: Rfq, v: dict):
        meta = dict(rfq.margin or {})
        prog, pending = dict(meta.get("zoho_progress") or {}), meta.get("pending_approve")
        if not pending or not prog.get("account_id"):
            return await t.send_text(f"{rfq.code}: nothing is waiting for a Books customer.")
        if not (self.is_manager(t) or self.is_procurement(t)):
            return await t.send_text(f"{t.user_name} is not on the procurement or manager list.")
        try:
            cid = await self.zoho.import_books_customer(prog["account_id"])
        except Exception as e:  # noqa: BLE001
            log.exception("books import failed")
            return await t.send_text(f"{rfq.code}: could not create the Books customer from CRM: {e}. "
                                     "Create it in Zoho (CRM account > Zoho Finance tab), then press Approve again.")
        prog["books_customer_id"] = cid
        meta["zoho_progress"] = prog
        meta.pop("pending_approve", None)
        rfq.margin = meta
        s.commit()
        await t.update_card(t.reply_to_id, cards.missing_customer_card(
            rfq.id, rfq.code, prog.get("account_name", ""), done=f"Books customer created from CRM by {t.user_name}."))
        vq = s.get(VendorQuote, int(pending.get("vq", 0)))
        return await self.act_margin_approve(_ReplyTo(t, vq.margin_card_id if vq else None), s, rfq,
                                             {**pending, "qb": "margin_approve"})

    async def act_customer_myself(self, t: Turn, s, rfq: Rfq, v: dict):
        name = ((rfq.margin or {}).get("zoho_progress") or {}).get("account_name", "")
        await t.update_card(t.reply_to_id, cards.missing_customer_card(
            rfq.id, rfq.code, name, done=f"{t.user_name} will create the Books customer in Zoho. "
                                         "When it exists, press Approve on the margin card again."))

    async def act_margin_approve(self, t: Turn, s, rfq: Rfq, v: dict):
        vq, res = self._load(s, rfq, v.get("vq"))
        rules, est, pct_all = self._estimate_from_inputs(res, vq, v)
        tot = totals(est)
        floors = self.floors(res, vq)
        below = [e for e in est if e.pct < floors.get(e.source.line_no, Decimal(0))]
        err = ""
        if self.is_manager(t):
            pass
        elif self.is_procurement(t):
            if below:
                names = ", ".join((self.store.get_setting("approvers") or []) + self.cfg.approvers) or "a manager"
                err = (f"{len(below)} line(s) are below the rule % (e.g. {below[0].item} at {below[0].pct:g}% vs rule "
                       f"{floors[below[0].source.line_no]:g}%). A manager must approve: {names}.")
        else:
            log.warning("approve refused: user=%r id=%r procurement=%r managers=%r", t.user_name, t.user_id,
                        self._people("procurement"), self._people("approvers"))
            err = (f"{t.user_name} is not on the procurement or manager list (type *team* to see it). "
                   f"A manager can add this person by ID: *team procurement add {t.user_id}*")
        if err:
            self.store.log(s, rfq, t.user_name, "approve_refused", reason=err)
            s.commit()
            return await t.update_card(t.reply_to_id or vq.margin_card_id, cards.margin_card(
                rfq.id, vq.id, rfq.code, est, tot, rules, pct_all, error=err, floors=floors))
        if rfq.status == "DRAFT_CREATED":
            return await t.send_text(f"{rfq.code} already has a draft estimate ({rfq.zoho_estimate_number}).")
        result_text = ""
        zoho_progress = None
        if self.zoho and self.cfg.crm_enabled:
            from ..zoho import NeedsBooksCustomer, ZohoPartial
            prev = (rfq.margin or {}).get("zoho_progress") or {}
            try:
                req = request_from_json(rfq.request_json)
                p = await self.zoho.create_all(rfq.code, req, quote_from_json(vq.quote_json), est, prev)
                rfq.zoho_estimate_id, rfq.zoho_estimate_number = p["estimate_id"], p["estimate_number"]
                zoho_progress = p
                result_text = (f"Zoho: estimate **{p['estimate_number']}** in Zoho Finance ({p['estimate_url']}) "
                               f"and CRM Quote ({p['quote_url']})"
                               + (f", Deal ({p['deal_url']})" if p.get("deal_url") else "") + ". All drafts.")
            except NeedsBooksCustomer as e:
                rfq.margin = {**(rfq.margin or {}), "zoho_progress": getattr(e, "progress", prev),
                              "pending_approve": {k: v[k] for k in v if k != "qb"}}
                self.store.log(s, rfq, t.user_name, "books_customer_missing", account=e.account_name)
                s.commit()
                return await t.send_card(cards.missing_customer_card(rfq.id, rfq.code, e.account_name))
            except Exception as e:  # noqa: BLE001
                log.exception("zoho failed")
                if isinstance(e, ZohoPartial):
                    rfq.margin = {**(rfq.margin or {}), "zoho_progress": e.progress}
                    s.commit()
                done = [k for k in ("deal_id", "estimate_id", "quote_id") if getattr(e, "progress", {}).get(k)]
                note = (f" Already created: {', '.join(d.split('_')[0] for d in done)} (reused when you approve again)."
                        if done else "")
                return await t.update_card(t.reply_to_id or vq.margin_card_id, cards.margin_card(
                    rfq.id, vq.id, rfq.code, est, tot, rules, pct_all, error=f"Zoho: {e}{note}", floors=floors))
        elif self.zoho:
            try:
                req = request_from_json(rfq.request_json)
                est_id, est_no, url = await self.zoho.create_estimate(req, quote_from_json(vq.quote_json), est)
                rfq.zoho_estimate_id, rfq.zoho_estimate_number = est_id, est_no
                result_text = f"Zoho draft **{est_no}** created: {url}"
            except Exception as e:  # noqa: BLE001
                log.exception("zoho failed")
                return await t.update_card(t.reply_to_id or vq.margin_card_id, cards.margin_card(
                    rfq.id, vq.id, rfq.code, est, tot, rules, pct_all, error=f"Zoho: {e}", floors=floors))
        else:
            rep = self._write_report(s, rfq, res, est, rules)
            result_text = f"Zoho is not connected yet; estimate lines are in the report: {self.file_url(rep)}"
        rfq.status = "DRAFT_CREATED"
        rfq.margin = {"pct_all": str(pct_all), "mode": rules.mode, "lines": {e.item: str(e.pct) for e in est},
                      "cost": str(tot["cost"]), "price": str(tot["subtotal"]),
                      "below_rule_lines": [e.item for e in below]}
        if zoho_progress:
            rfq.margin["zoho_progress"] = zoho_progress
        self.store.log(s, rfq, t.user_name, "margin_approved", **rfq.margin, zoho=rfq.zoho_estimate_number)
        s.commit()
        await t.update_card(t.reply_to_id or vq.margin_card_id, cards.margin_card(
            rfq.id, vq.id, rfq.code, est, tot, rules, pct_all, approved_by=t.user_name, result_text=result_text))

    # ------------------------------------------------------------ commands
    async def cmd_status(self, t: Turn, arg: str):
        with self.store.session() as s:
            rfq = (self.store.rfq_by_code(s, arg) if arg
                   else self.store.rfq_by_conversation(s, t.conversation_id, open_only=False))
            if not rfq:
                return await t.send_text("RFQ not found. Use e.g. *status 12* or *status RFQ-0012*.")
            q = next((x for x in rfq.quotes if x.status == "ACTIVE"), None)
            return await t.send_text(
                f"**{rfq.code}** · {rfq.customer or '-'} · status **{rfq.status}** · owner {rfq.owner_name}"
                + (f" · quote {q.vendor} {q.ref}" if q else "")
                + (f" · Zoho {rfq.zoho_estimate_number}" if rfq.zoho_estimate_number else ""))

    async def cmd_pending(self, t: Turn):
        with self.store.session() as s:
            rows = self.store.open_rfqs(s)
            if not rows:
                return await t.send_text("No open RFQs.")
            return await t.send_text("\n\n".join(f"**{r.code}** · {r.customer or '-'} · {r.status}" for r in rows))

    async def cmd_margin_rules(self, t: Turn, arg: str):
        """'margin rules' shows; 'margin rules default 12 margin whole' or 'margin rules brand Fortinet 8' sets."""
        r = dict(self.store.get_setting("margin_rules"))
        if arg:
            if not self.is_approver(t):
                return await t.send_text("Only approvers can change margin rules.")
            parts = arg.split()
            if parts[0] == "default" and len(parts) >= 2:
                r["default_pct"] = parts[1]
                for p in parts[2:]:
                    if p in ("markup", "margin"):
                        r["mode"] = p
                    if p in ("cent", "whole", "up_whole"):
                        r["rounding"] = p
            elif parts[0] in ("brand", "vendor") and len(parts) >= 3:
                key = "by_brand" if parts[0] == "brand" else "by_vendor"
                r[key] = {**r.get(key, {}), " ".join(parts[1:-1]): parts[-1]}
            else:
                return await t.send_text("Use: *margin rules default 15 markup cent* or *margin rules brand Fortinet 8*")
            self.store.set_setting("margin_rules", r)
        await t.send_text(f"Margin rules: default **{r['default_pct']}%**, mode **{r['mode']}**, rounding "
                          f"**{r['rounding']}**, brands {r.get('by_brand') or '-'}, vendors {r.get('by_vendor') or '-'}")

    async def cmd_team(self, t: Turn, arg: str):
        """team | team procurement add <name or id> | team manager remove <name or id>"""
        parts = arg.split(maxsplit=2)
        if len(parts) == 3 and parts[0].lower() in ("procurement", "manager", "managers") \
                and parts[1].lower() in ("add", "remove"):
            if not self.is_manager(t):
                return await t.send_text("Only managers can change the team.")
            key = "procurement" if parts[0].lower() == "procurement" else "approvers"
            cur = [x for x in (self.store.get_setting(key) or [])]
            who = " ".join(html.unescape(parts[2]).replace("\u00a0", " ").split())
            if parts[1].lower() == "add" and who.lower() not in [c.lower() for c in cur]:
                cur.append(who)
            if parts[1].lower() == "remove":
                cur = [c for c in cur if c.lower() != who.lower()]
            self.store.set_setting(key, cur)
        elif arg:
            return await t.send_text("Use: *team* · *team procurement add Mahammad Aatif* · "
                                     "*team manager add <name>* · *team procurement remove <name>*")
        mgr = (self.store.get_setting("approvers") or []) + self.cfg.approvers
        buy = (self.store.get_setting("procurement") or []) + self.cfg.procurement
        await t.send_text("**Managers** (approve any margin): " + (", ".join(mgr) or "-") +
                          "\n\n**Procurement** (approve at or above the rule %): " + (", ".join(buy) or "-") +
                          f"\n\nYou are: {t.user_name} ({t.user_id})")
