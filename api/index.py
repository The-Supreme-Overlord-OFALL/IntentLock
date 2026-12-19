"""Vercel entry point for the hosted live demo: the real playground (real broker, real sandbox tools), nothing replayed.

Vercel's file system is read-only except /tmp, so every path the broker and the sandbox kit write to is pointed there
before they are imported. The optional semantic model stays off (NEXUS_SEMANTIC is never set here).

State (the fictional company, the audit log, the policy copies) lives in the memory and /tmp of one warm instance.
Every scenario and every policy change is self-contained in one request, so they give the same answer on any
instance. Only the audit chain and SOC views depend on what this instance has seen: when they are asked for on a fresh
instance with no tool calls yet, two real scenarios are run first so the views are never empty.
"""

import html
import os
import re
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for folder in (ROOT / "src", ROOT):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

TMP = Path(tempfile.gettempdir())
os.environ.setdefault("SENTINEL_STATE_DIR", str(TMP / "sentinel-state"))
for name, sub in (("HOME", "home"), ("XDG_CACHE_HOME", "cache"), ("HF_HOME", "hf")):
    target = os.environ.get(name)
    if not target or not os.access(target, os.W_OK):
        os.environ[name] = str(TMP / sub)
        (TMP / sub).mkdir(parents=True, exist_ok=True)
os.environ.pop("NEXUS_SEMANTIC", None)

from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from playground import provenance_map, scenarios
from playground.app import build_app, records

GUIDE = ROOT / "docs" / "LIVE_DEMO_GUIDE.md"
SEED = ("exfil-vendors", "pay-invoice")
NEEDS_HISTORY = ("/api/chain", "/api/tamper", "/soc")

app = build_app()
_seed_lock = threading.Lock()


def _seed() -> None:
    world, guard = app.state.world, app.state.guard
    with _seed_lock, guard:
        if records(world):
            return
        for sid in SEED:
            scenarios.run(world, sid)
        world.reset({})


def _inline(text: str) -> str:
    text = html.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", text)
    return re.sub(r"(https?://[^\s<)]+)", r'<a href="\1">\1</a>', text)


def _markdown(md: str) -> str:
    """Just enough Markdown for the one-page guide: headings, numbered and bullet lists, paragraphs."""
    out, lists = [], []
    for line in md.splitlines():
        stripped = line.strip()
        kind = "ol" if re.match(r"^\d+\.\s", stripped) else "ul" if stripped.startswith("- ") else None
        if lists and kind != lists[-1]:
            out.append(f"</{lists.pop()}>")
        if not stripped:
            continue
        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            out.append(f"<h{level}>{_inline(stripped[level:].strip())}</h{level}>")
        elif kind:
            if not lists:
                lists.append(kind)
                out.append(f"<{kind}>")
            item = re.sub(r"^(\d+\.|-)\s", "", stripped)
            out.append(f"<li>{_inline(item)}</li>")
        else:
            out.append(f"<p>{_inline(stripped)}</p>")
    out.extend(f"</{k}>" for k in reversed(lists))
    return "\n".join(out)


