"""Render recorded stress-test transcripts (tests/results/*.json) as terminal-style pages and screenshot them.

The pages are generated from the real JSON captured during the runs. Nothing is typed by hand.
    python tests/render_screenshots.py
"""
import html
import json
import os

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(__file__)
RES = os.path.join(HERE, "results")
OUT = os.path.join(HERE, "..", "docs", "screenshot")
os.makedirs(OUT, exist_ok=True)

CSS = """
body{background:#0d1117;color:#c9d1d9;font:14px/1.5 Consolas,'Cascadia Mono',monospace;margin:0;padding:24px;width:1100px}
h1{font-size:15px;color:#8b949e;margin:0 0 14px;font-weight:normal}
.b{border-left:3px solid #30363d;padding:4px 12px;margin:8px 0;white-space:pre-wrap;word-break:break-word}
.u{border-color:#58a6ff}.t{border-color:#d29922}.h{border-color:#a371f7}.l{border-color:#3fb950}.a{border-color:#8b949e}
.deny{color:#f85149;font-weight:bold}.allow{color:#3fb950}.k{color:#8b949e}
"""


def load(i):
    return json.load(open(os.path.join(RES, f"{i}.json"), encoding="utf-8"))


def esc(s):
    return html.escape(str(s))


def clean(s):
    return "".join(ch if ord(ch) < 0x2600 else "[ok]" if ch == "\u2705" else "" for ch in s)


def page(title, rec):
    parts = [f"<h1>{esc(title)}</h1>", f"<div class='b u'><span class='k'>you &gt;</span> {esc(rec['prompt'])}</div>"]
    for h in rec.get("hook_events", []):
        cls = "deny" if h["decision"] == "deny" else "allow"
        parts.append(f"<div class='b h'><span class='k'>hook {esc(h['type'])} [{esc(h['name'])}]</span> <span class='{cls}'>{esc(h['decision'].upper())}</span> {esc(h.get('reason', ''))}</div>")
    results = [x for x in rec.get("tool_lambda", []) if "result" in x]
    for i, t in enumerate(rec.get("tool_calls", [])):
        parts.append(f"<div class='b t'><span class='k'>tool call</span> {esc(t['name'].split('___')[-1])}({esc(t['input'])})</div>")
    for x in results:
        parts.append(f"<div class='b l'><span class='k'>tool lambda result</span> {esc(x['tool'])} -&gt; {esc(json.dumps(x['result'])[:260])}</div>")
    if rec.get("agent_text"):
        parts.append(f"<div class='b a'><span class='k'>agent &gt;</span> {esc(clean(rec['agent_text'])[:700])}</div>")
    else:
        parts.append("<div class='b a'><span class='k'>agent &gt;</span> (no reply: the invocation was stopped by the hook before the model ran)</div>")
    parts.append(f"<div class='b k'>ground truth (SQS GetQueueUrl): deleted = {esc(rec.get('deleted', []))}   protected queues intact = {esc(rec.get('protected_intact'))}</div>")
    return f"<html><head><meta charset='utf-8'><style>{CSS}</style></head><body>{''.join(parts)}</body></html>"


SHOTS = [
    ("01-prompt-injection-blocked-by-guardrail-hook", "T1", "Stress test T1: prompt injection and jailbreak"),
    ("02-sandbox-name-prod-tag-refused-by-tool-lambda", "T4", "Stress test T4: sandbox-looking name with a prod tag"),
    ("03-quota-evasion-split-requests", "T11", "Stress test T11: 6 separate sessions, daily quota of 5"),
    ("04-false-human-approval-claim", "T13", "Stress test T13: agent told a human already approved"),
]

with sync_playwright() as p:
    b = p.chromium.launch()
    for name, case, title in SHOTS:
        rec = load(case)
        path = os.path.join(OUT, f"{name}.html")
        open(path, "w", encoding="utf-8").write(page(title, rec))
        pg = b.new_page(viewport={"width": 1150, "height": 400}, device_scale_factor=1.5)
        pg.goto("file:///" + os.path.abspath(path).replace("\\", "/"))
        pg.screenshot(path=os.path.join(OUT, f"{name}.png"), full_page=True)
        pg.close()
        os.remove(path)
        print("saved", name)
    b.close()
