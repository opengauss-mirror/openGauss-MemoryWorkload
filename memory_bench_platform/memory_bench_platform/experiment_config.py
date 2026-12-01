"""Configuration-only front end to the existing native and deployment runners."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .deployment_env import deployment_environment, expand_environment


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunOptions(StrictModel):
    benchmark: str = Field(min_length=1)
    agent: str = Field(min_length=1)
    memory_backend: str = Field(min_length=1)
    memory_integration: str = "backend_direct"
    data_path: str = Field(min_length=1)
    entrypoint: str | None = None
    sample_runtime_config: str | None = None
    run_id: str | None = None
    sample_concurrency: int | None = Field(default=None, gt=0, strict=True)
    qa_concurrency: int | None = Field(default=None, gt=0, strict=True)
    qa_per_sample: int | None = Field(default=None, gt=0, strict=True)
    judge_concurrency: int | None = Field(default=None, gt=0, strict=True)


class DeploymentReference(StrictModel):
    config: str = Field(min_length=1)


class ExperimentConfig(StrictModel):
    schema_: str = Field(alias="schema")
    env_file: str | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    run: RunOptions | None = None
    deployment: DeploymentReference | None = None


def _read(path: Path):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError("Invalid experiment YAML syntax") from None


def is_experiment(path: Path) -> bool:
    raw = _read(path)
    return isinstance(raw, dict) and raw.get("schema") == "experiment/1"


def _path(root: Path, value: str) -> str:
    resolved = (root / value).resolve()
    if not resolved.is_file():
        raise ValueError(f"missing experiment input file: {resolved}")
    return str(resolved)


@contextmanager
def configured_command(path: Path, command: str):
    """Yield ordinary CLI argv; restore the caller environment on every exit."""
    path = path.resolve()
    raw = _read(path)
    if not isinstance(raw, dict):
        raise ValueError("Expected an experiment/1 mapping")
    defaults = raw.get("environment", {})
    if not isinstance(defaults, dict):
        raise ValueError("Invalid experiment/1 configuration; check fields and types")
    for key, value in defaults.items():
        if not isinstance(key, str) or not key or "=" in key or "\0" in key:
            raise ValueError("Invalid environment variable name")
        if not isinstance(value, str):
            raise ValueError("Invalid experiment/1 configuration; check fields and types")

    with ExitStack() as stack:
        stack.enter_context(deployment_environment(path))
        deployment = raw.get("deployment")
        if command == "experiment" and raw.get("run") is None and isinstance(deployment, dict):
            reference = deployment.get("config")
            if isinstance(reference, str) and reference:
                # Resolve the reference before reading the selected deployment's dotenv.
                def lookup_reference(key):
                    if key in os.environ:
                        return os.environ[key]
                    if key in defaults:
                        return expand_environment(defaults[key])
                    return None

                reference = expand_environment(reference, lookup=lookup_reference)
                if not isinstance(reference, str) or not reference:
                    raise ValueError("Invalid deployment.config path")
                target = Path(_path(path.parent, reference))
                document = _read(target)
                if not isinstance(document, dict) or document.get("schema") != "deployment/1":
                    raise ValueError("deployment.config must reference a deployment/1 file")
                stack.enter_context(deployment_environment(target))
                raw = {**raw, "deployment": {**deployment, "config": str(target)}}

        # Resolve defaults against the higher-priority inputs before installing them.
        resolved_defaults = {
            key: expand_environment(value) for key, value in defaults.items()
            if key not in os.environ
        }
        if any(not isinstance(value, str) or "\0" in value for value in resolved_defaults.values()):
            raise ValueError("Invalid experiment/1 configuration; check fields and types")
        for key, value in resolved_defaults.items():
            os.environ[key] = value
            stack.callback(os.environ.pop, key, None)

        # Skip fields that were already consumed to build the effective environment.
        expanded = {key: expand_environment(value) for key, value in raw.items()
                    if key not in {"environment", "env_file", "deployment"}}
        expanded.update({key: raw[key] for key in ("env_file", "deployment") if key in raw})
        try:
            config = ExperimentConfig.model_validate(expanded)
        except ValidationError:
            raise ValueError("Invalid experiment/1 configuration; check fields and types") from None
        if config.schema_ != "experiment/1":
            raise ValueError("Expected schema: experiment/1")
        if (config.run is None) == (config.deployment is None):
            raise ValueError("Specify exactly one of run or deployment")
        if command == "run" and config.deployment:
            raise ValueError("Use experiment for a deployment reference; run never deploys services")
        if command == "experiment" and config.run:
            raise ValueError("Use run for existing services")
        if config.deployment:
            yield ["experiment", "--config", config.deployment.config]
        else:
            options = config.run.model_dump(exclude_none=True)
            if options["memory_integration"] not in {"backend_direct", "agent_plugin"}:
                raise ValueError("Unknown memory_integration")
            for key in ("data_path", "sample_runtime_config"):
                if key in options:
                    options[key] = _path(path.parent, options[key])
            argv = ["run"]
            for key, value in options.items():
                argv.extend(["--" + key.replace("_", "-"), str(value)])
            yield argv
