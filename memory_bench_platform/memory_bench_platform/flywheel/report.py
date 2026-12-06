"""Additive single-run report fragments; no changes to legacy report data."""

from __future__ import annotations

import html
import re
from urllib.parse import quote


_LIMIT = "单次运行仅提供描述性观察与瓶颈候选，不能证明性能提升或因果关系；质量门槛与受控重复比较仍需完整证据。"


def _md(value):
    return re.sub(r"([\\`*{}\[\]()#+.!|_])", r"\\\1", html.escape(str(value)))


def _evidence_link(evidence):
    path = evidence["path"]
    # Both analysis.md and run_report.html live inside reports/.
    relative = (
        "./" + path[len("reports/") :] if path.startswith("reports/") else "../" + path
    )
    return quote(relative, safe="/.") + "#" + quote(evidence["pointer"], safe="/~")


def render_run_findings_markdown(findings: dict) -> str:
    lines = ["", "## 结论", "", _LIMIT, ""]
    for row in findings["findings"]:
        subject = " / ".join(str(v) for v in row["subject"].values() if v is not None)
        value = row["observation"]["candidate"]
        lines.append(
            f"- **{_md(row['kind'])}** ({_md(row['confidence'])})：{_md(subject)}"
        )
        if value is not None:
            lines.append(
                f"  - 观察值：{_md(value)} {_md(row['observation']['unit'] or '')}"
            )
        lines.append(f"  - 下一次验证：{_md(row['next_experiment'])}")
        for evidence in row["evidence"]:
            lines.append(
                f"  - 证据：[{_md(evidence['path'])}]({_evidence_link(evidence)})，JSON Pointer：`{evidence['pointer']}`"
            )
    if not findings["findings"]:
        lines.append("暂无瓶颈候选或数据缺口；这不代表已证明优化成功。")
    return "\n".join(lines) + "\n"


def render_run_findings_html(findings: dict) -> str:
    rows = []
    for row in findings["findings"]:
        subject = " / ".join(str(v) for v in row["subject"].values() if v is not None)
        observation = row["observation"]
        value = observation["candidate"]
        evidence = " ".join(
            f'<a href="{html.escape(_evidence_link(item), quote=True)}">{html.escape(item["path"])}</a>'
            f' <code>{html.escape(item["pointer"])}</code>'
            for item in row["evidence"]
        )
        rows.append(
            f'<li><strong>{html.escape(row["kind"])}</strong> ({html.escape(row["confidence"])})：'
            f"{html.escape(subject)}"
            + (
                f'<p>观察值：{value} {html.escape(observation["unit"] or "")}</p>'
                if value is not None
                else ""
            )
            + f'<p>下一次验证：{html.escape(row["next_experiment"])}</p><p>证据：{evidence}</p></li>'
        )
    content = (
        "<ul>" + "".join(rows) + "</ul>"
        if rows
        else "<p>暂无瓶颈候选或数据缺口；这不代表已证明优化成功。</p>"
    )
    return (
        '<section id="run-findings" class="card"><h2>结论</h2><p>'
        + _LIMIT
        + "</p>"
        + content
        + "</section>"
    )