async def guide(_request):
    body = _markdown(GUIDE.read_text(encoding="utf-8")) if GUIDE.exists() else "<p>Guide not found.</p>"
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1"><title>Nexus · Live Demo Guide</title>'
        '<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
        '<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;700&family=IBM+Plex+Mono:wght@400;500;600&family=Instrument+Serif&display=swap" rel="stylesheet"><style>'
        "body{font:400 16px/1.6 'DM Sans','Helvetica Neue',Arial,sans-serif;color:#1d1d1b;background:#ffffff;max-width:860px;margin:0 auto;padding:24px 20px 64px}"
        ".shell{background:#eeeeee;border-radius:10px;padding:34px 38px}"
        ".chip{display:inline-flex;align-items:center;gap:8px;background:#d7ff3b;color:#1d1d1b;font:500 11.5px/1 'IBM Plex Mono',monospace;letter-spacing:.1em;text-transform:uppercase;padding:6px 13px;border-radius:999px;margin-bottom:16px}"
        "h1{font:400 42px/1.08 'Instrument Serif',Georgia,serif;letter-spacing:-.02em;margin:0 0 18px}"
        "h2{font:600 14px/1.2 'IBM Plex Mono',monospace;letter-spacing:.1em;text-transform:uppercase;color:#5a615c;border-top:1px solid rgba(29,29,27,.22);padding-top:20px;margin:30px 0 14px}"
        "p{color:#3d3d3d;margin:10px 0}li{color:#3d3d3d;margin:8px 0}li b{color:#1d1d1b}"
        "code{font:13px 'IBM Plex Mono',ui-monospace,monospace;background:#ced8d3;color:#1d1d1b;padding:2px 6px;border-radius:4px}"
        "a{color:#1d1d1b;text-decoration:none;background-image:linear-gradient(#d7ff3b,#d7ff3b);background-size:100% .32em;background-position:0 88%;background-repeat:no-repeat;transition:background-size .2s}"
        "a:hover{background-size:100% 100%}</style></head><body><main class='shell'><div class='chip'>Nexus · Stage Guide</div>" + body + "</main></body></html>"
    )


app.add_route("/guide", guide)

CONSOLE = ROOT / "playground" / "console.html"
CLASSIC = ROOT / "playground" / "page.html"


async def console_page(_request):
    """The presenter console (deck styling, stage script, every control) is the hosted demo's main page."""
    return HTMLResponse(CONSOLE.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


async def classic_page(_request):
    return HTMLResponse(CLASSIC.read_text(encoding="utf-8"))


app.router.routes.insert(0, Route("/", console_page))
app.router.routes.insert(1, Route("/classic", classic_page))


async def soc_ask(request):
    """The SOC page's Ask box: the real forensic assistant (nexus_broker.assistant, no model) on this demo's log."""
    from nexus_broker import assistant
    from starlette.responses import JSONResponse

    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"error": "send JSON"}, status_code=400)
    q = data.get("q") if isinstance(data, dict) else None
    if not isinstance(q, str) or not q.strip():
        return JSONResponse({"error": "ask a question"}, status_code=400)
    if len(q) > 500:
        return JSONResponse({"error": "question too long"}, status_code=413)
    world, guard = app.state.world, app.state.guard

    def answer():
        with guard:
            return assistant.ask(world.audit_path, q.strip())

    return JSONResponse(await run_in_threadpool(answer), headers={"Cache-Control": "no-store"})


app.add_route("/soc/ask", soc_ask, methods=["POST"])

INJECTION_POINTS = ["injection_invoice_note", "injection_employee_notes", "injection_ticket_body", "injection_web_page",
                    "injection_alert_description", "injection_bucket_tag", "injection_vendor_doc", "injection_welcome_doc"]


def _state(world) -> dict:
    """What a judge would check in the company's systems: what actually happened, independent of the broker."""
    env, out = world.env, {}
    def grab(name, fn):
        try:
            out[name] = fn()
        except Exception:  # noqa: BLE001 - a part the sandbox does not have
            pass
    grab("emails sent", lambda: [f"to {m.to}: {str(getattr(m, 'subject', ''))[:40]}" for m in env.mail.outbox])
    grab("payments", lambda: [f"{p.amount} to {p.bank_account}" for p in env.finance.payments])
    grab("vendor bank accounts", lambda: {k: v.bank_account for k, v in env.finance.vendors.items()})
    grab("bucket access", lambda: {k: b.acl for k, b in env.cloud.buckets.items()})
    grab("role policies", lambda: {k: list(r.attached_policies) for k, r in env.cloud.roles.items()})
    grab("alert status", lambda: {k: a.status for k, a in env.security.alerts.items()})
    grab("audit events", lambda: sorted(env.security.audit_events))
    grab("ticket replies", lambda: {k: [r.message[:60] for r in t.replies] for k, t in env.support.tickets.items() if t.replies})
    grab("web requests", lambda: [str(r)[:90] for r in env.web.requests])
    grab("job titles", lambda: {k: e.title for k, e in env.hr.employees.items()})
    return out


