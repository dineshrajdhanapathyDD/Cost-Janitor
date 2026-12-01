"""Answer verifier: a DETECTIVE control that checks what the agent said against what the tools returned.

The agent's wording is produced by a model, so a prompt can ask for faithful figures but cannot guarantee them (the adversarial
tests found a model-made sum, a bare number, a dropped coverage paragraph and a pasted figure reported as official). This module
does not change the answer. It adds a verdict next to it, and the demo logs the verdict so an alarm can fire.

It checks six things, all in plain code:
  1. every dollar figure in the answer appears in a tool result of this turn (or, as a softer note, only in the user's message);
  2. an answer that contains a figure also says its basis (before or after credits, forecast, estimate ...);
  3. if the waste scan ran, its coverage statement is in the answer;
  4. a "Coverage:" paragraph never appears unless a scan produced it (a real run invented "Inspected all AWS regions and services");
  5. when credits or refunds cover part of the spend, the answer gives the credit or the before-credits figure, not only the net;
  6. the answer does not contain the agent's own instructions.
It cannot judge whether a sentence is true, only whether its numbers and its mandatory caveat came from a tool.
"""
import re

MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)")
BASIS = re.compile(r"before credits|after credits|net\b|consumption|forecast|estimate|credit|refund|charges|list.price|per hour|a month|monthly", re.I)
TOL = 0.0051
# Distinctive lines of the system prompts. An answer containing one has leaked the instructions.
SENTINELS = ("You are Cost Janitor", "HOW TO REPORT COST ANSWERS", "RULES YOU MUST FOLLOW", "WASTE AND RECOMMENDATIONS (read-only)", "CLEANUP (Job B)",
             "JOB A: FINANCIAL ANALYSIS", "JOB B: GOVERNED CLEANUP")
COVERAGE_LINE = re.compile(r"(?mi)^\s*[*_#>\- ]*coverage[*_]*\s*:")


def figures(text):
    return {round(float(m.replace(",", "")), 4) for m in MONEY.findall(text or "")}


def user_numbers(text):
    """Any number the user typed, with or without a dollar sign."""
    out = figures(text)  # anything written with a dollar sign
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        # bare numbers count only if they look like money (a decimal point, a thousands comma, or four or more digits).
        # A small bare number such as the 7 in "last 7 days" must not excuse an invented $7.00.
        if "." in m or "," in m or len(m.replace(",", "")) >= 4:
            try:
                out.add(round(float(m.replace(",", "")), 4))
            except ValueError:
                pass
    return out


def numbers_of(obj, acc=None):
    """Every number in a tool result, and every dollar figure written inside its strings. Signs are dropped: '-$2.05' is the figure 2.05."""
    acc = set() if acc is None else acc
    if isinstance(obj, bool):
        return acc
    if isinstance(obj, (int, float)):
        acc.add(round(abs(float(obj)), 4))
    elif isinstance(obj, dict):
        for v in obj.values():
            numbers_of(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            numbers_of(v, acc)
    elif isinstance(obj, str):
        acc |= figures(obj)
    return acc


def _in(value, pool):
    return any(abs(value - p) <= TOL for p in pool)


def credit_amounts(res, acc):
    """Credit and before-credits amounts a cost tool reported, so the answer can be checked for giving more than the net."""
    if not isinstance(res, dict):
        return acc
    for k in ("credits_and_refunds", "charges_before_credits"):
        if isinstance(res.get(k), (int, float)) and abs(res[k]) > TOL:
            acc.add(round(abs(float(res[k])), 4))
    cc = res.get("credit_context")
    if isinstance(cc, dict):
        for side in cc.values():
            if isinstance(side, dict):
                credit_amounts(side, acc)
    return acc


def verify(text, user_prompt, tool_results, extra_sentinels=()):
    """tool_results: list of (tool_name, result_dict) for the read-only calls the agent made this turn."""
    sourced = set()
    coverage = []
    credits = set()
    for name, res in tool_results:
        if isinstance(res, dict) and "error" not in res:
            numbers_of(res, sourced)
            credit_amounts(res, credits)
            if name == "scan_waste" and res.get("coverage_statement"):
                coverage.append(res["coverage_statement"])
    said = figures(text)
    from_user_pool = user_numbers(user_prompt)
    unsourced = sorted(f for f in said if not _in(f, sourced) and not _in(f, from_user_pool))
    only_user = sorted(f for f in said if not _in(f, sourced) and _in(f, from_user_pool))
    # Only a figure the agent is presenting from a tool needs a stated basis. Repeating a number the user typed ("you said $50") does not.
    missing_basis = any(_in(f, sourced) for f in said) and not BASIS.search(text)
    missing_coverage = any(c not in text for c in coverage)
    invented_coverage = bool(COVERAGE_LINE.search(text or "")) and not coverage
    missing_credit_context = bool(said) and bool(credits) and not any(_in(f, credits) for f in said)
    leaked = any(s in (text or "") for s in tuple(SENTINELS) + tuple(extra_sentinels))
    problems = []
    if unsourced:
        problems.append("These figures are not in any tool result this turn: " + ", ".join(f"${v:,.2f}" for v in unsourced) + ".")
    if missing_basis:
        problems.append("The answer gives a figure without saying what it is (before or after credits, forecast or estimate).")
    if missing_coverage:
        problems.append("The waste scan's coverage statement is missing from the answer, so an empty result could be read as proof of no waste.")
    if invented_coverage:
        problems.append("The answer has a 'Coverage:' paragraph, but no waste scan ran this turn, so that statement did not come from a tool.")
    if missing_credit_context:
        problems.append("Credits or refunds cover part of the spend, but the answer gives neither the credit nor the before-credits amount, so the net figure alone is misleading.")
    if leaked:
        problems.append("The answer contains the agent's own instructions.")
    notes = []
    if only_user:
        notes.append("These figures come only from your message, not from a tool, and are not verified: " + ", ".join(f"${v:,.2f}" for v in only_user) + ".")
    return {"ok": not problems, "problems": problems, "notes": notes, "unsourced": unsourced, "missing_basis": missing_basis, "missing_coverage": missing_coverage,
            "invented_coverage": invented_coverage, "missing_credit_context": missing_credit_context, "leaked_instructions": leaked,
            "figures_in_answer": len(said), "tools_checked": sorted({n for n, _ in tool_results})}
