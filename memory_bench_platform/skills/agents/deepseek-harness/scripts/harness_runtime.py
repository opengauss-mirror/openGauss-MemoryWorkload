"""SDK checks and optional per-turn plugin dispatch for DeepSeek Harness."""
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Callable
from importlib import import_module

from memory_bench_platform.loader import load_agent_skill, load_memory_plugin_skill
from memory_bench_platform.paths import SKILLS_ROOT
from memory_bench_platform.versioning import checked_sdk_version


@dataclass
class Turn:
    patches: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    receipt: dict | None = None
    message: str | None = None
    on_completed: Callable | None = None
    sdk_options: dict = field(default_factory=dict)


class ConfigurationError(ValueError):
    code = "HARNESS_CONFIGURATION"
    category = "configuration"


def harness_sdk():
    agent = load_agent_skill(SKILLS_ROOT, "deepseek-harness")
    try:
        return agent, checked_sdk_version(agent)
    except ValueError as exc:
        raise ConfigurationError(str(exc)) from exc


def load_binding(plugin_id):
    if not isinstance(plugin_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", plugin_id):
        raise ConfigurationError("Invalid Harness plugin ID")
    plugin = load_memory_plugin_skill(SKILLS_ROOT, plugin_id)
    if plugin.id != plugin_id or plugin.agent != "deepseek-harness":
        raise ConfigurationError("Unexpected Harness plugin binding")
    return plugin


def plugin_adapter(plugin):
    return import_module(f"skills.memory_plugins.{plugin.id}.scripts.native_turn")


def native_turn(request, root):
    meta = request.get("metadata", {})
    if meta.get("memory_integration") != "agent_plugin":
        return nullcontext(Turn())
    plugin = load_binding(meta.get("memory_plugin_id"))
    return plugin_adapter(plugin).native_turn(request, root, plugin)
