"""Loads a client request.

In production the AI extractor turns any client email / RFQ / BoQ into this
structure; for now requests can also be written as YAML.
"""
from __future__ import annotations

import yaml

from .models import D, Line, Request
from .normalize import parse_date


def load_request(path: str) -> Request:
    data = yaml.safe_load(open(path, encoding="utf-8"))
    req = Request(rfq_id=str(data.get("rfq_id", "")), customer=data.get("customer", ""),
                  end_customer=data.get("end_customer", data.get("customer", "")),
                  end_customer_aliases=list(data.get("end_customer_aliases", [])),
                  term=str(data.get("term", "")), notes=list(data.get("notes", [])), source_file=path)
    for i, l in enumerate(data.get("lines", []), 1):
        req.lines.append(Line(sku=str(l.get("sku", "")), product=str(l.get("product", "")),
                              description=str(l.get("description", "")), qty=D(l.get("qty", 1)),
                              term=str(l.get("term", req.term)), end=parse_date(l.get("end")),
                              contract=str(l.get("contract", "")), serials=list(l.get("serials", [])),
                              end_customer=req.end_customer, line_no=i))
    return req
