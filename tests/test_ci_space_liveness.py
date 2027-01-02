"""Offline controls for the advisory public Space probes."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_space_liveness as checks
sys.path.pop(0)


class PublicLivenessTests(unittest.TestCase):
    def run_probe(self, app, body, status=200, kind="application/json", size=None):
        reply = MagicMock()
        reply.status = status
        reply.getheader.side_effect = {"Content-Type": kind, "Content-Length": size}.get
        reply.read.return_value = body
        with patch.object(checks.http.client, "HTTPSConnection") as tls:
            conn = tls.return_value
            conn.getresponse.return_value.__enter__.return_value = reply
            result = checks.observe(app)
            tls.assert_called_once_with(f"szlholdings-{app}.hf.space", timeout=5)
            conn.request.assert_called_once_with("GET", checks.CONTRACTS[app][0],
                                                 headers={"Accept": "application/json"})
            conn.close.assert_called_once()
        if status == 200 and kind.lower().split(";")[0] == "application/json":
            reply.read.assert_called_once_with(checks.MAX_BYTES + 1)
        else:
            reply.read.assert_not_called()
        return result

    def test_all_five_routes_and_shapes(self):
        cases = {
            "a11oy": ("/api/health", {"status": "ok", "service": "a11oy"}),
            "killinchu": ("/api/health", {"status": "ok", "service": "killinchu"}),
            "amaru": ("/healthz", {"status": "ok", "organ": "amaru"}),
            "rosie": ("/healthz", {"status": "ok", "organ": "rosie"}),
            "sentra": ("/healthz", {"status": "PROCESS_ALIVE", "domain": "sentra",
                                   "ok": True, "production_ready": False}),
        }
        self.assertEqual(set(cases), set(checks.CONTRACTS))
        for app, (path, data) in cases.items():
            with self.subTest(app=app):
                self.assertEqual(checks.CONTRACTS[app][0], path)
                body = json.dumps(data).encode()
                self.assertEqual(self.run_probe(app, body, kind="Application/JSON; charset=utf-8",
                                                size=str(len(body))), "ALIVE")
                data["status"] = "degraded"
                self.assertEqual(self.run_probe(app, json.dumps(data).encode()), "STATUS_MISMATCH")

    def test_status_and_identity_are_typed_and_bound(self):
        for value in [None, 1, "true", False]:
            raw = json.dumps({"status": "PROCESS_ALIVE", "domain": "sentra", "ok": value})
            self.assertEqual(self.run_probe("sentra", raw.encode()), "STATUS_MISMATCH")
        for raw in [b'[]', b'null', b'{"status":"ok"}', b'{"organ":"rosie","status":"ok"}']:
            self.assertEqual(self.run_probe("amaru", raw), "IDENTITY_MISMATCH")

    def test_status_codes_non_json_malformed_and_oversized_bodies(self):
        for code in (204, 301, 401, 404, 429, 503):
            self.assertEqual(self.run_probe("amaru", b"private", status=code), f"HTTP_{code}")
        self.assertEqual(self.run_probe("amaru", b"page", kind="text/html"), "CONTENT_TYPE")
        self.assertEqual(self.run_probe("amaru", b"{}", size="20"), "LENGTH_MISMATCH")
        self.assertEqual(self.run_probe("amaru", bytes(checks.MAX_BYTES + 1)), "BODY_TOO_LARGE")
        for body in (b"not JSON", b'{"status":"fail","status":"ok"}', b'{"x":NaN}', bytes([255])):
            self.assertEqual(self.run_probe("amaru", body), "INVALID_JSON")

    def test_transport_and_hard_timeouts(self):
        with patch.object(checks.http.client, "HTTPSConnection") as tls:
            tls.return_value.request.side_effect = [OSError("private"), TimeoutError("private")]
            self.assertEqual(checks.observe("sentra"), "TRANSPORT_ERROR")
            self.assertEqual(checks.observe("sentra"), "TIMEOUT")
        with patch.object(checks.subprocess, "run", side_effect=subprocess.TimeoutExpired("private", 10)) as run:
            self.assertEqual(checks.bounded("sentra"), "DEADLINE")
            self.assertEqual(run.call_args.kwargs["timeout"], 10)
        with patch.object(checks.subprocess, "run", return_value=subprocess.CompletedProcess([], 7, "private")):
            self.assertEqual(checks.bounded("sentra"), "WORKER_FAILED")

    def test_one_result_per_target_and_warning_totals(self):
        out = io.StringIO()
        with patch.object(checks, "bounded", side_effect=["ALIVE", "HTTP_404", "ALIVE", "TIMEOUT", "ALIVE"]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(checks.report(checks.CONTRACTS), 2)
        self.assertEqual(len(out.getvalue().splitlines()), 6)
        self.assertIn("WARN sentra /healthz HTTP_404", out.getvalue())
        self.assertNotIn("404ERR", out.getvalue())
        self.assertIn("PASS=3 WARN=2", out.getvalue())

    def test_workflow_is_advisory_and_preserves_required_gates(self):
        workflow = ROOT / ".github/workflows/k3d-smoke.yml"
        if ROOT.name == "fleet-overlay":
            workflow = ROOT.parent / ".github/workflows/fleet-overlay-smoke.yml"
        jobs = yaml.safe_load(workflow.read_text())["jobs"]
        steps = jobs["public-smoke"]["steps"]
        live = next(s for s in steps if "ci_space_liveness.py" in s.get("run", ""))
        self.assertEqual(live["run"].strip(), "python3 -I -B scripts/ci_space_liveness.py")
        self.assertEqual(live["timeout-minutes"], 2)
        self.assertEqual(live["if"], "steps.zarf-init.outcome == 'success'")
        gate = next(s for s in steps if s["name"] == "Require verified in-cluster bootstrap")
        self.assertEqual(gate["if"], "always()")
        self.assertFalse(gate.get("continue-on-error", False))
        self.assertNotIn("ci_space_liveness", gate["run"])
        self.assertIn("private-dcp-proof", jobs)


if __name__ == "__main__":
    unittest.main()
