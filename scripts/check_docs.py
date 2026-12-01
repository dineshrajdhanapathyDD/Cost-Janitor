"""Check the documentation: every relative link and image resolves, and every file path named in backticks under tests/, scripts/, docs/,
infra/ or agentcore/ exists. Read-only.   .venv\\Scripts\\python.exe scripts\\check_docs.py
"""
import os
import re
import subprocess
import sys

root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
docs = ["README.md", "RULES.md"] + [os.path.join("docs", f) for f in os.listdir(os.path.join(root, "docs")) if f.endswith(".md")]
bad = []
tracked = set(subprocess.check_output(["git", "ls-files"], cwd=root).decode().split("\n"))
for d in docs:
    text = open(os.path.join(root, d), encoding="utf-8").read()
    base = os.path.dirname(d)
    for target in re.findall(r"\]\(([^)#\s]+)", text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        p = os.path.normpath(os.path.join(root, base, target))
        if not os.path.exists(p):
            bad.append((d, "link", target))
    for m in re.findall(r"`((?:tests|scripts|docs|infra|agentcore|app)/[A-Za-z0-9_./*-]+)`", text):
        if "*" in m or m.endswith("/") or m == "tests/results/NOT_PUBLISHED.md":  # that note exists only in the public export
            continue
        if not os.path.exists(os.path.join(root, m)):
            bad.append((d, "path", m))
for b in bad:
    print("BROKEN", b)
print(f"{len(docs)} documents checked, {len(bad)} broken references")
sys.exit(1 if bad else 0)
