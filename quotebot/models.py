"""Common data model shared by every reader, the matcher and the pricing step.

Every vendor quote and every client request is turned into these objects,
whatever format it arrived in.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Optional


def D(value) -> Decimal:
    """Safe Decimal from str/int/float/None."""
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(round(value, 6)))
    return Decimal(str(value).replace(",", "").strip())


@dataclass
class Line:
    sku: str = ""                      # orderable SKU / part number as quoted
    description: str = ""
    qty: Decimal = Decimal("1")
    unit_cost: Optional[Decimal] = None   # vendor price to SAT (quotes only)
    product: str = ""                  # underlying product / model, e.g. C9200-48P-E
    brand: str = ""
    end_customer: str = ""
    start: Optional[date] = None
    end: Optional[date] = None
    term: str = ""                     # e.g. P1Y
    contract: str = ""                 # coterm / contract id
    serials: list[str] = field(default_factory=list)
    instances: list[str] = field(default_factory=list)
    discount: Optional[Decimal] = None
    list_price: Optional[Decimal] = None
    notes: list[str] = field(default_factory=list)
    source_rows: list[int] = field(default_factory=list)
    line_no: int = 0

    @property
    def ext_cost(self) -> Decimal:
        return (self.unit_cost or Decimal("0")) * self.qty

    @property
    def device_count(self) -> Decimal:
        """Contract lines are quoted as qty 1 but cover N serials."""
        if self.contract and self.serials and self.qty == 1:
            return Decimal(len(self.serials))
        return self.qty


@dataclass
class Quote:
    vendor: str = ""
    ref: str = ""
    revision: str = ""
    quote_date: Optional[date] = None
    valid_until: Optional[date] = None
    currency: str = "SAR"
    end_customer: str = ""
    lines: list[Line] = field(default_factory=list)
    subtotal: Optional[Decimal] = None
    vat: Optional[Decimal] = None
    total: Optional[Decimal] = None
    conditions: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    source_file: str = ""
    reader: str = ""

    @property
    def computed_subtotal(self) -> Decimal:
        return sum((l.ext_cost for l in self.lines), Decimal("0"))


@dataclass
class Request:
    rfq_id: str = ""
    customer: str = ""                 # Zoho account
    end_customer: str = ""
    end_customer_aliases: list[str] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    term: str = ""
    notes: list[str] = field(default_factory=list)
    source_file: str = ""