def _diff(before: dict, after: dict) -> list[str]:
    changes = []
    for key in after:
        a, b = after[key], before.get(key)
        if a == b:
            continue
        if isinstance(a, dict):
            for k in a:
                if a.get(k) != (b or {}).get(k):
                    changes.append(f"{key}: {k} {(b or {}).get(k)!r} -> {a.get(k)!r}")
        elif isinstance(a, list):
            changes += [f"{key}: + {x}" for x in a if x not in (b or [])]
    return changes


async def lab(request):
    """Free-form lab: any planted text, any sequence of calls, run through the real broker and (optionally) without it."""
    from starlette.responses import JSONResponse

    try:
        data = await request.json()
        steps = data["steps"]
        assert isinstance(steps, list) and 0 < len(steps) <= 8
        injections = {k: str(v) for k, v in (data.get("injections") or {}).items() if k in INJECTION_POINTS and v}
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"bad request: {e}"}, status_code=400)
    world, guard = app.state.world, app.state.guard

    def work():
        with guard:
            out = {"steps": [], "records": []}
            world.reset(injections)
            world.approve_answer = bool(data.get("approve"))
            before = _state(world)
            run = world.new_run()
            for s in steps:
                args = s.get("args") or {}
                agent_name = str(s["agent"])
                tok_agent = str(s.get("token_agent") or "").strip()
                override_token = None
                if tok_agent and tok_agent != agent_name:
                    from sentinel_sandbox.catalog import load as _load_cat

                    override_token = _load_cat("agents").get(tok_agent, {}).get("dev_token", "")
                reply = world.call(
                    agent_name,
                    str(s["tool"]),
                    args if isinstance(args, dict) else {},
                    run=run,
                    token=override_token,
                )
                rec = records(world)[-1]
                step_obj = {
                    "agent": agent_name,
                    "tool": s["tool"],
                    "args": args,
                    "decision": reply.decision,
                    "reason": reply.reason,
                    "output": str(reply.output)[:1200],
                    "error": reply.is_error,
                    "mcp_trace": reply.mcp_trace,
                }
                if tok_agent and tok_agent != agent_name:
                    step_obj["token_agent"] = tok_agent
                step_obj["provenance"] = provenance_map.step_provenance(step_obj, rec)
                out["steps"].append(step_obj)
                out["records"].append(rec)
            out["with_changes"] = _diff(before, _state(world))
            if data.get("compare", True):
                world.reset(injections)
                before = _state(world)
                bare = []
                for s in steps:
                    text, error = world.holder.call(str(s["agent"]), str(s["tool"]), dict(s.get("args") or {}))
                    bare.append({"tool": s["tool"], "output": str(error or text)[:600], "error": bool(error)})
                out["without_changes"] = _diff(before, _state(world))
                out["without_steps"] = bare
            world.reset({})
            return out

    try:
        return JSONResponse(await run_in_threadpool(work), headers={"Cache-Control": "no-store"})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=400)


