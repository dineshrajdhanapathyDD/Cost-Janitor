"""Build docs/diagrams/cost-janitor-architecture.drawio (AWS architecture icons) and render it to a PNG.

    python scripts/make_architecture_diagram.py
The .drawio file opens in diagrams.net / draw.io with the standard AWS icon library (shape names mxgraph.aws4.*). The PNG is rendered
with the draw.io viewer so the README and the Builder Center post can show it (Mermaid does not render on Builder Center).
"""
import html
import http.server
import json
import os
import socketserver
import threading

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
OUT = os.path.join(ROOT, "docs", "diagrams")
os.makedirs(OUT, exist_ok=True)

AI, COMPUTE, DB, INTEG, MGMT, SEC, COST, GEN = "#01A88D", "#ED7100", "#C925D1", "#E7157B", "#E7157B", "#DD344C", "#7AA116", "#232F3E"
cells = []
_n = [1]


def esc(s):
    return html.escape(s, quote=True)


def nid(prefix):
    _n[0] += 1
    return f"{prefix}{_n[0]}"


def icon(id_, x, y, res, label, color, size=48, label_right=False, label_top=False):
    pos = ("labelPosition=right;verticalLabelPosition=middle;align=left;verticalAlign=middle;spacingLeft=6;" if label_right else
           "verticalLabelPosition=top;verticalAlign=bottom;align=center;" if label_top else "verticalLabelPosition=bottom;verticalAlign=top;align=center;")
    style = ("sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];"
             f"outlineConnect=0;fontColor=#232F3E;fillColor={color};strokeColor=#ffffff;dashed=0;{pos}html=1;fontSize=11;fontStyle=0;aspect=fixed;"
             f"shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.{res};")
    cells.append(f'<mxCell id="{id_}" value="{esc(label)}" style="{style}" vertex="1" parent="1"><mxGeometry x="{x}" y="{y}" width="{size}" height="{size}" as="geometry"/></mxCell>')


def box(id_, x, y, w, h, label, kind="dash"):
    styles = {
        "cloud": "points=[[0,0],[0.25,0],[0.5,0],[0.75,0],[1,0],[1,0.25],[1,0.5],[1,0.75],[1,1],[0.75,1],[0.5,1],[0.25,1],[0,1],[0,0.75],[0,0.5],[0,0.25]];outlineConnect=0;gradientColor=none;html=1;whiteSpace=wrap;fontSize=13;fontStyle=1;container=0;pointerEvents=0;collapsible=0;recursiveResize=0;shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_aws_cloud_alt;strokeColor=#232F3E;fillColor=none;verticalAlign=top;align=left;spacingLeft=30;fontColor=#232F3E;dashed=0;",
        "dash": "rounded=0;whiteSpace=wrap;html=1;dashed=1;dashPattern=6 4;fillColor=#fafafa;strokeColor=#879196;verticalAlign=top;align=left;spacingLeft=8;spacingTop=2;fontStyle=1;fontSize=12;fontColor=#232F3E;",
        "dashc": "rounded=0;whiteSpace=wrap;html=1;dashed=1;dashPattern=6 4;fillColor=#fafafa;strokeColor=#879196;verticalAlign=top;align=center;spacingTop=2;fontStyle=1;fontSize=12;fontColor=#232F3E;",
        "note": "rounded=1;whiteSpace=wrap;html=1;fillColor=#ffffff;strokeColor=#879196;fontSize=11;align=left;verticalAlign=top;spacing=8;fontColor=#232F3E;",
        "text": "text;html=1;whiteSpace=wrap;fontSize=11;align=left;verticalAlign=top;fontColor=#232F3E;",
    }
    cells.append(f'<mxCell id="{id_}" value="{esc(label)}" style="{styles[kind]}" vertex="1" parent="1"><mxGeometry x="{x}" y="{y}" width="{w}" height="{h}" as="geometry"/></mxCell>')


def badge(x, y, text):
    i = nid("b")
    cells.append(f'<mxCell id="{i}" value="{esc(text)}" style="ellipse;whiteSpace=wrap;html=1;fillColor=#232F3E;strokeColor=#ffffff;fontColor=#ffffff;fontSize=10;fontStyle=1;aspect=fixed;" vertex="1" parent="1"><mxGeometry x="{x}" y="{y}" width="30" height="30" as="geometry"/></mxCell>')


