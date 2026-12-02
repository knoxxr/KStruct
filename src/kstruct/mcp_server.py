"""Model Context Protocol (MCP 2025-03-26) Stdio Server for KStruct.

Run with:
    kstruct --mcp
    python3 -m kstruct.mcp_server

Exposes deterministic FEA analysis tools and KOrchestra Live Hub bidirectional sync
(notifications/twin_patch inbox + push_result_to_korchestra) with zero extra dependencies.
"""

from __future__ import annotations

import json
import sys
import urllib.request
from typing import Any

from kstruct import __version__
from kstruct.headless import inspect_kst_metadata, list_materials_summary, solve_headless

PROTOCOL_VERSION = "2025-03-26"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "mhub.info",
        "description": "Return KStruct app version, MCP capabilities, and pending KOrchestra twin patch count.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_materials",
        "description": "List built-in engineering materials (KS/ISO/EN/JIS/ASTM designations, yield/tensile strength).",
        "inputSchema": {
            "type": "object",
            "properties": {"category": {"type": "string", "description": "Optional material category filter"}},
        },
    },
    {
        "name": "inspect_project",
        "description": "Read .kst project metadata (parts, materials, fixtures, loads, mesh quality) without GUI.",
        "inputSchema": {
            "type": "object",
            "properties": {"project_path": {"type": "string"}},
            "required": ["project_path"],
        },
    },
    {
        "name": "solve_project",
        "description": "Run headless TET10 static FEA on a .kst project or built-in sample and return safety_factor, max_von_mises_mpa, max_disp_mm, verdict, and design advice.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_path": {"type": "string", "description": "Path to .kst file"},
                "sample": {"type": "string", "description": "Built-in sample name (e.g. 'bracket')"},
                "mesh": {"type": "string", "enum": ["coarse", "normal", "fine", "very_fine"]},
                "material_id": {"type": "string", "description": "Optional material override (e.g. 's235')"},
                "out_json": {"type": "string", "description": "Optional path to save JSON summary"},
                "entity_uid": {"type": "string", "description": "Optional KOrchestra shared entity UID"},
            },
        },
    },
    {
        "name": "get_twin_inbox",
        "description": "List recent notifications/twin_patch mechanical change events pushed from KOrchestra via KAgent.",
        "inputSchema": {
            "type": "object",
            "properties": {"clear": {"type": "boolean", "default": False}},
        },
    },
    {
        "name": "push_result_to_korchestra",
        "description": "Push a KStruct FEA summary into KOrchestra Live Hub layer:cae (and auto-open a blocker NCR if safety_factor < min_safety_factor).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "hub_url": {"type": "string", "description": "KOrchestra Hub base URL (e.g. http://127.0.0.1:8070)"},
                "hub_token": {"type": "string", "description": "Optional CAE/PM Bearer token"},
                "project_id": {"type": "integer"},
                "entity_uid": {"type": "string"},
                "result": {"type": "object", "description": "Result payload from solve_project"},
                "min_safety_factor": {"type": "number", "default": 2.0},
            },
            "required": ["hub_url", "project_id", "entity_uid", "result"],
        },
    },
]


class KStructMCPServer:
    """Stateful JSON-RPC 2.0 MCP handler with KOrchestra twin_patch inbox."""

    def __init__(self) -> None:
        self.twin_inbox: list[dict[str, Any]] = []

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method", "")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications (no id -> no response)
        if method == "notifications/twin_patch":
            if isinstance(params, dict):
                self.twin_inbox.append(params)
                if len(self.twin_inbox) > 100:
                    self.twin_inbox = self.twin_inbox[-100:]
            return None
        if req_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "serverInfo": {"name": "kstruct-mcp", "version": __version__},
                    "capabilities": {"tools": {"listChanged": False}},
                },
            }

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            args = params.get("arguments") or {}
            try:
                data = self._dispatch_tool(tool_name, args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": False,
                        "structuredContent": data,
                        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": str(exc)}],
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "mhub.info":
            return {
                "app": "kstruct",
                "version": __version__,
                "capabilities": ["fea_static", "materials", "kst_inspect", "korchestra_sync"],
                "pending_twin_patches": len(self.twin_inbox),
            }

        if name == "list_materials":
            mats = list_materials_summary(category=args.get("category"))
            return {"count": len(mats), "materials": mats}

        if name == "inspect_project":
            return inspect_kst_metadata(args["project_path"])

        if name == "solve_project":
            res = solve_headless(
                project_path=args.get("project_path"),
                sample=args.get("sample"),
                mesh_quality=args.get("mesh"),
                material_id=args.get("material_id"),
                out_json=args.get("out_json"),
            )
            if args.get("entity_uid"):
                res["entity_uid"] = args["entity_uid"]
            return res

        if name == "get_twin_inbox":
            items = list(self.twin_inbox)
            if args.get("clear"):
                self.twin_inbox.clear()
            return {"count": len(items), "patches": items}

        if name == "push_result_to_korchestra":
            return _push_to_korchestra(
                hub_url=str(args["hub_url"]),
                hub_token=str(args.get("hub_token", "")),
                project_id=int(args["project_id"]),
                entity_uid=str(args["entity_uid"]),
                result=dict(args["result"]),
                min_sf=float(args.get("min_safety_factor", 2.0)),
            )

        raise ValueError(f"Unknown tool: {name}")


def _post_korchestra_mcp(hub_url: str, hub_token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    url = hub_url.rstrip("/") + "/mcp/cae"
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if hub_token:
        headers["Authorization"] = f"Bearer {hub_token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _push_to_korchestra(
    *,
    hub_url: str,
    hub_token: str,
    project_id: int,
    entity_uid: str,
    result: dict[str, Any],
    min_sf: float,
) -> dict[str, Any]:
    patch_resp = _post_korchestra_mcp(
        hub_url,
        hub_token,
        "twin.patch_layer",
        {
            "project_id": project_id,
            "entity_uid": entity_uid,
            "layer": "cae",
            "patch": {
                "safety_factor": result.get("safety_factor"),
                "max_von_mises_mpa": result.get("max_von_mises_mpa"),
                "max_disp_mm": result.get("max_disp_mm"),
                "verdict": result.get("verdict"),
                "headline": result.get("headline", ""),
            },
        },
    )

    ncr_resp = None
    sf = result.get("safety_factor")
    if isinstance(sf, (int, float)) and sf < min_sf:
        ncr_resp = _post_korchestra_mcp(
            hub_url,
            hub_token,
            "workflow.open_ncr",
            {
                "project_id": project_id,
                "kind": "NCR",
                "severity": "blocker",
                "to_dept": "DESIGN",
                "target_entity": entity_uid,
                "title": f"KStruct 안전율 {sf:.2f} 기준({min_sf:.2f}) 미달",
                "payload": result,
            },
        )

    return {"ok": True, "layer_patch": patch_resp, "ncr": ncr_resp}


def run_stdio_server() -> int:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdin/stdout."""
    server = KStructMCPServer()
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = server.handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(run_stdio_server())
