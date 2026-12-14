"""Zoho Books / Zoho Invoice client: creates the estimate as a DRAFT. Never sends it.

Auth: OAuth refresh token from a Zoho "Self Client" (api-console.zoho.<dc>).
Scopes needed (Books): ZohoBooks.estimates.CREATE, ZohoBooks.estimates.READ,
ZohoBooks.contacts.READ, ZohoBooks.settings.READ (items, taxes).
"""
from __future__ import annotations

import time
from datetime import date

import aiohttp

from .models import Quote, Request
from .normalize import name_core, sku_key
from .pricing import EstimateLine


class ZohoError(Exception):
    pass


class ZohoClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self.product = cfg.zoho_product            # books | invoice
        self.api = f"https://www.zohoapis.{cfg.zoho_dc}/{self.product}/v3"
        self.accounts = f"https://accounts.zoho.{cfg.zoho_dc}"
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

    async def _req(self, http, method: str, path: str, **kw) -> dict:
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
            raise ZohoError(f"{path}: {d.get('message', d)}")
        return d

    async def find_customer(self, http, name: str) -> dict:
        d = await self._req(http, "GET", "/contacts", params={"contact_type": "customer", "search_text": name})
        contacts = d.get("contacts", [])
        exact = [c for c in contacts if name_core(c.get("contact_name", "")) == name_core(name)]
        pick = exact or contacts
        if len(pick) != 1:
            names = ", ".join(c.get("contact_name", "") for c in contacts[:5]) or "none"
            raise ZohoError(f"customer '{name}' matched {len(contacts)} Zoho contacts ({names}). "
                            "Fix the client name on the request card to the exact Zoho name.")
        return pick[0]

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