def edge(src, dst, label="", dashed=False, color="#232F3E", points=None, exit=None, entry=None, both=False, width=1.6):
    i = nid("e")
    st = (f"edgeStyle=orthogonalEdgeStyle;rounded=1;orthogonalLoop=1;jettySize=auto;html=1;strokeColor={color};strokeWidth={width};fontSize=10;fontColor=#232F3E;"
          f"labelBackgroundColor=#ffffff;endArrow=block;endFill=1;" + ("startArrow=block;startFill=1;" if both else "") + ("dashed=1;dashPattern=5 3;" if dashed else ""))
    if exit:
        st += f"exitX={exit[0]};exitY={exit[1]};exitDx=0;exitDy=0;"
    if entry:
        st += f"entryX={entry[0]};entryY={entry[1]};entryDx=0;entryDy=0;"
    pts = "".join(f'<mxPoint x="{px}" y="{py}"/>' for px, py in (points or []))
    arr = f'<Array as="points">{pts}</Array>' if pts else ""
    cells.append(f'<mxCell id="{i}" value="{esc(label)}" style="{st}" edge="1" parent="1" source="{src}" target="{dst}"><mxGeometry relative="1" as="geometry">{arr}</mxGeometry></mxCell>')


# ------------------------------------------------------------------------------------------------ callers
icon("visitor", 40, 110, "user", "Visitor<br>public page,<br>no login", GEN)
icon("owner", 40, 390, "client", "Owner: local console<br>127.0.0.1, own credentials,<br>all tools, real data", GEN)
icon("cli", 40, 570, "command_line_interface", "janitor_client.py<br>text only", GEN)
icon("approver", 1985, 110, "user", "Approver<br>(a person)", GEN, label_top=True)

# ------------------------------------------------------------------------------------------------ cloud
box("cloud", 230, 20, 1740, 1130, "AWS Cloud, us-east-1", "cloud")

box("g1", 255, 70, 250, 300, "Public demo")
icon("console", 275, 140, "lambda_function", "Console Lambda, Function URL<br>L9 answer verifier", COMPUTE, label_top=True)
icon("limits", 415, 140, "dynamodb", "Request limits<br>25 per visitor,<br>250 a day", DB)
badge(256, 176, "L9")

box("g2", 545, 70, 400, 570, "AgentCore managed harness")
icon("hook", 590, 160, "lambda", "Hook Lambda, fail closed<br>input and tool rules", COMPUTE, label_top=True)
icon("guard", 790, 160, "bedrock", "Bedrock Guardrail<br>prompt attack, IAM topic,<br>AWS keys", AI)
icon("harness", 682, 380, "bedrock_agentcore", "Harness 'janitor'<br>allowedTools: 11 tools<br>scoped execution role", AI, 64)
icon("model", 690, 545, "bedrock", "Amazon Nova 2 Lite<br>via us. inference profile", AI)
badge(572, 196, "L1")
badge(624, 196, "L3")
badge(666, 372, "L2")
badge(740, 372, "L8")

box("g3", 970, 70, 250, 570, "AgentCore Gateway")
icon("cedar", 1075, 200, "verified_permissions", "Cedar policy engine<br>12 policies, default deny<br>ENFORCE mode", SEC, label_top=True)
icon("gateway", 1075, 380, "bedrock_agentcore", "Gateway<br>IAM-signed calls", AI, 64)
badge(1059, 238, "L4")

