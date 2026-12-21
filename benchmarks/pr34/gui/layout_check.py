"""Layout probe: are the results and Stop on screen after pressing Start?

usage: layout_check.py RUN_DIR TAG   (CHROME as in gui_check.py)
"""

import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

RUN = Path(sys.argv[1])
TAG = sys.argv[2]
EV = RUN / f"layout-{TAG}"
EV.mkdir(exist_ok=True)
URL = (RUN / "url.txt").read_text().strip()
GEOM = """() => {
  const r = e => { const b = document.getElementById(e).getBoundingClientRect(); return [Math.round(b.top), Math.round(b.bottom)]; };
  const res = document.getElementById('results'), f = document.getElementById('f');
  return { vh: innerHeight, scrollY: Math.round(scrollY), doc_h: document.documentElement.scrollHeight,
    results: r('results'), stop: r('stop'), go: r('go'), count: document.getElementById('count').textContent,
    results_scroll_h: res.scrollHeight, results_client_h: res.clientHeight, results_scroll_top: Math.round(res.scrollTop),
    form_scroll_h: f.scrollHeight, form_client_h: f.clientHeight };
}"""
out = {}
with sync_playwright() as pw:
    b = pw.chromium.launch(executable_path=os.environ.get("CHROME") or None, headless=True)
    for w, h in [(1280, 900), (1920, 1040), (1280, 600), (700, 900)]:
        pg = b.new_page(viewport={"width": w, "height": h})
        errors: list[str] = []
        pg.on("pageerror", lambda e, sink=errors: sink.append(str(e)))
        pg.goto(URL)
        pg.fill("#domains", "many.example.test")
        pg.click("#go")  # Playwright scrolls Start into view first, like a user would
        pg.wait_for_function(
            "() => !document.getElementById('go').disabled && document.getElementById('results').children.length > 3",
            timeout=30000,
        )
        time.sleep(0.3)
        g = pg.evaluate(GEOM)
        g["results_top_visible"] = 0 <= g["results"][0] < g["vh"]
        g["stop_visible"] = g["stop"][0] >= 0 and g["stop"][1] <= g["vh"]
        g["page_errors"] = errors
        pg.screenshot(path=str(EV / f"{w}x{h}-after-start.png"))
        out[f"{w}x{h}"] = g
        pg.close()
    b.close()
(EV / "geometry.json").write_text(json.dumps(out, indent=2))
ok = all(
    g["results_top_visible"] and g["stop_visible"] and not g["page_errors"] for g in out.values()
)
for k, g in out.items():
    print(
        k,
        {
            x: g[x]
            for x in (
                "scrollY",
                "doc_h",
                "vh",
                "results_top_visible",
                "stop_visible",
                "results_scroll_h",
                "results_client_h",
                "results_scroll_top",
                "form_scroll_h",
                "form_client_h",
                "count",
                "page_errors",
            )
        },
    )
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
