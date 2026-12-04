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

from application_reports import application_html, application_summary, build_application_reports
from goal_context import CHROME_OVERRIDES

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
    "application_lifecycle",
    "application_cleanup",
    "profile_data_preserved",
    "launch_context",
    "execution_progress",
    "request_id",
    "execution_adaptations",
    "calculator_preparation",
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


def chrome_debug_summary(output):
    ledger_path = output / "chrome-single-reruns.json"
    if not ledger_path.is_file():
        return None
    ledger = read_json(ledger_path)
    expected = {task_id: entry["source_sha256"] for task_id, entry in read_json(CHROME_OVERRIDES)["cases"].items()}
    if ledger.get("kind") != "latest_independent_debug_reruns" or ledger.get("not_a_formal_benchmark_mean") is not True or ledger.get("total_cases") != len(expected):
        raise ValueError("Chrome debug ledger has an incompatible result scope")
    if not (output / "chrome-single-reruns.html").is_file():
        raise ValueError("Chrome debug detail page is missing")
    limitations = ledger.get("limitations", [])
    if not isinstance(limitations, list) or any(not isinstance(item, str) for item in limitations):
        raise ValueError("Chrome debug limitations must be a string list")
    cases = []
    seen = set()
    for item in ledger["cases"]:
        task_id = item["id"]
        if task_id in seen or task_id not in expected:
            raise ValueError("Chrome debug ledger contains a duplicate or unknown case")
        seen.add(task_id)
        relative = Path(item["report"])
        if relative.is_absolute() or ".." in relative.parts or relative.parts[:2] != ("archive", "debug"):
            raise ValueError("Chrome debug result path must remain in the debug archive")
        path = output / relative
        if path.is_symlink() or not path.resolve().is_relative_to((output / "archive" / "debug").resolve()) or not path.is_file():
            raise ValueError("Chrome debug result path is unavailable or unsafe")
        details = read_json(path)
        if details.get("domain") != "chrome" or any(details.get(key) != item.get(key) for key in ("id", "status", "score", "fsq_exit_code")):
            raise ValueError("Chrome debug ledger differs from its referenced result")
        digest = details.get("case_sha256")
        if not isinstance(digest, str) or digest.lower() != expected[task_id].lower() or details.get("session_mode") != "per_app_debug_preserve/v1":
            raise ValueError("Chrome debug result has a different case definition or execution mode")
        score = details["score"]
        if (details["status"] == "scored") != (score is not None) or score is not None and (not isinstance(score, (int, float)) or not math.isfinite(float(score)) or not 0 <= score <= 1):
            raise ValueError("Chrome debug result has an invalid score")
        context = details.get("goal_context")
        row = {key: details[key] for key in ("domain", "id", "status", "score", "case_sha256", "session_mode")}
        row.update(
            attempted=True,
            source_report=relative.as_posix(),
            fsq_exit_code=details.get("fsq_exit_code"),
            applications=details.get("applications", []),
            goal_context=context,
            execution_goal_policy=context["policy"] if isinstance(context, dict) and context.get("policy") else "original_instruction/v1",
            errors=details.get("errors", []),
        )
        cases.append(row)
    app = application_summary("chrome", expected, cases)
    scores = [row["score"] for row in cases if row["status"] == "scored"]
    app.update(
        scope=ledger["kind"],
        report="chrome-single-reruns.html",
        ledger="chrome-single-reruns.json",
        updated_at=ledger.get("updated_at"),
        score_sum=sum(scores),
        partial_score_cases=sum(0 < score < 1 for score in scores),
        zero_score_cases=sum(score == 0 for score in scores),
        mean_scored_cases=None,
        full_app_mean=None,
        limitations=limitations,
    )
    app["brief"] = f"Chrome 调试复测：已尝试 {app['processed_cases']}/{app['total_cases']}，已评分 {app['scored_cases']}，未评分 {app['unscored_cases']}；累计 {app['score_sum']:.4f} 分。"
    return app


