import json
import pytest
from memory_bench_platform.deployment_config import ModelControl
from memory_bench_platform.model_identity import identity_from_verify, judge_identity, controls_status
from memory_bench_platform.flywheel.compare import CompareOptions
from memory_bench_platform.flywheel.archive import _pack_options, _unpack_options

CONTROL = ModelControl(service="memory", config="runtime", provider_class="/llm/provider",
                       model_id="/llm/model", settings="/llm/settings", revision="/llm/revision")


def model(**changes):
    data = dict(provider="openai", model="deepseek-flash", revision="v1",
                settings={"temperature": 0, "private": "never-export"}, hosted=True)
    return identity_from_verify({"llm": data | changes}, CONTROL)


def test_hosted_revision_requires_frozen_opt_in(monkeypatch):
    for k, v in dict(BASE_URL="https://api.deepseek.com", MODEL="deepseek-flash", API_KEY="never-export").items():
        monkeypatch.setenv("MEMORY_BENCH_JUDGE_" + k, v)
    judge = judge_identity({"api_format": "openai"})
    models = dict(agent_llm=model(), memory_llm=model(revision=None), memory_embedding=model())
    assert "never-export" not in json.dumps([models, judge])
    assert controls_status(models, judge, allow_unrevisioned=False) == "unverified"
    assert controls_status(models, judge, allow_unrevisioned=True) == "verified"
    assert controls_status(models | {"memory_embedding": model(revision=None, hosted=False)}, judge,
                           allow_unrevisioned=True) == "unverified"
    for role in models:
        assert controls_status({k:v for k,v in models.items() if k != role}, judge,
                               allow_unrevisioned=True) == "unverified"


@pytest.mark.parametrize("bad", [dict(model="${MODEL}"), dict(provider="sk-secret"),
                                 dict(settings={}), dict(revision="unknown"), dict(model="placeholder")])
def test_unknowns_cannot_be_verified(bad):
    assert model(**bad)["status"] == "unverified"


def test_policy_round_trip_and_default_omission():
    for flag in (True, False):
        opt = CompareOptions(allow_unrevisioned_models=flag, required_metrics=("recall.p95_ms",), primary_metrics=("recall.p95_ms",))
        assert ("allow_unrevisioned_models" in opt.policy()) is flag
        assert _unpack_options(_pack_options(opt)) == opt
    with pytest.raises(ValueError):
        CompareOptions(allow_unrevisioned_models=1)
