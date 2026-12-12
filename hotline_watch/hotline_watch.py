#!/usr/bin/env python3
"""
hotline_watch.py - watch Saskatchewan Highway Hotline road conditions near home.

Opens the public Highway Hotline road-conditions report in a headless browser
(the same page a person sees), keeps the road segments around the towns you
list, and alerts when one of them turns bad (e.g. "Travel Not Recommended",
closed, poor/zero visibility). Only *changes* are alerted, so running it every
15-30 minutes does not repeat the same warning.

No Home Assistant needed. Alerts go to stdout and, optionally, to your phone
through ntfy (https://ntfy.sh - free app, no account).

Setup (once):
    pip install playwright
    playwright install chromium

Run:
    python3 hotline_watch.py              # check once, alert on changes
    python3 hotline_watch.py --all        # show every matching segment
    python3 hotline_watch.py --loop 20    # keep running, check every 20 min

Schedule it with cron / Task Scheduler instead of --loop if you prefer, e.g.
    */20 * * * * /usr/bin/python3 /path/hotline_watch.py

Be polite: the Hotline is a public service - don't check more than every
~15 minutes (conditions are updated a few times a day).
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- settings ---
# Road segments are kept when their Location (or Area) mentions one of these.
TOWNS = [
    "Saskatoon", "Warman", "Martensville", "Osler", "Hague", "Rosthern",
    "Laird", "Waldheim", "Hepburn", "Duck Lake", "Dalmeny", "Langham",
    "Blaine Lake", "Prince Albert",
]
# Optionally only these highways (empty list = any highway near the towns).
HIGHWAYS = []          # e.g. ["11", "12", "312", "305"]

# What counts as bad. Matched case-insensitively against the condition text.
BAD_CONDITIONS = [
    "travel not recommended", "closed", "impassable",
    "ice", "drifting", "covered",          # remove "covered" if too chatty
]
BAD_VISIBILITY = ["poor", "zero"]

# Phone alerts via ntfy: install the ntfy app, subscribe to a hard-to-guess
# topic name, put it here (or set NTFY_TOPIC in the environment). Empty = off.
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")

REPORT_URL = "https://hotline.gov.sk.ca/roadconditions"
MAP_URL = "https://hotline.gov.sk.ca/map"
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "hotline_state.json"
SCREENSHOT = HERE / "hotline_map.png"
USER_AGENT = "hotline_watch/1.0 (personal road-condition alert)"
# --------------------------------------------------------------------------- #

COLUMNS = {  # report header text -> our key
    "area": "area", "roadway": "road", "location": "location",
    "primary condition": "condition", "secondary conditions": "secondary",
    "visibility": "visibility", "last updated": "updated",
}


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def _text(v):
    """The feed gives some fields as lists (e.g. secondaryConditions)."""
    return ", ".join(str(x) for x in v) if isinstance(v, list) else str(v)


def _rows_from_json(obj):
    """Find road-condition records in any JSON the page loads (its own data feed)."""
    found = []
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            keys = {k.lower() for k in obj[0]}
            if any("condition" in k for k in keys) and any(k in keys for k in ("roadwayname", "roadway", "road")):
                for x in obj:
                    low = {k.lower(): v for k, v in x.items()}
                    found.append({
                        "area": str(low.get("areaname") or low.get("area") or ""),
                        "road": str(low.get("roadwayname") or low.get("roadway") or low.get("road") or ""),
                        "location": str(low.get("locationdescription") or low.get("location") or low.get("description") or ""),
                        "condition": str(low.get("primarycondition") or low.get("primary_condition") or low.get("condition") or ""),
                        "secondary": _text(low.get("secondaryconditions") or low.get("secondary_conditions") or ""),
                        "visibility": str(low.get("visibility") or ""),
                        "updated": str(low.get("lastupdated") or low.get("last_updated") or ""),
                        # kept for drawing our own maps later, when the feed carries them
                        "lat": low.get("latitude") or low.get("lat"),
                        "lon": low.get("longitude") or low.get("lon") or low.get("lng"),
                        "geometry": low.get("encodedpolyline") or low.get("polyline") or low.get("geometry"),
                    })
                return found
        for x in obj:
            found += _rows_from_json(x)
    elif isinstance(obj, dict):
        for v in obj.values():
            if isinstance(v, (list, dict)):
                found += _rows_from_json(v)
    return found


def fetch_conditions(screenshot=True):
    """Open the report like a browser would and return its rows."""
    from playwright.sync_api import sync_playwright

    captured = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=USER_AGENT, viewport={"width": 1400, "height": 1000})

        seen, data_urls = [], []

        def on_response(resp):  # the page's own data request, if it makes one
            if resp.request.resource_type in ("xhr", "fetch"):
                seen.append(f"{resp.status} {resp.headers.get('content-type', '')[:30]} {resp.url[:140]}")
                if "/List/GetData/" in resp.url and "query=" in resp.url:
                    data_urls.append(resp.url)
            if "json" in (resp.headers.get("content-type") or ""):
                try:
                    captured.extend(_rows_from_json(resp.json()))
                except Exception:  # noqa: BLE001
                    pass

        page.on("response", on_response)
        page.goto(REPORT_URL, wait_until="networkidle", timeout=60000)
        try:  # the rows are filled in by script after the page loads
            page.wait_for_function("document.querySelectorAll('table tr').length > 3", timeout=30000)
        except Exception:  # noqa: BLE001
            log("table rows did not appear within 30 s")
        page.wait_for_timeout(2000)
        if not data_urls:
            log("data requests:", seen[:15])

        rows = captured
        # 1.0.3: the report pages its data feed 25 rows at a time. Ask the same feed,
        # from inside the page (same session), for every row in one request.
        if data_urls:
            try:
                full = page.evaluate("""async (u) => {
                    // 1.0.4: the server caps each request at 100 rows; page through all
                    const out = [];
                    for (let start = 0; start < 5000; start += 100) {
                        const url = new URL(u);
                        const q = JSON.parse(url.searchParams.get('query'));
                        q.start = start; q.length = 100;
                        url.searchParams.set('query', JSON.stringify(q));
                        const r = await fetch(url.toString(), {headers: {'Accept': 'application/json'}});
                        const j = await r.json();
                        const rows = j.data || j.Data || [];
                        out.push(...rows);
                        const total = j.recordsFiltered || j.recordsTotal || 0;
                        if (rows.length < 100 || (total && out.length >= total)) break;
                        await new Promise(res => setTimeout(res, 1000));  // be polite
                    }
                    return {data: out, sample: out.find(r => JSON.stringify(r).includes('HWY')) || out[0] || null};
                }""", data_urls[0])
                if full.get("sample"):
                    log("raw sample row:", json.dumps(full["sample"])[:400])
                all_rows = _rows_from_json(full)
                if len(all_rows) > len(rows):
                    rows = all_rows
            except Exception as e:  # noqa: BLE001
                log("full data request failed, using the first page:", e)
        source = "page data feed" if rows else "table"
        if not rows:
            # Fall back to reading the table on the page. Ask a DataTables table to
            # show every row (it pages 10/25 at a time), then read it.
            page.evaluate("""() => { try {
                if (window.jQuery && jQuery.fn.dataTable) {
                    jQuery('table').each(function(){ if (jQuery.fn.dataTable.isDataTable(this))
                        jQuery(this).DataTable().page.len(-1).draw(); });
                } } catch (e) {} }""")
            page.wait_for_timeout(1500)
            rows = read_table(page)
        log(f"read {len(rows)} rows from the {source}; sample: {rows[:1]}")
        if source == "table":
            info = page.evaluate("""() => ({tables: document.querySelectorAll('table').length,
                rows: document.querySelectorAll('table tr').length,
                pager: (document.querySelector('.dataTables_info, .dt-info, [class*=pagination], [class*=pager]') || {}).innerText || '',
                selects: [...document.querySelectorAll('select')].map(s => s.name + ':' + [...s.options].map(o => o.value).join('/')).join(' | ')})""")
            log("page info:", info)

        if screenshot:
            try:
                page.goto(MAP_URL, wait_until="networkidle", timeout=60000)
                page.wait_for_timeout(4000)
                page.screenshot(path=str(SCREENSHOT))
            except Exception as e:  # noqa: BLE001
                log("map screenshot skipped:", e)
        browser.close()
    return rows


def read_table(page):
    tables = page.evaluate("""() => [...document.querySelectorAll('table')].map(t =>
        [...t.querySelectorAll('tr')].map(r => [...r.querySelectorAll('th,td')].map(c => c.innerText.trim())))""")
    out = []
    for t in tables:
        if not t:
            continue
        header = [h.lower() for h in t[0]]
        if "roadway" not in header:
            continue
        idx = {COLUMNS[h]: i for i, h in enumerate(header) if h in COLUMNS}
        for r in t[1:]:
            if len(r) < len(header) or [c.lower() for c in r] == header:
                continue
            out.append({k: r[i] for k, i in idx.items()})
    return out


def near_home(row):
    # match the segment's own location ("Warman to Osler"), not its area: areas such
    # as "Saskatoon" or "Prince Albert" cover hundreds of kilometres of highway
    text = row.get("location", "") or ""
    if not any(re.search(rf"\b{re.escape(t)}\b", text, re.I) for t in TOWNS):
        return False
    if HIGHWAYS:
        num = re.sub(r"\D", "", row.get("road", ""))
        return num in [str(h) for h in HIGHWAYS]
    return True


def is_bad(row):
    cond = f"{row.get('condition', '')} {row.get('secondary', '')}".lower()
    vis = row.get("visibility", "").lower()
    return any(b in cond for b in BAD_CONDITIONS) or any(b in vis for b in BAD_VISIBILITY)


def key(row):
    return f"{row.get('road', '')}|{row.get('location', '')}"


def describe(row):
    vis = f", visibility {row['visibility']}" if row.get("visibility") else ""
    sec = f" ({row['secondary']})" if row.get("secondary") else ""
    return f"{row.get('road', '?')} {row.get('location', '')}: {row.get('condition', '?')}{sec}{vis}"


def notify(title, message):
    log(title + ":\n  " + message.replace("\n", "\n  "))
    if not NTFY_TOPIC:
        return
    req = urllib.request.Request(f"{NTFY_SERVER}/{NTFY_TOPIC}", data=message.encode(),
                                 headers={"Title": title, "Tags": "warning,car", "Click": MAP_URL})
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:  # noqa: BLE001
        log("ntfy failed:", e)


def check(show_all=False, screenshot=True):
    rows = fetch_conditions(screenshot=screenshot)
    if not rows:
        log("No road conditions found - the page layout may have changed. Not alerting.")
        return 2
    near = [r for r in rows if near_home(r)]
    bad = {key(r): r for r in near if is_bad(r)}
    log(f"{len(rows)} segments in the report, {len(near)} near home, {len(bad)} bad")
    if show_all:
        for r in near:
            print("  " + ("!! " if key(r) in bad else "   ") + describe(r))

    try:
        before = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        before = {}
    new = {k: r for k, r in bad.items() if before.get(k) != describe(r)}
    cleared = [before[k] for k in before if k not in bad]
    STATE_FILE.write_text(json.dumps({k: describe(r) for k, r in bad.items()}, indent=1))

    if new:
        notify("Road conditions near home", "\n".join(describe(r) for r in new.values()))
    if cleared:
        notify("Roads improved", "\n".join(f"Now OK: {c.split(':')[0]}" for c in cleared))
    if not new and not cleared:
        log("No changes.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--all", action="store_true", help="list every segment near home")
    ap.add_argument("--loop", type=int, metavar="MIN", help="repeat every MIN minutes (15 or more)")
    ap.add_argument("--no-screenshot", action="store_true", help="skip the map picture")
    a = ap.parse_args()
    if a.loop:
        every = max(a.loop, 15)
        while True:
            try:
                check(a.all, not a.no_screenshot)
            except Exception as e:  # noqa: BLE001
                log("check failed:", e)
            time.sleep(every * 60)
    return check(a.all, not a.no_screenshot)


if __name__ == "__main__":
    sys.exit(main())
