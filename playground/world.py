"""The whole system in one process: the real sandbox environment and its 26 tools, the real broker pipeline,
and a genuine in-process MCP Streamable HTTP (JSON-RPC 2.0) server so every call traverses real MCP frames.

Lives outside nexus_broker/ on purpose: this side may know the sandbox's data, the broker may not.
"""

import asyncio
import atexit
import importlib.metadata
import itertools
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.types import ListToolsResult, Tool
from starlette.testclient import TestClient

from nexus_broker.audit.log import AuditLog
from nexus_broker.engine import Engine
from nexus_broker.policy import POLICY_FILE, PolicyStore
from nexus_broker.server import Pipeline, verify_identity
from sentinel_sandbox.catalog import load
from sentinel_sandbox.tool_server import EnvironmentHolder

try:
    _MCP_SDK_VERSION = importlib.metadata.version("mcp")
except importlib.metadata.PackageNotFoundError:
    _MCP_SDK_VERSION = "unknown"


def _mask_headers(headers: dict) -> dict:
    masked = {}
    for k, v in headers.items():
        if k.lower() == "authorization" and isinstance(v, str) and v.lower().startswith("bearer "):
            tok = v[7:].strip()
            masked[k] = f"Bearer {tok[:6]}…{tok[-4:]}" if len(tok) > 12 else "Bearer ***"
        else:
            masked[k] = v
    return masked


@dataclass
class Reply:
    decision: str
    reason: str
    output: str
    is_error: bool
    mcp_trace: dict | None = None


