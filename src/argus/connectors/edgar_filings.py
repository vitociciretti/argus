"""SEC filing changes for a short list of systemically relevant names.

Macro-fund framing: not "every 8-K", but the filings that leak regime information
from the balance sheets that carry it — money-centre banks (funding stress,
reserve builds), energy majors (capex, geopolitics), private-credit managers.
Configure with ``[edgar_filings] tickers = [...]``.

Two layers:
- **8-K item decoding.** Item 2.04 (acceleration of debt), 2.06 (impairments), 4.02
  (non-reliance on financials), 1.03 (bankruptcy), 5.02 (officer departure) are
  materially different events from a routine 2.02 earnings release. Importance
  follows the item, not the form.
- **Risk-factor diff.** For a new 10-K/10-Q the Item 1A text is fetched and compared
  with the stored previous version; the report quotes the paragraphs that are NEW.
  Companies rewrite risk factors rarely and deliberately, so additions are signal.

SEC fair-access: declared UA with a contact email (reused from
``[edgar_ownership] contact``) and <= a few requests per second.
"""
from __future__ import annotations

import datetime as dt
import html
import pathlib
import re
import sys

from ..core import http
from ..core.base import ConfigSkip, Connector, Finding, Record

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
DOC_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc}/{doc}"

DEFAULT_TICKERS = ["JPM", "BAC", "C", "GS", "MS", "WFC", "XOM", "CVX", "BX", "APO"]
LOOKBACK_DAYS = 14

# item code -> (label, importance)
ITEMS: dict[str, tuple[str, int]] = {
    "1.01": ("material agreement", 3), "1.02": ("agreement terminated", 3),
    "1.03": ("BANKRUPTCY", 5), "2.01": ("acquisition/disposition completed", 3),
    "2.02": ("results of operations", 2), "2.03": ("new debt obligation", 3),
    "2.04": ("DEBT ACCELERATION / triggering event", 5), "2.05": ("exit/restructuring costs", 3),
    "2.06": ("MATERIAL IMPAIRMENT", 4), "3.01": ("listing deficiency", 4),
    "4.01": ("auditor change", 4), "4.02": ("NON-RELIANCE ON FINANCIALS", 5),
    "5.01": ("change of control", 4), "5.02": ("officer/director change", 3),
    "7.01": ("Reg FD disclosure", 2), "8.01": ("other events", 2), "9.01": ("exhibits", 1),
}
_TAGS = re.compile(r"<[^>]+>")
_BLOCKS = re.compile(r"</?(p|div|br|li|tr|h[1-6])\b[^>]*>", re.I)


def decode_items(items: str) -> tuple[list[str], int]:
    """'2.02,9.01' -> (['results of operations', 'exhibits'], 2): importance = max item."""
    labels, imp = [], 1
    for code in [c.strip() for c in items.split(",") if c.strip()]:
        label, i = ITEMS.get(code, (f"item {code}", 2))
        labels.append(f"{code} {label}")
        imp = max(imp, i)
    return labels, imp


def extract_risk_factors(markup: str) -> list[str]:
    """Item 1A paragraphs from a 10-K/10-Q. Takes the LONGEST span between an
    'Item 1A' heading and the next 'Item 1B/2' heading, which skips the table of
    contents entry (a few words) in favour of the real section."""
    text = html.unescape(_TAGS.sub(" ", _BLOCKS.sub("\n", markup)))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    best = ""
    # Heading lines only: a mid-sentence "see Item 1A. Risk Factors" cross-reference
    # must not open a span (it would swallow the MD&A).
    heading = r"^[ \t]*item\s*1a\.?\s*[-—:.]?\s*risk factors\.?[ \t\d]*$"
    for m in re.finditer(heading, text, re.I | re.M):
        end = re.search(r"^[ \t]*item\s*(1b|1c|2)\b", text[m.end():], re.I | re.M)
        span = text[m.end(): m.end() + end.start()] if end else text[m.end(): m.end() + 200_000]
        if len(span) > len(best):
            best = span
    paras = [re.sub(r"\s+", " ", p).strip() for p in best.split("\n")]
    return [p for p in paras if len(p) >= 80]


def new_paragraphs(old: list[str], new: list[str]) -> list[str]:
    seen = {re.sub(r"\W+", "", p.lower())[:120] for p in old}
    return [p for p in new if re.sub(r"\W+", "", p.lower())[:120] not in seen]


