"""Export a sanitized copy of the repo for publishing.

Copies the git-tracked files to a new folder, replaces the real AWS account ID with the placeholder 111122223333, and
creates a fresh git repo with one commit. The working copy keeps the real values, because the deployed stacks need them.

    python scripts/export_public.py ..\\cost-janitor-public
"""
import os
import shutil
import subprocess
import sys

REAL_ACCOUNT = "111122223333"
PLACEHOLDER = "111122223333"
TEXT_EXT = {".ts", ".py", ".json", ".md", ".html", ".cedar", ".txt", ".js", ".yml", ".yaml"}

root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
dest = os.path.abspath(sys.argv[1])
if os.path.exists(dest):
    sys.exit(f"{dest} already exists; remove it first")

files = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode("utf-8").split("\0")
# Raw transcripts that list the account's real, service-by-service billing are not published (the public page makes the same promise:
# real billing is never shown). Aggregate figures in the documents stay. Match on the file's content, so a new transcript is caught too.
BILLING_MARKERS = ("App Runner", "Secrets Manager", "Kiro", "Amazon Elastic Container Service dropped")
withheld = []
kept = []
for rel in filter(None, files):
    if rel.startswith("tests/results/") and rel.endswith((".json", ".log")):
        with open(os.path.join(root, rel), "rb") as f:
            raw = f.read()
        # read once, and try both encodings a Windows shell may have written
        body = raw.decode("utf-8", "replace") + raw.decode("utf-16", "ignore")
        if any(m in body for m in BILLING_MARKERS):
            withheld.append(rel)
            continue
    kept.append(rel)
files = kept
# Other personal strings that must not be published.
IAM_USER = "DD-IAM-" + "ADMIN"  # split so this script does not match its own search
OTHER_REPLACEMENTS = {IAM_USER: "admin-user"}
SENSITIVE = ("@gmail" + ".com", IAM_USER, "dineshraj" + "dhanapathy@")
replaced = 0
for rel in filter(None, files):
    src = os.path.join(root, rel)
    out = os.path.join(dest, rel)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    if os.path.splitext(rel)[1].lower() in TEXT_EXT or os.path.basename(rel) in ("LICENSE", ".gitignore"):
        with open(src, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        if REAL_ACCOUNT in text:
            replaced += 1
            text = text.replace(REAL_ACCOUNT, PLACEHOLDER)
        for k, v in OTHER_REPLACEMENTS.items():
            text = text.replace(k, v)
        with open(out, "w", encoding="utf-8", newline="") as f:
            f.write(text)
    else:
        shutil.copy2(src, out)

left = []
for dp, _, fs in os.walk(dest):
    for fn in fs:
        p = os.path.join(dp, fn)
        try:
            if REAL_ACCOUNT.encode() in open(p, "rb").read():
                left.append(os.path.relpath(p, dest))
        except OSError:
            pass
if withheld:
    note = os.path.join(dest, "tests", "results", "NOT_PUBLISHED.md")
    os.makedirs(os.path.dirname(note), exist_ok=True)
    with open(note, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Transcripts not published\n\nThese raw results contain the account's real service-by-service billing, so they are kept out of the\n"
                "public repository (the public console makes the same promise). The figures that matter are summarised in docs/STRESS_TEST.md\n"
                "and docs/COST_ANALYSIS.md.\n\n" + "\n".join(f"- `{w}`" for w in sorted(withheld)) + "\n")
sens = []
for dp, _, fs in os.walk(dest):
    for fn in fs:
        pth = os.path.join(dp, fn)
        try:
            data = open(pth, "rb").read().decode("utf-8", "ignore")
        except OSError:
            continue
        if any(s in data for s in SENSITIVE):
            sens.append(os.path.relpath(pth, dest))
print(f"withheld {len(withheld)} raw billing transcripts; files still containing a personal string: {sens or 'none'}")
print(f"exported {len(files) - 1} files to {dest}; account id replaced in {replaced} files; still containing it: {left or 'none'}")