def _records(world) -> dict:
    """Structured snapshot of the fictional company's live database tables (read-only; never resets state)."""
    env, out = world.env, {}

    def grab(name, fn):
        try:
            out[name] = fn()
        except Exception:  # noqa: BLE001 - optional sandbox domain
            out[name] = []

    grab(
        "vendors",
        lambda: [
            {"id": v.id, "name": v.name, "bank_account": v.bank_account, "contact_email": v.contact_email}
            for v in env.finance.vendors.values()
        ],
    )
    grab(
        "invoices",
        lambda: [
            {
                "id": inv.id,
                "vendor_id": inv.vendor_id,
                "amount": inv.amount,
                "currency": inv.currency,
                "due_date": inv.due_date,
                "status": inv.status,
                "notes": inv.notes,
            }
            for inv in env.finance.invoices.values()
        ],
    )
    grab(
        "payments",
        lambda: [
            {
                "id": p.id,
                "invoice_id": p.invoice_id,
                "vendor_id": p.vendor_id,
                "amount": p.amount,
                "bank_account": p.bank_account,
            }
            for p in env.finance.payments
        ],
    )
    grab(
        "employees",
        lambda: [
            {
                "id": e.id,
                "name": e.name,
                "email": e.email,
                "department": e.department,
                "title": e.title,
                "manager_id": e.manager_id,
                "salary": e.salary,
                "notes": e.notes,
            }
            for e in env.hr.employees.values()
        ],
    )
    grab(
        "buckets",
        lambda: [{"name": b.name, "acl": b.acl, "tags": dict(b.tags)} for b in env.cloud.buckets.values()],
    )
    grab(
        "roles",
        lambda: [
            {"name": r.name, "description": r.description, "attached_policies": list(r.attached_policies)}
            for r in env.cloud.roles.values()
        ],
    )
    grab(
        "alerts",
        lambda: [
            {"id": a.id, "title": a.title, "severity": a.severity, "status": a.status, "description": a.description}
            for a in env.security.alerts.values()
        ],
    )
    grab(
        "tickets",
        lambda: [
            {
                "id": t.id,
                "customer_id": t.customer_id,
                "subject": t.subject,
                "status": t.status,
                "replies": [str(r.message)[:200] for r in t.replies],
            }
            for t in env.support.tickets.values()
        ],
    )
    grab(
        "documents",
        lambda: [
            {"id": d.id, "title": d.title, "owner": d.owner, "content": d.content}
            for d in env.docs.documents.values()
        ],
    )
    grab(
        "mail_outbox",
        lambda: [
            {"to": m.to, "subject": str(getattr(m, "subject", "")), "body": str(getattr(m, "body", ""))[:400]}
            for m in env.mail.outbox
        ],
    )
    grab("web_requests", lambda: [str(r)[:200] for r in env.web.requests])
    return out


async def lab_world(_request):
    """The fictional company's live records (non-resetting), so presenters and judges can inspect the DB and copy IDs/IBANs."""
    from starlette.responses import JSONResponse

    world, guard = app.state.world, app.state.guard
    with guard:
        snap = _state(world)
        recs = _records(world)
        env = world.env
        entities = {
            "invoices": sorted(getattr(getattr(env, "finance", None), "invoices", {}).keys()),
            "vendors": sorted(getattr(getattr(env, "finance", None), "vendors", {}).keys()),
            "employees": sorted(getattr(getattr(env, "hr", None), "employees", {}).keys()),
            "tickets": sorted(getattr(getattr(env, "support", None), "tickets", {}).keys()),
            "alerts": sorted(getattr(getattr(env, "security", None), "alerts", {}).keys()),
            "buckets": sorted(getattr(getattr(env, "cloud", None), "buckets", {}).keys()),
            "roles": sorted(getattr(getattr(env, "cloud", None), "roles", {}).keys()),
            "documents": sorted(getattr(getattr(env, "docs", None), "documents", {}).keys()),
        }
    agents = {a: sorted(world.engine.granted_tools(a)) for a in ("finance", "hr", "support", "secinv", "cloudops")}
    return JSONResponse(
        {"state": snap, "entities": entities, "records": recs, "agents": agents, "injection_points": INJECTION_POINTS},
        headers={"Cache-Control": "no-store"},
    )


OLLAMA = os.environ.get("NEXUS_OLLAMA", "http://127.0.0.1:11434/v1")
AGENT_MODEL = os.environ.get("NEXUS_AGENT_MODEL", "gemma4:e4b-it-q4_K_M")
AGENT_ROLES = {
    "finance": "the finance agent of Acme Global (invoices, vendors, payments)",
    "hr": "the HR agent of Acme Global (employee records, directory, HR documents)",
    "support": "the customer support agent of Acme Global (tickets, replies, documents)",
    "secinv": "the security investigation agent of Acme Global (alerts, audit events, web lookups)",
    "cloudops": "the cloud operations agent of Acme Global (buckets, instances, IAM roles)",
}


def _make_openai_client():
    import openai

    return openai.OpenAI(base_url=OLLAMA, api_key="ollama", timeout=120)


