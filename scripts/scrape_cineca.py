#!/usr/bin/env python3
"""
GLADIA · HPC Status — CINECA newsletter scraper.

Mirrors what would run on a GitHub Actions cron. Fetches the WordPress RSS
feed at https://www.hpc.cineca.it/feed/, classifies Leonardo-related items,
extracts dates, pairs incidents with their resolutions, and writes a single
`cineca-events.json` file consumable by the status page.

Run:
  python3 scrape_cineca.py            # → cineca-events.json
  python3 scrape_cineca.py --emit-html  # → also writes status.html with data baked in
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

FEED_URL = "https://www.hpc.cineca.it/feed/"
USER_AGENT = "gladia-hpc-status/0.1 (+https://github.com/alexzilligmm/gladia-dashboard)"
NS = {"content": "http://purl.org/rss/1.0/modules/content/"}

# How far back we try to walk. ~10 items/page; 12 pages ≈ 120 days.
MAX_PAGES = 12
HISTORY_DAYS = 90

# ---- Component vocabulary --------------------------------------------------
# Each component has detection keywords (case-insensitive) and a display label.
COMPUTE = r"\bcompute nodes?\b|\bnode communication\b|\bsubnet manager\b"
COMPONENTS = [
    ("booster",   "Booster compute",   [r"\bbooster\b", COMPUTE]),
    ("dcgp",      "DCGP compute",      [r"\bDCGP\b", COMPUTE]),
    ("login",     "Login nodes",
        [r"\blogin\b", r"\bSSH\b", r"\bauthentication\b", r"\bSSO\b",
         r"\baccess(?:ing)?\s+(?:to\s+)?(?:the\s+|all\s+)?(?:Leonardo|(?:CINECA\s+)?(?:HPC\s+)?clusters?)\b",
         r"\bcluster is (?:now )?accessible\b"]),
    ("datamover", "Datamover",         [r"\bdata[\s-]?movers?\b"]),
    ("storage",   "Storage & filesystem",
        [r"\bstorage\b", r"\bfile ?systems?\b", r"\bGPFS\b", r"\blustre\b",
         r"\$(?:WORK|FAST|SCRATCH|HOME)\b"]),
    ("scheduler", "SLURM scheduler",
        [r"\bslurm\b", r"\bscheduler\b", r"\bjob submission\b", r"\bsubmi(?:t|tting|ssion of) (?:new )?jobs\b"]),
]
ALL_COMPONENTS = [cid for cid, _, _ in COMPONENTS]
COMPONENT_RES = [(cid, re.compile("|".join(pats), re.I)) for cid, _, pats in COMPONENTS]


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout).read()


def parse_pub_date(s):
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(dt.timezone.utc)
    except Exception:
        return None


def fetch_feed_items():
    """Walk paginated WP RSS until we cover HISTORY_DAYS or hit MAX_PAGES."""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=HISTORY_DAYS + 14)
    items = []
    seen_links = set()
    for page in range(1, MAX_PAGES + 1):
        url = FEED_URL if page == 1 else f"{FEED_URL}?paged={page}"
        try:
            data = http_get(url)
        except Exception as e:
            if page == 1:
                raise RuntimeError(f"feed fetch failed: {e}") from e
            sys.stderr.write(f"  ! page {page} fetch failed: {e}\n")
            break
        root = ET.fromstring(data)
        chan = root.find("channel")
        if chan is None:
            break
        page_items = chan.findall("item")
        if not page_items:
            break
        oldest_on_page = None
        for it in page_items:
            link = (it.findtext("link") or "").strip()
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            title = (it.findtext("title") or "").strip()
            pub_s = (it.findtext("pubDate") or "").strip()
            pub = parse_pub_date(pub_s)
            body_el = it.find("content:encoded", NS)
            if body_el is None:
                body_el = it.find("description")
            body_html = (body_el.text or "") if body_el is not None else ""
            body_text = re.sub(r"<[^>]+>", " ", body_html)
            body_text = html.unescape(re.sub(r"\s+", " ", body_text)).strip()
            items.append({
                "title": title,
                "link": link,
                "pub": pub,
                "body": body_text,
            })
            if pub and (oldest_on_page is None or pub < oldest_on_page):
                oldest_on_page = pub
        if oldest_on_page and oldest_on_page < cutoff:
            break
    items.sort(key=lambda x: x["pub"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return items


# ---- Relevance & classification -------------------------------------------

LEONARDO_RE = re.compile(r"\bleonardo\b|\bDCGP\b|\bbooster\b", re.I)
ALL_CLUSTERS_RE = re.compile(r"\ball\s+(?:hpc\s+)?clusters\b", re.I)
OTHER_CLUSTER_RE = re.compile(
    r"\b(?:pitagora|g100|galileo\s*100|efgw|ada|gaia|gitlab|userdb|unicore)\b", re.I)

RESOLVED_RE = re.compile(
    r"\b(?:solved|resolved|completed|restored|fixed|reopen(?:ed|ing)|operational again"
    r"|back (?:in|to) (?:full )?production|production resumed)\b", re.I)
UPDATE_RE = re.compile(r"\b(?:extended|still|ongoing|continuing)\b", re.I)
UPDATE_WORD_RE = re.compile(r"\bupdate\b", re.I)
UPDATE_NOUN_RE = re.compile(
    r"\b(?:issues?|maintenance|outage|incident|problems?|trouble|status|production|restoration)\b", re.I)
INCIDENT_RE = re.compile(
    r"\b(?:issues?|problems?|unavailab(?:le|ility)|not available|outage|down|blocked|prevented"
    r"|stopped|interruption|disruptions?|suspen(?:ded|sion)|out of production|failures?)\b", re.I)
MAJOR_RE = re.compile(
    r"\b(?:suspen(?:ded|sion)|out of production|all (?:hpc )?clusters|whole cluster"
    r"|security vulnerability|power|electrical|network|major)\b", re.I)
SCHEDULED_RE = re.compile(r"\bscheduled maintenance\b|\bmaintenance\b.*\b(?:on|from)\b", re.I)
CLUSTER_WIDE_RE = re.compile(
    r"\ball (?:hpc )?clusters\b|\bwhole cluster\b|\bout of production\b|\bsuspension of access\b"
    r"|\bproduction (?:activities )?(?:have been |has been )?(?:temporarily )?suspended\b", re.I)
# An incident notice that names no component and none of these is a notice, not an outage
# (e.g. a budget-display bug in the accounting procedure).
IMPACT_RE = re.compile(
    r"\bjobs?\b|\baccess\b|\bunavailab|\bnot (?:be )?available\b|\bfail|\bsubmi|\bdown\b|\boffline\b"
    r"|\bcrash|\bprevent", re.I)


def is_relevant(item):
    t = item["title"]
    if LEONARDO_RE.search(t) or ALL_CLUSTERS_RE.search(t):
        return True
    if OTHER_CLUSTER_RE.search(t):
        return False
    return bool(LEONARDO_RE.search(item["body"]))


def classify(item):
    """Return (kind, severity).

    kind ∈ {'scheduled', 'reminder', 'incident', 'resolved', 'info', 'update'}
    severity ∈ {'maintenance','partial','major','info'}
    """
    t = item["title"]
    if t.lower().startswith("reminder"):
        return ("reminder", "maintenance")
    if SCHEDULED_RE.search(t) and not RESOLVED_RE.search(t):
        return ("scheduled", "maintenance")
    if RESOLVED_RE.search(t):
        return ("resolved", "info")
    if UPDATE_RE.search(t) or (UPDATE_WORD_RE.search(t) and UPDATE_NOUN_RE.search(t)):
        return ("update", "info")
    if INCIDENT_RE.search(t):
        return ("incident", "major" if MAJOR_RE.search(t) else "partial")
    return ("info", "info")


# ---- Components ------------------------------------------------------------

# Clauses saying a component keeps working ("datamovers will remain available").
UNAFFECTED_RE = re.compile(
    r"\b(?:remain|stay)s?\s+(?:fully\s+)?(?:available|accessible|operational|online|up|reachable|in production)\b"
    r"|\b(?:will|to)\s+be\s+maintained\b"
    r"|\bcontinues?\s+to\s+(?:operate|function|work|run)\b"
    r"|\bnot\s+(?:expected\s+to\s+be\s+|be\s+)?(?:affected|impacted)\b"
    r"|\bunaffected\b|\bstill\s+be\s+up\b", re.I)
CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?;:])\s+|\s+(?:while|whereas)\s+|,?\s+but\s+", re.I)


def comps_in(text):
    return {cid for cid, rx in COMPONENT_RES if rx.search(text)}


def _complete_sentences(body):
    """The feed only carries excerpts; a sentence cut at "…" may have lost its "will remain available"."""
    body = re.sub(r"\s*Source\s*$", "", body)
    if body.endswith("…"):
        cut = max(body.rfind(". "), body.rfind("! "), body.rfind("? "))
        body = body[:cut + 1] if cut >= 0 else ""
    return body


def detect_components(item, kind):
    """Components the item says are affected, or None for an incident with no real impact."""
    affected, unaffected = set(), set()
    for clause in CLAUSE_SPLIT_RE.split(f"{item['title']}. {_complete_sentences(item['body'])}"):
        found = comps_in(clause)
        (unaffected if UNAFFECTED_RE.search(clause) else affected).update(found)
    if affected:
        return sorted(affected)

    text = f"{item['title']} {item['body']}"
    if CLUSTER_WIDE_RE.search(text):
        base = {"booster", "dcgp", "login", "scheduler"}
    elif kind in ("scheduled", "reminder"):
        base = {"booster", "dcgp"}
    elif kind == "incident":
        if not IMPACT_RE.search(text):
            return None
        base = {"scheduler"}
    else:
        base = set(ALL_COMPONENTS)  # vague resolved/update notices: pair broadly
    return sorted(base - unaffected) or sorted(base)


# ---- Date extraction -------------------------------------------------------

DAY = dt.timedelta(days=1)
MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]
MONTHS = {m.lower(): i for i, m in enumerate(MONTH_NAMES, 1)}
_M = "(?:" + "|".join(MONTH_NAMES) + ")"
_WD = r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?"
_ORD = r"(?:st|nd|rd|th)?(?!\d)"   # (?!\d) stops "September 2026" reading as Sept 20
_SEP = r"\s*(?:to|until|through|[–—-])\s*"
DATE_RES = [
    # "April 20th to Friday, April 24th", "April 20–24", "November 23rd-24th"
    re.compile(rf"\b(?P<m1>{_M})\s+(?P<d1>\d{{1,2}}){_ORD}{_SEP}{_WD}(?:(?P<m2>{_M})\s+)?(?P<d2>\d{{1,2}}){_ORD}", re.I),
    # "23rd-24th November", "30 November to 2 December"
    re.compile(rf"\b(?P<d1>\d{{1,2}}){_ORD}(?:\s+(?P<m1>{_M}))?{_SEP}{_WD}(?P<d2>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<m2>{_M})", re.I),
    # "May 26th", "Monday March 2"
    re.compile(rf"\b(?P<m1>{_M})\s+(?P<d1>\d{{1,2}}){_ORD}", re.I),
    # "30th September", "25 of February"
    re.compile(rf"\b(?P<d1>\d{{1,2}}){_ORD}\s+(?:of\s+)?(?P<m1>{_M})", re.I),
]
# Recent posts open with their own publication date ("30 September 2026 Dear Users, ...").
DATELINE_RE = re.compile(rf"^\s*\d{{1,2}}\s+{_M}\s+\d{{4}}\s+", re.I)


def _mkdate(y, m, d):
    try:
        return dt.datetime(y, m, d, tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def _closest_date(month, day, pub):
    """Year-less date → the occurrence nearest the post (handles Dec→Jan announcements)."""
    cands = [c for c in (_mkdate(pub.year + k, month, day) for k in (-1, 0, 1)) if c]
    return min(cands, key=lambda c: abs(c - pub)) if cands else None


def find_dates(text, pub):
    """All date mentions in reading order as (pos, endpos, start, end); ranges beat single dates."""
    matches = sorted((m for rx in DATE_RES for m in rx.finditer(text)),
                     key=lambda m: (m.start(), -(m.end() - m.start())))
    out, last_end = [], -1
    for m in matches:
        if m.start() < last_end:
            continue
        g = m.groupdict()
        m1 = (g.get("m1") or g.get("m2")).lower()
        m2 = (g.get("m2") or g.get("m1")).lower()
        d1 = int(g["d1"])
        d2 = int(g["d2"]) if g.get("d2") else d1
        start = _closest_date(MONTHS[m1], d1, pub)
        end = start and _mkdate(start.year, MONTHS[m2], d2)
        if start and end and end < start:
            end = _mkdate(start.year + 1, MONTHS[m2], d2)
        if not (start and end):
            continue
        out.append((m.start(), m.end(), start, end))
        last_end = m.end()
    return out


def is_midnight(d):
    return d.hour == d.minute == d.second == d.microsecond == 0


def eff_end(ev):
    """Date-only ends (00:00 UTC) cover the whole day."""
    return ev["end"] + DAY if is_midnight(ev["end"]) else ev["end"]


def item_events(item):
    """One feed item → zero or more raw events (multi-range maintenance titles split per range)."""
    kind, sev = classify(item)
    if kind == "info":
        return []
    comps = detect_components(item, kind)
    if comps is None:
        return []
    title, pub = item["title"], item["pub"]
    pub_day = pub.replace(hour=0, minute=0, second=0, microsecond=0)
    base = {"title": title, "link": item["link"], "pub": pub, "kind": kind, "severity": sev,
            "body": item["body"][:600], "title_components": sorted(comps_in(title))}

    # Only planned notices take dates from the body; incident bodies often mention unrelated dates.
    title_dates = find_dates(title, pub)
    dates = title_dates
    if not dates and kind in ("scheduled", "reminder"):
        dates = find_dates(DATELINE_RE.sub("", item["body"]), pub)

    if kind in ("scheduled", "reminder") and len(title_dates) > 1:
        events, cut = [], 0
        for _pos, endpos, s, e in title_dates:
            seg_comps = sorted(comps_in(title[cut:endpos])) or comps
            cut = endpos
            events.append({**base, "components": seg_comps, "start": s, "end": e})
        return events

    if dates:
        start, end = dates[0][2], dates[0][3]
    elif re.search(r"\btomorrow\b", title, re.I):
        start = end = pub_day + DAY
    else:
        start = end = pub_day

    ev = {**base, "components": comps}
    if kind in ("update", "resolved"):
        # Shown at their publication time; a future date in an update ("extended to April 27th")
        # is how long the parent lasts.
        ev.update(start=pub, end=pub, until=start if start.date() > pub.date() else None)
    elif kind == "incident" and start.date() > pub.date():
        ev.update(kind="scheduled", severity="maintenance", start=start, end=end)  # announced in advance
    elif kind == "incident":
        ev.update(start=start if start.date() < pub.date() else pub, end=pub)
    else:
        ev.update(start=start, end=end)
    return [ev]


# ---- Pairing: open intervals on components --------------------------------

INCIDENT_WINDOW = 7 * DAY        # an update/resolution this long after the last news is unrelated
PLANNED_GRACE = 3 * DAY          # ...or this long after a planned maintenance should have ended
CONTINUATION_WINDOW = 3 * DAY    # "still ongoing" / "Booster back" shortly after a resolution


def _attachable(prev, ev):
    if prev["kind"] == "incident":
        return ev["pub"] - prev["last"] <= INCIDENT_WINDOW
    if ev["kind"] == "resolved" and ev["pub"] < prev["start"]:
        return False  # can't resolve a maintenance that hasn't started
    return ev["pub"] <= eff_end(prev) + PLANNED_GRACE


def _attach(prev, ev):
    prev["last"] = ev["pub"]
    if ev["kind"] == "resolved":
        prev.update(end=ev["pub"], resolved_at=ev["pub"], resolved_link=ev["link"])
        return
    for cand in (ev["pub"], ev.get("until")):
        if cand and (cand + DAY if is_midnight(cand) else cand) > eff_end(prev):
            prev["end"] = cand


def _continuation(prev, ev):
    """Reopen only the components this notice is about, from where `prev` was declared resolved."""
    comps = set(ev["title_components"] or ev["components"]) & set(prev["components"])
    if not comps:
        return None
    cont = {"title": ev["title"], "link": ev["link"], "pub": ev["pub"], "kind": "incident",
            "severity": prev["severity"] if prev["severity"] in ("partial", "major") else "partial",
            "components": sorted(comps), "start": prev["resolved_at"], "end": ev["pub"],
            "last": ev["pub"], "body": ev["body"], "title_components": ev["title_components"],
            "continues": True}
    if ev["kind"] == "resolved":
        cont.update(resolved_at=ev["pub"], resolved_link=ev["link"])
    return cont


def build_events(items, now=None):
    """Turn feed items into events with start/end on components."""
    now = now or dt.datetime.now(dt.timezone.utc)
    shown = []      # everything listed on the page
    timeline = []   # outage intervals that later notices can extend or close

    for item in sorted((it for it in items if it["pub"]), key=lambda it: it["pub"]):
        if not is_relevant(item):
            continue
        for ev in item_events(item):
            shown.append(ev)
            if ev["kind"] == "reminder":
                twin = next((p for p in reversed(timeline)
                             if p["kind"] == "scheduled" and not p.get("resolved_at")
                             and p["start"].date() == ev["start"].date()), None)
                if twin:
                    twin["components"] = sorted(set(twin["components"]) | set(ev["components"]))
                    twin["last"] = ev["pub"]
                    ev["severity"] = "info"  # listed as news, but the twin carries the interval
                    continue
            if ev["kind"] in ("scheduled", "reminder", "incident"):
                ev["last"] = ev["pub"]
                timeline.append(ev)
                continue

            # update / resolved: per component, act on the latest event touching it.
            touched, handled = False, set()
            for c in ev["components"]:
                prev = max((p for p in timeline if c in p["components"]),
                           key=lambda p: p["last"], default=None)
                if prev is None or id(prev) in handled:
                    continue
                handled.add(id(prev))
                if not prev.get("resolved_at"):
                    if _attachable(prev, ev):
                        _attach(prev, ev)
                        touched = True
                elif ev["pub"] - prev["resolved_at"] <= CONTINUATION_WINDOW:
                    cont = _continuation(prev, ev)
                    if cont:
                        timeline.append(cont)
                        shown.append(cont)
                        handled.add(id(cont))
                        touched = True
            if ev["kind"] == "update" and not touched and INCIDENT_RE.search(ev["title"]):
                # First we hear of it is an "ongoing issues" update: it is the incident.
                ev.update(kind="incident", severity="major" if MAJOR_RE.search(ev["title"]) else "partial",
                          last=ev["pub"])
                timeline.append(ev)

    # Incidents never declared resolved: assume they ended a day after the last news.
    for ev in timeline:
        if ev["kind"] == "incident" and not ev.get("resolved_at"):
            natural = ev["last"] + DAY
            if natural > eff_end(ev):
                ev["end"] = natural

    cutoff = now - HISTORY_DAYS * DAY
    return [ev for ev in shown
            if (ev["pub"] if ev["kind"] in ("update", "resolved") else eff_end(ev)) >= cutoff]


# ---- Build daily status matrix --------------------------------------------

SEV_RANK = {"operational": 0, "maintenance": 1, "partial": 2, "major": 3}
SEV_LABEL = {v: k for k, v in SEV_RANK.items()}


def build_daily(events, now=None):
    """Per (component, day) → worst severity overlapping that day."""
    today = (now or dt.datetime.now(dt.timezone.utc)).replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - dt.timedelta(days=i) for i in range(HISTORY_DAYS - 1, -1, -1)]
    matrix = {cid: {d.date().isoformat(): "operational" for d in days} for cid, _, _ in COMPONENTS}

    for ev in events:
        # Only past/active intervals (not future scheduled); skip info-severity events
        if ev["severity"] not in SEV_RANK or ev["severity"] == "operational":
            continue
        if not ev["start"] or not ev["end"]:
            continue
        if ev["start"] > today + dt.timedelta(days=1):
            continue  # future-only scheduled, doesn't paint the timeline yet

        s = ev["start"].replace(hour=0, minute=0, second=0, microsecond=0)
        e = ev["end"].replace(hour=0, minute=0, second=0, microsecond=0)
        if e < s:
            e = s

        cur = s
        while cur <= e:
            if today - dt.timedelta(days=HISTORY_DAYS - 1) <= cur <= today:
                key = cur.date().isoformat()
                for c in ev["components"]:
                    if c in matrix:
                        existing = matrix[c].get(key, "operational")
                        if SEV_RANK[ev["severity"]] > SEV_RANK[existing]:
                            matrix[c][key] = ev["severity"]
            cur += dt.timedelta(days=1)

    # Compute per-component uptime % (operational + maintenance count as "up" for users
    # who only need GPUs to compute; but we report a strict "operational %" too)
    uptime = {}
    for cid in matrix:
        days_list = list(matrix[cid].values())
        op_days = sum(1 for s in days_list if s == "operational")
        soft_up = sum(1 for s in days_list if s in ("operational", "maintenance"))
        uptime[cid] = {
            "strict_pct": round(100.0 * op_days / len(days_list), 2),
            "soft_pct":   round(100.0 * soft_up / len(days_list), 2),
        }

    return {"days": [d.date().isoformat() for d in days], "matrix": matrix, "uptime": uptime}


# ---- Serialization ---------------------------------------------------------

def iso(d):
    return d.isoformat() if isinstance(d, dt.datetime) else d


def serialize(events, daily):
    def ev(e):
        return {
            "title": e["title"],
            "link": e["link"],
            "kind": e["kind"],
            "severity": e["severity"],
            "components": e["components"],
            "pub": iso(e["pub"]) if e["pub"] else None,
            "start": iso(e["start"]) if e["start"] else None,
            "end": iso(e["end"]) if e["end"] else None,
            "resolved_link": e.get("resolved_link"),
            "resolved_at": iso(e["resolved_at"]) if e.get("resolved_at") else None,
            "body": e.get("body", ""),
            **({"continues": True} if e.get("continues") else {}),
        }
    return {
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source": FEED_URL,
        "history_days": HISTORY_DAYS,
        "components": [{"id": cid, "label": label} for cid, label, _ in COMPONENTS],
        "events": [ev(e) for e in sorted(events, key=lambda x: x["pub"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc), reverse=True)],
        "daily": daily,
    }


# ---- Main ------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--emit-html", action="store_true", help="also write status.html with data baked in")
    ap.add_argument("--out", default="data/cineca-events.json")
    ap.add_argument("--dump-items", metavar="PATH", help="also write the raw fetched feed items as JSON")
    ap.add_argument("--from-items", metavar="PATH", help="parse items from a --dump-items file instead of fetching")
    args = ap.parse_args()

    if args.from_items:
        with open(args.from_items) as f:
            items = [{**it, "pub": dt.datetime.fromisoformat(it["pub"]) if it["pub"] else None}
                     for it in json.load(f)]
    else:
        sys.stderr.write(f"Fetching {FEED_URL} (up to {MAX_PAGES} pages)…\n")
        try:
            items = fetch_feed_items()
        except RuntimeError as e:
            sys.exit(f"  ! {e}; leaving {args.out} untouched")
    if args.dump_items:
        with open(args.dump_items, "w") as f:
            json.dump(items, f, indent=1, default=iso)
    if not items:
        sys.exit(f"  ! feed returned no items; leaving {args.out} untouched")
    sys.stderr.write(f"  fetched {len(items)} items\n")

    events = build_events(items)
    sys.stderr.write(f"  kept {len(events)} Leonardo events in last {HISTORY_DAYS}d\n")

    daily = build_daily(events)
    out = serialize(events, daily)

    with open(args.out, "w") as f:
        json.dump(out, f, indent=2, default=str)
    sys.stderr.write(f"  wrote {args.out}\n")

    if args.emit_html:
        html_template = open(os.path.join(os.path.dirname(__file__), "status.template.html")).read()
        baked = html_template.replace(
            "__CINECA_DATA__",
            json.dumps(out, default=str)
        )
        with open("status.html", "w") as f:
            f.write(baked)
        sys.stderr.write("  wrote status.html\n")


if __name__ == "__main__":
    main()