def render_compare_html(compare_result: dict, findings: dict) -> str:
    """Render every gate and its limits using archive-relative evidence links."""
    from .schema import canonical_json, validate_document

    validate_document(compare_result, "compare-result.schema.json")
    validate_document(findings, "findings.schema.json")

    def h(value):
        return html.escape("未知" if value is None else str(value), quote=True)

    def table(headers, rows):
        return (
            "<div class='scroll'><table><thead><tr>"
            + "".join("<th>" + h(x) + "</th>" for x in headers)
            + "</tr></thead><tbody>"
            + "".join(
                "<tr>" + "".join("<td>" + h(x) + "</td>" for x in row) + "</tr>"
                for row in rows
            )
            + "</tbody></table></div>"
        )

    sections = []
    for name, group in sorted(compare_result["combinations"].items()):
        quality = group["quality_gate"]
        content = "<h2>" + h(name) + " · " + h(group["verdict"]) + "</h2>"
        content += table(
            ["strength", "policy_predeclared", "baseline_key", "lookup_status"],
            [
                [
                    group[k]
                    for k in (
                        "strength",
                        "policy_predeclared",
                        "baseline_key",
                        "lookup_status",
                    )
                ]
            ],
        )
        content += "<h3>quality · 单侧质量非劣效</h3>" + table(
            [
                "state",
                "baseline_mean",
                "candidate_mean",
                "delta_quality",
                "单侧下界 lower_bound",
                "单侧上界 upper_bound",
                "margin",
                "method",
                "退化 degenerate",
                "paired_count",
            ],
            [
                [
                    quality[k]
                    for k in (
                        "state",
                        "baseline_mean",
                        "candidate_mean",
                        "delta_quality",
                        "lower_bound",
                        "upper_bound",
                        "margin",
                        "method",
                        "degenerate",
                        "paired_count",
                    )
                ]
            ],
        )
        reliability = group["reliability_gate"]
        counters = (
            "planned",
            "attempted",
            "completed",
            "system_failures",
            "harness_failures",
            "unknown_failures",
        )
        content += (
            "<h3>reliability · "
            + h(reliability["state"])
            + "</h3>"
            + table(
                ["side", *counters],
                [
                    [side, *[reliability[side][k] for k in counters]]
                    for side in ("baseline", "candidate")
                ],
            )
        )
        content += "<p>可靠性原因：" + h(", ".join(reliability["reasons"])) + "</p>"
        required = group["required_gate"]
        content += (
            "<h3>required · "
            + h(required["state"])
            + "</h3><p>缺少必需指标："
            + h(", ".join(required["missing_metrics"]))
            + "</p>"
        )
        metric_rows = []
        for metric, data in sorted(group["metrics"].items()):
            for field in ("p50_ms", "p95_ms"):
                item = data[field]
                metric_rows.append(
                    [
                        metric,
                        field,
                        item["baseline"],
                        item["candidate"],
                        item["delta_rel"],
                        item["ci95"],
                        data["guardrail"] if field == "p95_ms" else None,
                        data["verdict"] if field == "p95_ms" else "描述性观察",
                    ]
                )
            for field in ("success_rate", "qps"):
                item = data[field]
                metric_rows.append(
                    [
                        metric,
                        field,
                        item["baseline"],
                        item["candidate"],
                        item["delta"],
                        None,
                        None,
                        None,
                    ]
                )
        content += "<h3>性能 · 双侧 95% latency CI</h3>" + table(
            [
                "metric",
                "field",
                "baseline",
                "candidate",
                "delta_rel / delta",
                "双侧 95% CI",
                "guardrail",
                "verdict",
            ],
            metric_rows,
        )
        content += "<h3>排除运行</h3>" + table(
            ["run_id", "side", "reason", "failure_kind"],
            [
                [r[k] for k in ("run_id", "side", "reason", "failure_kind")]
                for r in group["excluded_runs"]
            ],
        )
        content += "<h3>variant 差异</h3>" + table(
            ["field", "baseline", "candidate"],
            [
                [r[k] for k in ("field", "baseline", "candidate")]
                for r in group["variant_diff"]
            ],
        )
        content += (
            "<p>未决原因："
            + h(", ".join(group["reasons"]))
            + "</p><details><summary>冻结策略与种子</summary><pre>"
            + h(
                canonical_json(
                    dict(
                        policy=group["comparison_policy"],
                        policy_sha256=group["policy_sha256"],
                        seeds=group["seeds"],
                    )
                )
            )
            + "</pre></details>"
        )
        sections.append("<section>" + content + "</section>")
    finding_rows = []
    for row in findings["findings"]:
        links = " ".join(
            '<a href="'
            + h(quote(x["path"], safe="/.") + "#" + quote(x["pointer"], safe="/~"))
            + '">'
            + h(x["path"])
            + " · "
            + h(x["pointer"])
            + "</a>"
            for x in row["evidence"]
        )
        subject = " / ".join(str(v) for v in row["subject"].values() if v is not None)
        finding_rows.append(
            "<li><strong>"
            + h(row["kind"])
            + "</strong> · "
            + h(row["confidence"])
            + " · "
            + h(subject)
            + "<p>"
            + h(row["next_experiment"])
            + "</p>"
            + links
            + "</li>"
        )
    role = compare_result["role"]
    limit = "本比较针对已测固定题集及冻结条件；逐指标区间不代表组合总体 95% 置信，不推断因果，也不自动晋升。"
    if role == "confirmation":
        limit += " 新候选重复确认：复用基线快照，基线侧未重新采样；共享基线噪声仍存在，不是独立双侧 A/B 实验。"
    else:
        limit += " discovery 为发现性比较；达到门槛后仍需全新候选确认。"
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width, initial-scale=1'><title>"
        + h(compare_result["compare_id"])
        + " · 受控比较</title><style>body{font:15px/1.6 system-ui,sans-serif;background:#f5f7fb;color:#17233a;margin:0}main{max-width:1400px;margin:auto;padding:24px}section,header{background:white;border:1px solid #d9e1ed;border-radius:10px;padding:20px;margin:16px 0}h1{font-size:26px}h2{font-size:21px}h3{font-size:17px;margin-top:24px}.scroll{overflow:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{border:1px solid #d9e1ed;padding:8px;text-align:left;vertical-align:top}th{background:#edf2f8}pre{white-space:pre-wrap;overflow-wrap:anywhere}a{color:#155cb0}li{margin:12px 0}</style></head><body><main><header><h1>受控比较 · "
        + h(compare_result["total_verdict"])
        + "</h1><p>role: "
        + h(role)
        + " · "
        + h(compare_result["compare_id"])
        + "</p><p>"
        + h(compare_result["started_at"])
        + " → "
        + h(compare_result["completed_at"])
        + "</p><p>"
        + h(limit)
        + "</p><a href='compare.json'>compare.json</a> · <a href='findings.json'>findings.json</a></header>"
        + "".join(sections)
        + "<section><h2>结构化结论</h2><ul>"
        + "".join(finding_rows)
        + "</ul></section></main></body></html>"
    )