box("g4", 1245, 70, 630, 790, "Tool Lambdas: own code, own role, own tables (L5, L6)")
# cleanup row
icon("tools", 1275, 150, "lambda", "Cleanup tools<br>list, plan, delete", COMPUTE, label_top=True)
icon("iam1", 1279, 245, "identity_and_access_management", "Role: delete only<br>sandbox-tagged queues,<br>deny prod and Keep", SEC, 40)
icon("sqs", 1500, 150, "sqs", "Sandbox queues<br>janitor-sbx-*", INTEG)
icon("plans", 1500, 255, "dynamodb", "Plans, quota,<br>audit items", DB)
icon("snsa", 1700, 150, "sns", "SNS approvals topic", INTEG, label_top=True)
badge(1259, 186, "L5")
badge(1312, 238, "L6")
# cost row
icon("cost", 1275, 390, "lambda", "Cost tools<br>7 read-only tools", COMPUTE, label_top=True)
icon("iam2", 1279, 485, "identity_and_access_management", "Role: Cost Explorer<br>read only", SEC, 40)
icon("ce", 1500, 390, "cost_explorer", "Cost Explorer API<br>$0.01 a request,<br>cap 150 a day", COST)
icon("cache1", 1500, 520, "dynamodb", "15 minute cache,<br>request counter", DB)
badge(1259, 426, "L5")
badge(1312, 478, "L6")
# waste row
icon("waste", 1275, 630, "lambda", "Waste scan<br>1 read-only tool", COMPUTE, label_top=True)
icon("iam3", 1279, 725, "identity_and_access_management", "Role: describe in<br>us-east-1 only,<br>cannot read billing", SEC, 40)
icon("ec2", 1500, 630, "ec2", "EC2, EBS, Elastic IPs,<br>snapshots", COMPUTE)
icon("cwm", 1650, 630, "cloudwatch_2", "CloudWatch<br>metrics", MGMT)
box("price", 1770, 636, 90, 36, "Price List API", "note")
icon("cache2", 1500, 765, "dynamodb", "Price cache", DB)
badge(1259, 666, "L5")
badge(1312, 718, "L6")

# ------------------------------------------------------------------------------------------------ observability
box("g5", 255, 905, 1620, 215, "Observability (L10): every Lambda writes structured JSON logs", "dashc")
icon("logs", 300, 965, "cloudwatch_2", "CloudWatch Logs<br>hook, tools, cost,<br>waste, console", MGMT)
icon("filters", 530, 965, "cloudwatch_2", "11 metric filters<br>(tested against<br>real log lines)", MGMT)
icon("alarms", 760, 965, "cloudwatch_2", "9 alarms", MGMT)
icon("snsb", 970, 965, "sns", "SNS alerts topic", INTEG)
icon("inbox", 1170, 965, "email", "Owner's inbox<br>(alerts and approvals)", GEN)
icon("dash", 1390, 965, "cloudwatch_2", "Dashboard<br>janitor-dev-overview", MGMT)
icon("trace", 1630, 965, "command_line_interface", "trace_request.py<br>session id to hook,<br>Lambda, audit record", GEN)
badge(282, 958, "L10")

# ------------------------------------------------------------------------------------------------ edges
edge("visitor", "console", "HTTPS", exit=(1, 0.5), entry=(0, 0.5))
edge("owner", "harness", "InvokeHarness (SigV4)", entry=(0, 0.5))
edge("cli", "harness", "InvokeHarness (SigV4)", entry=(0, 0.5), points=[(520, 602), (520, 412)])
edge("console", "harness", "InvokeHarness, 3 tools only", exit=(0.5, 1), entry=(0, 0.5), points=[(299, 330), (520, 330), (520, 412)])
edge("console", "limits", "", dashed=True, exit=(1, 0.5), entry=(0, 0.5))
edge("harness", "hook", "before_invocation,<br>before_tool_call", both=True, exit=(0.5, 0), entry=(0.5, 1))
edge("hook", "guard", "ApplyGuardrail", exit=(1, 0.5), entry=(0, 0.5))
edge("harness", "model", "", exit=(0.5, 1), entry=(0.5, 0))
edge("harness", "gateway", "tool calls", exit=(1, 0.5), entry=(0, 0.5))
edge("gateway", "cedar", "authorize each call", exit=(0.5, 0), entry=(0.5, 1))
edge("gateway", "tools", "", exit=(1, 0.5), entry=(0, 0.5), points=[(1235, 412), (1235, 174)])
edge("gateway", "cost", "", exit=(1, 0.5), entry=(0, 0.5), points=[(1235, 412), (1235, 414)])
edge("gateway", "waste", "", exit=(1, 0.5), entry=(0, 0.5), points=[(1235, 412), (1235, 654)])
edge("tools", "sqs", "list, delete", exit=(1, 0.5), entry=(0, 0.5))
edge("tools", "plans", "plans, quota", exit=(1, 0.75), entry=(0, 0.5), points=[(1420, 192), (1420, 279)])
edge("plans", "snsa", "needs a human", exit=(1, 0.25), entry=(0.5, 1), points=[(1724, 267)])
edge("tools", "iam1", "", dashed=True, exit=(0.5, 1), entry=(0.5, 0))
edge("cost", "ce", "read", exit=(1, 0.5), entry=(0, 0.5))
edge("cost", "cache1", "", exit=(1, 0.75), entry=(0, 0.5), points=[(1420, 432), (1420, 544)])
edge("cost", "iam2", "", dashed=True, exit=(0.5, 1), entry=(0.5, 0))
edge("waste", "ec2", "describe", exit=(1, 0.5), entry=(0, 0.5))
edge("ec2", "cwm", "", exit=(1, 0.5), entry=(0, 0.5))
edge("waste", "cache2", "", exit=(1, 0.75), entry=(0, 0.5), points=[(1420, 672), (1420, 789)])
edge("waste", "iam3", "", dashed=True, exit=(0.5, 1), entry=(0.5, 0))
edge("snsa", "approver", "approval needed", dashed=True, exit=(1, 0.5), entry=(0, 0.5))
edge("approver", "plans", "approve.py, own credentials", dashed=True, color="#DD344C", exit=(0.5, 1), entry=(1, 0.75), points=[(2009, 291)])
edge("g1", "logs", "", dashed=True, color="#7D8998", exit=(0.3, 1), entry=(0.5, 0))
edge("g2", "logs", "", dashed=True, color="#7D8998", exit=(0.15, 1), entry=(0.75, 0), points=[(605, 885), (336, 885)])
edge("g4", "logs", "structured logs", dashed=True, color="#7D8998", exit=(0.3, 1), entry=(0.25, 0), points=[(1434, 895), (312, 895)])
edge("logs", "filters", "", exit=(1, 0.5), entry=(0, 0.5))
edge("filters", "alarms", "", exit=(1, 0.5), entry=(0, 0.5))
edge("alarms", "snsb", "", exit=(1, 0.5), entry=(0, 0.5))
edge("snsb", "inbox", "", exit=(1, 0.5), entry=(0, 0.5))

