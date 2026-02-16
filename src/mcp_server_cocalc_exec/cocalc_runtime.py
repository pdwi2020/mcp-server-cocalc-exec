"""CoCalc runtime engine for auth, project lifecycle, execution, and cleanup."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import requests

API_BASE_URL = "https://cocalc.com/api/v2/"

# Reuse projects across tool calls in the same server process.
_PROJECT_CACHE: dict[str, str] = {}
_ACTIVE_PROJECT_ID: str | None = None


def _log(message: str) -> None:
    print(f"[cocalc-exec] {message}", file=sys.stderr)


def _is_empty(value: Any) -> bool:
    return value in (None, "", [], {}, ())


def _deep_find(data: Any, keys: tuple[str, ...]) -> Any:
    if isinstance(data, dict):
        for key in keys:
            if key in data and not _is_empty(data[key]):
                return data[key]
        for value in data.values():
            found = _deep_find(value, keys)
            if not _is_empty(found):
                return found
    elif isinstance(data, (list, tuple)):
        for item in data:
            found = _deep_find(item, keys)
            if not _is_empty(found):
                return found
    return None


def _coerce_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list, tuple)):
        try:
            return json.dumps(value, ensure_ascii=False)
        except Exception:
            return str(value)
    return str(value)


def _coerce_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except Exception:
        return None


def _is_already_running_error(message: str) -> bool:
    msg = (message or "").lower()
    return "already" in msg and ("running" in msg or "started" in msg)


def _extract_project_id(payload: dict[str, Any]) -> str | None:
    candidates = (
        payload.get("project_id"),
        payload.get("id"),
        payload.get("project", {}).get("project_id") if isinstance(payload.get("project"), dict) else None,
        payload.get("project", {}).get("id") if isinstance(payload.get("project"), dict) else None,
        payload.get("result", {}).get("project_id") if isinstance(payload.get("result"), dict) else None,
        payload.get("result", {}).get("id") if isinstance(payload.get("result"), dict) else None,
        _deep_find(payload, ("project_id", "id")),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def get_config() -> dict[str, str | None]:
    """Read required and optional CoCalc config from environment variables."""
    api_key = os.getenv("COCALC_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "[cocalc-exec] Missing required environment variable: COCALC_API_KEY"
        )

    project_id = os.getenv("COCALC_PROJECT_ID", "").strip() or None
    return {"api_key": api_key, "project_id": project_id}


def _api_call(api_key: str, endpoint: str, data: dict[str, Any]) -> dict[str, Any]:
    """POST JSON body to a CoCalc API endpoint and return parsed JSON response."""
    url = API_BASE_URL + endpoint.lstrip("/")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        response = requests.post(url, headers=headers, json=data, timeout=60)
    except requests.RequestException as exc:
        raise RuntimeError(
            f"[cocalc-exec] Network error calling CoCalc endpoint {endpoint}: {exc}"
        ) from exc

    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = response.text.strip()
        message = f"[cocalc-exec] CoCalc API call failed ({endpoint}): {exc}"
        if detail:
            message = f"{message}\n{detail}"
        raise RuntimeError(message) from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"[cocalc-exec] CoCalc API returned non-JSON response for {endpoint}: "
            f"{response.text[:500]}"
        ) from exc

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"[cocalc-exec] Unexpected CoCalc API response type for {endpoint}: {type(payload).__name__}"
        )

    return payload


def get_or_create_project(api_key: str, project_id: str | None) -> str:
    """Get provided project id or create/cache a new project."""
    global _ACTIVE_PROJECT_ID

    if project_id:
        _ACTIVE_PROJECT_ID = project_id
        return project_id

    cached = _PROJECT_CACHE.get(api_key)
    if cached:
        _ACTIVE_PROJECT_ID = cached
        return cached

    response = _api_call(api_key, "projects/create", {"title": "mcp-cocalc-exec"})
    created_project_id = _extract_project_id(response)
    if not created_project_id:
        raise RuntimeError(
            "[cocalc-exec] Failed to create project: response did not include a project id"
        )

    _PROJECT_CACHE[api_key] = created_project_id
    _ACTIVE_PROJECT_ID = created_project_id
    _log(f"Created project '{created_project_id}'")
    return created_project_id


def ensure_project_running(api_key: str, project_id: str) -> None:
    """Start project runtime, tolerating already-running responses."""
    try:
        response = _api_call(api_key, "projects/start", {"project_id": project_id})
    except Exception as exc:
        if _is_already_running_error(str(exc)):
            _log("Project already running; reusing existing runtime.")
            return
        raise RuntimeError(f"[cocalc-exec] Failed to start project: {exc}") from exc

    message = _coerce_text(_deep_find(response, ("message", "detail", "error", "status")))
    if _is_already_running_error(message):
        _log("Project already running; continuing.")


def execute_code(
    api_key: str, project_id: str, code: str, timeout: int = 300
) -> tuple[str, str, int]:
    """Execute python code on CoCalc and return (stdout, stderr, exit_code)."""
    response = _api_call(
        api_key,
        "projects/exec",
        {
            "project_id": project_id,
            "command": "python3",
            "args": ["-c", code],
            "timeout": timeout,
        },
    )

    stdout = _coerce_text(_deep_find(response, ("stdout", "out", "output", "logs", "text")))
    stderr = _coerce_text(_deep_find(response, ("stderr", "err", "error")))
    exit_code = _coerce_int(
        _deep_find(response, ("exit_code", "return_code", "returncode", "status_code", "rc", "code"))
    )

    if not stdout:
        result_value = response.get("result")
        if isinstance(result_value, str):
            stdout = result_value

    if exit_code is None:
        success = _deep_find(response, ("success", "ok"))
        if isinstance(success, bool):
            exit_code = 0 if success else 1
        else:
            status = _coerce_text(_deep_find(response, ("status", "state"))).strip().lower()
            exit_code = 1 if status in {"error", "failed", "failure"} else 0

    return stdout.strip("\n"), stderr.strip("\n"), exit_code


def stop_project(api_key: str, project_id: str) -> None:
    """Stop a CoCalc project runtime."""
    _api_call(api_key, "projects/stop", {"project_id": project_id})
