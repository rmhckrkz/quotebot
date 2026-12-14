"""Picks the right reader for a quote file.

Known vendor formats get a dedicated reader. Anything else will go to the
AI extractor (Claude API), which returns the same Quote model; that part is
wired in the service layer once the API key is available.
"""
from __future__ import annotations

from ..models import Quote
from . import cisco_ccw_xlsx, exclusive_pdf, html_table

READERS = [cisco_ccw_xlsx, exclusive_pdf, html_table]


class UnknownFormat(Exception):
    pass


def read_quote(path: str) -> Quote:
    for r in READERS:
        try:
            if r.can_read(path):
                return r.read(path)
        except UnknownFormat:
            continue
    raise UnknownFormat(f"No fixed reader for {path}; route to AI extractor")
