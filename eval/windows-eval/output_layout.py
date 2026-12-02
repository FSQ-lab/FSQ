# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Human-readable run folders, compact reports and a local results index."""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from datetime import datetime
from html import escape
from pathlib import Path

from application_reports import application_html, build_application_reports

CASE_NAMES = {
    "366de66e-cbae-4d72-b042-26390db2b145-WOS": "Notepad：保存 draft.txt",
    "a7d4b6c5-569b-452e-9e1d-ffdb3d431d15-WOS": "Notepad：统计 example",
}
STATE_NAMES = {"scored": "已评分", "completed": "已完成", "partial": "部分完成", "running": "运行中", "blocked": "被阻塞", "cancelled": "已取消", "paused": "已暂停（保留调试现场）"}
LARGE_FIELDS = {"fsq_sources", "eval_sources", "original_suite"}
RESULT_FIELDS = {
    "domain",
    "id",
    "status",
    "score",
    "metric_score",
    "fsq_exit_code",
    "case_sha256",
    "cleanup",
    "errors",
    "applications",
    "sandbox_id",
    "session_mode",
    "reset",
    "attempted",
    "debug_state_preserved",
}


def read_json(path):
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object: {path}")
    return value


def write_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def create_run_directory(output, mode, scope):
    scope = re.sub(r"[^a-zA-Z0-9_-]+", "-", scope).strip("-")[:60] or "windows"
    parent = output / "runs" if mode == "execution" else output / "archive" / mode
    parent.mkdir(parents=True, exist_ok=True)
    directory = parent / f"{datetime.now():%Y%m%d-%H%M%S}-{scope}-{uuid.uuid4().hex[:8]}"
    directory.mkdir()
    return directory


def auxiliary_directory(root, path, category):
    """Accept separated auxiliary folders and explicitly supported legacy output paths."""
    candidate = path.resolve(strict=True)
    for name in (category, "output"):
        parent = root / name
        resolved = parent.resolve()
        if resolved.is_relative_to(root.resolve()) and candidate != resolved and candidate.is_relative_to(resolved):
            return candidate
    raise ValueError(f"Input must be inside eval/windows-eval/{category} or legacy output")


def case_directory(directory, domain, task_id):
    for token in (domain, task_id):
        if not isinstance(token, str) or token in {".", ".."} or Path(token).name != token or ":" in token:
            raise ValueError("Unsafe case identity in report")
    result = directory / domain / task_id
    if not result.resolve().is_relative_to(directory.resolve()):
        raise ValueError("Case evidence path escapes its run")
    return result


def save_report(directory, report):
    """Keep full provenance and case details without duplicating them in the main report."""
    manifest_path = directory / "manifest.json"
    manifest = read_json(manifest_path) if manifest_path.is_file() else {}
    for key, value in report.items():
        if key in {"results", "summary", "stopped", "state", "layout_version", "manifest"}:
            continue
        if key in manifest and manifest[key] != value:
            manifest.setdefault("initial_values", {}).setdefault(key, manifest[key])
        manifest[key] = value
    if not manifest_path.is_file() or manifest != read_json(manifest_path):
        write_json(manifest_path, manifest)
    compact = {key: value for key, value in report.items() if key not in LARGE_FIELDS | {"results"}}
    compact.update({"layout_version": 1, "manifest": "manifest.json", "results": []})
    suite = manifest.get("original_suite", {})
    compact["full_manifest_cases"] = suite.get("case_count", report.get("full_manifest_cases"))
    for result in report.get("results", []):
        case = case_directory(directory, result["domain"], result["id"])
        case.mkdir(parents=True, exist_ok=True)
        details = case / "result.json"
        if report.get("layout_version") == 1 and result.get("details_file"):
            full_result = read_json(details)
        else:
            full_result = result
            write_json(details, full_result)
        row = {key: value for key, value in full_result.items() if key in RESULT_FIELDS}
        row["details_file"] = details.relative_to(directory).as_posix()
        compact["results"].append(row)
    write_json(directory / "report.json", compact)
    return compact


