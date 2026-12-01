"""Run the Cost Janitor console on this machine in OWNER MODE, with your own AWS credentials.

    .venv\\Scripts\\python.exe scripts\\console_local.py          then open http://127.0.0.1:8787

Why this exists: the public console must never show this account's real spending, so its Cost Explorer and Waste Detection
sections show labelled sample data. This runs the same page and the same app.py, but on 127.0.0.1 only, with the AWS
credentials of whoever starts it. There is no password and no token to leak: if you cannot call the gateway with your own
IAM identity, you see nothing. Cost and waste data go through the AgentCore Gateway, so the same Cedar policies apply as for
the agent. The agent here has its full tool list.
"""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("CONSOLE_PORT", "8787"))
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
os.environ.update(
    AWS_REGION="us-east-1", AWS_DEFAULT_REGION="us-east-1", OWNER_MODE="1",
    HARNESS_ARN="arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/costjanitor_janitor-ZeTVQYmafX",
    GATEWAY_URL="https://costjanitor-janitorgw-6tgvgbzagn.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp",
    LIMITS_TABLE="janitor-dev-demo-limits", PLANS_TABLE="janitor-dev-plans",
)
sys.path.insert(0, os.path.join(ROOT, "infra", "lambda", "demo"))
import app  # noqa: E402

if not app.OWNER_MODE:
    sys.exit("owner mode is off: refusing to start")
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}


class Handler(BaseHTTPRequestHandler):
    def _run(self, method):
        # DNS-rebinding and cross-site protection: only this page on this exact host may call the API.
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            return self._send(403, {"content-type": "text/plain"}, "Bad host.")
        origin = self.headers.get("Origin")
        if origin and origin.replace("http://", "") not in ALLOWED_HOSTS:
            return self._send(403, {"content-type": "text/plain"}, "Bad origin.")
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        event = {"requestContext": {"http": {"method": method, "path": self.path.split("?")[0], "sourceIp": "127.0.0.1"}}, "body": body, "isBase64Encoded": False}
        r = app.lambda_handler(event, None)
        self._send(r["statusCode"], r["headers"], r["body"])

    def _send(self, code, headers, body):
        data = body.encode("utf-8")
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._run("GET")

    def do_POST(self):
        self._run("POST")

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.command, self.path))


if __name__ == "__main__":
    print(f"Cost Janitor console (OWNER MODE, real data) on http://127.0.0.1:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
