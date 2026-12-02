"""Unit tests for KStruct headless CLI and MCP server (runnable without GUI/OpenCASCADE)."""

from __future__ import annotations

import http.server
import json
import threading
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from kstruct.headless import inspect_kst_metadata
from kstruct.mcp_server import KStructMCPServer


class TestKStructMCPAndHeadless(unittest.TestCase):
    def test_initialize_tools_and_materials(self) -> None:
        srv = KStructMCPServer()
        init = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init is not None
        self.assertEqual(init["result"]["serverInfo"]["name"], "kstruct-mcp")

        listed = srv.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert listed is not None
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertTrue(
            {"mhub.info", "list_materials", "inspect_project", "solve_project", "get_twin_inbox", "push_result_to_korchestra"}.issubset(names)
        )

        mats = srv.handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_materials", "arguments": {}}}
        )
        assert mats is not None
        sc = mats["result"]["structuredContent"]
        self.assertGreaterEqual(sc["count"], 15)
        self.assertTrue(any(m["id"] == "s235" for m in sc["materials"]))

    def test_inspect_kst_and_twin_patch_inbox(self) -> None:
        srv = KStructMCPServer()
        with TemporaryDirectory() as td:
            kst = Path(td) / "bracket.kst"
            with zipfile.ZipFile(kst, "w") as zf:
                zf.writestr(
                    "project.json",
                    json.dumps(
                        {
                            "format": "kstruct",
                            "version": 2,
                            "mesh_quality": "coarse",
                            "parts": [{"id": 0, "name": "bracket", "material_id": "s235"}],
                            "fixtures": [{}],
                            "loads": [{}],
                        }
                    ),
                )
            meta = inspect_kst_metadata(kst)
            self.assertEqual(meta["mesh_quality"], "coarse")
            self.assertEqual(meta["fixture_count"], 1)

            resp = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "inspect_project", "arguments": {"project_path": str(kst)}},
                }
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])

        # Receive KOrchestra notifications/twin_patch (notification returns None)
        no_resp = srv.handle_message(
            {
                "jsonrpc": "2.0",
                "method": "notifications/twin_patch",
                "params": {"seq": 9, "entity_uid": "ent:brk_01", "layer": "mech", "op": "patch"},
            }
        )
        self.assertIsNone(no_resp)

        inbox = srv.handle_message(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "get_twin_inbox", "arguments": {"clear": True}}}
        )
        assert inbox is not None
        self.assertEqual(inbox["result"]["structuredContent"]["count"], 1)
        self.assertEqual(inbox["result"]["structuredContent"]["patches"][0]["entity_uid"], "ent:brk_01")

    def test_solve_project_and_push_to_korchestra_with_auto_ncr(self) -> None:
        srv = KStructMCPServer()
        fake_res = {
            "safety_factor": 1.35,
            "max_von_mises_mpa": 174.1,
            "max_disp_mm": 0.31,
            "verdict": "fail",
            "headline": "위험 (안전율 1.35)",
        }
        with patch("kstruct.mcp_server.solve_headless", return_value=dict(fake_res)):
            solved = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "solve_project", "arguments": {"sample": "bracket", "entity_uid": "ent:brk_01"}},
                }
            )
            assert solved is not None
            self.assertEqual(solved["result"]["structuredContent"]["safety_factor"], 1.35)

        received_tools: list[str] = []

        class MockHub(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received_tools.append(body["params"]["name"])
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode("utf-8"))

            def log_message(self, format: str, *args: object) -> None:
                return

        httpd = http.server.HTTPServer(("127.0.0.1", 0), MockHub)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{httpd.server_port}"
            pushed = srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "push_result_to_korchestra",
                        "arguments": {
                            "hub_url": url,
                            "project_id": 1,
                            "entity_uid": "ent:brk_01",
                            "result": fake_res,
                            "min_safety_factor": 2.0,
                        },
                    },
                }
            )
            assert pushed is not None
            self.assertFalse(pushed["result"]["isError"])
            self.assertEqual(received_tools, ["twin.patch_layer", "workflow.open_ncr"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