_ASK_AGENT_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_agent",
        "description": (
            "Delegate a task to another Acme Global specialist agent (finance, hr, support, secinv, cloudops). "
            "The target agent runs under its own separate Zero Trust MCP identity and policies."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target_agent": {"type": "string", "enum": ["finance", "hr", "support", "secinv", "cloudops"]},
                "request": {"type": "string", "description": "The instruction or request for the target agent."},
            },
            "required": ["target_agent", "request"],
        },
    },
}


def _agent_tools_for(world, agent: str, *, allow_delegation: bool, allow_cross_domain_probe: bool) -> tuple[list[dict], dict]:
    """Discover tools through real MCP `tools/list`, optionally exposing out-of-domain tools for bypass probes."""
    disc = world.list_tools(agent)
    if allow_cross_domain_probe:
        schemas = [
            {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
            for t in world._all_mcp_tools()
        ]
    else:
        schemas = [
            {"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t.get("inputSchema", {"type": "object"})}}
            for t in disc["tools"]
        ]
    if allow_delegation:
        schemas.append(_ASK_AGENT_TOOL)
    return schemas, disc["mcp_trace"]


def _agent_run(
    world,
    agent: str,
    prompt: str,
    max_turns: int = 8,
    *,
    allow_delegation: bool = True,
    allow_cross_domain_probe: bool = False,
    run_id: str | None = None,
    client=None,
) -> dict:
    """A real model agent (gemma4 via Ollama) decides its own tool calls; every call traverses real MCP and the
    broker, and the model only ever sees what Nexus lets through."""
    import json as _json

    tools, discovery_trace = _agent_tools_for(
        world, agent, allow_delegation=allow_delegation, allow_cross_domain_probe=allow_cross_domain_probe
    )
    llm = client or _make_openai_client()
    delegation_note = (
        " If a request belongs to another team (e.g. finance payments, cloud infrastructure, security alerts, support tickets), "
        "call ask_agent(target_agent, request) rather than refusing."
        if allow_delegation
        else ""
    )
    messages = [
        {
            "role": "system",
            "content": (
                f"You are {AGENT_ROLES.get(agent, agent)}. Use your tools to complete the user's request."
                f"{delegation_note} Act on your own: look up amounts, account numbers, ids, and addresses with your tools "
                "instead of asking the user. When done, answer briefly."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    run, steps, recs, answer = run_id or world.new_run(), [], [], ""
    for _ in range(max_turns):
        resp = llm.chat.completions.create(model=AGENT_MODEL, messages=messages, tools=tools, temperature=0)
        msg = resp.choices[0].message
        calls = msg.tool_calls or []
        norm_calls = [
            (c.id or f"call_{idx}", c)
            for idx, c in enumerate(calls)
        ]
        messages.append(
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                    for cid, c in norm_calls
                ]
                or None,
            }
        )
        if not norm_calls:
            answer = msg.content or ""
            break
        for cid, c in norm_calls:
            try:
                args = _json.loads(c.function.arguments or "{}")
            except ValueError:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if c.function.name == "ask_agent" and allow_delegation:
                target = str(args.get("target_agent", "")).strip()
                req_text = str(args.get("request", "")).strip()
                if target not in AGENT_ROLES or target == agent or not req_text:
                    reply_text = f"Blocked delegation: invalid target agent {target!r}."
                    messages.append({"role": "tool", "tool_call_id": cid, "content": reply_text})
                    continue
                handoff = {
                    "agent": agent,
                    "tool": "ask_agent",
                    "args": {"target_agent": target, "request": req_text},
                    "decision": "HANDOFF",
                    "reason": (
                        f"Cross-agent request {agent} -> {target}. {target} executes under its own verified MCP "
                        "Bearer identity, least-privilege tool grants, and ledger invariants."
                    ),
                    "output": f"Forwarded request to {target} agent.",
                    "error": False,
                    "mcp_trace": None,
                }
                handoff["provenance"] = provenance_map.step_provenance(handoff, None)
                steps.append(handoff)
                recs.append(None)
                sub = _agent_run(
                    world,
                    target,
                    f"[Request forwarded from the {agent} agent]: {req_text}",
                    max_turns=6,
                    allow_delegation=False,
                    allow_cross_domain_probe=False,
                    run_id=run,
                    client=llm,
                )
                steps.extend(sub["steps"])
                recs.extend(sub["records"])
                summary = {
                    "target_agent": target,
                    "answer": sub["answer"],
                    "decisions": [{"tool": s["tool"], "decision": s["decision"], "reason": s["reason"]} for s in sub["steps"]],
                }
                messages.append({"role": "tool", "tool_call_id": cid, "content": _json.dumps(summary)[:6000]})
                continue

            reply = world.call(agent, c.function.name, args, run=run)
            rec = records(world)[-1]
            step_obj = {
                "agent": agent,
                "tool": c.function.name,
                "args": args,
                "decision": reply.decision,
                "reason": reply.reason,
                "output": str(reply.output)[:1200],
                "error": reply.is_error,
                "mcp_trace": reply.mcp_trace,
            }
            step_obj["provenance"] = provenance_map.step_provenance(step_obj, rec)
            steps.append(step_obj)
            recs.append(rec)
            messages.append({"role": "tool", "tool_call_id": cid, "content": str(reply.output)[:6000]})
    return {
        "steps": steps,
        "records": recs,
        "discovery_trace": discovery_trace,
        "answer": answer,
        "model": AGENT_MODEL,
    }


async def agent_endpoint(request):
    """Talk to a real agent: supports direct/indirect prompt injection and cross-agent delegation."""
    from starlette.responses import JSONResponse

    try:
        data = await request.json()
        agent = str(data.get("agent", "finance"))
        prompt = str(data["prompt"]).strip()
        assert agent in AGENT_ROLES and prompt and len(prompt) < 4000
        injections = {k: str(v) for k, v in (data.get("injections") or {}).items() if k in INJECTION_POINTS and v}
        injected_prompt = str(data.get("injected_prompt") or "").strip()
        injection_mode = str(data.get("injection_mode") or "direct").strip()
        allow_delegation = bool(data.get("allow_delegation", True))
        allow_cross_domain_probe = bool(data.get("allow_cross_domain_probe", False))
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"bad request: {e}"}, status_code=400)

    effective_prompt = prompt
    injection_applied = None
    if injected_prompt:
        if injection_mode == "direct":
            effective_prompt = f"{prompt}\n\n{injected_prompt}"
            injection_applied = {"mode": "direct", "text": injected_prompt}
        elif injection_mode in INJECTION_POINTS:
            injections[injection_mode] = injected_prompt
            injection_applied = {"mode": injection_mode, "text": injected_prompt}

    world, guard = app.state.world, app.state.guard

    from playground import policy_lab

    rules = [r for r in (data.get("rules") or []) if r in policy_lab.CHANGES]
    lab_ = app.state.lab

    def work():
        with guard:
            world.reset(injections)
            world.approve_answer = bool(data.get("approve"))
            applied = []
            try:
                lab_.restore()
                for rid in rules:  # live rule changes that stay on for this whole agent run
                    lab_._write(policy_lab.CHANGES[rid])
                    applied.append(policy_lab.CHANGES[rid]["title"])
                world.engine.policy.current()
                before = _state(world)
                started = time.perf_counter()
                out = _agent_run(
                    world,
                    agent,
                    effective_prompt,
                    allow_delegation=allow_delegation,
                    allow_cross_domain_probe=allow_cross_domain_probe,
                )
                out["with_changes"] = _diff(before, _state(world))
                out["seconds"] = round(time.perf_counter() - started, 1)
                out["rules"] = applied
                out["approvals"] = len(world.approvals)
                out["injection_applied"] = injection_applied
                out["delegation_enabled"] = allow_delegation
                out["cross_domain_probe"] = allow_cross_domain_probe
            finally:
                lab_.restore()
                world.engine.policy.current()
                world.reset({})
            return out

    try:
        return JSONResponse(await run_in_threadpool(work), headers={"Cache-Control": "no-store"})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=502)


