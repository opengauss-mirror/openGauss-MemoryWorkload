from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

MIN_PLUGIN_VERSION = (2026, 4, 8)


def parse_version(version_text: str) -> str | None:
    # The CLI may decorate a package version with a name and build hash.
    match = re.fullmatch(
        r"(?:OpenClaw\s+)?v?(\d+\.\d+\.\d+(?:[-+.][\w.-]+)*)(?:\s+\([^)]+\))?",
        version_text.strip(), re.IGNORECASE,
    )
    return match[1] if match else None


def parse_version_tuple(version_text: str) -> tuple[int, int, int] | None:
    version = parse_version(version_text)
    if not version:
        return None
    major, minor, patch = re.split(r"[-+.]", version)[:3]
    return int(major), int(minor), int(patch)


def version_gte(left: tuple[int, int, int] | None, right: tuple[int, int, int]) -> bool:
    if left is None:
        return False
    return left >= right


def resolve_openclaw_bin() -> str | None:
    custom = os.environ.get("OPENCLAW_BIN")
    if custom:
        return custom
    return shutil.which("openclaw")


def main() -> None:
    binary = resolve_openclaw_bin()
    if not binary:
        print(json.dumps({"status": "missing", "binary": None}, ensure_ascii=False))
        return
    version = subprocess.run([binary, "--version"], text=True, capture_output=True, timeout=15)
    parsed_version = parse_version_tuple(version.stdout)
    try:
        health = subprocess.run([binary, "health"], text=True, capture_output=True, timeout=15)
        health_payload = {
            "health_exit_code": health.returncode,
            "health_stdout": health.stdout.strip(),
            "health_stderr": health.stderr.strip(),
            "health_timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        health_payload = {
            "health_exit_code": None,
            "health_stdout": (exc.stdout or "").strip(),
            "health_stderr": (exc.stderr or "").strip(),
            "health_timeout": True,
        }
    try:
        plugin_status = subprocess.run(
            [binary, "openviking", "status", "--json"],
            text=True,
            capture_output=True,
            timeout=8,
        )
        plugin_payload = {
            "plugin_status_exit_code": plugin_status.returncode,
            "plugin_status_stdout": plugin_status.stdout.strip(),
            "plugin_status_stderr": plugin_status.stderr.strip(),
            "plugin_status_timeout": False,
        }
    except subprocess.TimeoutExpired as exc:
        plugin_payload = {
            "plugin_status_exit_code": None,
            "plugin_status_stdout": (exc.stdout or "").strip(),
            "plugin_status_stderr": (exc.stderr or "").strip(),
            "plugin_status_timeout": True,
        }
    print(
        json.dumps(
            {
                "status": "ok",
                "binary": binary,
                "version_exit_code": version.returncode,
                "version_stdout": version.stdout.strip(),
                "required_min_version": ".".join(str(x) for x in MIN_PLUGIN_VERSION),
                "parsed_version": None if parsed_version is None else ".".join(str(x) for x in parsed_version),
                "plugin_version_supported": version_gte(parsed_version, MIN_PLUGIN_VERSION),
                **health_payload,
                **plugin_payload,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
