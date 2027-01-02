"""Read-only public Space liveness. These observations never establish readiness."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import subprocess
import sys

# Path, required identity field, expected liveness status.
CONTRACTS = {
    "a11oy": ("/api/health", "service", "ok"),
    "sentra": ("/healthz", "domain", "PROCESS_ALIVE"),
    "amaru": ("/healthz", "organ", "ok"),
    "rosie": ("/healthz", "organ", "ok"),
    "killinchu": ("/api/health", "service", "ok"),
}
MAX_BYTES = 65536


def unique_fields(pairs):
    obj = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("Duplicate JSON key")
        obj[name] = value
    return obj


def invalid_number(_):
    raise ValueError("Invalid JSON number")


def observe(app: str) -> str:
    path, identity, expected = CONTRACTS[app]
    # Direct TLS GET only. No redirects, environment credentials or response logging.
    conn = http.client.HTTPSConnection(f"szlholdings-{app}.hf.space", timeout=5)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                return f"HTTP_{response.status}"
            content_type = response.getheader("Content-Type", "").partition(";")[0].strip()
            if content_type.lower() != "application/json":
                return "CONTENT_TYPE"
            body = response.read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                return "BODY_TOO_LARGE"
            length = response.getheader("Content-Length")
            if length is not None and length != str(len(body)):
                return "LENGTH_MISMATCH"
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields,
                          parse_constant=invalid_number)
        if not isinstance(data, dict) or data.get(identity) != app:
            return "IDENTITY_MISMATCH"
        if data.get("status") != expected or (app == "sentra" and data.get("ok") is not True):
            return "STATUS_MISMATCH"
        return "ALIVE"
    except TimeoutError:
        return "TIMEOUT"
    except (http.client.HTTPException, OSError):
        return "TRANSPORT_ERROR"
    except (ValueError, RecursionError):
        return "INVALID_JSON"
    finally:
        conn.close()


def bounded(app: str) -> str:
    # Bound the complete exchange including DNS, TLS and slow streamed responses.
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--one", app],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, text=True,
        )
    except subprocess.TimeoutExpired:
        return "DEADLINE"
    except OSError:
        return "WORKER_FAILED"
    return result.stdout.strip() if result.returncode == 0 else "WORKER_FAILED"


def report(apps) -> int:
    passed = 0
    for app in apps:
        result = bounded(app)
        ok = result == "ALIVE"
        passed += int(ok)
        print(f"{'PASS' if ok else 'WARN'} {app} {CONTRACTS[app][0]} {result}", flush=True)
    warnings = len(apps) - passed
    print(f"HF Space liveness (advisory) PASS={passed} WARN={warnings}")
    return warnings


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--one" and args[1] in CONTRACTS:
        print(observe(args[1]))
    elif args and args[0] == "--check" and args[1:] and all(a in CONTRACTS for a in args[1:]):
        sys.exit(int(bool(report(args[1:]))))
    elif not args:
        report(CONTRACTS)
    else:
        sys.exit("Use no arguments for advisory checks or --check followed by Space names.")
