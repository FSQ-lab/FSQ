# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json

from cli_evidence import project


def envelope(candidates):
    return json.dumps(
        {
            "schema_version": "fsq.machine/v1",
            "type": "error",
            "operation": "quick-test.run",
            "error": {"code": "quick_test.application_ambiguous", "details": {"candidates": candidates, "token": "SECRET"}},
        }
    )


def test_candidate_names_paths_and_ids_survive_projection():
    candidates = [
        {"label": "Google Chrome", "candidate_id": "windows:1", "app_path": r"C:\Program Files\Google\Chrome\Application\chrome.exe", "token": "SECRET"},
        {"label": "Microsoft Edge", "candidate_id": "windows:2", "app_path": r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"},
    ]
    result = project(envelope(candidates))["error"]["details"]
    assert result["candidate_count"] == 2 and result["candidates_omitted"] == 0
    assert result["candidates"][0] == {key: value for key, value in candidates[0].items() if key != "token"}
    assert result["candidates"][1] == candidates[1]
    assert "SECRET" not in json.dumps(result)


def test_unsafe_candidate_fields_are_not_exported():
    candidates = [
        {"label": "Bearer SECRET", "app_path": "https://user:SECRET@example.com/app.exe", "candidate_id": "SECRET"},
        {"label": "Unsafe\nSECRET", "app_path": r"\\user:SECRET\share\app.exe"},
        {"app_path": r"C:\private\auth.json"},
        {"label": "Chrome", "app_path": "C:\\apps\\chrome.exe?token=SECRET"},
    ]
    result = project(envelope(candidates))["error"]["details"]
    assert all("app_path" not in candidate for candidate in result["candidates"])
    assert all("candidate_id" not in candidate for candidate in result["candidates"])


def test_candidates_are_bounded_and_omissions_explicit():
    result = project(envelope([{"label": "Chrome", "candidate_id": f"windows:{index + 1}"} for index in range(10)]))["error"]["details"]
    assert result["candidate_count"] == 10 and len(result["candidates"]) == 8
    assert result["candidates_omitted"] == 2


def test_legacy_record_does_not_invent_candidate_names():
    result = project(envelope([]))["error"]["details"]
    assert result["candidates"] == [] and result["candidate_count"] == 0