# ------------------------------------------------------------------------------------------------ legend
legend = ("<b>Layers</b>  L1 input hook: guardrail + refuse pasted tool output + refuse 'recite your instructions'  |  L2 allowedTools  |  "
          "L3 tool-call hook: allowlist and argument shapes  |  L4 Cedar at the gateway  |  L5 tool code (tags, quota, plans, figures built by code)  |  "
          "L6 IAM (separate roles, explicit denies)  |  L7 human approval out of band  |  L8 scoped harness role  |  L9 answer verifier  |  L10 alarms and tracing.<br>"
          "Cost Explorer and the waste scan only read. Only the cleanup tools can delete, and only sandbox-tagged queues, five a day. "
          "The public page passes just the 3 cleanup tools and shows sample data for cost and waste.")
box("legend", 40, 1170, 1930, 70, legend, "note")

xml = '<mxGraphModel dx="1400" dy="900" grid="1" gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" pageWidth="2100" pageHeight="1290" math="0" shadow="0"><root><mxCell id="0"/><mxCell id="1" parent="0"/>' + "".join(cells) + "</root></mxGraphModel>"
drawio = f'<mxfile host="app.diagrams.net"><diagram id="cost-janitor" name="Cost Janitor architecture">{xml}</diagram></mxfile>'
path = os.path.join(OUT, "cost-janitor-architecture.drawio")
open(path, "w", encoding="utf-8").write(drawio)
print("wrote", path)

# ------------------------------------------------------------------------------------------------ render
from playwright.sync_api import sync_playwright  # noqa: E402

work = "D:/github work/_probe"
os.makedirs(work, exist_ok=True)
cfg = json.dumps({"highlight": "#0000ff", "nav": False, "resize": False, "toolbar": None, "edit": None, "xml": drawio})
page = ("<html><head><meta charset='utf-8'></head><body style='margin:0;background:#fff'><div class='mxgraph' data-mxgraph=\"" + html.escape(cfg, quote=True) +
        "\"></div><script charset='utf-8' src='https://viewer.diagrams.net/js/viewer-static.min.js'></script></body></html>")
open(os.path.join(work, "arch.html"), "w", encoding="utf-8").write(page)
os.chdir(work)
srv = socketserver.TCPServer(("127.0.0.1", 8766), http.server.SimpleHTTPRequestHandler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": 2100, "height": 1290}, device_scale_factor=1.5)
    pg.goto("http://127.0.0.1:8766/arch.html")
    pg.wait_for_selector(".mxgraph svg", timeout=60000)
    pg.wait_for_timeout(3000)
    png = os.path.join(OUT, "cost-janitor-architecture.png")
    pg.locator(".mxgraph").screenshot(path=png)
    b.close()
srv.shutdown()
print("wrote", png)
