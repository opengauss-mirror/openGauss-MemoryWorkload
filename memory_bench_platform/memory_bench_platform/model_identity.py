"""Project observed model configuration onto public, reproducible fields."""
import os
import re
from urllib.parse import urlsplit

from .deployment_config import ModelControl, _pointer_value
from .flywheel.schema import sha256_json
from .judges import _judge_env

ROLES = ("agent_llm", "memory_llm", "memory_embedding")
SELECTORS = {
    "provider_class": {"provider", "provider_class", "api_format", "api_type"},
    "model_id": {"model", "model_id", "model_name"},
    "revision": {"revision", "model_revision", "model_version", "version"},
}


def valid_selectors(control, role=None):
    parents = {getattr(control, field).rsplit("/", 1)[0] for field in (*SELECTORS, "settings")}
    if len(parents) != 1:
        return False
    if role in ROLES and parents != ({"/embedding"} if role == "memory_embedding" else {"/llm"}):
        return False
    return all(
        path.startswith("/") and path.rsplit("/", 1)[-1] in leaves
        and not re.search(r"password|secret|token|api.?key|endpoint|base.?url", path, re.I)
        for key, leaves in SELECTORS.items() for path in [getattr(control, key)]
    ) and control.settings.startswith("/")


def _public(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,255}", value)
            and not value.startswith(("sk-", "Bearer", "eyJ"))
            and value.lower() not in {"unknown", "none", "latest", "placeholder", "unset", "null"})


def _identity(provider, model, revision, settings, hosted, source):
    valid = (_public(provider) and _public(model) and isinstance(settings, dict) and settings
             and "${" not in str(settings))
    observable = valid and _public(revision)
    exception = valid and revision is None and hosted is True
    return dict(provider_class=provider if _public(provider) else None,
                model_id=model if _public(model) else None,
                revision=revision if observable else None,
                settings_sha256=sha256_json(settings) if valid else None,
                status="verified" if observable else "unverified", source=source,
                revision_status=("verified" if observable else
                                 "model_revision_unverifiable" if exception else "unknown"))


def identity_from_verify(effective_parameters: dict, control: ModelControl) -> dict:
    if valid_selectors(control):
        try:
            get = lambda path: _pointer_value(effective_parameters, path)
            parent = control.model_id.rsplit("/", 1)[0]
            section = get(parent) if parent else effective_parameters
            return _identity(get(control.provider_class), get(control.model_id),
                             get(control.revision), get(control.settings),
                             section.get("hosted"), "verify")
        except (ValueError, TypeError, AttributeError):
            pass
    return _identity(None, None, None, None, False, "verify")


def judge_identity(judge_runtime: dict) -> dict:
    def value(key):
        return _judge_env(judge_runtime, key, "MEMORY_BENCH_JUDGE_" + key.upper())[1]

    model_env, model = _judge_env(judge_runtime, "model", "MEMORY_BENCH_JUDGE_MODEL")
    key_env, key = _judge_env(judge_runtime, "api_key", "MEMORY_BENCH_JUDGE_API_KEY")
    if model_env == key_env or model == key or re.search("KEY|TOKEN|SECRET|PASSWORD", model_env, re.I):
        model = None
    endpoint = value("base_url")
    provider = str(judge_runtime.get("api_format") or "openai").strip().lower()
    settings = dict(endpoint_sha256=sha256_json(endpoint), temperature=0,
                    max_tokens=int(judge_runtime.get("max_tokens")
                                   or os.environ.get("MEMORY_BENCH_JUDGE_MAX_TOKENS", "256")))
    hosted = urlsplit(endpoint).scheme == "https" and urlsplit(endpoint).hostname == "api.deepseek.com"
    return _identity(provider, model, None,
                     settings if endpoint and value("api_key") else None, hosted, "judge_runtime")


def controls_status(models, judge, *, allow_unrevisioned):
    if not set(ROLES) <= models.keys():
        return "unverified"
    for item in [*models.values(), *([judge] if judge is not None else [])]:
        if not (item and item.get("source") == ("judge_runtime" if item is judge else "verify")
                and item.get("provider_class") and item.get("model_id") and item.get("settings_sha256")):
            return "unverified"
        if item.get("revision") and item.get("status") == "verified":
            continue
        if not (allow_unrevisioned and item.get("revision_status") == "model_revision_unverifiable"
                and item.get("revision") is None):
            return "unverified"
    return "verified"
