import json
from pathlib import Path

from memory_bench_platform.deployment_env import expand_environment

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def test_openviking_template_preserves_types_and_credentials(monkeypatch):
    values = {
        "MEMORY_PORT": "1933", "MEMORY_API_KEY": 'test-key$literal"quote',
        "MEMORY_DATA_TARGET": "/data/openviking",
        "LLM_MODEL": "chat", "LLM_BASE_URL": "https://model.invalid/v1",
        "LLM_API_KEY": "chat-key", "EMBEDDING_MODEL": "embed",
        "EMBEDDING_BASE_URL": "https://embedding.invalid/v1",
        "EMBEDDING_API_KEY": "embed-key", "EMBEDDING_DIMENSION": "1024",
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    p = EXAMPLES / "openviking-openclaw/configs/openviking.json"
    before = p.read_text()
    d = expand_environment(json.loads(before))
    assert d["server"]["port"] == 1933
    assert d["server"]["root_api_key"] == values["MEMORY_API_KEY"]
    assert d["embedding"]["dense"]["dimension"] == 1024
    assert d["auto_generate_l0"] is False
    assert d["auto_generate_l1"] is False
    assert p.read_text() == before


def test_mem0_uses_dimension_for_store_not_openai_request():
    p = EXAMPLES / "mem0-openclaw/configs/openclaw.json"
    d = json.loads(p.read_text())["plugins"]["entries"]["openclaw-mem0"]["config"]["oss"]
    assert "embeddingDims" not in d["embedder"]["config"]
    assert d["vectorStore"]["config"]["embeddingModelDims"] == "${EMBEDDING_DIMENSION:int}"


def test_mem0_direct_qdrant_thread_limits(monkeypatch):
    import yaml

    keys = ("MEM0_QDRANT_MAX_WORKERS", "MEM0_QDRANT_MAX_SEARCH_THREADS")
    for agent in ("openclaw", "deepseek-harness"):
        path = EXAMPLES / f"mem0-{agent}" / "deployment-direct.yaml"
        vector = yaml.safe_load(path.read_text())["vectors"]["database"]
        if agent == "openclaw":
            assert "environment" not in vector
            continue
        env = vector["environment"]
        assert set(vector["fingerprint_env"]) == set(env)
        for key in keys:
            monkeypatch.delenv(key, raising=False)
        defaults = expand_environment(env)
        assert defaults["QDRANT__SERVICE__MAX_WORKERS"] == "4"
        assert defaults["QDRANT__STORAGE__PERFORMANCE__MAX_SEARCH_THREADS"] == "4"
        monkeypatch.setenv(keys[0], "6")
        monkeypatch.setenv(keys[1], "8")
        overrides = expand_environment(env)
        assert overrides["QDRANT__SERVICE__MAX_WORKERS"] == "6"
        assert overrides["QDRANT__STORAGE__PERFORMANCE__MAX_SEARCH_THREADS"] == "8"


def test_builtin_proxy_resolves_without_machine_path(tmp_path):
    import pytest
    from pydantic import ValidationError
    from memory_bench_platform.deployment_config import Mount
    m = Mount(builtin="token_proxy", target="/app/token_proxy.py")
    assert m.resolve_source(tmp_path).name == "token_proxy.py"
    assert m.resolve_source(tmp_path).is_file()
    assert m.resolve_source(tmp_path).parent != tmp_path
    with pytest.raises(ValidationError):
        Mount(builtin="arbitrary_module", target="/app/x.py")
    with pytest.raises(ValidationError):
        Mount(source="file.py", builtin="token_proxy", target="/app/x.py")


def test_jiuwen_template_auth_and_embedding_types(monkeypatch):
    import yaml

    values = {
        "MEMORY_LLM_MODEL": "extract", "LLM_API_KEY": "chat-key",
        "MEMORY_API_KEY": "test-mcp-key", "EMBEDDING_API_KEY": "embed-key",
        "EMBEDDING_MODEL": "embed", "EMBEDDING_DIMENSION": "1024",
        "LLM_BASE_URL": "https://model.invalid/v1",
        "EMBEDDING_BASE_URL": "https://embedding.invalid/v1",
        "JIUWEN_SOURCE_ID_GUIDANCE": "true",
        "LLM_MODEL": "agent",
        "JIUWEN_MCP_REQUEST_TIMEOUT_MS": "180000",
    }
    for k,v in values.items():
        monkeypatch.setenv(k,v)
    root = EXAMPLES / "jiuwenmemory-openclaw/configs"
    native = expand_environment(json.loads((root / "jiuwenmemory.json").read_text()))
    proxy = expand_environment(json.loads((root / "proxy.json").read_text()))
    claw = expand_environment(json.loads((root / "openclaw.json").read_text()))
    assert native["memory_api"]["globals"]["embedder_dim"] == 1024
    key = native["memory_api"]["security"]["default"]["params"]["authenticator"]["params"]["root_api_key"]
    assert claw["mcp"]["servers"]["jiuwen"]["headers"]["Authorization"] == "Bearer "+key
    assert claw["mcp"]["servers"]["jiuwen"]["requestTimeoutMs"] == 180000
    monkeypatch.delenv("JIUWEN_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("JIUWEN_EMBEDDER_BASE_URL", raising=False)
    for config_name in ("jiuwenmemory.json", "jiuwenmemory-direct.json"):
        raw = json.loads((root / config_name).read_text())
        default = expand_environment(raw)["memory_api"]["globals"]
        assert default["llm_base_url"] == default["embedder_base_url"] == "http://127.0.0.1:8799/v1"
        overrides = {**values, "JIUWEN_LLM_BASE_URL": "https://chat.invalid/custom",
                     "JIUWEN_EMBEDDER_BASE_URL": "https://embed.invalid/other"}
        configured = expand_environment(raw, lookup=overrides.get)["memory_api"]
        assert configured["security"] == native["memory_api"]["security"]
        assert configured["globals"]["llm_base_url"] == overrides["JIUWEN_LLM_BASE_URL"]
        assert configured["globals"]["embedder_base_url"] == overrides["JIUWEN_EMBEDDER_BASE_URL"]
    assert proxy["llm_base_url"] == values["LLM_BASE_URL"]
    assert proxy["embedding_base_url"] == values["EMBEDDING_BASE_URL"]
    service = yaml.safe_load((root.parent / "deployment-direct.yaml").read_text())["memories"]["jiuwenmemory"]
    assert service["client"]["environment_from"]["JIUWENMEMORY_API_KEY"] == "MEMORY_API_KEY"
    assert "--auth-mode required" in service["command"][-1]
    assert proxy["jiuwen_source_id_guidance"] is True


def test_jiuwen_gateway_uses_short_health_interval():
    import yaml
    d = yaml.safe_load((EXAMPLES / "jiuwenmemory-openclaw/deployment.yaml").read_text())
    assert d["agents"]["claw"]["healthcheck_interval_seconds"] == 5
    assert "AbortSignal.timeout(15000)" in d["agents"]["claw"]["verify"]["command"][-1]


def test_direct_memory_model_routes(tmp_path, monkeypatch):
    import shutil

    import yaml

    from memory_bench_platform.deployment_compose import TOKEN_PROXY_URL, render_project
    from memory_bench_platform.deployment_config import load_deployment, resolve_groups
    from memory_bench_platform.deployment_config_files import prepare_instance_configs
    from memory_bench_platform.deployment_env import deployment_environment

    data = tmp_path / "data.json"
    data.write_text("[]")
    monkeypatch.setenv("DATA_PATH", str(data))
    monkeypatch.setenv("NO_PROXY", "host.example, localhost")
    monkeypatch.setenv("CONTAINER_BYPASS", "service.example")
    monkeypatch.delenv("no_proxy", raising=False)
    for backend in ("mem0", "memos"):
        source = EXAMPLES / f"{backend}-openclaw"
        directory = tmp_path / backend
        shutil.copytree(source / "configs", directory / "configs")
        path = directory / "deployment-direct.yaml"
        deployment = yaml.safe_load((source / path.name).read_text())
        deployment["memories"][backend]["environment_from"]["no_proxy"] = "CONTAINER_BYPASS"
        path.write_text(yaml.safe_dump(deployment))
        shutil.copyfile(source / ".env.example", directory / ".env")
        with deployment_environment(path):
            group, = resolve_groups(load_deployment(path))
            mounts = prepare_instance_configs(group, directory / "files")
            services = render_project(group, "direct", mounts, directory)["services"]
        env = services["memory"]["environment"]
        assert "memory_token_proxy" in services["memory"]["depends_on"]
        bypass = env["NO_PROXY"].split(",")
        assert env["NO_PROXY"] == env["no_proxy"]
        assert {"host.example", "service.example", "localhost", "127.0.0.1",
                "vector", "memory_token_proxy"} <= set(bypass)
        assert bypass.count("localhost") == 1
        assert "vector" not in services[f"agent_{backend}_openclaw"]["environment"]["no_proxy"].split(",")
        if backend == "mem0":
            config = yaml.safe_load(Path(mounts["memory"][0]["source"]).read_text())
            assert "max_tokens" not in config["llm"]["config"]
            assert "max_tokens" not in config["embedder"]["config"]
            for role in ("llm", "embedder"):
                assert config[role]["config"]["openai_base_url"] == "${MEM0_MODEL_BASE_URL}"
            assert "embedding_dims" not in config["embedder"]["config"]
            vector = config["vector_store"]
            assert vector["provider"] == "qdrant"
            assert vector["config"]["host"] == "${QDRANT_HOST}"
            assert vector["config"]["embedding_model_dims"] == 1024
            assert env["MEM0_MODEL_BASE_URL"] == TOKEN_PROXY_URL
        else:
            for key in ("OPENAI_API_BASE", "MEMRADER_API_BASE", "QWEN_API_BASE", "MOS_EMBEDDER_API_BASE"):
                assert env[key] == TOKEN_PROXY_URL



def test_proxy_bypass_preserves_global_opt_out(monkeypatch):
    from memory_bench_platform.deployment_compose import _bypass_internal_proxy

    monkeypatch.setenv("no_proxy", "*")
    services = {"memory": {"networks": ["internal"], "environment": {"NO_PROXY": "local.test"}}}
    _bypass_internal_proxy(services)
    assert services["memory"]["environment"] == {"NO_PROXY": "*", "no_proxy": "*"}



def test_server_reads_the_config_file_mounted_by_workload():
    import yaml

    for name in ("deployment.yaml", "deployment-direct.yaml"):
        for backend, variable in (("jiuwenmemory", "MEMORY_CONFIG_TARGET"),
                                  ("openviking", "OPENVIKING_CONFIG_FILE")):
            path = EXAMPLES / f"{backend}-openclaw" / name
            service = yaml.safe_load(path.read_text())["memories"][backend]
            target = service["config_files"]["runtime"]["target"]
            assert service["environment"][variable] == target == "${MEMORY_CONFIG_TARGET}"
            if backend == "jiuwenmemory":
                assert service["command"][-1].endswith('"$MEMORY_CONFIG_TARGET"')
