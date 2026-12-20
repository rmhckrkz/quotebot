"""Zoho Books / Zoho Invoice client: creates the estimate as a DRAFT. Never sends it.

Auth: OAuth refresh token from a Zoho "Self Client" (api-console.zoho.<dc>).
Scopes needed (Books): ZohoBooks.estimates.CREATE, ZohoBooks.estimates.READ,
ZohoBooks.contacts.READ, ZohoBooks.settings.READ (items, taxes).
"""
from __future__ import annotations

import re
import time
from datetime import date

import aiohttp

from .models import Quote, Request
from .normalize import name_core, sku_key
from .pricing import EstimateLine


class ZohoError(Exception):
    def __init__(self, msg: str = "", payload=None):
        super().__init__(msg)
        self.payload = payload


class NeedsBooksCustomer(ZohoError):
    """The CRM account has no linked Zoho Books customer yet: a person decides what to do."""
    def __init__(self, account_id: str, account_name: str):
        super().__init__(f"CRM account '{account_name}' has no Zoho Books customer yet.")
        self.account_id, self.account_name = account_id, account_name


class ZohoPartial(ZohoError):
    """A step failed after earlier steps succeeded; `progress` lets the next attempt reuse them."""
    def __init__(self, msg: str, progress: dict):
        super().__init__(msg)
        self.progress = progress


class ZohoClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.product = cfg.zoho_product            # books | invoice
        self.api = f"https://www.zohoapis.{cfg.zoho_dc}/{self.product}/v3"
        self.accounts = f"https://accounts.zoho.{cfg.zoho_dc}"
        self.crm = f"https://www.zohoapis.{cfg.zoho_dc}/crm/v8"
        self.crm_v2 = f"https://www.zohoapis.{cfg.zoho_dc}/crm/v2"
        self.crm_web = f"https://crm.zoho.{cfg.zoho_dc}/crm"
        self._token, self._exp = "", 0.0

    async def _access_token(self, http: aiohttp.ClientSession) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        async with http.post(f"{self.accounts}/oauth/v2/token", params={
                "refresh_token": self.cfg.zoho_refresh_token, "client_id": self.cfg.zoho_client_id,
                "client_secret": self.cfg.zoho_client_secret, "grant_type": "refresh_token"}) as r:
            d = await r.json(content_type=None)
        if "access_token" not in d:
            raise ZohoError(f"token refresh failed: {d.get('error', d)}")
        self._token, self._exp = d["access_token"], time.time() + int(d.get("expires_in", 3600))
        return self._token

    async def _req(self, http, method: str, path: str, _retried: bool = False, **kw) -> dict:
        tok = await self._access_token(http)
        headers = {"Authorization": f"Zoho-oauthtoken {tok}"}
        params = kw.pop("params", {}) or {}
        if self.product == "invoice":
            headers["X-com-zoho-invoice-organizationid"] = self.cfg.zoho_org_id
        else:
            params["organization_id"] = self.cfg.zoho_org_id
        async with http.request(method, self.api + path, headers=headers, params=params, **kw) as r:
            d = await r.json(content_type=None)
        if d.get("code", 0) != 0:
            msg = str(d.get("message", d))
            if "organization" in msg.lower() and not _retried:
                # The saved organization ID does not match what this Zoho login can open.
                async with http.get(self.api + "/organizations", headers={"Authorization": headers["Authorization"]}) as r2:
                    orgs = (await r2.json(content_type=None)).get("organizations", [])
                names = ", ".join(f"{o.get('name')} = {o.get('organization_id')}" for o in orgs) or "none"
                if len(orgs) == 1 and str(orgs[0]["organization_id"]) != str(self.cfg.zoho_org_id):
                    self.cfg.zoho_org_id = str(orgs[0]["organization_id"])
                    return await self._req(http, method, path, params={k: v for k, v in params.items()
                                                                        if k != "organization_id"},
                                           _retried=True, **kw)
                raise ZohoError(f"{path}: {msg}. Saved ZOHO_ORG_ID is {self.cfg.zoho_org_id}; this Zoho login can "
                                f"open: {names}. Set ZOHO_ORG_ID to the right one.")
            raise ZohoError(f"{path}: {msg}")
        return d

    async def find_customer(self, http, name: str) -> dict:
        # search_text is a loose search and can return hundreds of unrelated contacts; filter by name instead.
        word = max(re.split(r"[^A-Za-z0-9]+", name or ""), key=len, default="") or name
        d = await self._req(http, "GET", "/contacts", params={"contact_type": "customer",
                                                              "contact_name_contains": word, "per_page": 200})
        contacts = d.get("contacts", [])
        exact = [c for c in contacts if name_core(c.get("contact_name", "")) == name_core(name)
                 or name_core(c.get("company_name", "")) == name_core(name)]
        if len(exact) == 1:
            return exact[0]
        close = [c for c in contacts if name_core(name) in name_core(c.get("contact_name", ""))]
        pick = exact or close
        if len(pick) == 1:
            return pick[0]
        shown = pick or contacts
        names = "; ".join(c.get("contact_name", "") for c in shown[:6]) or "none"
        raise ZohoError(f"Zoho Books customer '{name}': {len(pick) or len(contacts)} possible matches ({names}). "
                        "Link the Books customer to the CRM account (Zoho Finance sync), or make the names identical.")

    async def find_item(self, http, sku: str):
        if not sku:
            return None
        d = await self._req(http, "GET", "/items", params={"search_text": sku})
        for it in d.get("items", []):
            if sku_key(it.get("sku", "")) == sku_key(sku) or sku_key(it.get("name", "")) == sku_key(sku):
                return it
        return None

    async def create_estimate(self, req: Request, quote: Quote, est: list[EstimateLine]):
        async with aiohttp.ClientSession() as http:
            cust = await self.find_customer(http, req.customer)
            items = []
            for e in est:
                it = await self.find_item(http, e.item)
                li = {"description": e.description, "rate": float(e.rate), "quantity": float(e.qty)}
                if it:
                    li["item_id"] = it["item_id"]
                else:
                    li["name"] = e.item           # free-text line when the product is not in Zoho
                if self.cfg.zoho_tax_id:
                    li["tax_id"] = self.cfg.zoho_tax_id
                items.append(li)
            body = {"customer_id": cust["contact_id"], "date": date.today().isoformat(),
                    "reference_number": f"{req.rfq_id} / {quote.vendor} {quote.ref}"[:50],
                    "line_items": items,
                    "notes": f"Prepared by QuoteBot from {quote.vendor} quote {quote.ref}."}
            d = await self._req(http, "POST", "/estimates", json=body)
            e = d["estimate"]
            url = (f"https://{self.product}.zoho.{self.cfg.zoho_dc}/app/{self.cfg.zoho_org_id}"
                   f"#/quotes/{e['estimate_id']}")
            return e["estimate_id"], e.get("estimate_number", ""), url


    # ------------------------------------------------------------------ Zoho CRM
    async def _crm(self, http, method: str, path: str, base: str = "", **kw):
        tok = await self._access_token(http)
        headers = {"Authorization": f"Zoho-oauthtoken {tok}"}
        async with http.request(method, (base or self.crm) + path, headers=headers, **kw) as r:
            if r.status == 204:
                return {"data": []}
            d = await r.json(content_type=None)
            status = r.status
        rows = d.get("data") if isinstance(d, dict) else None
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get("status") == "error":
            x = rows[0]
            raise ZohoError(f"CRM {path}: {x.get('code')} {x.get('message')} {x.get('details') or ''}".strip(), x)
        if status >= 400 or not isinstance(d, dict):
            raise ZohoError(f"CRM {path}: {(d or {}).get('message') or (d or {}).get('code') or d}", d)
        return d

    @staticmethod
    def _created_id(d: dict) -> str:
        return d["data"][0]["details"]["id"]

    async def search_accounts(self, name: str) -> list[dict]:
        """CRM accounts whose name contains the text; exact matches first. Used to let procurement choose."""
        async with aiohttp.ClientSession() as http:
            d = await self._crm(http, "GET", "/Accounts/search",
                                params={"word": name, "fields": "Account_Name,Billing_City,Account_Number,Owner"})
        rows = d.get("data", [])
        rows.sort(key=lambda a: name_core(a.get("Account_Name", "")) != name_core(name))
        return rows

    async def find_account(self, http, name: str) -> dict:
        d = await self._crm(http, "GET", "/Accounts/search", params={"word": name, "fields": "Account_Name"})
        rows = d.get("data", [])
        exact = [a for a in rows if name_core(a.get("Account_Name", "")) == name_core(name)]
        pick = exact or rows
        if len(pick) != 1:
            names = ", ".join(a.get("Account_Name", "") for a in rows[:5]) or "none"
            raise ZohoError(f"client '{name}' matched {len(rows)} CRM accounts ({names}). "
                            "Fix the client name on the request card to the exact CRM Account name.")
        return pick[0]

    async def create_deal(self, http, account: dict, name: str, amount, closing: date) -> str:
        row = {"Deal_Name": name[:120], "Account_Name": {"id": account["id"]}, "Stage": self.cfg.zoho_deal_stage,
               "Amount": float(amount), "Closing_Date": closing.isoformat(), "Lead_Source": "QuoteBot"}
        if self.cfg.zoho_deal_pipeline:
            row["Pipeline"] = self.cfg.zoho_deal_pipeline
        try:
            return self._created_id(await self._crm(http, "POST", "/Deals", json={"data": [row]}))
        except ZohoError as e:
            if "Lead_Source" in str(e):
                row.pop("Lead_Source")
                return self._created_id(await self._crm(http, "POST", "/Deals", json={"data": [row]}))
            raise ZohoError(f"{e}. If the stage name is the problem, set ZOHO_DEAL_STAGE to one of your Deal stages.")

    async def product_for(self, http, e: EstimateLine) -> str:
        code = (e.item or "").strip()
        if code:
            d = await self._crm(http, "GET", "/Products/search",
                                params={"criteria": f"(Product_Code:equals:{code})", "fields": "Product_Name,Product_Code"})
            if d.get("data"):
                return d["data"][0]["id"]
        name = (code or e.description or "Item")[:120]
        row = {"Product_Name": name, "Product_Code": code[:100] if code else None,
               "Description": e.description[:2000], "Unit_Price": float(e.rate), "Product_Active": True}
        row = {k: v for k, v in row.items() if v is not None}
        try:
            return self._created_id(await self._crm(http, "POST", "/Products", json={"data": [row]}))
        except ZohoError as e:
            # A product with this name already exists (often without a Product Code): use that one.
            x = e.payload if isinstance(e.payload, dict) else {}
            dup = ((x.get("details") or {}).get("duplicate_record") or {}).get("id")
            if x.get("code") == "DUPLICATE_DATA" and dup:
                return dup
            raise

    async def find_books_customer(self, http, name: str, account_id: str) -> dict:
        """Only the Books customer synced from this CRM account; never a look-alike name (that picked wrong ones)."""
        d = await self._req(http, "GET", "/contacts", params={"zcrm_account_id": account_id})
        rows = d.get("contacts", [])
        linked = [c for c in rows if str(c.get("zcrm_account_id") or "") == str(account_id)]
        if linked:
            return linked[0]
        if len(rows) == 1:          # the list API filtered by zcrm_account_id but does not echo the field
            return rows[0]
        raise NeedsBooksCustomer(account_id, name)

    async def import_books_customer(self, account_id: str) -> str:
        """Creates the Books customer from the CRM account, linked (needs ZohoBooks.contacts.CREATE)."""
        async with aiohttp.ClientSession() as http:
            d = await self._req(http, "POST", f"/crm/account/{account_id}/import")
        return str((d.get("data") or {}).get("contact_id") or "")

    async def create_quote(self, http, subject: str, account_id: str, deal_id: str, valid_till, est, products) -> str:
        tax = [{"name": self.cfg.zoho_crm_tax, "percentage": 15}] if self.cfg.zoho_crm_tax else None
        items = []
        for e in est:
            it = {"Product_Name": {"id": products[e.item]}, "Quantity": float(e.qty), "List_Price": float(e.rate),
                  "Description": e.description[:2000]}
            if tax:
                it["Line_Tax"] = tax
            items.append(it)
        row = {"Subject": subject[:250], "Account_Name": {"id": account_id}, "Quote_Stage": "Draft",
               "Quoted_Items": items}
        if deal_id:
            row["Deal_Name"] = {"id": deal_id}
        if valid_till:
            row["Valid_Till"] = valid_till.isoformat()
        try:
            return self._created_id(await self._crm(http, "POST", "/Quotes", json={"data": [row]}))
        except ZohoError as first:
            # Older CRM orgs take line items as Product_Details (API v2 style)
            old = dict(row)
            old.pop("Quoted_Items")
            old["Product_Details"] = [{"product": {"id": products[e.item]}, "quantity": float(e.qty),
                                       "list_price": float(e.rate), "product_description": e.description[:2000],
                                       **({"line_tax": tax} if tax else {})} for e in est]
            try:
                return self._created_id(await self._crm(http, "POST", "/Quotes", base=self.crm_v2,
                                                        json={"data": [old]}))
            except ZohoError:
                raise first

    async def create_all(self, rfq_code: str, req: Request, quote: Quote, est: list[EstimateLine],
                         progress: dict | None = None) -> dict:
        """CRM products -> Books estimate for the CRM-linked customer (shows in Zoho Finance) -> CRM Quote.
        A Deal is created only when ZOHO_CRM_DEAL=1. Re-runnable after a failure: done steps are skipped."""
        p = dict(progress or {})
        p.setdefault("products", {})
        sub = sum(e.rate * e.qty for e in est)
        closing = quote.valid_until if quote.valid_until and quote.valid_until > date.today() else \
            date.fromordinal(date.today().toordinal() + 30)
        title = f"{rfq_code} {req.customer} - {quote.vendor or 'vendor'} {quote.ref or ''}".strip()
        async with aiohttp.ClientSession() as http:
            try:
                if not p.get("account_id"):
                    acc = await self.find_account(http, req.customer)
                    p["account_id"], p["account_name"] = acc["id"], acc.get("Account_Name", req.customer)
                if self.cfg.zoho_crm_deal and not p.get("deal_id"):
                    p["deal_id"] = await self.create_deal(http, {"id": p["account_id"]}, title, sub, closing)
                for e in est:
                    if e.item not in p["products"]:
                        p["products"][e.item] = await self.product_for(http, e)
                if not p.get("estimate_id"):
                    if p.get("books_customer_id"):
                        cust = {"contact_id": p["books_customer_id"], "zcrm_account_id": p["account_id"]}
                    else:
                        cust = await self.find_books_customer(http, p["account_name"], p["account_id"])
                        p["books_customer_id"] = cust["contact_id"]
                    items = []
                    for e in est:
                        it = await self.find_item(http, e.item)
                        li = {"description": e.description, "rate": float(e.rate), "quantity": float(e.qty)}
                        if it:
                            li["item_id"] = it["item_id"]
                        else:
                            li["name"] = e.item
                        if self.cfg.zoho_tax_id:
                            li["tax_id"] = self.cfg.zoho_tax_id
                        items.append(li)
                    body = {"customer_id": cust["contact_id"], "date": date.today().isoformat(),
                            "reference_number": f"{rfq_code} / {quote.vendor} {quote.ref}"[:50],
                            "line_items": items, "notes": f"Prepared by QuoteBot from {quote.vendor} quote {quote.ref}."}
                    if p.get("deal_id"):
                        body["zcrm_potential_id"] = p["deal_id"]
                    d = await self._req(http, "POST", "/estimates", json=body)
                    e_ = d["estimate"]
                    p["estimate_id"], p["estimate_number"] = e_["estimate_id"], e_.get("estimate_number", "")
                if not p.get("quote_id"):
                    p["quote_id"] = await self.create_quote(http, title, p["account_id"], p.get("deal_id"),
                                                            quote.valid_until, est, p["products"])
            except NeedsBooksCustomer as e:
                e.progress = p
                raise
            except ZohoError as e:
                raise ZohoPartial(str(e), p) from e
        if p.get("deal_id"):
            p["deal_url"] = f"{self.crm_web}/tab/Potentials/{p['deal_id']}"
        p["quote_url"] = f"{self.crm_web}/tab/Quotes/{p['quote_id']}"
        p["estimate_url"] = (f"https://{self.product}.zoho.{self.cfg.zoho_dc}/app/{self.cfg.zoho_org_id}"
                             f"#/quotes/{p['estimate_id']}")
        return p
