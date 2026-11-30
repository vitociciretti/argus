"""Web-page change monitoring: the pages that move markets before they have an
RSS feed — central-bank calendars, Treasury/OFAC "recent actions", trade offices.

Each watched page is fetched, reduced to visible text lines, and compared with the
snapshot from the previous scan. A change becomes a Finding whose ``reason`` quotes
the lines that were ADDED — the report says what the page now says, not merely that
it changed. First sight of a page seeds silently.

Snapshots live as plain text under ``snapshot_dir`` (default ``data/webwatch``) so a
diff is auditable with ``diff`` / ``git``. A page that errors (403, JS-only shell,
timeout) is reported in the health section via the per-page error list and never
blocks the others; only if EVERY page fails does the connector itself fail.
"""
from __future__ import annotations

import hashlib
import html
import pathlib
import re
import sys

from ..core import http
from ..core.base import Connector, Finding, Record, utcnow

# Macro-relevant defaults. Overridable: [webwatch] pages = [{name=, url=, ignore=}].
DEFAULT_PAGES = [
    {"name": "Fed press releases", "url": "https://www.federalreserve.gov/newsevents/pressreleases.htm"},
    {"name": "FOMC calendar", "url": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"},
    {"name": "Treasury press releases", "url": "https://home.treasury.gov/news/press-releases"},
    {"name": "OFAC recent actions", "url": "https://ofac.treasury.gov/recent-actions"},
    {"name": "ECB press releases", "url": "https://www.ecb.europa.eu/press/pr/html/index.en.html"},
    {"name": "BoJ policy decisions", "url": "https://www.boj.or.jp/en/mopo/mpmdeci/index.htm"},
    {"name": "USTR press releases", "url": "https://ustr.gov/about-us/policy-offices/press-office/press-releases"},
]

_STRIP_BLOCKS = re.compile(r"<(script|style|noscript|svg|nav|footer|header)\b.*?</\1>", re.S | re.I)
_BREAKS = re.compile(r"</?(p|div|li|tr|h[1-6]|br|section|article|ul|ol|table|td|th)\b[^>]*>", re.I)
_TAGS = re.compile(r"<[^>]+>")
MAX_ADDED_SHOWN = 4


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def visible_lines(markup: str, ignore: str | None = None) -> list[str]:
    """HTML -> de-duplicated, order-preserving list of visible text lines."""
    text = _STRIP_BLOCKS.sub(" ", markup)
    text = _BREAKS.sub("\n", text)
    text = html.unescape(_TAGS.sub(" ", text))
    skip = re.compile(ignore, re.I) if ignore else None
    seen: set[str] = set()
    out: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if len(line) < 12 or line in seen:
            continue
        if skip and skip.search(line):
            continue
        seen.add(line)
        out.append(line)
    return out


def added_lines(old: list[str], new: list[str]) -> list[str]:
    old_set = set(old)
    return [ln for ln in new if ln not in old_set]


class WebWatch(Connector):
    name = "webwatch"
    category = "web-change"
    license_note = "Public web pages fetched at one request per page per day with a declared UA."
    new_importance = 3

    def fetch(self) -> list[Record]:
        pages = self.cfg.get("pages", DEFAULT_PAGES)
        snap_dir = pathlib.Path(self.cfg.get("snapshot_dir", "data/webwatch"))
        snap_dir.mkdir(parents=True, exist_ok=True)
        records: list[Record] = []
        errors: list[str] = []
        for page in pages:
            name, url = page["name"], page["url"]
            try:
                markup = http.get(url, min_interval=2.0, timeout=45).text
            except Exception as exc:
                errors.append(f"{name}: {type(exc).__name__}")
                continue
            lines = visible_lines(markup, page.get("ignore"))
            if len(lines) < 5:  # JS shell or block page: don't poison the snapshot
                errors.append(f"{name}: no visible text (JS-only or blocked)")
                continue
            snap = snap_dir / f"{slug(name)}.txt"
            old = snap.read_text().splitlines() if snap.exists() else None
            new_lines = added_lines(old, lines) if old is not None else []
            digest = hashlib.sha1("\n".join(lines).encode()).hexdigest()[:12]
            snap.write_text("\n".join(lines))
            records.append(
                Record(
                    uid=f"webwatch:{slug(name)}:{digest}",
                    source=self.name,
                    category=self.category,
                    ts=utcnow(),
                    title=f"{name}: page changed",
                    url=url,
                    entities=[name],
                    metrics={"added": float(len(new_lines))},
                    raw={"added": new_lines[:20]},
                )
            )
        if not records and errors:
            raise RuntimeError("every watched page failed: " + "; ".join(errors))
        if errors:
            print(f"[webwatch] {len(errors)} page(s) skipped: {'; '.join(errors)}", file=sys.stderr)
        return records

    def finding_for_new(self, record: Record) -> Finding:
        added = record.raw.get("added", [])
        n = int(record.metrics.get("added", 0))
        if n == 0:
            # changed only by removal/reorder: real but low-value
            return Finding(record, "content changed (nothing new added)", 1)
        shown = " | ".join(a[:140] for a in added[:MAX_ADDED_SHOWN])
        more = f" (+{n - MAX_ADDED_SHOWN} more)" if n > MAX_ADDED_SHOWN else ""
        return Finding(record, f"+{n} new line{'s' if n != 1 else ''}: {shown}{more}", 3,
                       extra={"added": added})