def update_index(output):
    output.mkdir(parents=True, exist_ok=True)
    latest = {}
    runs = []
    full_count = None
    expected_apps = {}
    for directory in sorted((output / "runs").glob("*")):
        if not directory.is_dir():
            continue
        path = directory / "report.json"
        if not path.is_file():
            continue
        report = read_json(path)
        manifest_path = directory / "manifest.json"
        if manifest_path.is_file():
            suite = read_json(manifest_path).get("original_suite", {})
            expected = {}
            for item in suite.get("cases", []):
                if isinstance(item.get("domain"), str) and isinstance(item.get("id"), str):
                    expected.setdefault(item["domain"], {})[item["id"]] = item.get("sha256")
            if expected:
                expected_apps = expected
        full_count = report.get("full_manifest_cases", full_count)
        report_link = path.relative_to(output).as_posix()
        runs.append({"directory": directory.name, "report": report_link, "state": report.get("state", "recorded")})
        results = {(row["domain"], row["id"]): row for row in report.get("results", [])}
        selections = report.get("selected", []) or [{"domain": domain, "id": task_id} for domain, task_id in results]
        for selected in selections:
            key = (selected["domain"], selected["id"])
            row = results.get(key, {"domain": key[0], "id": key[1], "status": report.get("state", "unscored"), "score": None})
            entry = dict(row, source_report=report_link, attempted=row.get("attempted", key in results))
            if "case_sha256" not in entry and selected.get("sha256"):
                entry["case_sha256"] = selected["sha256"]
            case = case_directory(directory, key[0], key[1])
            details = case / "result.json"
            full_result = read_json(details) if details.is_file() else row
            diagnostic = full_result.get("fsq_terminal", {}).get("error", {})
            entry["fsq_error_code"] = diagnostic.get("code")
            entry["application_candidates"] = diagnostic.get("details", {}).get("candidates", [])
            entry["goal_context"] = full_result.get("goal_context")
            context = full_result.get("goal_context")
            entry["execution_goal_policy"] = (
                context["policy"]
                if isinstance(context, dict) and context.get("policy")
                else report.get("execution_goal_policies", {}).get(key[0], report.get("execution_goal_policy", "original_instruction/v1"))
            )
            entry["session_mode"] = full_result.get("session_mode", "per_case_sandbox/v1")
            entry["reset"] = full_result.get("reset")
            entry["sandbox_id"] = full_result.get("sandbox_id")
            entry["text_evidence"] = []
            entry["fsq_evidence"] = []
            for item in full_result.get("fsq_evidence", {}).get("files", []):
                artifact = case / item["path"]
                if artifact.is_symlink() or not artifact.resolve().is_relative_to(case.resolve()) or not artifact.is_file():
                    raise ValueError("FSQ evidence path is unavailable or unsafe")
                if hashlib.sha256(artifact.read_bytes()).hexdigest() != item["sha256"]:
                    raise ValueError("FSQ evidence hash does not match")
                entry["fsq_evidence"].append(dict(item, path=artifact.relative_to(output).as_posix()))
            for item in full_result.get("evidence_files", []):
                if item.get("status") != "preserved":
                    continue
                artifact = case / item["path"]
                if artifact.is_symlink() or not artifact.resolve().is_relative_to(case.resolve()):
                    raise ValueError("Evidence link escapes its case")
                if not artifact.is_file():
                    raise ValueError("Preserved evidence file is missing")
                if hashlib.sha256(artifact.read_bytes()).hexdigest() != item["sha256"]:
                    raise ValueError("Preserved evidence hash does not match")
                entry["text_evidence"].append(dict(item, path=artifact.relative_to(output).as_posix()))
            latest[key] = entry
    cases = list(latest.values())
    scored = [row for row in cases if row.get("status") == "scored"]
    scores = [row["score"] for row in scored]
    if any(not isinstance(score, (int, float)) or not math.isfinite(float(score)) for score in scores):
        raise ValueError("Invalid score in saved run")
    summary = {
        "scope": "latest_recorded_case_results",
        "full_manifest_cases": full_count,
        "recorded_cases": len(cases),
        "scored_cases": len(scored),
        "unscored_cases": len(cases) - len(scored),
        "mean_scored_cases": sum(scores) / len(scores) if scores else None,
        "full_suite_mean": sum(scores) / full_count
        if full_count and len(scored) == full_count and len({row["session_mode"] for row in cases}) <= 1 and not any(row["session_mode"] == "per_app_debug_preserve/v1" for row in cases)
        else None,
        "source_runs_recorded_separately": len({row["source_report"] for row in cases}) > 1,
        "cases": cases,
    }
    summary["applications"] = []
    for app in build_application_reports(expected_apps, cases):
        if app["cases"]:
            directory = case_directory(output, "apps", app["domain"])
            directory.mkdir(parents=True, exist_ok=True)
            app["report"] = (directory / "index.html").relative_to(output).as_posix()
            write_json(directory / "report.json", app)
            (directory / "index.html").write_text(application_html(app), encoding="utf-8")
        summary["applications"].append({key: value for key, value in app.items() if key != "cases"})
    write_json(output / "summary.json", summary)
    write_json(output / "latest.json", {"report": runs[-1]["report"] if runs else None})
    rows = []
    for row in cases:
        label = CASE_NAMES.get(row["id"], f"{row['domain']} / {row['id'][:8]}")
        score = row.get("score")
        css = "pass" if row["status"] == "scored" and score == 1 else "other"
        evidence = " / ".join(f'<a href="{escape(item["path"], quote=True)}">{("生成文本" if item["role"] == "result" else "参考文本")}</a>' for item in row["text_evidence"]) or "未保留文本"
        fsq_links = " / ".join(f'<a href="{escape(item["path"], quote=True)}">{("FSQ HTML" if item["kind"] == "html" else "截图/步骤证据包")}</a>' for item in row["fsq_evidence"])
        if fsq_links:
            evidence += " / " + fsq_links
        rows.append(
            f'<tr><td>{escape(label)}</td><td class="{css}">{escape(str(score) if score is not None else "未评分")}</td>'
            f"<td>{escape(str(row.get('fsq_exit_code', '—')))}</td><td>{escape(STATE_NAMES.get(row['status'], row['status']))}</td>"
            f'<td><a href="{escape(row["source_report"], quote=True)}">报告</a></td><td>{evidence}</td></tr>'
        )
    history = "".join(f'<li><a href="{escape(run["report"], quote=True)}">{escape(run["directory"])}</a> — {escape(STATE_NAMES.get(run["state"], run["state"]))}</li>' for run in reversed(runs))
    app_rows = []
    for app in summary["applications"]:
        link = f'<a href="{escape(app["report"], quote=True)}">应用评测结果</a>' if app.get("report") else "尚未运行"
        state = "已完成" if app["complete"] else "已结束（存在未评分）" if app["all_cases_processed"] else "未开始" if app["state"] == "not_started" else "未完成"
        total = app["total_cases"] if app["total_cases"] is not None else "未知"
        app_rows.append(
            f"<tr><td>{escape(app['name'])}</td><td>{escape(app['version_display'])}</td><td>{state}</td><td>{app['processed_cases']}/{total}</td>"
            f"<td>{app['full_score_cases']}</td><td>{app['unscored_cases']}</td><td>{link}</td></tr>"
        )
    html = f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><title>Windows 评测结果</title>
