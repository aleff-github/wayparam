"""Drive the real wayparam GUI in Chrome against the offline fixture server.

usage: gui_check.py RUN_DIR
RUN_DIR holds url.txt, server.log and archive-requests.jsonl from serve_offline.py.
Evidence (screenshots, downloads, steps.json) is written to RUN_DIR/evidence/.
Set CHROME to a browser executable, or leave it unset to use Playwright's Chromium.
"""

import atexit
import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

RUN = Path(sys.argv[1]).resolve()
EV = RUN / "evidence"
EV.mkdir(exist_ok=True)
OUT = RUN / "out"
URL = (RUN / "url.txt").read_text().strip()
REQ_LOG = RUN / "archive-requests.jsonl"
SERVER_LOG = RUN / "server.log"

steps: list[dict] = []
console: list[dict] = []


atexit.register(
    lambda: (EV / "steps.json").write_text(
        json.dumps({"steps": steps, "console": console}, indent=2)
    )
)


def step(name, ok, observed, shot=None):
    steps.append({"scenario": name, "pass": bool(ok), "observed": observed, "screenshot": shot})
    print(("PASS " if ok else "FAIL ") + name + " :: " + json.dumps(observed)[:400], flush=True)


def shot(page, name, full=False):
    path = EV / f"{len(list(EV.glob('*.png'))):02d}-{name}.png"
    page.screenshot(path=str(path), full_page=full)
    return path.name


def requests_since(t0):
    if not REQ_LOG.exists():
        return []
    return [e for e in map(json.loads, REQ_LOG.read_text().splitlines()) if e["t"] >= t0]


def ui_state(page):
    return page.evaluate(
        """() => ({
        start_disabled: document.getElementById('go').disabled,
        stop_disabled: document.getElementById('stop').disabled,
        copy_disabled: document.getElementById('copy').disabled,
        save_disabled: document.getElementById('save').disabled,
        dot: document.getElementById('dot').className,
        count: document.getElementById('count').textContent,
        results: [...document.querySelectorAll('#results > div:not(.msg)')].map(d => d.textContent),
        messages: [...document.querySelectorAll('#results > div.msg')].map(d => [d.className, d.textContent]),
    })"""
    )


def fill_form(
    page,
    *,
    domains="",
    fmt="txt",
    outdir="",
    analysis="",
    baseline="",
    comparison="",
    source="wayback",
):
    page.reload()
    page.select_option("#source", source)
    page.fill("#domains", domains)
    page.select_option("#analysis", analysis)
    if baseline or comparison:
        page.fill("#change_baseline", baseline)
        page.fill("#change_comparison", comparison)
    if not page.is_disabled("#format"):
        page.select_option("#format", fmt)
    page.fill("#outdir", str(outdir) if outdir else "")


def wait_finished(page, timeout=90_000):
    page.wait_for_function(
        "() => !document.getElementById('go').disabled && document.querySelectorAll('#results > div').length > 0",
        timeout=timeout,
    )


def download(page, name):
    with page.expect_download() as info:
        page.click("#save")
    d = info.value
    target = EV / f"download-{name}-{d.suggested_filename}"
    d.save_as(str(target))
    return d.suggested_filename, target.read_text().splitlines()


def file_lines(paths):
    lines = []
    for p in paths:
        lines += [ln for ln in p.read_text().splitlines() if ln]
    return lines


