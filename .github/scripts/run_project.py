"""GitHub Actions runner: checkout a pinned public repo, run its setup + tests, record results.

Standard library only. Invoked by .github/workflows/run-project-tests.yml with:
  PROJECT_ID   - id in pipeline/definitions/<id>.json
  RUNNER_LABEL - the matrix runner label (e.g. ubuntu-latest)
  GITHUB_*     - provided by Actions
"""

from __future__ import annotations

import json
import os
import platform as py_platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESULTS_DIR = ROOT / "pipeline" / "results"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_definition(project_id: str) -> dict:
    path = ROOT / "jobs" / f"{project_id}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def run_cmd(cmd: str, cwd: Path, timeout_s: float, extra_env: dict | None = None) -> tuple[int, str, str, bool]:
    env = os.environ.copy()
    env.update(
        {
            "CI": "true",
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PIP_NO_INPUT": "1",
        }
    )
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", False
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        return 124, out or "", err or "", True


def checkout_target(repo: str, sha: str, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)

    git_commands = [
        ["git", "init", "-q"],
        ["git", "remote", "add", "origin", f"https://github.com/{repo}.git"],
        ["git", "fetch", "--depth", "1", "origin", sha],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ]
    ok = True
    for cmd in git_commands:
        proc = subprocess.run(cmd, cwd=str(dest), capture_output=True, text=True)
        if proc.returncode != 0:
            ok = False
            break
    if ok:
        return

    # Fallback: download the pinned tarball directly from codeload.
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    url = f"https://codeload.github.com/{repo}/tar.gz/{sha}"
    tar_path = Path(tempfile.gettempdir()) / f"{repo.replace('/', '_')}_{sha}.tar.gz"
    req = urllib.request.Request(url, headers={"User-Agent": "archx-realworld-pipeline/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tar_path, "wb") as f:
        shutil.copyfileobj(resp, f)
    extract_dir = Path(tempfile.mkdtemp(prefix="archx_target_"))
    with tarfile.open(tar_path, "r:gz") as tf:
        try:
            tf.extractall(extract_dir, filter="data")
        except TypeError:
            tf.extractall(extract_dir)
    top_dirs = [p for p in extract_dir.iterdir() if p.is_dir()]
    if not top_dirs:
        raise RuntimeError(f"Could not extract tarball from {url}")
    src = top_dirs[0]
    for item in src.iterdir():
        target = dest / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)
    shutil.rmtree(extract_dir, ignore_errors=True)
    try:
        tar_path.unlink()
    except OSError:
        pass


def platform_from_env() -> tuple[str, str]:
    label = os.environ.get("RUNNER_LABEL") or ""
    runner = label or os.environ.get("RUNNER_OS") or py_platform.system()
    low = runner.lower()
    if "ubuntu" in low or "linux" in low:
        plat = "linux"
    elif "windows" in low or low.startswith("win"):
        plat = "windows"
    elif "macos" in low or "mac" in low or "darwin" in low:
        plat = "macos"
    else:
        plat = "other"
    return plat, runner


def parse_pytest_summary(output: str) -> dict:
    tail = "\n".join(output.splitlines()[-40:])
    found: dict[str, int] = {}
    for num_s, label in re.findall(
        r"(\d+)\s+(passed|failed|skipped|errors?|xfailed|xpassed)\b", tail, flags=re.I
    ):
        key = label.lower()
        if key == "error":
            key = "errors"
        found[key] = int(num_s)
    if not found:
        return {"total": None, "passed": None, "failed": None, "skipped": None, "errors": None}
    passed = found.get("passed", 0)
    failed = found.get("failed", 0)
    skipped = found.get("skipped", 0)
    errors = found.get("errors", 0)
    return {
        "total": passed + failed + skipped + errors,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
    }


def parse_go_summary(output: str) -> dict:
    passed = len(re.findall(r"^--- PASS:", output, flags=re.M))
    failed = len(re.findall(r"^--- FAIL:", output, flags=re.M))
    skipped = len(re.findall(r"^--- SKIP:", output, flags=re.M))
    if passed + failed + skipped == 0:
        return {"total": None, "passed": None, "failed": None, "skipped": None, "errors": None}
    return {
        "total": passed + failed + skipped,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": 0,
    }


def tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return "...[truncated]...\n" + text[-limit:]


def main() -> int:
    project_id = os.environ["PROJECT_ID"]
    definition = load_definition(project_id)
    test_cfg = definition["test"]
    source_cfg = definition["source"]

    repo = source_cfg["repo"]
    sha = source_cfg["commit_sha"]
    platform, runner = platform_from_env()
    started_at = utc_now()

    work_root = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    target_dir = work_root / f"archx_target_{project_id}"
    checkout_target(repo, sha, target_dir)

    setup_workdir = target_dir / test_cfg.get("setup_workdir", ".")
    test_workdir = target_dir / test_cfg.get("workdir", ".")

    setup_stdout_parts: list[str] = []
    setup_stderr_parts: list[str] = []
    setup_failed = False
    setup_exit_code = 0
    t0 = time.monotonic()

    extra_env = test_cfg.get("env", {})
    setup_cmds = list(test_cfg.get("setup_commands", []))
    setup_cmds += list(test_cfg.get("setup_commands_by_platform", {}).get(platform, []))
    for cmd in setup_cmds:
        rc, out, err, timed_out = run_cmd(cmd, setup_workdir, 900, extra_env)
        setup_stdout_parts.append(f"$ {cmd}\n{out}")
        setup_stderr_parts.append(f"$ {cmd}\n{err}")
        if rc != 0:
            setup_failed = True
            setup_exit_code = rc
            break

    status: str
    exit_code: int
    test_stdout = ""
    test_stderr = ""
    test_command = test_cfg["test_command"]

    if setup_failed:
        status = "error"
        exit_code = setup_exit_code
    else:
        timeout_s = float(test_cfg.get("timeout_minutes", 30)) * 60
        rc, test_stdout, test_stderr, timed_out = run_cmd(test_command, test_workdir, timeout_s, extra_env)
        exit_code = rc
        if timed_out:
            status = "timeout"
        elif rc == 0:
            status = "passed"
        else:
            status = "failed"

    duration_s = round(time.monotonic() - t0, 2)
    finished_at = utc_now()

    combined_stdout = "\n".join(p for p in setup_stdout_parts if p.strip())
    combined_stdout += ("\n--- TEST STDOUT ---\n" if combined_stdout else "") + test_stdout
    combined_stderr = "\n".join(p for p in setup_stderr_parts if p.strip())
    combined_stderr += ("\n--- TEST STDERR ---\n" if combined_stderr else "") + test_stderr

    framework = (test_cfg.get("framework") or "").lower()
    if framework == "pytest" or "pytest" in test_command:
        summary = parse_pytest_summary(test_stdout + "\n" + test_stderr)
    elif framework in ("go test", "go") or "go test" in test_command:
        summary = parse_go_summary(test_stdout + "\n" + test_stderr)
    else:
        summary = {"total": None, "passed": None, "failed": None, "skipped": None, "errors": None}

    run_url = ""
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (
            f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
            f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        )

    result = {
        "project_id": project_id,
        "platform": platform,
        "runner": runner,
        "status": status,
        "exit_code": exit_code,
        "duration_s": duration_s,
        "command": test_command,
        "summary": summary,
        "stdout_tail": tail(combined_stdout, 8000),
        "stderr_tail": tail(combined_stderr, 4000),
        "started_at": started_at,
        "finished_at": finished_at,
        "run_url": run_url,
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "workflow": os.environ.get("GITHUB_WORKFLOW", ""),
        "runner_os": os.environ.get("RUNNER_OS", ""),
        "runner_arch": os.environ.get("RUNNER_ARCH", ""),
        "python_version": py_platform.python_version(),
        "target_commit_sha": sha,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_json = RESULTS_DIR / f"{project_id}__{platform}.json"
    out_json.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    out_log = RESULTS_DIR / f"{project_id}__{platform}.log"
    out_log.write_text(
        "\n".join(
            [
                f"project_id: {project_id}",
                f"repo: {repo}",
                f"commit_sha: {sha}",
                f"runner: {runner}",
                f"platform: {platform}",
                f"status: {status}",
                f"exit_code: {exit_code}",
                f"duration_s: {duration_s}",
                f"started_at: {started_at}",
                f"finished_at: {finished_at}",
                "===== STDOUT =====",
                combined_stdout,
                "===== STDERR =====",
                combined_stderr,
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    print(
        f"[archx] {project_id} on {runner}: {status} "
        f"(exit={exit_code}, duration={duration_s}s, summary={json.dumps(summary)})"
    )
    print(f"[archx] wrote {out_json.relative_to(ROOT)}")
    return 0 if status == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
