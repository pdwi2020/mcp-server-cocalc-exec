"""MCP server for executing Python code on CoCalc cloud projects.

Exposes four tools via the FastMCP API:
- cocalc_execute: Run inline Python code on CoCalc
- cocalc_execute_file: Run a local .py file on CoCalc
- cocalc_execute_notebook: Run code and collect generated artifacts
- cocalc_stop_project: Stop the active project to conserve resources
"""

import base64
import json
import os
import re
import zipfile

from mcp.server.fastmcp import FastMCP

from . import cocalc_runtime

mcp = FastMCP("cocalc-exec")

# ── Cell wrapping / parsing ──────────────────────────────────────────────────

CELL_START = "===CELL_START_{n}==="
CELL_END = "===CELL_END_{n}==="
ARTIFACT_B64_START = "ARTIFACT_BASE64_START"
ARTIFACT_B64_END = "ARTIFACT_BASE64_END"


def _wrap_cells(code: str) -> tuple[str, int]:
    """Wrap code in cell-boundary markers so output can be parsed per-cell."""
    raw_cells = re.split(r"\n{2,}", code.strip())
    cells = [c.strip() for c in raw_cells if c.strip()]
    if not cells:
        cells = [code]

    wrapped_parts = []
    for i, cell in enumerate(cells):
        marker_start = CELL_START.format(n=i)
        marker_end = CELL_END.format(n=i)
        wrapped_parts.append(
            f'print("{marker_start}", flush=True)\n'
            f"{cell}\n"
            f'print("{marker_end}", flush=True)'
        )
    return "\n\n".join(wrapped_parts), len(cells)


def _parse_cell_output(stdout: str, num_cells: int) -> list[dict]:
    """Parse cell outputs from stdout using cell boundary markers."""
    cells = []
    for i in range(num_cells):
        start_marker = CELL_START.format(n=i)
        end_marker = CELL_END.format(n=i)
        pattern = re.escape(start_marker) + r"\n?(.*?)\n?" + re.escape(end_marker)
        match = re.search(pattern, stdout, re.DOTALL)
        cell_stdout = match.group(1).strip() if match else ""
        cells.append(
            {
                "cell_num": i,
                "stdout": cell_stdout,
                "status": "ok" if match else "no_output",
            }
        )
    return cells


def _extract_artifact_b64(stdout: str) -> str | None:
    """Extract base64-encoded artifact zip from stdout."""
    pattern = re.escape(ARTIFACT_B64_START) + r"\n(.*?)\n" + re.escape(ARTIFACT_B64_END)
    match = re.search(pattern, stdout, re.DOTALL)
    return match.group(1).strip() if match else None


# ── Runtime lifecycle helper ─────────────────────────────────────────────────


def _run_on_cocalc(code: str, timeout: int) -> tuple[str, str, int]:
    """Execute code on CoCalc and return (stdout, stderr, exit_code)."""
    config = cocalc_runtime.get_config()
    api_key = str(config["api_key"])
    project_id = cocalc_runtime.get_or_create_project(
        api_key=api_key, project_id=config["project_id"]
    )
    cocalc_runtime.ensure_project_running(api_key=api_key, project_id=project_id)
    return cocalc_runtime.execute_code(
        api_key=api_key,
        project_id=project_id,
        code=code,
        timeout=timeout,
    )


# ── Tools ────────────────────────────────────────────────────────────────────


@mcp.tool(
    annotations={
        "title": "Execute Python Code on CoCalc",
        "readOnlyHint": False,
        "destructiveHint": False,
    }
)
def cocalc_execute(code: str, timeout: int = 300) -> str:
    """Execute Python code on a CoCalc project runtime.

    Runs code remotely and returns structured JSON with per-cell output,
    errors, stderr, and exit code.

    Args:
        code: Python code to execute on CoCalc.
        timeout: Max execution time in seconds. Default: 300.
    """
    wrapped, num_cells = _wrap_cells(code)
    stdout, stderr, rc = _run_on_cocalc(wrapped, timeout)
    cells = _parse_cell_output(stdout, num_cells)
    errors = [c for c in cells if c["status"] != "ok"] if rc != 0 else []
    result = {"cells": cells, "errors": errors, "stderr": stderr, "exit_code": rc}
    return json.dumps(result, indent=2)


@mcp.tool(
    annotations={
        "title": "Execute Python File on CoCalc",
        "readOnlyHint": False,
        "destructiveHint": False,
    }
)
def cocalc_execute_file(file_path: str, timeout: int = 300) -> str:
    """Execute a local Python file on a CoCalc project runtime.

    Reads the file contents and sends them for execution on CoCalc.

    Args:
        file_path: Path to a local .py file.
        timeout: Max execution time in seconds. Default: 300.
    """
    file_path = os.path.expanduser(file_path)
    if not os.path.isfile(file_path):
        return json.dumps({"error": f"File not found: {file_path}"}, indent=2)

    try:
        with open(file_path, encoding="utf-8") as file_obj:
            code = file_obj.read()
    except Exception as exc:
        return json.dumps({"error": f"Failed to read file: {exc}"}, indent=2)

    wrapped, num_cells = _wrap_cells(code)
    stdout, stderr, rc = _run_on_cocalc(wrapped, timeout)
    cells = _parse_cell_output(stdout, num_cells)
    errors = [c for c in cells if c["status"] != "ok"] if rc != 0 else []
    result = {"cells": cells, "errors": errors, "stderr": stderr, "exit_code": rc}
    return json.dumps(result, indent=2)