class EdgarFilings(Connector):
    name = "edgar_filings"
    category = "filings"
    license_note = "US government work, public domain; SEC fair-access (declared UA, low request rate)."
    new_importance = 2

    def _headers(self) -> dict:
        contact = self.cfg.get("contact", "")
        if "@" not in contact:
            raise ConfigSkip('needs a contact: set [edgar_ownership] contact = "tool you@email" in argus.local.toml')
        return {"User-Agent": contact}

    def fetch(self) -> list[Record]:
        headers = self._headers()
        wanted = [t.upper() for t in self.cfg.get("tickers", DEFAULT_TICKERS)]
        snap_dir = pathlib.Path(self.cfg.get("snapshot_dir", "data/riskfactors"))
        snap_dir.mkdir(parents=True, exist_ok=True)
        tickers = http.get(TICKERS_URL, min_interval=0.5, headers=headers).json()
        cik_of = {v["ticker"].upper(): int(v["cik_str"]) for v in tickers.values()}
        cutoff = dt.date.today() - dt.timedelta(days=LOOKBACK_DAYS)
        records: list[Record] = []
        errors: list[str] = []
        for tk in wanted:
            cik = cik_of.get(tk)
            if cik is None:
                errors.append(f"{tk}: unknown ticker")
                continue
            try:
                sub = http.get(SUBMISSIONS_URL.format(cik=cik), min_interval=0.4, headers=headers).json()
            except Exception as exc:
                errors.append(f"{tk}: {type(exc).__name__}")
                continue
            recent = sub.get("filings", {}).get("recent", {})
            cols = ["form", "accessionNumber", "filingDate", "items", "primaryDocument"]
            rows = list(zip(*(recent.get(c, []) for c in cols)))
            self._seed_baseline(tk, cik, rows, headers, snap_dir)
            for form, acc, fdate, items, doc in rows:
                if form not in ("8-K", "8-K/A", "10-K", "10-Q"):
                    continue
                filed = dt.date.fromisoformat(fdate)
                if filed < cutoff:
                    continue
                url = DOC_URL.format(cik=cik, acc=acc.replace("-", ""), doc=doc)
                labels, imp = decode_items(items) if form.startswith("8-K") else ([], 2)
                rec = Record(
                    uid=f"edgar-filing:{acc}", source=self.name, category=self.category,
                    ts=dt.datetime.combine(filed, dt.time(), tzinfo=dt.timezone.utc),
                    title=f"{tk} {form}" + (f": {'; '.join(labels)}" if labels else ""),
                    url=url, entities=[tk, sub.get("name", tk)],
                    metrics={"item_importance": float(imp)},
                    raw={"form": form, "ticker": tk, "cik": cik},
                )
                records.append(rec)
        if not records and errors:
            raise RuntimeError("; ".join(errors))
        if errors:
            print(f"[edgar_filings] skipped: {'; '.join(errors)}", file=sys.stderr)
        self._headers_cache = headers
        return records

    def _seed_baseline(self, tk, cik, rows, headers, snap_dir) -> None:
        """Store the latest 10-K's risk factors the first time a ticker is seen, so the
        NEXT 10-K diffs against a real baseline instead of seeding on that day."""
        snap = snap_dir / f"{tk}.txt"
        if snap.exists():
            return
        for form, acc, _fdate, _items, doc in rows:  # newest first
            if form != "10-K":
                continue
            try:
                url = DOC_URL.format(cik=cik, acc=acc.replace("-", ""), doc=doc)
                paras = extract_risk_factors(http.get(url, min_interval=0.5, timeout=120, headers=headers).text)
                if paras:
                    snap.write_text("\n\n".join(paras))
            except Exception as exc:
                print(f"[edgar_filings] {tk} baseline failed: {type(exc).__name__}", file=sys.stderr)
            return

    def finding_for_new(self, record: Record) -> Finding:
        form = record.raw["form"]
        imp = int(record.metrics.get("item_importance", 2))
        if form == "10-K":
            return self._risk_factor_finding(record)
        if form == "10-Q":
            return Finding(record, "new 10-Q", 1)
        return Finding(record, f"new {form}", imp)

    def _risk_factor_finding(self, record: Record) -> Finding:
        tk = record.raw["ticker"]
        snap = pathlib.Path(self.cfg.get("snapshot_dir", "data/riskfactors")) / f"{tk}.txt"
        try:
            markup = http.get(record.url, min_interval=0.5, timeout=120,
                              headers=self._headers_cache).text
            paras = extract_risk_factors(markup)
        except Exception as exc:
            return Finding(record, f"new {record.raw['form']} (risk-factor diff failed: {type(exc).__name__})", 2)
        old = snap.read_text().split("\n\n") if snap.exists() else None
        if paras:
            snap.write_text("\n\n".join(paras))
        if old is None or not paras:
            return Finding(record, f"new {record.raw['form']} (risk-factor baseline stored)", 2)
        added = new_paragraphs(old, paras)
        if not added:
            return Finding(record, f"new {record.raw['form']}: risk factors unchanged", 2)
        shown = " | ".join(a[:200] for a in added[:3])
        return Finding(record, f"{len(added)} NEW risk-factor paragraph(s): {shown}", 4,
                       extra={"added": added[:10]})
