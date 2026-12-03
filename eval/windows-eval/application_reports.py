# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Per-application progress and concise results using original case identities."""

from __future__ import annotations

import sys
from html import escape
from pathlib import Path

APP_NAMES = {
    "file_explorer": "文件资源管理器",
    "libreoffice_calc": "LibreOffice Calc",
    "notepad": "Notepad",
    "chrome": "Google Chrome",
    "microsoft_paint": "Microsoft Paint",
    "libreoffice_writer": "LibreOffice Writer",
    "settings": "Windows 设置",
    "vs_code": "VS Code",
    "msedge": "Microsoft Edge",
    "vlc": "VLC",
    "windows_calc": "Windows 计算器",
    "clock": "Windows 时钟",
}


def case_application_versions(domain, row):
    aliases = {"msedge": {"msedge", "edge"}, "chrome": {"chrome", "google-chrome"}, "notepad": {"notepad"}}
    versions = set()
    for app in row.get("applications", []):
        matches = app.get("application") in aliases.get(domain, {domain})
        if domain == "notepad" and not app.get("application"):
            matches = Path(app.get("executable", "")).stem.lower() == "notepad"
        if matches and isinstance(app.get("version"), str) and app["version"]:
            versions.add(app["version"])
    return sorted(versions)


def application_summary(domain, expected, cases):
    known = bool(expected)
    matching = [row for row in cases if not known or row["id"] in expected]
    compatible = [
        row
        for row in matching
        if not isinstance(expected, dict) or not expected.get(row["id"]) or (isinstance(row.get("case_sha256"), str) and row["case_sha256"].lower() == expected[row["id"]].lower())
    ]
    processed = [row for row in compatible if row.get("attempted") and row["status"] != "running"]
    scored = [row for row in processed if row["status"] == "scored"]
    scores = [row["score"] for row in scored]
    all_processed = known and len(processed) == len(expected)
    complete = all_processed and len(scored) == len(expected)
    state = "completed" if complete else "completed_with_unscored" if all_processed else "partial" if matching else "not_started"
    total = len(expected) if known else None
    mean = sum(scores) / len(scores) if scores else None
    versions = sorted({version for row in processed for version in case_application_versions(domain, row)})
    policies = sorted({row.get("execution_goal_policy", "original_instruction/v1") for row in processed})
    adaptation_manifests = sorted(
        {
            context["case_adaptation"]["manifest_sha256"]
            for row in processed
            if isinstance(context := row.get("goal_context"), dict) and isinstance(context.get("case_adaptation"), dict) and context["case_adaptation"].get("manifest_sha256")
        }
    )
    modes = sorted({row.get("session_mode", "per_case_sandbox/v1") for row in processed})
    mode_text = (
        "混合会话口径"
        if len(modes) > 1
        else "每应用一个 Sandbox；每 case 显式恢复应用基线"
        if modes == ["per_app_explicit_baseline/v1"]
        else "调试复用；不恢复应用状态，不作为隔离测评"
        if modes == ["per_app_debug_preserve/v1"]
        else "每 case 独立 Sandbox"
    )
    policy_text = (
        "混合口径：不同指令/上下文策略"
        if len(policies) > 1 or len(adaptation_manifests) > 1
        else "应用及 Chrome profile 上下文增强"
        if policies == ["related_apps_and_chrome_profile_prefix/v1"]
        else "应用上下文增强"
        if policies == ["related_apps_context_prefix/v1"]
        else "原始指令"
    )
    version_text = versions[0] if len(versions) == 1 else "混合版本：" + " / ".join(versions) if versions else "未记录"
    full_scores = sum(score == 1 for score in scores)
    state_text = "已完成" if complete else "已结束（存在未评分）" if all_processed else "未完成"
    brief = (
        f"{APP_NAMES.get(domain, domain)}："
        f"{state_text}，版本 {version_text}，已处理 {len(processed)}/{total if total is not None else '未知'}；"
        f"满分 {full_scores}，未满分 {len(scored) - full_scores}，未评分 {len(processed) - len(scored)}；"
        f"已评分均值 {mean if mean is not None else '暂无'}。"
    )
    return {
        "domain": domain,
        "name": APP_NAMES.get(domain, domain),
        "app_version": versions[0] if len(versions) == 1 else None,
        "app_versions": versions,
        "version_display": version_text,
        "version_state": "consistent" if len(versions) == 1 else "mixed" if versions else "not_recorded",
        "execution_goal_policies": policies,
        "case_adaptation_manifests": adaptation_manifests,
        "session_modes": modes,
        "session_mode_display": mode_text,
        "goal_policy_display": policy_text,
        "version_recorded_cases": sum(bool(case_application_versions(domain, row)) for row in processed),
        "state": state,
        "complete": complete,
        "all_cases_processed": all_processed,
        "total_cases": total,
        "processed_cases": len(processed),
        "scored_cases": len(scored),
        "full_score_cases": full_scores,
        "not_full_score_cases": len(scored) - full_scores,
        "unscored_cases": len(processed) - len(scored),
        "mean_scored_cases": mean,
        "full_app_mean": sum(scores) / total
        if complete and len(scored) == total and len(versions) <= 1 and len(policies) <= 1 and len(adaptation_manifests) <= 1 and len(modes) <= 1 and "per_app_debug_preserve/v1" not in modes
        else None,
        "source_runs_recorded_separately": len({row["source_report"] for row in matching}) > 1,
        "definition_mismatches": len(matching) - len(compatible),
        "brief": brief,
        "cases": matching,
    }


