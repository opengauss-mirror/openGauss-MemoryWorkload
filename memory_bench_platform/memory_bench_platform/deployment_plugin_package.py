"""Prepare a pinned upstream npm package in the exact Agent image."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import uuid


def install_npm_plugin(spec, image: str, directory: Path, command=None) -> Path:
    command = command or subprocess.run
    directory.mkdir(parents=True, mode=0o700)
    package = directory / "node_modules" / spec.name
    name = "memory-bench-npm-" + uuid.uuid4().hex
    # Keep diagnostics outside the owned deployment directory: rollback removes it.
    log_dir = Path.cwd() / "runs" / "plugin-preparation"
    log_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    log = log_dir / (name + ".log")
    argv = ["docker", "run", "--rm", "--pull=never", "--name", name,
            "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
            "--network", spec.network, "--mount", f"type=bind,source={directory.resolve()},target=/install",
            "--entrypoint", "npm", image, "install", "--prefix", "/install",
            "--install-strategy=nested", "--omit=dev", "--no-audit", "--no-fund"]
    if spec.legacy_peer_deps:
        argv.append("--legacy-peer-deps")
    argv.append(f"{spec.name}@{spec.version}")
    # The package and its dependencies are kept with the owned deployment;
    # existing adapter provenance and immutable package copies still apply.
    with log.open("w") as output:
        log.chmod(0o600)
        try:
            result = command(argv, stdout=output, stderr=subprocess.STDOUT,
                             check=False, timeout=spec.timeout_seconds)
            if result.returncode:
                raise RuntimeError(f"Official npm plugin installation failed; inspect {log}")
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Official npm plugin installation timed out; inspect {log}") from None
        finally:
            # Killing a Docker CLI on timeout does not necessarily stop its container.
            try:
                command(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, check=False, timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass
    try:
        installed = json.loads((package / "package.json").read_text())
    except (OSError, ValueError):
        raise RuntimeError(f"Installed npm plugin metadata unavailable; inspect {log}") from None
    if installed.get("name") != spec.name or installed.get("version") != spec.version:
        raise RuntimeError("Installed npm plugin does not match the pinned name/version")
    if not (package / "openclaw.plugin.json").is_file():
        raise RuntimeError("Installed npm package has no openclaw.plugin.json")
    return package.resolve()
