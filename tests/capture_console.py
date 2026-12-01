"""Open every console section in a real browser, save screenshots to docs/screenshot/ and report page errors (JS errors, CSP violations).
    python tests/capture_console.py http://127.0.0.1:8787/ owner
    python tests/capture_console.py https://<function-url>/ public
No agent requests are sent.
"""
import os
import sys
from playwright.sync_api import sync_playwright

url = sys.argv[1].rstrip("/") + "/"
mode = sys.argv[2]
# Owner-mode shots show real account data (ids, spend, approver ARN): they go to a gitignored folder, never to docs/.
out = os.path.join(os.path.dirname(__file__), "..", *(["docs", "screenshot"] if mode == "public" else ["captures-private"]))
os.makedirs(out, exist_ok=True)
SECTIONS = [("overview", "Overview"), ("cost", "Cost Explorer"), ("waste", "Waste Detection"), ("cleanup", "Cleanup Manager"), ("ai", "FinOps Assistant"), ("lab", "Boundary Breaker Lab"), ("audit", "Audit Center")]
errors = []


def poll(page, sel, bad, tries=480):
    """Wait until the element no longer contains `bad` (no eval-based waits: the page CSP forbids them)."""
    for _ in range(tries):
        if bad not in page.inner_text(sel):
            return
        page.wait_for_timeout(500)
    raise TimeoutError(sel + " still contains " + bad)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1400, "height": 900}, device_scale_factor=1.25)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
    page.on("console", lambda m: errors.append("console." + m.type + ": " + m.text) if m.type in ("error", "warning") else None)
    page.goto(url)
    page.wait_for_selector("#modePill:not(:text('loading'))", timeout=60000)
    page.wait_for_timeout(500)
    print("mode pill:", page.inner_text("#modePill"))
    for i, (key, label) in enumerate(SECTIONS, start=1):
        page.click(f'.tab[data-s="{key}"]')
        if key == "overview":
            poll(page, "#ovk", "...")
        elif key == "cost":
            page.wait_for_selector("#costout .kpis, #costout .box.bad", timeout=240000)
        elif key == "waste":
            page.wait_for_selector("#wasteout .find, #wasteout .box", timeout=240000)
        elif key == "cleanup":
            page.wait_for_selector("#queues tr .badge", timeout=60000)
            poll(page, "#plans", "Loading")
        elif key == "audit":
            poll(page, "#audit", "Loading")
        page.wait_for_timeout(600)
        name = f"console-{mode}-{i}-{key}.png"
        page.screenshot(path=os.path.join(out, name), full_page=True)
        print("saved", name, flush=True)
    b.close()
print("page errors:", errors if errors else "none")
sys.exit(1 if errors else 0)
