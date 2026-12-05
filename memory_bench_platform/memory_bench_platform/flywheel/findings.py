"""Archive-only single-run findings with bounded subjects and real evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile

from .schema import canonical_json, validate_document, write_document

SNAPSHOT = "reports/metric_snapshot.json"
PROFILE = "reports/profiling_analysis.json"
CONTEXT = "records/deployment_context.json"
_BOTTLENECK_EXPERIMENT = (
    "按相同固定协议复跑并核对阶段耗时与请求关联；候选仅表明相关性，再做单变量对照实验。"
)
_EXTRACTORS = {"protocol", "quality", "profiling", "step_timing", "state"}
_STAGES = {
    "preprocess",
    "extract_llm",
    "vectorize",
    "memory_write",
    "query_vectorize",
    "vector_search",
    "keyword_search",
    "fusion",
    "rerank",
    "format",
    "other_leaf",
}


def _read(run_dir, name):
    path = run_dir / name
    if not path.resolve().is_relative_to(run_dir.resolve()):
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _duration(value):
    if type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def _verified_profile(run_dir):
    from ..profiling_analysis import analyze_profiling_archive

    try:
        # The profiler also reads raw spans and counters, beyond snapshot inputs.
        paths = [
            run_dir / name
            for name in (
                "run.json",
                "run_config.json",
                "request_events.jsonl",
                "profiling_client_events.jsonl",
                "phase_events.jsonl",
                "target_registry.json",
                "reports/case_results.json",
                PROFILE,
                "external_artifacts/replay/run_config.json",
                "external_artifacts/replay/request_events.jsonl",
                "profiling",
            )
        ]
        if any(not p.resolve().is_relative_to(run_dir.resolve()) for p in paths):
            return None
        if any(
            not p.resolve().is_relative_to(run_dir.resolve())
            for p in (run_dir / "profiling").rglob("*")
        ):
            return None
        checked = analyze_profiling_archive(run_dir, write_reports=False)
        return checked.summary if checked else None
    except Exception:
        return None


def build_run_findings(
    run_dir: Path, snapshot: dict, *, min_coverage: float = 0.95
) -> dict:
    """Describe one archived run, without making cross-run improvement claims."""
    if type(min_coverage) not in (int, float) or not 0 <= min_coverage <= 1:
        raise ValueError("invalid_min_coverage")
    run_dir = Path(run_dir)
    archived = _read(run_dir, SNAPSHOT)
    try:
        validate_document(snapshot, "metric-snapshot.schema.json")
        usable = archived == snapshot
    except ValueError:
        usable = False
    context = _read(run_dir, CONTEXT)
    try:
        validate_document(context, "deployment-context.schema.json")
    except ValueError:
        context = None
    combination = context["combination"] if context else None
    if (
        combination is not None
        and re.fullmatch(r"[a-z][a-z0-9-]{0,47}", combination) is None
    ):
        combination = (
            "sha256-" + hashlib.sha256(combination.encode("utf-8")).hexdigest()
        )
    rows = {}

    def add(
        kind,
        target,
        stage,
        metric,
        path,
        pointer,
        next_experiment,
        *,
        phase=None,
        confidence="inconclusive",
        value=None,
        unit=None,
    ):
        subject = dict(
            combination=combination,
            target=target,
            phase=phase,
            stage=stage,
            metric=metric,
        )
        identity = hashlib.sha256(
            (kind + "|" + canonical_json(subject)).encode("utf-8")
        ).hexdigest()[:16]
        evidence = dict(path=path, pointer=pointer)
        if identity in rows:
            if evidence not in rows[identity]["evidence"]:
                rows[identity]["evidence"].append(evidence)
            if confidence == "hypothesis":
                rows[identity]["confidence"] = confidence
            return
        rows[identity] = dict(
            id=identity,
            kind=kind,
            subject=subject,
            observation=dict(
                baseline=None, candidate=value, delta_rel=None, ci95=None, unit=unit
            ),
            evidence=[evidence],
            confidence=confidence,
            next_experiment=next_experiment,
            suggested_change=None,
        )

    if not usable:
        # analysis.json is written before this stage, including when extraction fails.
        source = (
            "reports/analysis.json"
            if _read(run_dir, "reports/analysis.json") is not None
            else "run.json"
        )
        record = _read(run_dir, source) or {}
        if _read(run_dir, source) is None:
            raise ValueError("findings_evidence_unavailable")
        run_id = record.get("run_id")
        # Apply the source contract without copying arbitrary legacy identifiers.
        document = dict(
            schema="findings/1",
            scope="run",
            role=None,
            source=dict(
                run_ids=[run_id] if isinstance(run_id, str) else [], compare_id=None
            ),
            findings=[],
        )
        try:
            validate_document(document, "findings.schema.json")
        except ValueError:
            document["source"]["run_ids"] = []
        add(
            "data_gap",
            "snapshot",
            "unavailable",
            None,
            source,
            "",
            "指标快照不可用，无法形成完整质量与性能结论；补齐归档后重新分析。",
        )
    else:
        document = dict(
            schema="findings/1",
            scope="run",
            role=None,
            source=dict(run_ids=[snapshot["run_id"]], compare_id=None),
            findings=[],
        )
        for index, extractor in enumerate(snapshot["extractors"]):
            if extractor["state"] in ("unavailable", "failed"):
                target = (
                    extractor["id"] if extractor["id"] in _EXTRACTORS else "snapshot"
                )
                add(
                    "data_gap",
                    target,
                    "extractor_unavailable",
                    None,
                    SNAPSHOT,
                    f"/extractors/{index}",
                    "该来源提取证据缺失或失败，相关结论未决；补齐采集与归档后重新分析。",
                )
        for target in ("protocol", "quality", "profiling"):
            if not any(e["id"] == target for e in snapshot["extractors"]):
                add(
                    "data_gap",
                    target,
                    "extractor_missing",
                    None,
                    SNAPSHOT,
                    "/extractors",
                    "缺少必要提取器状态，相关结论未决；补齐归档后重新分析。",
                )
        if snapshot["protocol"] is None:
            add(
                "data_gap",
                "protocol",
                "not_frozen",
                None,
                SNAPSHOT,
                "/protocol",
                "固定实验协议未冻结，无法认定受控测量；运行前声明并冻结协议后重测。",
            )
        if snapshot["validity"]["valid"] is not True:
            add(
                "data_gap",
                "validity",
                "run_invalid",
                None,
                SNAPSHOT,
                "/validity",
                "运行有效性未通过；保留已观测分数，排查失败后重测，不据此判断性能提升。",
            )
        quality = snapshot["quality"]
        coverage = quality["evaluation_coverage"]
        if quality["capability"] == "performance_only":
            checks = quality["correctness_checks"]
            for index, check in enumerate(checks):
                if check["state"] != "passed":
                    add(
                        "data_gap",
                        "quality",
                        "correctness",
                        "check-"
                        + hashlib.sha256(check["id"].encode("utf-8")).hexdigest()[:16],
                        SNAPSHOT,
                        f"/quality/correctness_checks/{index}",
                        "正确性检查未通过或结果缺失，不能据此认定性能优化有效；补齐检查并通过后再比较。",
                    )
            if not checks:
                add(
                    "data_gap",
                    "quality",
                    "correctness",
                    "correctness_checks",
                    SNAPSHOT,
                    "/quality/correctness_checks",
                    "缺少正确性检查证据；预先声明检查并完成验证后再比较。",
                )
        else:
            if quality["capability"] != "scored" or quality["primary_score"] is None:
                add(
                    "data_gap",
                    "quality",
                    "score_unavailable",
                    "primary_score",
                    SNAPSHOT,
                    "/quality",
                    "质量评分证据不足，无法判断质量门槛；完成固定题集评分并复核聚合。",
                )
            if coverage is None or coverage < 1:
                text = (
                    "评分覆盖率低于告知阈值；"
                    if coverage is not None and coverage < min_coverage
                    else "评分未覆盖完整题集；"
                )
                add(
                    "data_gap",
                    "quality",
                    "incomplete",
                    "evaluation_coverage",
                    SNAPSHOT,
                    "/quality/evaluation_coverage",
                    text + "质量门槛未决，补齐评分后再比较。",
                    value=coverage,
                    unit="ratio",
                )

        profile = _read(run_dir, PROFILE)
        if profile is not None and profile.get("run_id") not in (
            None,
            snapshot["run_id"],
        ):
            add(
                "data_gap",
                "profiling",
                "run_mismatch",
                None,
                PROFILE,
                "/run_id",
                "profiling 报告与当前运行不一致，不能引用其瓶颈候选；核对归档归属后重新分析。",
            )
        elif profile is not None:
            profile = _verified_profile(run_dir)
            if profile is None:
                add(
                    "data_gap",
                    "profiling",
                    "evidence_unavailable",
                    None,
                    PROFILE,
                    "",
                    "profiling 摘要缺少可复核的原始证据或与证据冲突，不能引用旧瓶颈候选；补齐采集后重新分析。",
                )
                profile = {}
            trace = profile.get("trace")
            if not isinstance(trace, dict) or trace.get("validity") != "valid":
                add(
                    "data_gap",
                    "trace",
                    "invalid",
                    None,
                    PROFILE,
                    "/trace" if "trace" in profile else "",
                    "内部 trace 无效或缺失，瓶颈候选不能用于因果归因；补齐关联证据后复测。",
                )
            candidates = profile.get("bottleneck_candidates", [])
            if not isinstance(candidates, list):
                add(
                    "data_gap",
                    "profiling",
                    "invalid_candidates",
                    None,
                    PROFILE,
                    "/bottleneck_candidates",
                    "瓶颈候选归档无效，无法复核内部耗时；补齐证据后重新分析。",
                )
                candidates = []
            observed = {}
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                operation, stage = candidate.get("operation"), candidate.get("stage")
                durations = (
                    _duration(candidate.get("stage_p95_ms")),
                    _duration(candidate.get("client_p95_ms")),
                )
                if (
                    isinstance(operation, str)
                    and isinstance(stage, str)
                    and None not in durations
                ):
                    observed.setdefault((operation, stage), set()).add(durations)
            for index, candidate in enumerate(candidates):
                pointer = f"/bottleneck_candidates/{index}"
                operation = (
                    candidate.get("operation") if isinstance(candidate, dict) else None
                )
                phase = (
                    {"add": "ingest", "search": "recall", "drain": "drain"}.get(
                        operation
                    )
                    if isinstance(operation, str)
                    else None
                )
                if (
                    not isinstance(candidate, dict)
                    or phase is None
                    or not isinstance(candidate.get("stage"), str)
                    or candidate.get("confidence") not in ("supported", "hypothesis")
                    or _duration(candidate.get("stage_p95_ms")) is None
                    or _duration(candidate.get("client_p95_ms")) is None
                ):
                    add(
                        "data_gap",
                        "profiling",
                        "invalid_candidates",
                        None,
                        PROFILE,
                        pointer,
                        "瓶颈候选字段不完整或无效，无法复核内部耗时；补齐证据后重新分析。",
                    )
                    continue
                stage = candidate["stage"]
                if len(observed[(operation, stage)]) > 1:
                    add(
                        "data_gap",
                        "profiling",
                        "conflicting_candidates",
                        None,
                        PROFILE,
                        pointer,
                        "同一阶段的候选耗时互相冲突，无法给出可信观察值；核对归档来源后重新分析。",
                    )
                    continue
                if stage not in _STAGES:
                    stage = (
                        "sha256-" + hashlib.sha256(stage.encode("utf-8")).hexdigest()
                    )
                add(
                    "bottleneck_candidate",
                    "memory",
                    stage,
                    "p95_ms",
                    PROFILE,
                    pointer,
                    _BOTTLENECK_EXPERIMENT,
                    phase=phase,
                    confidence=candidate["confidence"],
                    value=candidate["stage_p95_ms"],
                    unit="ms",
                )
        elif (run_dir / PROFILE).is_file():
            add(
                "data_gap",
                "profiling",
                "report_unavailable",
                None,
                SNAPSHOT,
                "/extractors",
                "profiling 报告不可读取，无法复核瓶颈候选；补齐归档后重新分析。",
            )
    document["findings"] = [rows[key] for key in sorted(rows)]
    validate_document(document, "findings.schema.json")
    return document


def write_run_findings(run_dir: Path) -> dict:
    """Refresh derived evidence; an extractor error never exposes exception text."""
    from .snapshot import write_snapshot

    run_dir = Path(run_dir)
    if not (run_dir / "reports").resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("invalid_findings_path")
    try:
        try:
            snapshot = write_snapshot(run_dir)
        except Exception:
            snapshot = {}
            # Never leave a previous successful snapshot pretending this refresh succeeded.
            (run_dir / SNAPSHOT).unlink(missing_ok=True)
        document = build_run_findings(run_dir, snapshot)
        fd, temporary = tempfile.mkstemp(dir=run_dir / "reports", prefix=".findings-")
        os.close(fd)
        try:
            write_document(Path(temporary), document, "findings.schema.json")
            os.replace(temporary, run_dir / "reports/findings.json")
        finally:
            Path(temporary).unlink(missing_ok=True)
    except Exception:
        (run_dir / "reports/findings.json").unlink(missing_ok=True)
        raise
    return document


def build_compare_findings(compare_result: dict, *, candidate_findings) -> dict:
    """Describe frozen comparison gates; never infer improvement from count alone."""
    validate_document(compare_result, "compare-result.schema.json")
    rows = {}

    def add(
        kind,
        name,
        stage,
        metric,
        pointer,
        observation=None,
        confidence="inconclusive",
        *,
        subject=None,
        evidence=None,
    ):
        subject = subject or dict(
            combination=name, target="memory", phase=None, stage=stage, metric=metric
        )
        identity = hashlib.sha256(
            (kind + "|" + canonical_json(subject)).encode("utf-8")
        ).hexdigest()[:16]
        templates = {
            "improvement": "使用相同冻结策略和配置执行全新候选确认，核对共享基线噪声与全部门槛。",
            "regression": "复核回退指标、失败分母与固定条件，补齐受控重复证据后定位原因。",
            "quality_regression": "优先复核完整题集主指标、分组权重和评分条件，质量回退未解决前不晋升。",
            "data_gap": "补齐该门槛的归档证据并按预声明策略复跑；未决不代表优化通过。",
            "bottleneck_candidate": "结合单次运行瓶颈和比较证据复跑验证，不将相关性推断为因果。",
        }
        row = dict(
            id=identity,
            kind=kind,
            subject=subject,
            observation=(
                dict(observation)
                if observation is not None
                else dict(
                    baseline=None, candidate=None, delta_rel=None, ci95=None, unit=None
                )
            ),
            evidence=evidence or [dict(path="compare.json", pointer=pointer)],
            confidence=confidence,
            next_experiment=templates[kind],
            suggested_change=None,
        )
        if identity in rows:
            previous = rows[identity]
            rank = {"inconclusive": 0, "hypothesis": 1, "supported": 2}
            previous["confidence"] = min(
                previous["confidence"], confidence, key=rank.get
            )
            for key, value in row["observation"].items():
                if previous["observation"][key] != value:
                    previous["observation"][key] = None
            for item in row["evidence"]:
                if item not in rows[identity]["evidence"]:
                    rows[identity]["evidence"].append(item)
        else:
            rows[identity] = row

    def escape(value):
        return value.replace("~", "~0").replace("/", "~1")

    for name, group in sorted(compare_result["combinations"].items()):
        pointer = "/combinations/" + escape(name)
        quality = group["quality_gate"]
        if quality["state"] == "regressed":
            add(
                "quality_regression",
                name,
                "quality",
                "primary_score",
                pointer + "/quality_gate",
                dict(
                    baseline=quality["baseline_mean"],
                    candidate=quality["candidate_mean"],
                    delta_rel=None,
                    ci95=None,
                    unit="ratio",
                ),
                (
                    "supported"
                    if group["strength"] == "replicated"
                    and quality["upper_bound"] is not None
                    else "hypothesis"
                ),
            )
        for gate in ("quality_gate", "reliability_gate", "required_gate"):
            if group[gate]["state"] == "inconclusive":
                add("data_gap", name, gate, None, pointer + "/" + gate)
        if (
            group["verdict"] in ("invalid", "incomparable", "inconclusive")
            or not group["policy_predeclared"]
        ):
            add("data_gap", name, "comparison", None, pointer + "/reasons")
        allowed = (
            group["verdict"] == "improved"
            and quality["state"] in ("passed", "not_applicable")
            and group["reliability_gate"]["state"] == "passed"
            and group["required_gate"]["state"] == "passed"
            and group["policy_predeclared"]
        )
        for metric, estimate in sorted(group["metrics"].items()):
            value = estimate["p95_ms"]
            ci = value["ci95"]
            sufficient = ci is not None and ci[0] <= ci[1]
            confidence = (
                "supported"
                if group["strength"] == "replicated" and sufficient
                else "hypothesis"
            )
            observation = {**value, "unit": "ms"}
            target = pointer + "/metrics/" + escape(metric) + "/p95_ms"
            if (
                allowed
                and estimate["verdict"] == "improved"
                and estimate["guardrail"] == "passed"
                and sufficient
            ):
                add(
                    "improvement",
                    name,
                    "comparison",
                    metric + ".p95_ms",
                    target,
                    observation,
                    confidence,
                )
            elif (
                group["verdict"] not in ("invalid", "incomparable")
                and estimate["verdict"] == "regressed"
                and sufficient
            ):
                add(
                    "regression",
                    name,
                    "comparison",
                    metric + ".p95_ms",
                    target,
                    observation,
                    confidence,
                )
        if group["reliability_gate"]["state"] == "regressed":
            add(
                "regression",
                name,
                "reliability",
                None,
                pointer + "/reliability_gate",
                confidence="hypothesis",
            )
    # Only content-addressed, registered, candidate-local single-run evidence is linked.
    refs = {x["path"]: x["sha256"] for x in compare_result["inputs"]["evidence"]}
    candidates = {x["run_id"] for x in compare_result["inputs"]["candidate"]}
    owners = {
        a["run_id"]: name
        for name, g in compare_result["combinations"].items()
        for a in g["attempts"]["candidate"]
    }
    for document in candidate_findings:
        validate_document(document, "findings.schema.json")
        encoded = canonical_json(document).encode("utf-8")
        path = "inputs/evidence/" + hashlib.sha256(encoded).hexdigest() + ".json"
        ids = document["source"]["run_ids"]
        if (
            document["scope"] != "run"
            or len(ids) != 1
            or ids[0] not in candidates
            or ids[0] not in owners
            or refs.get(path) != hashlib.sha256(encoded + b"\n").hexdigest()
        ):
            continue
        name = owners[ids[0]]
        for index, row in enumerate(document["findings"]):
            if row["kind"] != "bottleneck_candidate":
                continue
            subject = {**row["subject"], "combination": name}
            confidence = row["confidence"]
            if compare_result["combinations"][name]["verdict"] in (
                "invalid",
                "incomparable",
            ):
                confidence = "hypothesis"
            add(
                "bottleneck_candidate",
                name,
                subject["stage"],
                subject["metric"],
                "",
                row["observation"],
                confidence,
                subject=subject,
                evidence=[dict(path=path, pointer=f"/findings/{index}")],
            )
    for row in rows.values():
        row["evidence"].sort(key=canonical_json)
    result = dict(
        schema="findings/1",
        scope="compare",
        role=compare_result["role"],
        source=dict(
            run_ids=sorted(
                {
                    x["run_id"]
                    for side in ("baseline", "candidate")
                    for x in compare_result["inputs"][side]
                }
            ),
            compare_id=compare_result["compare_id"],
        ),
        findings=[rows[key] for key in sorted(rows)],
    )
    validate_document(result, "findings.schema.json")
    return result
