"""Small injectable Docker CLI boundary for deployment operations."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable


def _tei_prompt_digest(args, env):
    # TEI accepts either a literal prefix or a named prompt. CLI overrides env.
    values = {}
    for i, arg in enumerate(args):
        flag, sep, value = arg.partition("=")
        if flag in ("--default-prompt", "--default-prompt-name"):
            values[flag[2:].replace("-", "_").upper()] = value if sep else args[i + 1]
    # Clap only reads the environment fallback for an absent option.
    for key, raw_value in env.items():
        if key not in values:
            values[key] = raw_value.decode()
    if len(values) > 1:
        raise ValueError("unverified_embedding_prompt")
    if values:
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class DockerClient:
    def container_logs(self, container: str) -> str:
        result = self.command(["docker", "logs", "--tail", "10000", container],
                              text=True, capture_output=True, check=False, timeout=30)
        if result.returncode:
            raise RuntimeError("could not archive container logs")
        return result.stdout + result.stderr

    def __init__(self, command: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.command = command

    def _run(self, args: list[str], *, input_text: str | None = None,
             env: dict[str, str] | None = None, timeout: int = 300) -> str:
        result = self.command(args, input=input_text, text=True, capture_output=True,
                              check=False, timeout=timeout, env=env)
        if result.returncode:
            raise RuntimeError(f"Docker command failed ({result.returncode}): {' '.join(args[:5])}: {result.stderr.strip()}")
        return result.stdout

    def load_image(self, archive: Path, name: str) -> str:
        self._run(["docker", "load", "-i", str(archive)])
        return self.inspect_image(name)["Id"]

    def inspect_image(self, name: str) -> dict:
        return json.loads(self._run(["docker", "image", "inspect", name]))[0]

    def info(self) -> dict:
        return json.loads(self._run(["docker", "info", "--format", "{{json .}}"] ))

    def compose_up(self, project: str, file: Path, env: dict[str, str] | None = None) -> None:
        self._run(["docker", "compose", "-p", project, "-f", str(file), "up", "-d", "--wait"], env=env)

    def compose_down(self, project: str, file: Path) -> None:
        self._run(["docker", "compose", "-p", project, "-f", str(file), "down", "-v", "--remove-orphans"])

    def compose_ps(self, project: str, file: Path, service: str) -> str:
        return self._run(["docker", "compose", "-p", project, "-f", str(file), "ps", "-q", service]).strip()

    def inspect(self, container: str) -> dict:
        return json.loads(self._run(["docker", "inspect", container]))[0]

    def tei_identity(self, container, endpoint, *, require_limits=True):
        """Bind the external TEI listener to the actual model file used by this image."""
        from urllib.parse import urlsplit

        info = self.inspect(container)
        url = urlsplit(endpoint)
        cmd = info["Config"]["Cmd"]
        path = cmd[cmd.index("--model-id") + 1]
        port = cmd[cmd.index("--port") + 1]
        bindings = info["NetworkSettings"]["Ports"][port + "/tcp"]
        limits = info["HostConfig"]
        if (path != "/opt/models/bge-m3" or info["State"]["Health"]["Status"] != "healthy"
                or (require_limits and (not limits["NanoCpus"] or not limits["Memory"]))
                or not any(b["HostIp"] == url.hostname and int(b["HostPort"]) == url.port
                           for b in bindings)):
            raise ValueError("unverified_embedding_endpoint")
        try:
            weights, model_config = self._tei_model_digests(info, path)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            raise ValueError("unverified_embedding_weights") from exc
        # Entrypoint scripts can change the router's arguments and environment.
        try:
            # Encode before crossing the text-mode CLI boundary to preserve CR/LF.
            cmdline = base64.b64decode(self._run(
                ["docker", "exec", info["Id"], "base64", "/proc/1/cmdline"])).decode()
            environ = base64.b64decode(self._run(
                ["docker", "exec", info["Id"], "base64", "/proc/1/environ"]))
            if not cmdline.endswith("\0") or (environ and not environ.endswith(b"\0")):
                raise ValueError("unverified_embedding_prompt")
            prompt_env = {}
            for item in environ.split(b"\0")[:-1]:
                key, _, value = item.partition(b"=")
                if key in (b"DEFAULT_PROMPT", b"DEFAULT_PROMPT_NAME"):
                    prompt_env[key.decode()] = value
            prompt = _tei_prompt_digest(cmdline.split("\0")[:-1], prompt_env)
        except (RuntimeError, subprocess.TimeoutExpired, UnicodeDecodeError) as exc:
            raise ValueError("unverified_embedding_prompt") from exc
        proof = dict(weights=weights, model_config=model_config, image=info["Image"],
                     cpus=limits["NanoCpus"], memory=limits["Memory"],
                     container_id=info["Id"], started_at=info["State"]["StartedAt"])
        if prompt:
            proof["default_prompt_sha256"] = prompt
        return proof

    def _tei_model_digests(self, info, path):
        """Bind the mapped weights and model inputs to the router's startup layout."""
        cmd = ["docker", "exec", info["Id"]]
        if Path(self._run([*cmd, "readlink", "/proc/1/exe"]).strip()).name != "text-embeddings-router":
            raise ValueError("unverified_embedding_weights")
        maps = self._run([*cmd, "cat", "/proc/1/maps"])
        mapped = {(row[5], row[4]) for line in maps.splitlines()
                  if len(row := line.split(maxsplit=5)) == 6 and row[5].startswith(path + "/")}
        if len(mapped) != 1:
            raise ValueError("unverified_embedding_weights")
        source, inode = mapped.pop()
        onnx = source == path + "/onnx/model.onnx_data"
        if not onnx and source != path + "/model.safetensors":
            raise ValueError("unverified_embedding_weights")
        entries = self._run([*cmd, "find", path, "-maxdepth", "2", "-printf", r"%y %p\0"])
        file_types = {entry[2:]: entry[0] for entry in entries.split("\0") if entry}
        configs = {path + "/config.json", path + "/tokenizer.json"}
        for name in file_types:
            relative = name.removeprefix(path + "/")
            if (relative in {"tokenizer_config.json", "config_sentence_transformers.json", "1_Pooling/config.json"}
                    or re.fullmatch(r"sentence_[^/]+_config\.json", relative)):
                configs.add(name)
        directories = [path]
        if path + "/1_Pooling" in file_types:
            directories.append(path + "/1_Pooling")
        weights = [source]
        if onnx:
            directories.append(path + "/onnx")
            weights = sorted(name for name in file_types if name.startswith(path + "/onnx/"))
            if (path + "/model.onnx" in file_types or path + "/onnx/model.onnx" not in weights
                    or source not in weights):
                raise ValueError("unverified_embedding_weights")
        files = weights + sorted(configs)
        if (any(file_types.get(name) != "f" for name in files)
                or any(file_types.get(name) != "d" for name in directories)):
            raise ValueError("unverified_embedding_weights")
        hashes = self._run([*cmd, "sha256sum", *files]).splitlines()
        if len(hashes) != len(files) or any(not re.fullmatch("[a-f0-9]{64}  " + re.escape(f), row)
                                           for f, row in zip(files, hashes)):
            raise ValueError("unverified_embedding_weights")
        # Directory ctimes also cover removed startup inputs, including a preferred root graph.
        # Docker emits RFC3339Nano. datetime alone truncates the last three digits.
        stamp = info["State"]["StartedAt"]
        seconds = datetime.fromisoformat(stamp).replace(microsecond=0).timestamp()
        fraction = re.search(r"\.\d+", stamp)
        started = Decimal(int(seconds)) + Decimal(fraction[0] if fraction else "0")
        stats = self._run([*cmd, "stat", "-c", "%i %.9Z", *files, *directories]).splitlines()
        if (len(stats) != len(files) + len(directories) or stats[files.index(source)].split()[0] != inode
                or any(Decimal(row.split()[1]) >= started for row in stats)):
            raise ValueError("unverified_embedding_weights")
        weights_digest = (hashes[0][:64] if not onnx else
                          hashlib.sha256("\n".join(hashes[:len(weights)]).encode()).hexdigest())
        return weights_digest, hashlib.sha256("\n".join(hashes[len(weights):]).encode()).hexdigest()

    def exec_json(self, container: str, command: list[str], input_data: object | None = None,
                  *, timeout_seconds: int = 300) -> dict:
        raw = self._run(["docker", "exec", "-i", container, *command],
                        input_text=json.dumps(input_data) if input_data is not None else None,
                        timeout=timeout_seconds)
        try:
            result = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("container verification did not return JSON") from exc
        if not isinstance(result, dict):
            raise ValueError("container verification did not return an object")
        return result

    def update_resources(self, container: str, *, cpus: float | None = None,
                         memory_mb: int | None = None) -> None:
        args = ["docker", "update"]
        if cpus is not None:
            args += ["--cpus", str(cpus)]
        if memory_mb is not None:
            args += ["--memory", f"{memory_mb}m"]
        self._run([*args, container])

    def volume_exists(self, name: str) -> bool:
        names = self._run(["docker", "volume", "ls", "-q", "--filter", f"name=^{name}$"])
        return name in names.splitlines()

    def volume_entries(self, name: str, helper_image: str) -> dict:
        script = (
            "import json,pathlib; p=pathlib.Path('/data'); "
            "m=p/'.memory-bench-golden.json'; "
            "print(json.dumps({x.name:json.loads(x.read_text()) if x==m else None "
            "for x in p.iterdir()}))"
        )
        return json.loads(self._run(["docker", "run", "--rm", "-v", f"{name}:/data:ro",
                                     "--entrypoint", "python3", helper_image, "-c", script]))

    def volume_digest(self, name: str, helper_image: str) -> str:
        from .deployment_golden import MARKER

        script = Path(__file__).with_name("deployment_volume_digest.py").resolve()
        digest = self._run(["docker", "run", "--rm", "-v", f"{name}:/data:ro",
                            "-v", f"{script}:/opt/volume_digest.py:ro", "--entrypoint", "python3",
                            helper_image, "/opt/volume_digest.py", "/data", MARKER], timeout=3600).strip()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("volume digest helper returned an invalid SHA-256")
        return digest

    def create_volume(self, name: str, *, project: str | None = None,
                      volume_key: str | None = None) -> None:
        args = ["docker", "volume", "create"]
        if project and volume_key:
            args += ["--label", f"com.docker.compose.project={project}",
                     "--label", f"com.docker.compose.volume={volume_key}"]
        self._run([*args, name])

    @contextmanager
    def claim_golden(self, name: str, helper_image: str):
        lock_name = "memory-bench-golden-" + hashlib.sha256(name.encode()).hexdigest()
        container = self._run(["docker", "create", "--name", lock_name,
                               "--label", f"memory-bench.golden-lock={name}",
                               "--entrypoint", "python3", helper_image, "-c", "pass"]).strip()
        if not container:
            raise RuntimeError("Docker did not return a Golden lock container ID")
        try:
            yield
        finally:
            self._run(["docker", "rm", container])

    def running_volume_containers(self, name: str) -> list[str]:
        return self._run(["docker", "ps", "-q", "--filter", f"volume={name}"]).splitlines()

    def attached_volume_containers(self, name: str) -> list[str]:
        return self._run(["docker", "ps", "-aq", "--filter", f"volume={name}"]).splitlines()

    def copy_volume(self, source: str, target: str, helper_image: str) -> None:
        script = (
            "set -eu; "
            "need=$(du -sk /source | cut -f1); "
            "free=$(df -Pk /target | tail -1 | awk '{print $4}'); "
            "test \"$free\" -ge \"$((need * 11 / 10))\" || "
            "{ echo 'not enough disk space to clone Golden volume' >&2; exit 1; }; "
            "cp -a /source/. /target/; sync"
        )
        self._run(["docker", "run", "--rm", "-v", f"{source}:/source:ro",
                   "-v", f"{target}:/target", "--entrypoint", "sh", helper_image, "-c", script],
                  timeout=3600)

    def write_volume_manifest(self, name: str, manifest: dict,
                              helper_image: str) -> None:
        script = ("import json,pathlib,sys; "
                  "pathlib.Path('/data/.memory-bench-golden.json').write_text("
                  "json.dumps(json.load(sys.stdin),sort_keys=True)+'\\n')")
        self._run(["docker", "run", "--rm", "-i", "-v", f"{name}:/data",
                   "--entrypoint", "python3", helper_image, "-c", script],
                  input_text=json.dumps(manifest))

    def stop_container(self, container: str) -> None:
        self._run(["docker", "stop", "-t", "120", container])

    def remove_volume(self, name: str) -> None:
        self._run(["docker", "volume", "rm", name])