def update_index(output):
    output.mkdir(parents=True, exist_ok=True)
    chrome_debug = chrome_debug_summary(output)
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
            entry["application_cleanup"] = full_result.get("application_cleanup", "not_recorded")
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
        "score_scope": "formal_runs_only",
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
        "debug_applications": [chrome_debug] if chrome_debug is not None else [],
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
    display_apps = []
    debug_displayed = False
    for app in summary["applications"]:
        if chrome_debug is not None and app["domain"] == "chrome" and not app["processed_cases"]:
            display_apps.append((chrome_debug, "调试复测（非隔离）"))
            debug_displayed = True
        else:
            display_apps.append((app, "正式运行"))
    if chrome_debug is not None and not debug_displayed:
        display_apps.append((chrome_debug, "调试复测（非隔离）"))
    for app, scope in display_apps:
        link = f'<a href="{escape(app["report"], quote=True)}">应用评测结果</a>' if app.get("report") else "尚未运行"
        state = "已完成" if app["complete"] else "已结束（存在未评分）" if app["all_cases_processed"] else "未开始" if app["state"] == "not_started" else "未完成"
        total = app["total_cases"] if app["total_cases"] is not None else "未知"
        app_rows.append(
            f"<tr><td>{escape(app['name'])}</td><td>{scope}</td><td>{escape(app['version_display'])}</td><td>{state}</td><td>{app['processed_cases']}/{total}</td>"
            f"<td>{app['full_score_cases']}</td><td>{app['unscored_cases']}</td><td>{link}</td></tr>"
        )
    debug_html = ""
    if chrome_debug is not None:
        notes = "".join(f"<li>{escape(note)}</li>" for note in chrome_debug["limitations"])
        debug_html = f"""<h2 id="chrome-debug-results">Google Chrome：逐条调试复测</h2>
<p>{escape(chrome_debug["brief"])}</p>
<p>满分 {chrome_debug["full_score_cases"]}，部分得分 {chrome_debug["partial_score_cases"]}，0 分 {chrome_debug["zero_score_cases"]}，未评分 {chrome_debug["unscored_cases"]}。
未评分不算 0 分；复用 Sandbox/profile 且未恢复基线，不计入正式均值或全量通过率。</p>
<p><a href="chrome-single-reruns.html">Chrome 逐条结果、报告及证据</a> · <a href="chrome-single-reruns.json">Chrome 调试汇总 JSON</a></p>
<ul>{notes}</ul>"""
    html = f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><title>Windows 评测结果</title>
<style>body{{font:16px system-ui;max-width:1100px;margin:36px auto;padding:0 20px;color:#222}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:12px;border-bottom:1px solid #ddd}}
.pass{{color:#087a35;font-weight:bold}}.other{{color:#985300}}a{{color:#1659ad}}small{{color:#555}}</style>
<h1>Windows 评测结果</h1>
<p>正式运行已记录 {len(cases)} 项 / 全量 {full_count if full_count is not None else "未知"} 项，已评分 {len(scored)} 项。
当前已评分部分平均分：{summary["mean_scored_cases"] if scores else "暂无"}。这不是全量通过率。</p>
<p><a href="summary.json">评分汇总 JSON</a> · <a href="latest.json">最新运行位置</a> · <a href="archive/">历史预检、失败和部署检查</a></p>
<h2>按应用汇总</h2>
<table><thead><tr><th>应用</th><th>结果口径</th><th>实际版本</th><th>状态</th><th>已处理 case</th><th>满分 case</th><th>未评分 case</th><th>结果链接</th></tr></thead>
<tbody>{"".join(app_rows) or '<tr><td colspan="8">暂无应用结果。</td></tr>'}</tbody></table>
{debug_html}
<h2>正式运行：最新 case 结果</h2>
<table><thead><tr><th>应用 / 任务</th><th>独立评分</th><th>FSQ exit</th><th>状态</th><th>运行报告</th><th>文本证据</th></tr></thead>
<tbody>{"".join(rows) or '<tr><td colspan="6">还没有正式运行结果。预检不算评测。</td></tr>'}</tbody></table>
<p><small>现有 Notepad 历史记录没有截图，只有评分和文本证据。完整源码指纹及原始 case 清单保存在每个 run 的 manifest.json。</small></p>
<h2>正式运行记录</h2><ul>{history or "<li>暂无</li>"}</ul>
<p><small>缓存和依赖不在 output：见同级 .cache、.runtime、.tmp。归档记录保留，未删除。</small></p></html>"""
    (output / "index.html").write_text(html, encoding="utf-8")
    return summary