<style>body{{font:16px system-ui;max-width:1100px;margin:36px auto;padding:0 20px;color:#222}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:12px;border-bottom:1px solid #ddd}}
.pass{{color:#087a35;font-weight:bold}}.other{{color:#985300}}a{{color:#1659ad}}small{{color:#555}}</style>
<h1>Windows 评测结果</h1>
<p>已记录 {len(cases)} 项 / 全量 {full_count if full_count is not None else "未知"} 项，已评分 {len(scored)} 项。
当前已评分部分平均分：{summary["mean_scored_cases"] if scores else "暂无"}。这不是全量通过率。</p>
<p><a href="summary.json">评分汇总 JSON</a> · <a href="latest.json">最新运行位置</a> · <a href="archive/">历史预检、失败和部署检查</a></p>
<h2>按应用汇总</h2>
<table><thead><tr><th>应用</th><th>实际版本</th><th>状态</th><th>已处理 case</th><th>满分 case</th><th>未评分 case</th><th>结果链接</th></tr></thead>
<tbody>{"".join(app_rows) or '<tr><td colspan="7">暂无应用结果。</td></tr>'}</tbody></table>
<h2>最新 case 结果</h2>
<table><thead><tr><th>应用 / 任务</th><th>独立评分</th><th>FSQ exit</th><th>状态</th><th>运行报告</th><th>文本证据</th></tr></thead>
<tbody>{"".join(rows) or '<tr><td colspan="6">还没有正式运行结果。预检不算评测。</td></tr>'}</tbody></table>
<p><small>现有 Notepad 历史记录没有截图，只有评分和文本证据。完整源码指纹及原始 case 清单保存在每个 run 的 manifest.json。</small></p>
<h2>正式运行记录</h2><ul>{history or "<li>暂无</li>"}</ul>
<p><small>缓存和依赖不在 output：见同级 .cache、.runtime、.tmp。归档记录保留，未删除。</small></p></html>"""
    (output / "index.html").write_text(html, encoding="utf-8")
    return summary
