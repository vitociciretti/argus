import datetime as dt
import subprocess

from argus import synthesis
from argus.connectors import edgar_filings as ef
from argus.connectors import rss_news as rn
from argus.connectors import webwatch as ww
from argus.core.base import Finding, Record, ScanResult
from argus.relevance import apply


def test_visible_lines_strips_scripts_and_dedupes():
    html = "<html><script>var x=1;</script><div>Federal Open Market Committee statement</div><p>Federal Open Market Committee statement</p><p>short</p></html>"
    assert ww.visible_lines(html) == ["Federal Open Market Committee statement"]


def test_added_lines():
    assert ww.added_lines(["a long old line here"], ["a long old line here", "brand new headline"]) == ["brand new headline"]


def test_webwatch_reason_quotes_added_lines():
    r = Record("w:1", "webwatch", "web-change", dt.datetime.now(dt.timezone.utc), "Fed: page changed",
               metrics={"added": 2.0}, raw={"added": ["Statement on policy", "Minutes released"]})
    f = ww.WebWatch().finding_for_new(r)
    assert f.importance == 3 and "Statement on policy" in f.reason and "+2 new lines" in f.reason


def test_webwatch_removal_only_is_low():
    r = Record("w:2", "webwatch", "web-change", dt.datetime.now(dt.timezone.utc), "x", metrics={"added": 0.0})
    assert ww.WebWatch().finding_for_new(r).importance == 1


RSS = """<rss><channel><item><title>Fed holds rates</title><link>http://a/1</link>
<pubDate>Mon, 30 Nov 2026 14:00:00 GMT</pubDate></item></channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>BoE minutes</title>
<link href="http://b/2"/><updated>2026-11-30T09:00:00Z</updated></entry></feed>"""


def test_parse_rss_and_atom():
    assert rn.parse_feed(RSS)[0]["title"] == "Fed holds rates"
    a = rn.parse_feed(ATOM)[0]
    assert a["link"] == "http://b/2" and a["ts"].tzinfo is not None


def test_topic_spike_fires_only_vs_baseline(tmp_path):
    from argus.core.state import StateStore
    st = StateStore(tmp_path / "s.db")
    c = rn.RssNews()
    mk = lambda n: Record("t", "rss_news", "narrative", dt.datetime.now(dt.timezone.utc), "n",
                          metrics={"headlines": float(n)}, raw={"kind": "topic", "term": "tariffs", "top": ["h1", "h2"]})
    assert c.metric_findings([mk(10)], st, first_run=True) == []   # seeds baseline
    assert c.metric_findings([mk(12)], st, first_run=False) == []  # normal
    out = c.metric_findings([mk(60)], st, first_run=False)
    assert len(out) == 1 and out[0].importance == 4


def test_decode_items_takes_max_importance():
    labels, imp = ef.decode_items("2.02,9.01")
    assert imp == 2
    assert ef.decode_items("2.04,9.01")[1] == 5
    assert ef.decode_items("4.02")[0][0].startswith("4.02")


RF_OLD = "<p>Item 1A. Risk Factors</p>" + "".join(f"<p>{'Old risk number %d: ' % i + 'x' * 90}</p>" for i in range(3)) + "<p>Item 1B. Unresolved</p>"
RF_NEW = RF_OLD.replace("<p>Item 1B", "<p>Brand new geopolitical conflict exposure risk factor " + "y" * 60 + "</p><p>Item 1B")


def test_risk_factor_extract_skips_toc_and_diffs():
    toc = "<p>Item 1A. Risk Factors 12</p><p>Item 1B. Unresolved 30</p>"
    old = ef.extract_risk_factors(toc + RF_OLD)
    assert len(old) == 3
    new = ef.extract_risk_factors(toc + RF_NEW)
    added = ef.new_paragraphs(old, new)
    assert len(added) == 1 and "geopolitical" in added[0]