@mcp.tool(
    annotations={
        "title": "Execute Code and Download Artifacts from CoCalc",
        "readOnlyHint": False,
        "destructiveHint": False,
    }
)
def cocalc_execute_notebook(code: str, output_dir: str, timeout: int = 300) -> str:
    """Execute Python code on CoCalc and collect generated artifacts.

    Runs the code, then scans the runtime for output files (images, CSVs,
    models, etc.), zips them, and downloads to a local directory.

    Args:
        code: Python code to execute on CoCalc.
        output_dir: Local directory to save artifacts zip and extracted files.
        timeout: Max execution time in seconds. Default: 300.
    """
    output_dir = os.path.expanduser(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    artifact_code = '''

# --- cocalc-exec artifact collection ---
import base64, os, zipfile

_artifact_dir = "/tmp/cocalc_artifacts"
os.makedirs(_artifact_dir, exist_ok=True)

_scan_dirs = ["/tmp", os.getcwd()]
_skip_prefixes = ["/tmp/cocalc_artifacts", "/tmp/."]
_collected = []
for _scan_dir in _scan_dirs:
    if not os.path.isdir(_scan_dir):
        continue
    for _root, _dirs, _files in os.walk(_scan_dir):
        _dirs[:] = [d for d in _dirs if not d.startswith('.')]
        if any(_root.startswith(prefix) for prefix in _skip_prefixes):
            continue
        for _file_name in _files:
            _file_path = os.path.join(_root, _file_name)
            if _file_name.endswith((
                '.png', '.jpg', '.jpeg', '.gif', '.svg', '.csv', '.json', '.txt',
                '.pt', '.pth', '.h5', '.pkl', '.npy', '.npz', '.onnx', '.mp4',
                '.wav', '.mp3', '.pdf'
            )):
                try:
                    if os.path.getsize(_file_path) < 50 * 1024 * 1024:
                        _collected.append(_file_path)
                except OSError:
                    pass

if _collected:
    _zip_path = "/tmp/cocalc_artifacts.zip"
    with zipfile.ZipFile(_zip_path, 'w', zipfile.ZIP_DEFLATED) as _zip_file:
        for _file_path in _collected:
            _zip_file.write(_file_path, os.path.basename(_file_path))
    with open(_zip_path, 'rb') as _zip_handle:
        _b64_payload = base64.b64encode(_zip_handle.read()).decode('ascii')
    print("ARTIFACT_BASE64_START")
    print(_b64_payload)
    print("ARTIFACT_BASE64_END")
    print(f"[cocalc-exec] Collected {len(_collected)} artifact(s)", flush=True)
else:
    print("[cocalc-exec] No artifacts found to collect", flush=True)
'''

    full_code = code + artifact_code
    wrapped, num_cells = _wrap_cells(full_code)
    stdout, stderr, rc = _run_on_cocalc(wrapped, timeout)
    cells = _parse_cell_output(stdout, num_cells)
    errors = [c for c in cells if c["status"] != "ok"] if rc != 0 else []

    artifact_files = []
    artifacts_zip_path = None
    b64_data = _extract_artifact_b64(stdout)
    if b64_data:
        try:
            zip_bytes = base64.b64decode(b64_data)
            artifacts_zip_path = os.path.join(output_dir, "cocalc_artifacts.zip")
            with open(artifacts_zip_path, "wb") as file_obj:
                file_obj.write(zip_bytes)
            with zipfile.ZipFile(artifacts_zip_path, "r") as zip_obj:
                artifact_files = zip_obj.namelist()
                zip_obj.extractall(output_dir)
        except Exception as exc:
            errors.append({"artifact_error": str(exc)})

    result = {
        "cells": cells,
        "errors": errors,
        "artifacts_zip": artifacts_zip_path,
        "artifact_files": artifact_files,
        "stderr": stderr,
        "exit_code": rc,
    }
    return json.dumps(result, indent=2)


@mcp.tool(
    annotations={
        "title": "Stop CoCalc Project",
        "readOnlyHint": False,
        "destructiveHint": False,
    }
)
def cocalc_stop_project() -> str:
    """Stop the cached CoCalc project to conserve cloud resources."""
    try:
        config = cocalc_runtime.get_config()
        api_key = str(config["api_key"])
        project_id = (
            cocalc_runtime._ACTIVE_PROJECT_ID
            or config["project_id"]
            or cocalc_runtime._PROJECT_CACHE.get(api_key)
        )
        if not project_id:
            return json.dumps({"status": "no_active_project"}, indent=2)

        cocalc_runtime.stop_project(api_key=api_key, project_id=project_id)
        return json.dumps({"status": "stopped"}, indent=2)
    except Exception as exc:
        return json.dumps({"error": str(exc)}, indent=2)


# ── Entry point ──────────────────────────────────────────────────────────────


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
