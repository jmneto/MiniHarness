"""Running one pwsh command in a fresh process."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .config import MAX_TIMEOUT_S

PRELUDE = (
    "$ProgressPreference = 'SilentlyContinue'\n"
    "[Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
)
POLL_S = 0.25


@dataclass
class ShellResult:
    text: str
    exit_code: int | None
    killed: bool
    duration_s: float
    chars: int
    output_path: Path


def validate_args(args: object, default_timeout: int) -> tuple[str, int]:
    """Return (command, timeout_s) or raise ValueError naming the problem."""
    if not isinstance(args, dict):
        raise ValueError("the arguments must be a JSON object")
    unknown = sorted(set(args) - {"command", "timeout_s"})
    if unknown:
        raise ValueError(f"unknown argument(s): {', '.join(unknown)}")
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command must be a non-empty string")
    timeout = args.get("timeout_s")
    if timeout is None:
        return command, default_timeout
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}, not {timeout!r}")
    return command, timeout


def build_script(command: str) -> str:
    return PRELUDE + command


def encode_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def truncate(text: str, max_chars: int, path: Path) -> str:
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    omitted = len(text) - 2 * half
    return f"{text[:half]}…[{omitted} characters omitted; full output: {path}]…{text[len(text) - half:]}"


def find_pwsh() -> str:
    path = shutil.which("pwsh")
    if not path:
        raise FileNotFoundError("pwsh (PowerShell 7) was not found on PATH")
    return path


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        proc.kill()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def run_pwsh(command: str, timeout_s: int, cwd: Path, out_path: Path, max_chars: int) -> ShellResult:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    argv = [find_pwsh(), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand",
            encode_command(build_script(command))]
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    start = time.monotonic()
    with open(out_path, "wb") as output:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=None,  # MiniHarness's own environment, which never holds configuration values
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
    killed = False
    try:
        deadline = start + timeout_s
        # Short waits keep Ctrl+C responsive on Windows. Waiting on the process, not a
        # pipe, means a Start-Process child holding the output file cannot block us.
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                killed = True
                kill_tree(proc)
                break
            try:
                proc.wait(timeout=min(POLL_S, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        kill_tree(proc)
        raise
    duration = time.monotonic() - start
    text = out_path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
    body = truncate(text, max_chars, out_path)
    trailer = f"[killed after {timeout_s}s timeout]" if killed else f"[exit {proc.returncode}, {duration:.1f}s]"
    separator = "" if not body or body.endswith("\n") else "\n"
    return ShellResult(
        text=f"{body}{separator}{trailer}",
        exit_code=None if killed else proc.returncode,
        killed=killed,
        duration_s=duration,
        chars=len(text),
        output_path=out_path,
    )
