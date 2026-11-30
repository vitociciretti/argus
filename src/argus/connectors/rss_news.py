"""News and narrative, two ways, no API keys:

1. **Official feeds** — central banks and regulators publish RSS. Every new item
   is a Record (first-hand, so importance 3).
2. **Topic intensity** — for each watchlist theme (countries, commodities, terms)
   count headlines in the last 24h via Google News RSS search and compare with the
   theme's own stored baseline. Individual headlines are noise; a theme running at
   3x its normal volume is a narrative forming. The finding carries the top
   headlines so the LLM layer (and you) can see what the spike is about.

Stdlib XML only (RSS 2.0 and Atom). A feed that fails is skipped and logged; only
total failure raises.
"""
from __future__ import annotations

import datetime as dt
import email.utils
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET

from ..core import http
from ..core.base import Connector, Finding, Record, StateStore, utcnow

DEFAULT_FEEDS = [
    {"name": "Fed", "url": "https://www.federalreserve.gov/feeds/press_all.xml"},
    {"name": "ECB", "url": "https://www.ecb.europa.eu/rss/press.html"},
    {"name": "BoE", "url": "https://www.bankofengland.co.uk/rss/news"},
    {"name": "BIS", "url": "https://www.bis.org/doclist/bis_fsi_publs.rss"},
    {"name": "BIS speeches", "url": "https://www.bis.org/doclist/cbspeeches.rss"},
    {"name": "SEC press", "url": "https://www.sec.gov/news/pressreleases.rss"},
]
GNEWS = "https://news.google.com/rss/search?q={q}+when:1d&hl=en-US&gl=US&ceid=US:en"
# Official feeds are mostly housekeeping (banknote designs, committee minutes). Items
# that touch policy paths, funding or sanctions are signal; the rest is background.
SIGNAL = re.compile(
    r"\b(rate|rates|monetary|policy|decision|fomc|mpc|inflation|financial stability|stress|"
    r"sanction|tariff|emergency|swap line|balance sheet|reserve|liquidity|crisis|default|"
    r"qe|qt|asset purchase|dollar|yen|euro|bank rate|funding|repo|treasury|capital requirement|"
    r"basel|enforcement|charges|halt|suspend)\b", re.I)
MIN_ABS_SPIKE = 15
GNEWS_CAP = 100          # Google News RSS returns at most 100 items: a saturated theme can't ratio-spike      # headlines/day below which a "spike" is just a quiet theme waking up
SPIKE_RATIO = 2.5


def _text(el: ET.Element | None) -> str:
    return (el.text or "").strip() if el is not None else ""


def _ts(value: str) -> dt.datetime:
    try:
        d = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return utcnow()
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def parse_feed(xml_text: str) -> list[dict]:
    """RSS 2.0 <item> or Atom <entry> -> [{title, link, ts}]."""
    if isinstance(xml_text, str):
        xml_text = xml_text.lstrip("\ufeff").lstrip()  # Fed's feed ships a BOM
    root = ET.fromstring(xml_text.encode() if isinstance(xml_text, str) else xml_text)
    out = []
    for item in root.iter():
        tag = item.tag.rsplit("}", 1)[-1]
        if tag == "item":
            link = _text(item.find("link"))
            out.append({"title": _text(item.find("title")), "link": link,
                        "ts": _ts(_text(item.find("pubDate")) or _text(item.find("{*}date")))})
        elif tag == "entry":
            link_el = item.find("{*}link")
            link = link_el.get("href", "") if link_el is not None else ""
            out.append({"title": _text(item.find("{*}title")), "link": link,
                        "ts": _ts(_text(item.find("{*}updated")) or _text(item.find("{*}published")))})
    return [o for o in out if o["title"]]


def watch_terms(cfg: dict) -> list[str]:
    wl = cfg.get("watchlist", {})
    return [t for key in ("countries", "commodities", "terms") for t in wl.get(key, [])]


class RssNews(Connector):
    name = "rss_news"
    category = "narrative"
    license_note = "Official publisher RSS and Google News RSS search; headlines + links only, no article text stored."
    new_importance = 3

    def fetch(self) -> list[Record]:
        records: list[Record] = []
        errors: list[str] = []
        for feed in self.cfg.get("feeds", DEFAULT_FEEDS):
            try:
                items = parse_feed(http.get(feed["url"], min_interval=1.5, timeout=30).content)
            except Exception as exc:
                errors.append(f"{feed['name']}: {type(exc).__name__}")
                continue
            for it in items[:25]:
                records.append(Record(
                    uid=f"rss:{feed['name']}:{it['link'] or it['title']}",
                    source=self.name, category=self.category, ts=it["ts"],
                    title=f"{feed['name']}: {it['title']}", url=it["link"],
                    entities=[feed["name"]], raw={"kind": "official"},
                ))

        today = utcnow().date().isoformat()
        for term in watch_terms(self.cfg) if self.cfg.get("topics", True) else []:
            try:
                items = parse_feed(http.get(GNEWS.format(q=urllib.parse.quote_plus(f'"{term}"')),
                                            min_interval=2.0, timeout=30).content)
            except Exception as exc:
                errors.append(f"topic {term}: {type(exc).__name__}")
                continue
            heads = [i["title"] for i in items[:5]]
            records.append(Record(
                uid=f"rss-topic:{term}:{today}",
                source=self.name, category=self.category, ts=utcnow(),
                title=f"Narrative: “{term}” — {len(items)} headlines/24h",
                url=GNEWS.format(q=urllib.parse.quote_plus(f'"{term}"')),
                entities=[term], metrics={"headlines": float(len(items))},
                raw={"kind": "topic", "term": term, "top": heads},
            ))

        if not records and errors:
            raise RuntimeError("all feeds failed: " + "; ".join(errors))
        if errors:
            print(f"[rss_news] {len(errors)} feed(s) skipped: {'; '.join(errors)}", file=sys.stderr)
        return records

    def finding_for_new(self, record: Record) -> Finding:
        # topic records are new every day by construction; they report via metric_findings
        if record.raw.get("kind") == "topic":
            return Finding(record, "", 1)
        if SIGNAL.search(record.title):
            return Finding(record, "new official release", self.new_importance)
        return Finding(record, "new official release (routine)", 1)

    def scan(self, state: StateStore):
        res = super().scan(state)
        # topic records are daily-unique uids; drop their placeholder "new" findings
        res.findings = [f for f in res.findings if f.record.raw.get("kind") != "topic"
                        or f.reason]
        return res

    def metric_findings(self, records, state, first_run) -> list[Finding]:
        findings: list[Finding] = []
        for r in records:
            if r.raw.get("kind") != "topic":
                continue
            n = r.metrics["headlines"]
            key = f"rss-topic:{r.raw['term']}"
            base = state.get_metric(key, "headlines_ema")
            ema = n if base is None else 0.8 * base + 0.2 * n
            state.set_metric(key, "headlines_ema", ema)
            if base is None or first_run:
                continue
            top = " | ".join(h[:90] for h in r.raw["top"][:3])
            saturating = n >= GNEWS_CAP and base < 0.8 * GNEWS_CAP  # newly hot, hit the API ceiling
            if saturating or (n >= MIN_ABS_SPIKE and n >= SPIKE_RATIO * max(base, 1.0)):
                findings.append(Finding(
                    r, f"{n:.0f}{'+' if n >= GNEWS_CAP else ''} headlines vs ~{base:.0f} normal "
                       f"({n / max(base, 1):.1f}x): {top}",
                    importance=4 if n >= 2 * MIN_ABS_SPIKE else 3,
                    extra={"top": r.raw["top"]},
                ))
        return findings