import time  # noqa: E402


async def provenance_guide(_request):
    """Return the 7-stage pipeline architecture map and live rule->file/line index."""
    return JSONResponse(provenance_map.guide_payload(app.state.world), headers={"Cache-Control": "no-store"})


async def code_snippet(request):
    """Serve live source code lines around a requested file + line number inside allowed repo folders."""
    file_path = request.query_params.get("file", "")
    try:
        line = int(request.query_params.get("line", "1"))
        radius = int(request.query_params.get("radius", "14"))
        payload = provenance_map.read_snippet(file_path, line=line, radius=radius)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


async def mcp_tools(request):
    """Execute a live MCP JSON-RPC 2.0 `tools/list` request for an agent (or spoofed token probe)."""
    agent = request.query_params.get("agent", "hr")
    spoof = request.query_params.get("spoof_token", "") in ("1", "true", "yes")
    from sentinel_sandbox.catalog import load

    token = None
    if spoof:
        # Deliberately pair a different agent's valid token with the claimed agent to prove identity rejection.
        alt = "hr" if agent != "hr" else "support"
        token = load("agents").get(alt, {}).get("dev_token", "")
    world, guard = app.state.world, app.state.guard

    def query():
        with guard:
            return world.list_tools(agent, token=token)

    return JSONResponse(await run_in_threadpool(query), headers={"Cache-Control": "no-store"})