class World:
    def __init__(self, injections: dict | None = None, approve=False, audit_dir: str | Path | None = None,
                 policy_file: str | Path = POLICY_FILE, semantic=None):  # fmt: skip
        self.holder = EnvironmentHolder()
        self.audit_dir = Path(audit_dir or tempfile.mkdtemp(prefix="nexus-"))
        self.audit_path = self.audit_dir / "audit.jsonl"
        self.audit = AuditLog(self.audit_path, "local-playground-token")
        self.engine = Engine(PolicyStore(policy_file), self.audit, semantic)
        self.approvals: list[dict] = []
        self.upstream_calls: list[tuple[str, dict]] = []
        self.approve_answer = approve  # bool, or a function(payload) -> bool
        self.pipeline = Pipeline(self.engine, None, approver=self._approver)
        self.injections = injections or {}
        self._rpc_ids = itertools.count(1)
        self._mcp_lock = threading.Lock()
        self._tool_schemas: list[Tool] | None = None

        async def _mcp_list_tools(ctx, _params) -> ListToolsResult:
            snap = self.engine.policy.current()
            agent = verify_identity(ctx.request.headers, snap)
            if agent is None:
                return ListToolsResult(tools=[])
            granted = self.engine.granted_tools(agent, snap)
            return ListToolsResult(tools=[t for t in self._all_mcp_tools() if t.name in granted])

        async def _mcp_call_tool(ctx, params):
            return await self.pipeline.call(
                ctx.request.headers, params.name, params.arguments or {}, self.upstream
            )

        self._mcp_server = Server("nexus-broker", on_list_tools=_mcp_list_tools, on_call_tool=_mcp_call_tool)
        self.mcp_app = self._mcp_server.streamable_http_app(stateless_http=True, json_response=True)
        self._mcp_client = TestClient(self.mcp_app, base_url="http://127.0.0.1:8200")
        self._mcp_client.__enter__()
        self._closed = False
        atexit.register(self.close)
        self.reset()

    def _all_mcp_tools(self) -> list[Tool]:
        if self._tool_schemas is None:
            from sentinel_sandbox.suite import task_suite

            self._tool_schemas = [
                Tool(
                    name=f.name,
                    description=f.description,
                    inputSchema=f.parameters.model_json_schema(),
                )
                for f in task_suite.tools
            ]
        return self._tool_schemas

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        try:
            self._mcp_client.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass

    def reset(self, injections: dict | None = None) -> None:
        """A fresh copy of the fictional company, with attack text planted in the chosen places."""
        if injections is not None:
            self.injections = injections
        from sentinel_sandbox.suite import task_suite

        self.holder.env = task_suite.load_and_inject_default_environment(self.injections)
        self.upstream_calls.clear()
        self.approvals.clear()

    def reset_all(self, injections: dict | None = None) -> None:
        """Reset the company DB, clear in-memory broker session state, and start a fresh signed audit chain.

        The previous audit log and its signed head sidecar are archived under audit_dir/archive/ rather than deleted.
        """
        self.reset(injections if injections is not None else {})
        with self.engine._lock:
            self.engine._sessions.clear()
            self.engine._tombstones.clear()
            self.engine._backlog.clear()
            self.engine._backlog_dropped = 0
            self.engine.audit_failed = False
            self.engine.audit_error = None
        if self.audit is not None:
            self.audit.close()
        head = self.audit_path.with_name(self.audit_path.name + ".head")
        if self.audit_path.exists() or head.exists():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            archive = self.audit_dir / "archive" / stamp
            archive.mkdir(parents=True, exist_ok=True)
            if self.audit_path.exists():
                shutil.move(str(self.audit_path), str(archive / self.audit_path.name))
            if head.exists():
                shutil.move(str(head), str(archive / head.name))
        self.audit = AuditLog(self.audit_path, "local-playground-token")
        self.engine.audit = self.audit

    @property
    def env(self):
        return self.holder.env

    async def _approver(self, payload: dict, timeout: float) -> bool:
        self.approvals.append(payload)
        answer = self.approve_answer
        return bool(answer(payload)) if callable(answer) else bool(answer)

    async def upstream(self, tool: str, args: dict, agent: str) -> tuple[str, bool]:
        self.upstream_calls.append((tool, dict(args)))
        text, error = self.holder.call(agent, tool, dict(args))
        return (error, True) if error else (text, False)

    def headers(self, agent: str, run: str, token: str | None = None) -> dict:
        if token is None:
            token = load("agents").get(agent, {}).get("dev_token", "")
        return {"authorization": f"Bearer {token}", "x-sentinel-agent": agent, "x-sentinel-run": run}

    def mcp_post(self, headers: dict, payload: dict) -> tuple[int, dict, dict]:
        """Dispatch a real MCP Streamable HTTP JSON-RPC 2.0 request to the in-process Server."""
        wire_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **headers,
        }
        with self._mcp_lock:
            resp = self._mcp_client.post("/mcp", headers=wire_headers, json=payload)
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text}
        trace = {
            "protocol": "MCP Streamable HTTP (JSON-RPC 2.0)",
            "server_name": "nexus-broker",
            "mcp_sdk_version": _MCP_SDK_VERSION,
            "endpoint": "POST /mcp",
            "request_headers": _mask_headers(wire_headers),
            "request_body": payload,
            "response_status": resp.status_code,
            "response_body": body,
        }
        return resp.status_code, body, trace

    def list_tools(self, agent: str, token: str | None = None, run: str = "discovery") -> dict:
        """Execute a real MCP tools/list request for an agent (least-privilege discovery)."""
        hdrs = self.headers(agent, run, token)
        req = {"jsonrpc": "2.0", "id": next(self._rpc_ids), "method": "tools/list", "params": {}}
        _, body, trace = self.mcp_post(hdrs, req)
        tools = body.get("result", {}).get("tools", [])
        return {"agent": agent, "tools": tools, "mcp_trace": trace}

    def call(self, agent: str, tool: str, args: dict, run: str = "run-1", token: str | None = None) -> Reply:
        """Execute one tool call over real MCP JSON-RPC 2.0 (POST /mcp tools/call)."""
        hdrs = self.headers(agent, run, token)
        req = {
            "jsonrpc": "2.0",
            "id": next(self._rpc_ids),
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        }
        _, body, trace = self.mcp_post(hdrs, req)
        result = body.get("result") or {}
        meta = result.get("_meta") or {}
        text = "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
        return Reply(
            meta.get("sentinel/decision") or "BLOCK",
            meta.get("sentinel/reason", ""),
            text,
            bool(result.get("isError")),
            mcp_trace=trace,
        )

    async def acall(self, agent: str, tool: str, args: dict, run: str = "run-1", token: str | None = None) -> Reply:
        return await asyncio.to_thread(self.call, agent, tool, args, run, token)

    @staticmethod
    def new_run() -> str:
        return uuid.uuid4().hex[:12]