def test_macro_gate_demotes_small_quake_keeps_big():
    mk = lambda mag: Finding(Record(f"q{mag}", "usgs", "nat-hazards", dt.datetime.now(dt.timezone.utc),
                                    f"M{mag}", metrics={"magnitude": mag}), "q", 4)
    small, big = mk(6.0), mk(8.0)
    apply([ScanResult("usgs", "nat-hazards", [small, big], 2, False)], {})
    assert small.importance == 2 and big.importance == 4


def test_macro_gate_can_be_disabled():
    f = Finding(Record("q", "usgs", "nat-hazards", dt.datetime.now(dt.timezone.utc), "M6", metrics={"magnitude": 6.0}), "q", 4)
    apply([ScanResult("usgs", "nat-hazards", [f], 1, False)], {"relevance": {"macro": {"enabled": False}}})
    assert f.importance == 4


def test_cli_provider_parses_briefing(monkeypatch):
    out = '{"headline":"h","narrative":"n","signals":[],"watch":["FOMC 14:00"],"ignore":"quakes"}'
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    f = Finding(Record("u", "s", "c", dt.datetime.now(dt.timezone.utc), "t"), "r", 3)
    b = synthesis.generate([], [f], [], {"llm": {"enabled": True, "provider": "claude-cli"}})
    assert b is not None and b.watch == ["FOMC 14:00"] and b.ignore == "quakes"


def test_cli_provider_failure_returns_none(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom"))
    monkeypatch.setattr("time.sleep", lambda s: None)
    f = Finding(Record("u", "s", "c", dt.datetime.now(dt.timezone.utc), "t"), "r", 3)
    assert synthesis.generate([], [f], [], {"llm": {"enabled": True, "provider": "claude-cli"}}) is None


def test_official_feed_routine_vs_signal():
    c = rn.RssNews()
    mk = lambda t: Record("u" + t, "rss_news", "narrative", dt.datetime.now(dt.timezone.utc), t, raw={"kind": "official"})
    assert c.finding_for_new(mk("BoE: Bank rate increased to 4%")).importance == 3
    assert c.finding_for_new(mk("BoE: Banknote imagery advisory group minutes")).importance == 1


def test_bom_feed_parses():
    assert rn.parse_feed("﻿<?xml version='1.0'?>" + RSS)[0]["title"] == "Fed holds rates"


def test_saturation_fires_once_then_stays_quiet(tmp_path):
    from argus.core.state import StateStore
    st = StateStore(tmp_path / "s.db")
    c = rn.RssNews()
    mk = lambda n: Record("t", "rss_news", "narrative", dt.datetime.now(dt.timezone.utc), "n",
                          metrics={"headlines": float(n)}, raw={"kind": "topic", "term": "hormuz", "top": ["h"]})
    c.metric_findings([mk(40)], st, first_run=True)
    assert len(c.metric_findings([mk(100)], st, first_run=False)) == 1   # ratio 2.5x AND ceiling
    for _ in range(12):                                                  # stays hot: EMA converges
        out = c.metric_findings([mk(100)], st, first_run=False)
    assert out == []


def test_bytes_with_bom_parse():
    raw = b"\xef\xbb\xbf<?xml version='1.0' encoding='utf-8'?><rss><channel><item><title>T</title><link>l</link></item></channel></rss>"
    assert rn.parse_feed(raw)[0]["title"] == "T"


def test_watchlist_section_is_capped():
    from argus.report import WATCHLIST_CAP, render
    fs = []
    for i in range(WATCHLIST_CAP + 7):
        f = Finding(Record(f"w{i}", "s", "attention", dt.datetime.now(dt.timezone.utc), f"hit {i}"), "r", 2)
        f.watchlist = ["x"]
        fs.append(f)
    text = render([ScanResult("s", "attention", fs, len(fs), False)], [], "2026-11-30")
    assert "+7 more lower-ranked watchlist hits" in text