def build_application_reports(expected, cases):
    domains = set(expected) | {row["domain"] for row in cases}
    reports = []
    for domain in sorted(domains):
        rows = [row for row in cases if row["domain"] == domain]
        app = application_summary(domain, expected.get(domain, set()), rows)
        reports.append(app)
    return reports


def application_html(app):
    table = "".join(
        f"<tr><td>{escape(row['id'])}</td><td>{escape(str(row['score']) if row.get('score') is not None else '未评分')}</td>"
        f"<td>{escape(' / '.join(case_application_versions(app['domain'], row)) or '未记录')}</td>"
        f"<td>{escape(row['status'])}<br>{escape(row.get('fsq_error_code') or '')}"
        + "".join("<br>" + escape(" | ".join(candidate.get(key, "") for key in ("label", "candidate_id", "app_path") if candidate.get(key))) for candidate in row.get("application_candidates", []))
        + f'</td><td><a href="../../{escape(row["source_report"], quote=True)}">该次运行报告及证据</a>'
        + "".join(f' / <a href="../../{escape(item["path"], quote=True)}">{"FSQ HTML" if item["kind"] == "html" else "截图/步骤包"}</a>' for item in row.get("fsq_evidence", []))
        + goal_context_html(row)
        + (
            f"<br>会话：{escape(str(row.get('sandbox_id') or '未记录'))}；重置：{escape(str((row.get('reset') or {}).get('status', '未记录')))}"
            f"<br>基线：{escape(str((row.get('reset') or {}).get('baseline_id', '未记录')))}"
            f"<br>App 清理：{escape(str(row.get('application_cleanup') or '未记录'))}"
        )
        + "</td></tr>"
        for row in app["cases"]
    )
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<title>{escape(app["name"])} 评测结果</title>
<style>body{{font:16px system-ui;max-width:1100px;margin:36px auto;padding:0 20px}}td,th{{padding:12px;text-align:left;border-bottom:1px solid #ddd}}</style>
<h1>{escape(app["name"])} 评测结果</h1><p>被测试应用版本：<strong>{escape(app["version_display"])}</strong></p><p>{escape(app["brief"])}</p>
<p>执行目标口径：{escape(app["goal_policy_display"])}。新增上下文不改原始 JSON，但提交给 FSQ 的 goal 不再与原始指令字节一致。</p>
<p>会话/重置口径：{escape(app["session_mode_display"])}。显式基线不是 VM 快照，不恢复远端网站或任意系统状态。</p>
<p><a href="report.json">应用汇总 JSON</a> · <a href="../../index.html">全部应用总览</a></p>
<table><thead><tr><th>原始 case ID</th><th>独立评分</th><th>实际 app 版本</th><th>状态</th><th>详情</th></tr></thead><tbody>{table}</tbody></table>
<p>基于每个原始 case 的最新记录，可能来自分别记录的运行。均值只包含已评分项；未评分不是零分，也不算通过。</p>
<p>“已处理”包括已返回明确结果的失败/阻塞 case；只选取部分 case 或尚在运行时不宣称整个应用完成。</p>
<p>定义不匹配的历史记录：{app["definition_mismatches"]} 项，不计入当前进度和评分。</p></html>"""


def goal_context_html(row):
    context = row.get("goal_context")
    if not isinstance(context, dict):
        return "<br>目标口径：原始指令"
    return (
        "<details><summary>执行上下文增强：查看原始指令 / 实际 goal</summary>"
        f"<p>目标应用：{escape(context['target_application'])}</p><p>原始指令：</p><pre>{escape(context['original_instruction'])}</pre>"
        f"<p>实际提交：</p><pre>{escape(context['submitted_goal'])}</pre></details>"
    )


def emit_application_result(output, applications, domain, selected_cases):
    app = next(row for row in applications if row["domain"] == domain)
    if (getattr(sys.stderr, "encoding", None) or "utf-8").lower() not in {"utf-8", "utf8"} and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    print(app["brief"] + f" 本次选择 {selected_cases} 项。", file=sys.stderr, flush=True)
    if app.get("report"):
        path = output.joinpath(*app["report"].split("/")).resolve()
        print("评测结果：" + path.as_uri(), file=sys.stderr, flush=True)
