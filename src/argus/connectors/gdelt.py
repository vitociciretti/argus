"""GDELT DOC 2.0 headline search on configurable watch terms. Headline flow
is context rather than signal, so findings carry low importance."""
from __future__ import annotations

import time

import datetime as dt
import hashlib

from ..core import http
from ..core.base import Connector, Record, utcnow

DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
DEFAULT_QUERY = '("export controls" OR "new sanctions" OR "tariffs on") sourcelang:english'


def build_query(cfg: dict) -> str:
    """Explicit query wins; else derive one from the shared watchlist
    (countries/commodities/terms — tickers are useless as news queries)."""
    if cfg.get("query"):
        return cfg["query"]
    wl = cfg.get("watchlist", {})
    terms = [t for key in ("countries", "commodities", "terms") for t in wl.get(key, [])]
    if terms:
        joined = " OR ".join(f'"{t}"' if " " in t else t for t in terms)
        return f"({joined}) sourcelang:english"
    return DEFAULT_QUERY


def parse_articles(payload: dict) -> list[Record]:
    records = []
    for a in payload.get("articles", []):
        url = a.get("url", "")
        try:
            ts = dt.datetime.strptime(a.get("seendate", ""), "%Y%m%dT%H%M%SZ").replace(
                tzinfo=dt.timezone.utc
            )
        except ValueError:
            ts = utcnow()
        records.append(
            Record(
                uid="gdelt:" + hashlib.sha1(url.encode()).hexdigest()[:16],
                source="gdelt",
                category="news-events",
                ts=ts,
                title=a.get("title", ""),
                url=url,
                entities=[a.get("domain", "")],
                raw={"source_country": a.get("sourcecountry")},
            )
        )
    return records


class Gdelt(Connector):
    name = "gdelt"
    category = "news-events"
    license_note = "Free API; articles link to original publishers. Cite GDELT."
    new_importance = 1

    def fetch(self) -> list[Record]:
        params = {
            "query": build_query(self.cfg),
            "mode": "artlist",
            "format": "json",
            "maxrecords": str(int(self.cfg.get("max_records", 40))),
            "timespan": self.cfg.get("timespan", "1d"),
            "sort": "datedesc",
        }
        # GDELT's limiter counts every retry as a new violation, so fast retries dig
        # the hole deeper. Wait out the window instead: a few long, spaced attempts.
        waits = self.cfg.get("retry_waits", [60, 150])
        resp = None
        for attempt in range(len(waits) + 1):
            try:
                resp = http.get(DOC_URL, params=params, min_interval=6.0, retries=False)
                break
            except Exception as exc:
                if "429" not in str(exc):
                    raise
                if attempt == len(waits):
                    raise RuntimeError(
                        "GDELT rate limit (429) after patient retries: penalty window still active"
                    ) from exc
                time.sleep(waits[attempt])
        try:
            payload = resp.json()
        except ValueError:
            raise RuntimeError(f"GDELT returned non-JSON (bad query?): {resp.text[:200]}")
        return parse_articles(payload)
