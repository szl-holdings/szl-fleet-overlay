#!/usr/bin/env python3
"""Own one disposable GitHub Actions cluster; refuse ambiguous cleanup.

The local receipt detects accidental context/resource replacement. It is not a
security boundary against an actor who can rewrite this runner's files or daemon.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


class OwnershipError(RuntimeError):
    pass


def run(*args: str, timeout: int = 30) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        # Do not print daemon inspection payloads, kubeconfig, or command stderr.
        raise OwnershipError(f"{args[0]} {args[1]} failed (exit {result.returncode})")
    return result.stdout


def require(condition: bool, message: str) -> None:
    if not condition:
        raise OwnershipError(message)


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def config() -> tuple[str, Path, Path]:
    require(os.environ.get("GITHUB_ACTIONS") == "true", "GitHub Actions runner required")
    run_id, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    require(all(re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in (run_id, attempt)),
            "Invalid run or attempt identifier")
    name = f"szl-smoke-{run_id}-{attempt}"
    require(os.environ.get("CLUSTER_NAME") == name, "Cluster name does not match this run")
    temporary = Path(os.environ.get("RUNNER_TEMP", ""))
    require(temporary.is_absolute() and temporary.is_dir(), "Absolute runner temp directory required")
    kubeconfig = temporary / f"{name}.yaml"
    require(os.environ.get("KUBECONFIG") == str(kubeconfig), "Unexpected kubeconfig path")
    return name, kubeconfig, temporary / f"{name}.ownership.json"


def docker_context() -> str:
    name = run("docker", "context", "show").strip()
    require(bool(name), "Missing Docker context")
    endpoint = run("docker", "context", "inspect", name, "--format", "{{json .Endpoints.docker}}")
    daemon = run("docker", "info", "--format", "{{.ID}}").strip()
    require(bool(daemon), "Missing Docker daemon identifier")
    values = {key: os.environ.get(key) for key in
              ("DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")}
    return digest(json.dumps([name, endpoint, daemon, values], sort_keys=True).encode())


def inspect_one(kind: str, name: str) -> dict:
    objects = json.loads(run("docker", kind, "inspect", name))
    require(isinstance(objects, list) and len(objects) == 1 and isinstance(objects[0], dict),
            f"Ambiguous {kind} inspection")
    return objects[0]


def cluster_volumes(name: str) -> list[str]:
    # k3d deletion selects all of these volumes, not just its named image volume.
    return run("docker", "volume", "ls", "--filter", "label=app=k3d",
               "--filter", f"label=k3d.cluster={name}", "--format", "{{.Name}}").splitlines()


def snapshot(name: str, kubeconfig: Path) -> dict:
    require(kubeconfig.is_file() and not kubeconfig.is_symlink(), "Missing regular kubeconfig")
    require(run("kubectl", "config", "current-context").strip() == f"k3d-{name}",
            "Kubernetes context does not match owned cluster")
    network_name = f"k3d-{name}"
    network = inspect_one("network", network_name)
    require(network.get("Name") == network_name and network.get("Driver") == "bridge"
            and network.get("Labels", {}).get("app") == "k3d", "Unexpected cluster network")
    network_id = network.get("Id", "")
    require(bool(re.fullmatch(r"[0-9a-f]{64}", network_id)), "Invalid network identifier")
    ids = run("docker", "ps", "-aq", "--no-trunc", "--filter", f"label=k3d.cluster={name}").split()
    require(len(ids) == 2 and len(set(ids)) == 2
            and all(re.fullmatch(r"[0-9a-f]{64}", item) for item in ids), "Unexpected cluster containers")
    objects = json.loads(run("docker", "container", "inspect", *ids))
    require(isinstance(objects, list) and len(objects) == 2, "Ambiguous container inspection")
    expected_names = {f"/k3d-{name}-server-0", f"/k3d-{name}-serverlb"}
    require({item.get("Name") for item in objects} == expected_names, "Unexpected container names")
    volume_name = f"k3d-{name}-images"
    for item in objects:
        labels = item.get("Config", {}).get("Labels", {}) or {}
        expected = {"app": "k3d", "k3d.cluster": name, "k3d.cluster.network": network_name,
                    "k3d.cluster.network.id": network_id, "k3d.cluster.network.external": "false",
                    "k3d.cluster.imageVolume": volume_name}
        require(all(labels.get(key) == value for key, value in expected.items()),
                "Container ownership labels differ")
        require(item.get("Id") in ids, "Container identifier differs")
        attached = item.get("NetworkSettings", {}).get("Networks", {})
        require(set(attached) == {network_name}
                and attached[network_name].get("NetworkID") == network_id, "Container network differs")
    require(set(network.get("Containers", {})) == set(ids), "Unowned member on cluster network")
    require(cluster_volumes(name) == [volume_name], "Unexpected cluster volume membership")
    volume = inspect_one("volume", volume_name)
    labels = volume.get("Labels", {}) or {}
    require(volume.get("Name") == volume_name and labels.get("app") == "k3d"
            and labels.get("k3d.cluster") == name, "Image volume ownership differs")
    return {"version": 1, "cluster": name, "docker_context": docker_context(),
            "network_id": network_id, "containers": sorted(ids),
            "volume": volume_name,
            "volume_identity": {key: volume.get(key) for key in ("CreatedAt", "Driver", "Mountpoint")},
            "kubeconfig_sha256": digest(kubeconfig.read_bytes())}


def exclusive_json(path: Path, value: dict) -> None:
    # O_EXCL rejects pre-existing files and symlinks; no shared receipt is replaced.
    with path.open("x", encoding="utf-8") as handle:
        os.chmod(path, 0o600)
        json.dump(value, handle, sort_keys=True)
        handle.write("\n")


def create() -> None:
    name, kubeconfig, receipt = config()
    require(not kubeconfig.exists() and not kubeconfig.is_symlink()
            and not receipt.exists() and not receipt.is_symlink(), "Existing local cluster state")
    clusters = json.loads(run("k3d", "cluster", "list", "-o", "json"))
    require(isinstance(clusters, list) and all(item.get("name") != name for item in clusters),
            "Cluster already exists")
    require(f"k3d-{name}" not in run("docker", "network", "ls", "--format", "{{.Name}}").splitlines(),
            "Cluster network already exists")
    require(not any(value.startswith(f"k3d-{name}-") for value in
                    run("docker", "ps", "-a", "--format", "{{.Names}}").splitlines()),
            "Cluster container already exists")
    require(f"k3d-{name}-images" not in run("docker", "volume", "ls", "--format", "{{.Name}}").splitlines(),
            "Cluster volume already exists")
    require(not cluster_volumes(name), "Pre-existing labeled cluster volume")
    before_context = docker_context()
    run("k3d", "cluster", "create", name, "-p", "80:80@server:*", "-p", "443:443@server:*",
        "--api-port", "6550", "--runtime-ulimit", "nofile=1048576:1048576",
        "--k3s-arg", "--disable=traefik@server:*",
        "--k3s-arg", "--disable=metrics-server@server:*",
        "--k3s-arg", "--disable=servicelb@server:*",
        "--image", "ghcr.io/defenseunicorns/uds-k3d/k3s:v1.35.4-k3s1",
        "--kubeconfig-update-default=false", "--kubeconfig-switch-context=false",
        "--wait", "--timeout", "5m", timeout=330)
    require(docker_context() == before_context, "Docker context changed during creation")
    contents = run("k3d", "kubeconfig", "get", name)
    with kubeconfig.open("x", encoding="utf-8") as handle:
        os.chmod(kubeconfig, 0o600)
        handle.write(contents)
    state = snapshot(name, kubeconfig)
    require(state["docker_context"] == before_context, "Docker context changed during inspection")
    exclusive_json(receipt, state)
    print("Created and recorded this run's disposable cluster")


def guard() -> dict:
    name, kubeconfig, receipt = config()
    require(receipt.is_file() and not receipt.is_symlink(), "No owned creation receipt")
    recorded = json.loads(receipt.read_text(encoding="utf-8"))
    require(snapshot(name, kubeconfig) == recorded, "Cluster ownership or context changed")
    return recorded


def delete() -> None:
    name, _, receipt = config()
    if not receipt.exists() and not receipt.is_symlink():
        print("No successful owned creation; cleanup skipped")
        return
    recorded = guard()
    run("k3d", "cluster", "delete", name, timeout=120)
    # k3d 5.8.3 can return zero while network/volume removal only logs a warning.
    # Keep the receipt until readbacks establish removal on the same daemon.
    require(docker_context() == recorded["docker_context"], "Docker context changed during cleanup")
    remaining_ids = set(run("docker", "ps", "-aq", "--no-trunc").split())
    require(not remaining_ids.intersection(recorded["containers"]), "Owned containers remain")
    require(not any(value.startswith(f"k3d-{name}-") for value in
                    run("docker", "ps", "-a", "--format", "{{.Names}}").splitlines()),
            "Cluster containers remain")
    networks = run("docker", "network", "ls", "--no-trunc", "--format", "{{.ID}} {{.Name}}").split()
    require(recorded["network_id"] not in networks and f"k3d-{name}" not in networks,
            "Cluster network remains")
    require(recorded["volume"] not in run("docker", "volume", "ls", "--format", "{{.Name}}").splitlines()
            and not cluster_volumes(name), "Cluster volumes remain")
    require(docker_context() == recorded["docker_context"], "Docker context changed during readback")
    receipt.unlink()
    print("Deleted only this run's recorded cluster; no volume prune")


def main() -> int:
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in {"create", "guard", "delete"},
                "Usage: ci_cluster.py create|guard|delete")
        {"create": create, "guard": guard, "delete": delete}[sys.argv[1]]()
        return 0
    except (OwnershipError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as error:
        # Do not display malformed external JSON or subprocess payloads.
        message = str(error) if isinstance(error, OwnershipError) else type(error).__name__
        print(f"::error::Disposable cluster operation refused: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
