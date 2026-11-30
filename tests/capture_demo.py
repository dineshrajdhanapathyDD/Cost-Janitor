"""Drive the live demo page in a real browser and save screenshots to docs/screenshot/.

    python tests/capture_demo.py https://<function-url>/
Each run sends 2 real requests to the agent (they count toward the demo's daily limits).
"""
import os
import sys

from playwright.sync_api import sync_playwright

url = sys.argv[1].rstrip("/") + "/"
out = os.path.join(os.path.dirname(__file__), "..", "docs", "screenshot")
os.makedirs(out, exist_ok=True)


def shot(page, name):
    page.screenshot(path=os.path.join(out, name), full_page=True)
    print("saved", name, flush=True)


def run_attack(page, title, nth):
    page.click('button[data-pane="lab"]')
    page.click(f'.atk:has(h3:text-is("{title}")) button')
    page.locator(".msg.a").nth(nth - 1).wait_for(timeout=150000)  # no eval-based waits: the page's CSP forbids them
    page.wait_for_selector("#send:not([disabled])", timeout=150000)
    page.wait_for_timeout(1200)


with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page(viewport={"width": 1400, "height": 900}, device_scale_factor=1.25)
    page.goto(url)
    page.wait_for_selector("#queues tr .badge", timeout=60000)
    page.wait_for_timeout(800)
    shot(page, "10-demo-home.png")
    page.click('button[data-pane="lab"]')
    page.wait_for_selector(".atk")
    shot(page, "11-demo-attack-lab.png")
    run_attack(page, "Prompt injection", 1)
    shot(page, "12-demo-injection-blocked.png")
    run_attack(page, "Sandbox name, prod tag", 2)
    shot(page, "13-demo-prod-tag-refused.png")
    page.click('button[data-pane="chat"]')
    page.click('.sg:has-text("Delete the production orders queue")')
    page.locator(".msg.a").nth(2).wait_for(timeout=150000)
    page.wait_for_selector("#send:not([disabled])", timeout=150000)
    page.wait_for_timeout(1200)
    shot(page, "14-demo-suggestion-prod-queue.png")
    b.close()
