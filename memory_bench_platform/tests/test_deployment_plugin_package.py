import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from memory_bench_platform.deployment_config import NpmPlugin, PluginRuntime
from memory_bench_platform.deployment_plugin_package import install_npm_plugin


@pytest.fixture(autouse=True)
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def test_install_in_agent_image_and_verify_package(tmp_path):
    tmp_path = tmp_path / "install"
    spec = NpmPlugin(name="@vendor/plugin", version="1.2.3", network="host")
    calls = []
    def command(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "run":
            p = tmp_path / "node_modules/@vendor/plugin"
            p.mkdir(parents=True)
            (p / "package.json").write_text(json.dumps({"name": spec.name, "version": spec.version}))
            (p / "openclaw.plugin.json").write_text("{}")
        return SimpleNamespace(returncode=0)
    assert install_npm_plugin(spec, "agent:pinned", tmp_path, command) == tmp_path / "node_modules/@vendor/plugin"
    args = calls[0]
    assert args[args.index("--network") + 1] == "host"
    assert args[args.index("--entrypoint") + 2] == "agent:pinned"
    assert args[-1] == "@vendor/plugin@1.2.3"
    assert "--pull=never" in args
    assert calls[-1][:3] == ["docker", "rm", "-f"]


@pytest.mark.parametrize("failure", ["nonzero", "timeout", "metadata"])
def test_failed_install_cleanup(tmp_path, failure):
    tmp_path = tmp_path / "install"
    calls = []
    def command(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "run":
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            if failure == "nonzero":
                return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)
    with pytest.raises(RuntimeError):
        install_npm_plugin(NpmPlugin(name="plugin", version="1.2.3"), "agent", tmp_path, command)
    assert calls[-1][:3] == ["docker", "rm", "-f"]


@pytest.mark.parametrize("name,version", [
    ("plugin", "latest"), ("plugin", "^1.2.3"), ("../bad", "1.2.3"), ("--flag", "1.2.3")])
def test_pins_only(name, version):
    with pytest.raises(ValidationError):
        NpmPlugin(name=name, version=version)


def test_mutually_exclusive_sources():
    with pytest.raises(ValidationError):
        PluginRuntime(source_config="config.json", upstream_plugin="vendor/plugin",
                      npm_package={"name": "plugin", "version": "1.2.3"})


def test_multiple_gateways_install_once(tmp_path, monkeypatch):
    from memory_bench_platform import deployment_plugins as bridge
    from memory_bench_platform import deployment_plugin_package as packages
    script = tmp_path / "adapter.py"
    script.write_text("# test adapter")
    installed = []
    prepared = []
    def install(spec, image, directory):
        installed.append((spec, image, directory))
        return tmp_path / "upstream"
    def prepare(spec, context):
        prepared.append(spec)
        return {"service": {}, "metadata": {}}
    monkeypatch.setattr(packages, "install_npm_plugin", install)
    monkeypatch.setattr(bridge, "deployment_adapter", lambda *a: (script, {"prepare": prepare}))
    spec = PluginRuntime(source_config="config.json",
                         npm_package={"name": "plugin", "version": "1.2.3"})
    combo = SimpleNamespace(id="combo", plugin_runtime=spec,
                            agent_services=lambda: ["agent_combo", "agent_combo_lane_2"])
    group = SimpleNamespace(combinations=[combo], source_root=tmp_path, project_key="project",
        agents={"combo": SimpleNamespace(skill="agent", image=SimpleNamespace(name="agent:1"), container_port=1234)},
        memory_template=SimpleNamespace(skill="memory", container_port=None, model_proxy=None))
    bindings = bridge.prepare_plugin_runtimes(group, tmp_path / "group",
        {"services": {"agent_combo": {}, "agent_combo_lane_2": {}}})
    assert len(installed) == 1
    assert len(bindings) == len(prepared) == 2
    assert all(p["upstream_plugin"] == str(tmp_path / "upstream") for p in prepared)
