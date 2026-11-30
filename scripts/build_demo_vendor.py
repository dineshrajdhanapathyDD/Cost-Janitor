"""Vendor a recent boto3 into the demo Lambda (the Lambda runtime's boto3 is too old for InvokeHarness).

Trims botocore's service data to the two services the demo uses so the package stays small, and writes a
BUILD_ID.txt so every build gets a new asset hash. Run before `cdk deploy janitor-dev-demo`:

    python scripts/build_demo_vendor.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.join(os.path.dirname(__file__), "..")
DEST = os.path.join(ROOT, "infra", "lambda", "demo", "vendor")
KEEP_SERVICES = {"bedrock-agentcore", "dynamodb"}
BOTO3_VERSION = "1.44.15"

if os.path.isdir(DEST):
    shutil.rmtree(DEST)
tmp = tempfile.mkdtemp(prefix="demo-vendor-")
subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "--no-compile", "--target", tmp, f"boto3=={BOTO3_VERSION}"])

data = os.path.join(tmp, "botocore", "data")
for entry in os.listdir(data):
    full = os.path.join(data, entry)
    if os.path.isdir(full) and entry not in KEEP_SERVICES:
        shutil.rmtree(full)
shutil.rmtree(os.path.join(tmp, "boto3", "data"), ignore_errors=True)  # resource models, unused
for dirpath, dirnames, _ in os.walk(tmp):
    for d in list(dirnames):
        if d == "__pycache__" or d.endswith(".dist-info"):
            shutil.rmtree(os.path.join(dirpath, d), ignore_errors=True)
            dirnames.remove(d)
shutil.copytree(tmp, DEST)
shutil.rmtree(tmp, ignore_errors=True)
with open(os.path.join(DEST, "BUILD_ID.txt"), "w") as f:
    f.write(str(time.time()))
files = sum(len(fs) for _, _, fs in os.walk(DEST))
size = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(DEST) for f in fs)
print(f"vendored boto3 {BOTO3_VERSION}: {files} files, {size / 1e6:.1f} MB")