def attach_console(page, tag):
    page.on("console", lambda m: console.append({"page": tag, "type": m.type, "text": m.text}))
    page.on(
        "pageerror", lambda e: console.append({"page": tag, "type": "pageerror", "text": str(e)})
    )


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.environ.get("CHROME") or None, headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
    ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=URL.split("/?")[0])
    page = ctx.new_page()
    attach_console(page, "main")

    # 1. open + visual ------------------------------------------------------
    resp = page.goto(URL)
    st = ui_state(page)
    disabled = page.evaluate(
        """() => Object.fromEntries(['cc_index','cc_page_size','cc_rps','timeline_granularity',
        'change_baseline','change_comparison','provenance','format'].map(i => [i, document.getElementById(i).disabled]))"""
    )
    s = shot(page, "initial", full=True)
    step(
        "1 open page",
        resp.status == 200
        and st["count"] == "idle"
        and st["stop_disabled"]
        and not st["start_disabled"]
        and not st["messages"],
        {"status": resp.status, "title": page.title(), "state": st, "disabled_controls": disabled},
        s,
    )
    page.select_option("#source", "wayback,commoncrawl")
    after = page.evaluate(
        "() => ({cc: document.getElementById('cc_index').disabled, "
        "history: document.querySelector('#analysis option[value=history]').disabled, "
        "summary: document.querySelector('#analysis option[value=source_summary]').disabled})"
    )
    s = shot(page, "source-both")
    step(
        "1b source switch toggles dependent controls",
        after == {"cc": False, "history": True, "summary": False},
        after,
        s,
    )
    page.select_option("#source", "wayback")
    page.select_option("#analysis", "report")
    rep = page.evaluate(
        "() => ({fmt: document.getElementById('format').value, fmt_disabled: document.getElementById('format').disabled, "
        "periods: !document.getElementById('change_baseline').disabled, gran: !document.getElementById('timeline_granularity').disabled})"
    )
    s = shot(page, "report-mode-controls", full=True)
    step(
        "1c report view forces JSONL and enables periods/granularity",
        rep == {"fmt": "jsonl", "fmt_disabled": True, "periods": True, "gran": True},
        rep,
        s,
    )

    # 2. TXT search, two domains, files ------------------------------------
    out_txt = OUT / "txt"
    fill_form(page, domains="example.com\nexample.org", fmt="txt", outdir=out_txt)
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "txt-done")
    files = sorted(out_txt.glob("*.txt"))
    flines = file_lines(files)
    dl_name, dl_lines = download(page, "txt")
    page.click("#copy")
    clip = page.evaluate("() => navigator.clipboard.readText()").splitlines()
    ok = (
        st["messages"][-1][1] == "Done."
        and sorted(st["results"]) == sorted(flines)
        and dl_lines == st["results"]
        and clip == st["results"]
        and [f.name for f in files] == ["example.com.txt", "example.org.txt"]
        and st["count"] == f"{len(st['results'])} results"
    )
    step(
        "2 TXT search two domains: display == saved files == download == clipboard",
        ok,
        {
            "results": st["results"],
            "messages": st["messages"],
            "count": st["count"],
            "files": [f.name for f in files],
            "file_lines": flines,
            "download": dl_name,
        },
        s,
    )

    # 3. JSONL search ---------------------------------------------------------
    out_jsonl = OUT / "jsonl"
    fill_form(page, domains="example.com\nexample.org", fmt="jsonl", outdir=out_jsonl)
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "jsonl-done")
    files = sorted(out_jsonl.glob("*.jsonl"))
    recs = [json.loads(x) for x in file_lines(files)]
    dl_name, dl_lines = download(page, "jsonl")
    dl_is_json = all(x.startswith("{") for x in dl_lines)
    ok = (
        st["messages"][-1][1] == "Done."
        and sorted(st["results"]) == sorted(r["url"] for r in recs)
        and {r["domain"] for r in recs} == {"example.com", "example.org"}
    )
    step(
        "3 JSONL search: displayed URLs == url field of saved JSONL records",
        ok,
        {
            "results": st["results"],
            "files": [f.name for f in files],
            "records": recs,
            "download_name": dl_name,
            "download_lines_are_json": dl_is_json,
            "download": dl_lines,
        },
        s,
    )

    # 4. historical analysis (history view, JSONL) on two domains ------------
    out_hist = OUT / "history"
    fill_form(
        page, domains="example.com\nexample.org", fmt="jsonl", outdir=out_hist, analysis="history"
    )
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "history-done")
    files = sorted(out_hist.glob("*.jsonl"))
    flines = file_lines(files)
    dl_name, dl_lines = download(page, "history")
    ok = (
        st["messages"][-1][1] == "Done."
        and st["results"] == flines
        and dl_lines == flines
        and [f.name for f in files] == ["example.com.history.jsonl", "example.org.history.jsonl"]
    )
    step(
        "4 history analysis JSONL two domains: display == files == download",
        ok,
        {
            "n": len(st["results"]),
            "files": [f.name for f in files],
            "messages": st["messages"],
            "download": dl_name,
            "first": st["results"][:2],
        },
        s,
    )

    # 5. evidence report JSONL on two domains (spool path) --------------------
    out_rep = OUT / "report"
    fill_form(
        page,
        domains="example.com\nexample.org",
        outdir=out_rep,
        analysis="report",
        baseline="2020",
        comparison="2024",
    )
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "report-done")
    files = sorted(out_rep.glob("*.jsonl"))
    flines = file_lines(files)
    dl_name, dl_lines = download(page, "report")
    parsed = [json.loads(x) for x in st["results"]]
    ok = (
        st["messages"][-1][1] == "Done."
        and st["results"] == flines
        and dl_lines == flines
        and [f.name for f in files] == ["example.com.report.jsonl", "example.org.report.jsonl"]
        and sorted(p["domain"] for p in parsed if p.get("type") == "report_manifest")
        == ["example.com", "example.org"]
    )
    step(
        "5 evidence report JSONL two domains: display == files == download",
        ok,
        {
            "n": len(st["results"]),
            "files": [f.name for f in files],
            "download": dl_name,
            "record_types": sorted({p.get("type") for p in parsed}),
            "display_equals_files": st["results"] == flines,
            "messages": st["messages"],
        },
        s,
    )

    # 6. loading state + Stop during a long search ---------------------------
    fill_form(page, domains="slow.example.test", fmt="txt")
    t0 = time.time()
    page.click("#go")
    page.wait_for_function(
        "() => document.querySelectorAll('#results > div:not(.msg)').length >= 6", timeout=30_000
    )
    mid = ui_state(page)
    s_mid = shot(page, "slow-running")
    step(
        "6a loading state during long search",
        mid["start_disabled"]
        and not mid["stop_disabled"]
        and "live" in mid["dot"]
        and mid["count"].endswith("results")
        and mid["messages"][0][1].startswith("Searching slow.example.test"),
        {
            "count": mid["count"],
            "dot": mid["dot"],
            "start_disabled": mid["start_disabled"],
            "stop_disabled": mid["stop_disabled"],
            "messages": mid["messages"],
        },
        s_mid,
    )
    page.click("#stop")
    t_stop = time.time()
    page.wait_for_function("() => !document.getElementById('go').disabled", timeout=5_000)
    st = ui_state(page)
    s = shot(page, "slow-stopped")
    time.sleep(4)  # let any in-flight block finish; there must be no more after the server notices
    reqs = [e for e in requests_since(t0)]
    pages_requested = [e for e in reqs if e["event"] == "request" and "page=" in e["url"]]
    after_stop = [e for e in pages_requested if e["t"] > t_stop + 1.5]
    closed = [e for e in reqs if e["event"] == "slow_block_closed"]
    log_tail = SERVER_LOG.read_text()
    ok = (
        st["messages"][-1] == ["msg err", "Stopped."]
        and not st["start_disabled"]
        and st["stop_disabled"]
        and "live" not in st["dot"]
        and not after_stop
        and closed
        and "client disconnected; run cancelled" in log_tail
    )
    step(
        "6b Stop aborts the run in the browser and on the server",
        ok,
        {
            "shown_before_stop": len(st["results"]),
            "messages": st["messages"][-2:],
            "block_pages_requested": len(pages_requested),
            "of_total": 40,
            "block_requests_after_stop": len(after_stop),
            "streams_closed": len(closed),
            "server_logged_cancel": "client disconnected; run cancelled" in log_tail,
        },
        s,
    )

    # 7. new search after interruption -------------------------------------
    fill_form(page, domains="example.com", fmt="txt")
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "after-stop-new-search")
    step(
        "7 new search after Stop completes normally",
        st["messages"][-1][1] == "Done."
        and len(st["results"]) == 2
        and not any("Stopped" in m[1] for m in st["messages"]),
        {"results": st["results"], "messages": st["messages"]},
        s,
    )

    # 8. error state --------------------------------------------------------
    fill_form(page, domains="error.example.test\nexample.org", fmt="txt")
    page.click("#go")
    wait_finished(page, timeout=120_000)
    st = ui_state(page)
    s = shot(page, "error-state")
    errs = [m for m in st["messages"] if m[0] == "msg err"]
    ok = (
        st["messages"][-1][1] == "Done."
        and any(m[1].startswith("error.example.test:") for m in errs)
        and len(st["results"]) == 3
    )
    step(
        "8 archive failure shown as error, other domain still delivered",
        ok,
        {"messages": st["messages"], "results": st["results"]},
        s,
    )

    # 9. close the tab during a long run -> server cancels; new tab works ----
    tab = ctx.new_page()
    attach_console(tab, "closing-tab")
    tab.goto(URL)
    tab.fill("#domains", "slow.example.test")
    t0 = time.time()
    tab.click("#go")
    tab.wait_for_function(
        "() => document.querySelectorAll('#results > div:not(.msg)').length >= 4", timeout=30_000
    )
    s = shot(tab, "tab-before-close")
    log_before = SERVER_LOG.read_text().count("client disconnected; run cancelled")
    tab.close()
    t_close = time.time()
    time.sleep(5)
    reqs = requests_since(t0)
    pages_requested = [e for e in reqs if e["event"] == "request" and "page=" in e["url"]]
    after_close = [e for e in pages_requested if e["t"] > t_close + 1.5]
    log_after = SERVER_LOG.read_text().count("client disconnected; run cancelled")
    page.reload()
    page.fill("#domains", "example.org")
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s2 = shot(page, "after-tab-close-new-search")
    ok = (
        not after_close
        and log_after == log_before + 1
        and st["messages"][-1][1] == "Done."
        and len(st["results"]) == 3
    )
    step(
        "9 closing the tab cancels the run; new tab search works",
        ok,
        {
            "block_pages_requested": len(pages_requested),
            "requests_after_close": len(after_close),
            "server_cancel_logged": log_after - log_before,
            "new_search": st["results"],
        },
        [s, s2],
    )

    # 9b. close the tab during a multi-domain report (spool path) ------------
    out_closed = OUT / "report-closed-tab"
    tab = ctx.new_page()
    attach_console(tab, "closing-tab-report")
    tab.goto(URL)
    tab.fill("#domains", "slow.example.test\nexample.com")
    tab.select_option("#analysis", "report")
    tab.fill("#outdir", str(out_closed))
    tab.fill("#rps", "0")  # mocked archive: 40 paced requests would outlast the deadline
    tab.click("#go")
    tab.wait_for_function(
        "() => document.querySelectorAll('#results > div.msg').length >= 1", timeout=10_000
    )
    s = shot(tab, "report-tab-before-close")
    tab.close()
    deadline = time.time() + 90
    names = []
    while time.time() < deadline:
        names = sorted(p.name for p in out_closed.glob("*.jsonl")) if out_closed.exists() else []
        if len(names) == 2:
            break
        time.sleep(1)
    time.sleep(2)
    slow_lines = (
        (out_closed / "slow.example.test.report.jsonl").read_text().splitlines()
        if len(names) == 2
        else []
    )
    step(
        "9b tab closed during multi-domain report: every report file still written",
        names == ["example.com.report.jsonl", "slow.example.test.report.jsonl"] and slow_lines,
        {"files": names, "slow_report_lines": len(slow_lines)},
        s,
    )

    # 10. empty / malformed input and recovery ------------------------------
    cases = [
        ("empty domains", dict(domains=""), "No domain given."),
        ("whitespace/commas only", dict(domains="  ,  \n ,"), "No domain given."),
        (
            "malformed change periods",
            dict(domains="example.com", analysis="changes", baseline="20x0", comparison="2024"),
            "change periods must use YYYY or YYYYMM",
        ),
        (
            "reversed change periods",
            dict(domains="example.com", analysis="changes", baseline="2024", comparison="2020"),
            "change baseline must be earlier than comparison",
        ),
        (
            "mixed period granularity",
            dict(domains="example.com", analysis="report", baseline="2020", comparison="202401"),
            "change periods must use the same granularity",
        ),
    ]
    for label, kw, expected in cases:
        fill_form(page, **kw)
        page.click("#go")
        page.wait_for_function(
            "() => !document.getElementById('go').disabled && document.querySelectorAll('#results > div').length > 0",
            timeout=10_000,
        )
        st = ui_state(page)
        s = shot(page, "invalid-" + label.replace(" ", "-").replace("/", "-"))
        step(
            f"10 invalid input: {label}",
            st["messages"] == [["msg err", expected]] and not st["results"] and st["save_disabled"],
            {"messages": st["messages"], "count": st["count"]},
            s,
        )

    # 10e. host-like garbage: entries with blanks are dropped by normalize_domain, the rest
    # must finish cleanly with zero results; markup must render as inert text.
    marker = "<img>"
    fill_form(page, domains="not a domain!!\n" + marker)
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    inj = page.evaluate(
        "() => ({pwned: !!window.__pwned, imgs: document.querySelectorAll('#results img').length})"
    )
    s = shot(page, "garbage-domains-and-markup")
    step(
        "10e garbage/markup domains: run completes, 0 results, markup shown as text",
        st["messages"][-1][1] == "Done."
        and not st["results"]
        and inj == {"pwned": False, "imgs": 0}
        and marker in st["messages"][0][1],
        {"messages": st["messages"], "injection": inj},
        s,
    )

    # 10f. out-of-range number: native constraint validation blocks submission
    fill_form(page, domains="example.com")
    page.fill("#concurrency", "99999")
    before = len(REQ_LOG.read_text().splitlines())
    page.click("#go")
    time.sleep(1.5)
    st = ui_state(page)
    v = page.evaluate(
        "() => ({valid: document.getElementById('f').checkValidity(), "
        "msg: document.getElementById('concurrency').validationMessage})"
    )
    sent = len(REQ_LOG.read_text().splitlines()) - before
    s = shot(page, "out-of-range-blocked")
    step(
        "10f out-of-range concurrency (99999 > max 64) is blocked by form validation, nothing sent",
        not v["valid"] and v["msg"] and sent == 0 and not st["messages"] and st["count"] == "idle",
        {"validation": v, "archive_requests_sent": sent, "state_count": st["count"]},
        s,
    )
    page.fill("#concurrency", "64")
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "out-of-range-corrected")
    step(
        "10g after correcting the number the run completes",
        st["messages"][-1][1] == "Done." and len(st["results"]) == 2,
        {"messages": st["messages"], "results": st["results"]},
        s,
    )

    # 10g-api: values the form cannot produce, posted from the page itself, are clamped
    api = page.evaluate("""async () => {
        const token = new URLSearchParams(location.search).get('t');
        const r = await fetch('/api/run', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-Wayparam-Token': token}, body: JSON.stringify({domains: 'example.org', concurrency: 1e308,
            rps: 'NaN', timeout: 'Infinity', limit: -7, cc_page_size: 'x'})});
        return {status: r.status, events: (await r.text()).trim().split('\\n').map(l => JSON.parse(l).type)};
    }""")
    step(
        "10g-api out-of-range/non-finite values posted from the page are clamped, run completes",
        api["status"] == 200 and api["events"][-1] == "done" and "error" not in api["events"],
        api,
    )

    # recovery: after an error, correct the input in place (no reload)
    page.reload()
    page.fill("#domains", "")
    page.click("#go")
    page.wait_for_function(
        "() => document.querySelectorAll('#results > div.msg').length > 0", timeout=10_000
    )
    first = ui_state(page)["messages"]
    page.fill("#domains", "example.org")
    page.click("#go")
    wait_finished(page)
    st = ui_state(page)
    s = shot(page, "recovered-after-invalid")
    step(
        "10h recovery: same page, fix input after error, run succeeds",
        first == [["msg err", "No domain given."]]
        and st["messages"][-1][1] == "Done."
        and len(st["results"]) == 3
        and not any(m[1] == "No domain given." for m in st["messages"]),
        {"error_first": first, "after": st["messages"], "results": st["results"]},
        s,
    )

    # 11. page without a token ------------------------------------------------
    t = ctx.new_page()
    attach_console(t, "no-token")
    r = t.goto(URL.split("?")[0])
    body = t.inner_text("body")
    s = shot(t, "no-token")
    step(
        "11 page without token is refused",
        r.status == 403 and "Missing or invalid token" in body,
        {"status": r.status, "body": body},
        s,
    )
    t.close()

    browser.close()

# Chrome logs every non-2xx fetch. The only ones allowed are the deliberate
# rejections above: six 400s (invalid inputs) and one 403 (page without token).
BAD_REQUEST = "Failed to load resource: the server responded with a status of 400 (Bad Request)"
FORBIDDEN = "Failed to load resource: the server responded with a status of 403 (Forbidden)"
expected = sorted([("main", "error", BAD_REQUEST)] * 6 + [("no-token", "error", FORBIDDEN)])
seen = sorted((c["page"], c["type"], c["text"]) for c in console)
step(
    "console contains only the deliberate 400/403 responses, no page errors",
    seen == expected,
    {"console": seen},
)
print(f"{sum(s['pass'] for s in steps)}/{len(steps)} passed")
sys.exit(0 if all(s["pass"] for s in steps) else 1)
