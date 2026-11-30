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
print(f"exported {len(files) - 1} files to {dest}; account id replaced in {replaced} files; still containing it: {left or 'none'}")