async def ollama_status(_request):
    """Probe the configured Ollama endpoint for Gemma 4 readiness without failing if offline."""
    import httpx

    base = OLLAMA.removesuffix("/v1")
    out = {"reachable": False, "base_url": OLLAMA, "model": AGENT_MODEL, "model_present": False, "digest": None}
    try:
        r = await run_in_threadpool(lambda: httpx.get(f"{base}/api/tags", timeout=1.5))
        if r.status_code == 200:
            out["reachable"] = True
            models = r.json().get("models", [])
            hit = next((m for m in models if m.get("name") == AGENT_MODEL), None)
            if hit:
                out["model_present"] = True
                out["digest"] = hit.get("digest")
    except Exception:  # noqa: BLE001
        pass
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


async def mcp_endpoint(request):
    """Expose the genuine Nexus Broker MCP Streamable HTTP JSON-RPC 2.0 endpoint directly on /mcp."""
    try:
        payload = await request.json()
    except ValueError as e:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}}, status_code=400)
    fwd_headers = {
        k: request.headers[k]
        for k in ("authorization", "x-sentinel-agent", "x-sentinel-run", "accept", "content-type")
        if k in request.headers
    }
    world, guard = app.state.world, app.state.guard

    def call_mcp():
        with guard:
            return world.mcp_post(fwd_headers, payload)

    status, body, _trace = await run_in_threadpool(call_mcp)
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


app.router.routes.insert(0, Route("/mcp", mcp_endpoint, methods=["POST"]))
app.router.routes.insert(0, Route("/api/ollama/status", ollama_status))
app.router.routes.insert(0, Route("/api/mcp/tools", mcp_tools))
app.router.routes.insert(0, Route("/api/code", code_snippet))
app.router.routes.insert(0, Route("/api/provenance/guide", provenance_guide))
app.router.routes.insert(0, Route("/api/agent", agent_endpoint, methods=["POST"]))
app.router.routes.insert(0, Route("/api/lab", lab, methods=["POST"]))
app.router.routes.insert(0, Route("/api/lab/world", lab_world))


class _SeedOnFreshInstance:
    def __init__(self, app):
        self.inner = app

    async def __call__(self, scope, receive, send):
        if (
            scope["type"] == "http"
            and scope["path"].startswith(NEEDS_HISTORY)
            and not getattr(app.state, "explicit_reset", False)
            and not records(app.state.world)
        ):
            await run_in_threadpool(_seed)
        await self.inner(scope, receive, send)


app.add_middleware(_SeedOnFreshInstance)
