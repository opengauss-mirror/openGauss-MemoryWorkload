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
