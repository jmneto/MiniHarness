"""Session state and the request/tool-result loop."""

from __future__ import annotations

import ctypes
import getpass
import hashlib
import json
import os
import platform
import queue
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from . import shell
from .auth import AuthError, TokenProvider, redact
from .azure import ApiError, ModelClient, build_request
from .config import Config, atomic_write_bytes

TRANSCRIPT = "transcript.json"
LAST_GOOD = "transcript.last_good.json"
META = "session.json"
LAST_FOLDER = "last_folder"


def remembered_folder(home: Path) -> Path | None:
    """The working folder in use when MiniHarness last changed folders, if it still exists."""
    try:
        text = (Path(home) / LAST_FOLDER).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    folder = Path(text) if text else None
    return folder if folder and folder.is_absolute() and folder.is_dir() else None
JOURNAL = "journal.jsonl"
LOCK = "session.lock"

INTERRUPTED_OUTPUT = "[interrupted by the user before this finished]"
DECLINED_OUTPUT = "[not run: the user declined this command]"
INTERRUPT_NOTE = "[harness] the user interrupted your previous turn."
CONTEXT_MESSAGE = "the context no longer fits the model's window"
NAME_LENGTH = 60
MAX_EMPTY_RESPONSES = 3


class SessionError(Exception):
    """A session command that cannot be carried out; nothing was changed."""


class UI(Protocol):
    def write(self, text: str) -> None: ...
    def line(self, text: str = "", style: str | None = None) -> None: ...
    def end_line(self) -> None: ...
    def status(self, text: str) -> None: ...
    def clear_status(self) -> None: ...
    def refresh(self) -> None: ...
    def show_command(self, command: str, timeout_s: int) -> None: ...
    def confirm_command(self, command: str, timeout_s: int) -> tuple[str, str | None]: ...


# ---------------------------------------------------------------- small helpers

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def one_line(text: str, limit: int = NAME_LENGTH) -> str:
    return " ".join(text.split())[:limit]


def same_folder(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def relative_time(when: datetime | None) -> str:
    if when is None:
        return "unknown"
    seconds = (datetime.now().astimezone() - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 2 * 86400:
        return "yesterday"
    if seconds < 30 * 86400:
        return f"{int(seconds // 86400)} days ago"
    return when.strftime("%Y-%m-%d")


def format_size(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def format_cost(cost: float | None) -> str:
    return "" if cost is None else f"${cost:.2f}"


def folder_size(folder: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def read_items(data: bytes) -> list[dict]:
    """Parse transcript.json bytes; raise ValueError when they are not {"items": [objects]}."""
    obj = json.loads(data.decode("utf-8-sig"))
    if not isinstance(obj, dict) or not isinstance(obj.get("items"), list):
        raise ValueError('expected an object with an "items" list')
    items = obj["items"]
    if not all(isinstance(item, dict) for item in items):
        raise ValueError('every entry of "items" must be an object')
    return items


def encode_items(items: list[dict]) -> bytes:
    return json.dumps({"items": items}, ensure_ascii=False, indent=1).encode("utf-8")


def repair_pairs(items: list[dict]) -> int:
    """Give every function_call without an output the interrupted marker. Returns the count."""
    answered = {item.get("call_id") for item in items if item.get("type") == "function_call_output"}
    repaired = 0
    index = 0
    while index < len(items):
        item = items[index]
        if item.get("type") == "function_call" and item.get("call_id") not in answered:
            position = index + 1
            while position < len(items) and items[position].get("type") in ("function_call", "function_call_output"):
                position += 1
            items.insert(position, {"type": "function_call_output", "call_id": item.get("call_id"),
                                    "output": INTERRUPTED_OUTPUT})
            answered.add(item.get("call_id"))
            repaired += 1
        index += 1
    return repaired


# ---------------------------------------------------------------- process liveness and locks

_kernel32 = None


def pid_alive(pid: int) -> bool:
    """Whether a process exists, via OpenProcess/GetExitCodeProcess (never os.kill)."""
    global _kernel32
    if pid <= 0:
        return False
    if os.name != "nt":
        return Path(f"/proc/{pid}").exists()
    from ctypes import wintypes

    if _kernel32 is None:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        _kernel32 = k32
    process_query_limited_information = 0x1000
    still_active = 259
    error_access_denied = 5
    handle = _kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return ctypes.get_last_error() == error_access_denied
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return True
        return code.value == still_active
    finally:
        _kernel32.CloseHandle(handle)


def read_lock_pid(folder: Path) -> int | None:
    try:
        return int((folder / LOCK).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def lock_holder(folder: Path) -> int | None:
    """The pid of another live MiniHarness process holding the session, if any."""
    pid = read_lock_pid(folder)
    if pid is None or pid == os.getpid() or not pid_alive(pid):
        return None
    return pid


def acquire_lock(folder: Path) -> None:
    path = folder / LOCK
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = lock_holder(folder)
            if holder is not None:
                raise SessionError(f"session {folder.name[:8]} is open in another MiniHarness process (pid {holder})")
            _remove_stale_lock(path)
            continue
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        return
    raise SessionError(f"could not take the lock of session {folder.name[:8]}")


def _remove_stale_lock(path: Path) -> None:
    """Remove a lock whose process is gone, without removing one another process has just taken."""
    stale_pid = read_lock_pid(path.parent)
    if stale_pid is None:
        try:
            if time.time() - path.stat().st_mtime < 10:
                time.sleep(0.2)  # probably being written by the process that just created it
                return
        except FileNotFoundError:
            return
    moved = path.with_name(f"{LOCK}.{os.getpid()}.{uuid.uuid4().hex[:8]}.stale")
    try:
        os.rename(path, moved)  # only one process can move a given file
    except FileNotFoundError:
        return
    try:
        moved_pid = int(moved.read_text(encoding="ascii").strip() or "0")
    except (OSError, ValueError):
        moved_pid = 0
    if stale_pid is not None and moved_pid != stale_pid:
        try:
            os.rename(moved, path)  # it was a fresh lock taken meanwhile; put it back
            return
        except OSError:
            pass
    try:
        moved.unlink()
    except OSError:
        pass


def release_lock(folder: Path) -> None:
    if read_lock_pid(folder) == os.getpid():
        try:
            (folder / LOCK).unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- the session store

@dataclass
class Entry:
    id: str
    folder: Path
    meta: dict | None
    holder: int | None

    @property
    def damaged(self) -> bool:
        return self.meta is None

    @property
    def updated(self) -> datetime | None:
        return parse_time(self.meta.get("updated")) if self.meta else None

    @property
    def name(self) -> str:
        return str(self.meta.get("name") or "") if self.meta else ""


class Store:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.state = self.home / "session-state"
        self.memory = self.home / "memory"

    def entries(self) -> list[Entry]:
        if not self.state.is_dir():
            return []
        result = []
        for folder in self.state.iterdir():
            if not folder.is_dir():
                continue
            meta = None
            try:
                loaded = json.loads((folder / META).read_bytes().decode("utf-8-sig"))
                if isinstance(loaded, dict) and loaded.get("id"):
                    meta = loaded
            except (OSError, ValueError):
                pass
            result.append(Entry(folder.name, folder, meta, lock_holder(folder)))
        oldest = datetime.min.replace(tzinfo=datetime.now().astimezone().tzinfo)
        result.sort(key=lambda entry: (not entry.damaged, entry.updated or oldest), reverse=True)
        return result

    def for_folder(self, cwd: Path) -> list[Entry]:
        return [entry for entry in self.entries() if entry.meta and same_folder(entry.meta.get("cwd", ""), cwd)]

    def resolve(self, spec: str) -> Entry:
        """Find a session by full id, unique id prefix of 4+ characters, or exact name."""
        spec = spec.strip()
        if not spec:
            raise SessionError("name a session by id, id prefix, or name")
        entries = self.entries()
        lowered = spec.lower()
        exact = [entry for entry in entries if entry.id.lower() == lowered]
        if exact:
            return exact[0]
        matches = []
        for entry in entries:
            if (len(spec) >= 4 and entry.id.lower().startswith(lowered)) or (
                entry.name and entry.name.lower() == lowered
            ):
                matches.append(entry)
        if not matches:
            raise SessionError(f"no session matches {spec!r}; /sessions all lists them")
        if len(matches) > 1:
            listed = "\n".join(f"  {entry.id[:8]}  {entry.name or '(damaged)'}" for entry in matches)
            raise SessionError(f"{spec!r} matches several sessions; nothing was changed:\n{listed}")
        return matches[0]


# ---------------------------------------------------------------- environment description

_pwsh_version: str | None = None


def pwsh_version() -> str:
    global _pwsh_version
    if _pwsh_version is None:
        try:
            completed = subprocess.run(
                [shell.find_pwsh(), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command",
                 "$PSVersionTable.PSVersion.ToString()"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _pwsh_version = completed.stdout.strip() or "unknown"
        except (OSError, subprocess.SubprocessError):
            _pwsh_version = "unknown"
    return _pwsh_version


def os_description() -> str:
    if os.name != "nt":
        return platform.platform()
    version = platform.version()
    product = "Windows"
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
            product = str(winreg.QueryValueEx(key, "ProductName")[0])
    except OSError:
        pass
    try:
        build = int(version.split(".")[2])
    except (IndexError, ValueError):
        build = 0
    # ProductName still says "Windows 10" on Windows 11.
    if build >= 22000 and product.startswith("Windows 10"):
        product = "Windows 11" + product[len("Windows 10"):]
    return f"{product} {version}"


def environment_block(cwd: Path) -> str:
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    return (
        "<environment>\n"
        f"os: {os_description()}\n"
        f"pwsh: {pwsh_version()}\n"
        f"user: {getpass.getuser()}\n"
        f"cwd: {cwd}\n"
        f"date: {now:%Y-%m-%d %H:%M} {offset[:3]}:{offset[3:]}\n"
        "</environment>"
    )


def tool_schema(cwd: Path, default_timeout: int) -> dict:
    return {
        "type": "function",
        "name": "pwsh",
        "description": (
            f"Run a PowerShell 7 command as {getpass.getuser()} in {cwd}. Returns combined output and the exit code. "
            f"The process tree is killed after timeout_s seconds (default {default_timeout}). For a job that should "
            "outlive the call, start it with Start-Process and redirect its output to a file, then read that file later."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout_s": {"type": "integer", "description": "seconds before the command is killed"},
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    }


def load_prompt_template() -> str:
    return (Path(__file__).with_name("prompt.md")).read_text(encoding="utf-8").rstrip("\n")


def developer_message(text: str) -> dict:
    return {"type": "message", "role": "developer", "content": text}


def parse_output(response: dict) -> tuple[list[dict], list[dict], str]:
    """Split a final response object into transcript items, calls to run, and reply text."""
    items: list[dict] = []
    calls: list[dict] = []
    texts: list[str] = []
    for item in response.get("output") or []:
        if not isinstance(item, dict):
            continue
        items.append(item)
        kind = item.get("type")
        if kind == "message":
            parts = [part.get("text") or part.get("refusal") or "" for part in item.get("content") or []
                     if isinstance(part, dict) and part.get("type") in ("output_text", "refusal")]
            if any(parts):
                texts.append("".join(parts))
        elif kind == "function_call":
            calls.append(item)
    return items, calls, "\n\n".join(texts)


def _mentions_missing_output(text: str) -> bool:
    return "no tool output" in text or (("function call" in text or "function_call" in text or "tool call" in text)
                                        and "output" in text)


def _mentions_context(text: str) -> bool:
    return any(phrase in text for phrase in ("context length", "context_length", "context window", "maximum context"))


@dataclass
class Session:
    id: str
    folder: Path
    meta: dict
    items: list[dict]
    saved_sha: str | None = None
    saved_len: int = 0
    last_good: list[dict] | None = None
    since_good: list[dict] = field(default_factory=list)  # items the harness appended since last_good was set
    edit_pending: bool = False
    notes: list[str] = field(default_factory=list)
    last_elapsed: float = 0.0
    instructions: str = ""
    tools: list[dict] = field(default_factory=list)

    @property
    def cwd(self) -> Path:
        return Path(self.meta["cwd"])


COUNTERS = ("turn", "input_tokens", "cached_tokens", "output_tokens", "context_tokens")


class Agent:
    def __init__(self, config: Config, ui: UI, cwd: Path):
        self.config = config
        self.ui = ui
        self._cwd = Path(cwd).resolve()
        self.store = Store(config.home)
        self.tokens = TokenProvider(config)
        self.client = ModelClient(config, self.tokens)
        self.session: Session | None = None
        self.pending_name: str | None = None
        self.approve_all = False
        self._template = load_prompt_template()

    @property
    def cwd(self) -> Path:
        return self._cwd

    @cwd.setter
    def cwd(self, value: Path) -> None:
        """Change the working folder and remember it as the folder the next start uses."""
        self._cwd = Path(value)
        try:
            self.store.home.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(self.store.home / LAST_FOLDER, str(self._cwd).encode("utf-8"))
        except OSError:
            pass

    # ------------------------------------------------------------ persistence

    def _redact(self, text: str) -> str:
        return redact(text, self.tokens.secrets())

    def _new_meta(self, sid: str, name: str, named: bool, cwd: Path, forked_from: str | None = None) -> dict:
        stamp = now_iso()
        return {
            "id": sid, "name": name, "named": named, "cwd": str(cwd), "created": stamp, "updated": stamp,
            "deployment": self.config.deployment, "status": "idle", "forked_from": forked_from,
            "turn": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
            "cost_usd": 0.0 if self.config.prices_configured else None,
            "context_tokens": 0, "transcript_sha256": None,
        }

    def _prepare(self, session: Session) -> None:
        for key in COUNTERS:
            session.meta[key] = int(session.meta.get(key) or 0)
        session.instructions = (self._template.replace("{memory_dir}", str(self.store.memory))
                                .replace("{transcript_path}", str(session.folder / TRANSCRIPT)))
        session.tools = [tool_schema(session.cwd, self.config.default_timeout_s)]

    def _activate(self, session: Session) -> None:
        self.session = session
        self.cwd = session.cwd
        self.pending_name = None

    def _save(self) -> None:
        session = self.session
        data = encode_items(session.items)
        atomic_write_bytes(session.folder / TRANSCRIPT, data)
        session.saved_sha = sha256(data)
        session.saved_len = len(session.items)
        session.meta["transcript_sha256"] = session.saved_sha
        self._save_meta()
        if not session.edit_pending:
            # Everything here came from accepted requests and the harness, so it is the new rollback point.
            session.last_good = list(session.items)
            session.since_good = []
            try:
                atomic_write_bytes(session.folder / LAST_GOOD, data)
            except OSError:
                pass

    def _save_meta(self) -> None:
        session = self.session
        session.meta["updated"] = now_iso()
        atomic_write_bytes(session.folder / META, json.dumps(session.meta, ensure_ascii=False, indent=2).encode("utf-8"))

    def journal(self, kind: str, **fields: object) -> None:
        if self.session is None:
            return
        record = {"ts": now_iso(), "turn": self.session.meta.get("turn", 0), "kind": kind, **fields}
        line = self._redact(json.dumps(record, ensure_ascii=False))
        try:
            with open(self.session.folder / JOURNAL, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass

    def _append(self, item: dict) -> None:
        self.session.items.append(item)
        self.session.since_good.append(item)

    def _repair(self) -> int:
        session = self.session
        repair_pairs(session.since_good)
        return repair_pairs(session.items)

    def _flush_notes(self) -> None:
        session = self.session
        for note in session.notes:
            self._append(developer_message(note))
        session.notes = []

    def _check_edit(self) -> None:
        """Load transcript.json if something other than the harness changed it."""
        session = self.session
        try:
            data: bytes | None = (session.folder / TRANSCRIPT).read_bytes()
        except FileNotFoundError:
            data = None
        except OSError:
            return  # briefly locked by another process; checked again later
        digest = sha256(data) if data is not None else "missing"
        if digest == session.saved_sha:
            return
        session.saved_sha = digest
        try:
            if data is None:
                raise ValueError("the file is missing")
            items = read_items(data)
        except ValueError as exc:
            session.notes.append(f"[harness] transcript.json was edited but could not be loaded ({exc}); "
                                 "the previous transcript is used.")
            return
        before = session.saved_len
        unsaved = session.items[session.saved_len:]
        session.items = items + unsaved
        session.saved_len = len(items)
        session.edit_pending = True
        session.notes.append(f"[harness] loaded your edited transcript.json ({before} -> {len(items)} items).")
        self.journal("transcript_edit", items_before=before, items_after=len(items))

    # ------------------------------------------------------------ the meter

    def meter(self, console: bool, started: float | None = None) -> str:
        meta = self.session.meta if self.session else {key: 0 for key in COUNTERS} | {"cost_usd": 0.0}
        if started is not None:
            elapsed = time.monotonic() - started
        else:
            elapsed = self.session.last_elapsed if self.session else 0.0
        cost = format_cost(meta.get("cost_usd") or 0.0) if self.config.prices_configured else ""
        if console:
            parts = [f"turn {meta['turn']}", f"context {meta['context_tokens']:,}",
                     f"in {meta['input_tokens']:,} (cached {meta['cached_tokens']:,}) out {meta['output_tokens']:,}",
                     cost, f"{elapsed / 60:.1f} min"]
            return "[" + " | ".join(part for part in parts if part) + "]"
        parts = [f"[harness] turn {meta['turn']}", f"context {meta['context_tokens']:,} tokens",
                 f"total in {meta['input_tokens']:,} (cached {meta['cached_tokens']:,}) out {meta['output_tokens']:,}",
                 cost, f"{elapsed / 60:.1f} min elapsed"]
        return " | ".join(part for part in parts if part)

    def _count_usage(self, response: dict) -> float | None:
        usage = response.get("usage") or {}
        input_tokens = int(usage.get("input_tokens") or 0)
        cached = int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0)
        output_tokens = int(usage.get("output_tokens") or 0)
        meta = self.session.meta
        meta["input_tokens"] += input_tokens
        meta["cached_tokens"] += cached
        meta["output_tokens"] += output_tokens
        meta["context_tokens"] = input_tokens + output_tokens
        cost = self.config.cost(input_tokens, cached, output_tokens)
        if cost is not None:
            meta["cost_usd"] = (meta.get("cost_usd") or 0.0) + cost
        return cost

    # ------------------------------------------------------------ a user message and its turn

    def send(self, text: str) -> None:
        if self.session is None:
            content = environment_block(self.cwd) + "\n" + text
            self._create_session(text)
        else:
            content = text
        session = self.session
        self.approve_all = False
        started = time.monotonic()
        try:
            self._append({"type": "message", "role": "user", "content": content})
            self.journal("user", text=text)
            session.meta["status"] = "running"
            self._save_meta()
            outcome = self._run_turn(started)
            session.meta["status"] = "error" if outcome == "error" else "idle"
        except KeyboardInterrupt:
            self.ui.clear_status()
            self.ui.line("[interrupted]", "meter")
            self._end_abruptly()
            session.notes.append(INTERRUPT_NOTE)
            self.journal("interrupt")
            session.meta["status"] = "interrupted"
        except Exception as exc:  # a bug or I/O failure must not lose the session
            message = self._redact(f"{type(exc).__name__}: {exc}")
            self.ui.line(f"[error] {message}", "error")
            self._end_abruptly()
            self.journal("error", status=None, message=message)
            session.meta["status"] = "error"
        finally:
            session.last_elapsed = time.monotonic() - started
            try:
                self._save()
            except OSError as exc:
                self.ui.line(f"[error] could not save the session: {exc}", "error")

    def _end_abruptly(self) -> None:
        """Keep an edit made during the turn, then pair every open call."""
        try:
            self._check_edit()
        except Exception:
            pass
        self._repair()

    def _create_session(self, first_text: str) -> None:
        sid = str(uuid.uuid4())
        folder = self.store.state / sid
        folder.mkdir(parents=True)
        acquire_lock(folder)
        self.store.memory.mkdir(parents=True, exist_ok=True)
        named = self.pending_name is not None
        name = self.pending_name or one_line(first_text) or "untitled"
        session = Session(sid, folder, self._new_meta(sid, name, named, self.cwd), [])
        self._prepare(session)
        self._activate(session)
        self._save()
        self.journal("session", action="opened", name=name, forked_from=None)

    def _run_turn(self, started: float) -> str:
        config = self.config
        session = self.session
        calls_made = 0
        cost = 0.0
        empty = 0
        while True:
            if config.max_turns is not None and calls_made >= config.max_turns:
                return self._stop(f"MAX_TURNS ({config.max_turns})")
            if config.max_cost_usd is not None and config.prices_configured and cost >= config.max_cost_usd:
                return self._stop(f"MAX_COST_USD (${config.max_cost_usd:g})")
            self._check_edit()
            self._flush_notes()
            session.meta["turn"] += 1
            calls_made += 1
            result = self._call_with_recovery()
            if result is None:
                return "error"
            response, streamed_chars, duration = result
            items, calls, reply = parse_output(response)
            for item in items:
                self._append(item)
            status = str(response.get("status") or "completed")
            call_cost = self._count_usage(response)
            cost += call_cost or 0.0
            usage = response.get("usage") or {}
            self.journal("model_call", status=status,
                         input_tokens=int(usage.get("input_tokens") or 0),
                         cached_tokens=int((usage.get("input_tokens_details") or {}).get("cached_tokens") or 0),
                         output_tokens=int(usage.get("output_tokens") or 0), duration_s=round(duration, 2))
            if streamed_chars:
                self.ui.end_line()
                self.ui.line()
            elif reply:
                self.ui.line()
                self.ui.line(reply)
                self.ui.line()
            if reply:
                self.journal("assistant", text=reply)
            if status == "incomplete":
                reason = (response.get("incomplete_details") or {}).get("reason")
                self.ui.line(f"[response incomplete{': ' + str(reason) if reason else ''}; continuing]", "meter")
            for index, call in enumerate(calls, 1):
                output = self._run_call(call, index)
                self._append({"type": "function_call_output", "call_id": call.get("call_id"), "output": output})
            if calls:
                self._check_edit()
                self._append(developer_message(self.meter(console=False, started=started)))
            self.ui.line(self.meter(console=True, started=started), "meter")
            self.ui.refresh()
            self._save()
            if calls or reply:
                empty = 0
                if not calls and status != "incomplete":
                    return "done"
                continue
            empty += 1
            if empty >= MAX_EMPTY_RESPONSES:
                self._error(f"the model returned {MAX_EMPTY_RESPONSES} responses in a row with no text and no tool call")
                return "error"

    def _stop(self, limit: str) -> str:
        self.ui.line(f"[stopped: {limit} reached for this message]", "error")
        self.session.notes.append(f"[harness] your previous turn was stopped because {limit} was reached.")
        self.journal("error", status=None, message=f"stopped: {limit} reached")
        return "stopped"

    def _error(self, message: str, status: int | None = None) -> None:
        text = self._redact(message)
        self.ui.line(f"[error] {text}", "error")
        self.journal("error", status=status, message=text)

    # ------------------------------------------------------------ calling the model

    def _call_with_recovery(self) -> tuple[dict, int, float] | None:
        session = self.session
        tried: set[str] = set()
        while True:
            snapshot = list(session.items)
            body = build_request(self.config, session.instructions, session.tools, snapshot)
            try:
                result = self._call_model(body)
            except AuthError as exc:
                self._error(str(exc))
                return None
            except ApiError as exc:
                if self._recover(exc, tried):
                    continue
                return None
            session.last_good = snapshot
            session.since_good = []
            session.edit_pending = False
            try:
                atomic_write_bytes(session.folder / LAST_GOOD, encode_items(snapshot))
            except OSError:
                pass
            return result

    def _recover(self, exc: ApiError, tried: set[str]) -> bool:
        """Handle the errors that need a transcript change (context too large, 400 after an edit). True means retry."""
        session = self.session
        described = self._redact(exc.describe())
        lowered = (exc.message or "").lower()
        if exc.kind == "context":
            self._error(f"{CONTEXT_MESSAGE} ({described})", exc.status)
            return False
        if exc.kind == "bad_request":
            if session.edit_pending and session.last_good is not None and "edit" not in tried:
                tried.add("edit")
                session.items = list(session.last_good) + list(session.since_good)
                session.edit_pending = False
                self._repair()
                session.notes.append("[harness] the API rejected the request that followed your edit of "
                                     "transcript.json, so transcript.last_good.json was restored. "
                                     f"Error: {described[:1500]}")
                return self._retry_after_fix("the API rejected the edited transcript; restored "
                                             "transcript.last_good.json", described)
            if ("reasoning" in lowered or "encrypted" in lowered) and "reasoning" not in tried:
                tried.add("reasoning")
                session.items = [item for item in session.items if item.get("type") != "reasoning"]
                session.since_good = [item for item in session.since_good if item.get("type") != "reasoning"]
                if session.last_good is not None:
                    session.last_good = [item for item in session.last_good if item.get("type") != "reasoning"]
                session.notes.append("[harness] the API rejected the reasoning items in the transcript, "
                                     "so all of them were removed.")
                return self._retry_after_fix("the API rejected the reasoning items; removed them", described)
            if _mentions_missing_output(lowered) and "pairing" not in tried:
                tried.add("pairing")
                self._repair()
                return self._retry_after_fix("the API found a tool call without output; paired it", described)
            if _mentions_context(lowered):
                self._error(f"{CONTEXT_MESSAGE} ({described})", exc.status)
                return False
        self._error(described, exc.status)
        return False

    def _retry_after_fix(self, what: str, described: str) -> bool:
        self.ui.line(f"[{what}; retrying]", "error")
        self.journal("error", status=400, message=described)
        self._flush_notes()
        self._save()
        return True

    def _call_model(self, body: dict) -> tuple[dict, int, float]:
        """Run the HTTP work in a thread so Ctrl+C is handled promptly; print its events here."""
        events: queue.Queue = queue.Queue()
        cancel = threading.Event()
        box: dict = {}

        def work() -> None:
            try:
                box["response"] = self.client.create(body, events.put, cancel)
            except BaseException as exc:  # handed to the main thread
                box["error"] = exc
            finally:
                events.put(("done", None))

        started = time.monotonic()
        streamed = 0
        shown = -1
        worker = threading.Thread(target=work, name="model-call", daemon=True)
        worker.start()
        try:
            while True:
                try:
                    kind, payload = events.get(timeout=0.1)
                except queue.Empty:
                    if not streamed:
                        seconds = int(time.monotonic() - started)
                        if seconds != shown:
                            shown = seconds
                            self.ui.status(f"waiting for the model... {seconds}s")
                    continue
                if kind == "done":
                    break
                if kind == "delta":
                    if not streamed:
                        self.ui.line()  # a blank line before the reply
                    self.ui.write(payload)
                    streamed += len(payload)
                elif kind == "retry":
                    if payload.get("lost"):
                        self.ui.line("[connection lost; retrying]", "error")
                    self.ui.line(f"[retry {payload['attempt']}/5 in {payload['wait_s']:g}s: {payload['reason']}]", "error")
                    self.journal("retry", status=payload.get("status"), code=payload.get("code"),
                                 wait_s=payload.get("wait_s"), attempt=payload.get("attempt"))
        except KeyboardInterrupt:
            cancel.set()
            self.client.abort()
            raise
        finally:
            self.ui.clear_status()
        if "error" in box:
            raise box["error"]
        return box["response"], streamed, time.monotonic() - started

    # ------------------------------------------------------------ running one call

    def _run_call(self, call: dict, index: int) -> str:
        session = self.session
        name = call.get("name")
        if name != "pwsh":
            return self._call_failed(f'unknown tool "{name}"; the only tool is pwsh')
        try:
            args = json.loads(call.get("arguments") or "{}")
        except ValueError as exc:
            return self._call_failed(f"pwsh: the arguments are not valid JSON ({exc})")
        try:
            command, timeout = shell.validate_args(args, self.config.default_timeout_s)
        except ValueError as exc:
            return self._call_failed(f"pwsh: {exc}")
        self.journal("tool_call", command=command, timeout_s=timeout)
        if self.config.approve_commands and not self.approve_all:
            try:
                answer, reason = self.ui.confirm_command(command, timeout)
            except KeyboardInterrupt:
                self.journal("approval", answer="interrupted", reason=None)
                raise
            self.journal("approval", answer=answer, reason=reason)
            if answer == "no":
                self.ui.line("  [not run]", "fail")
                return DECLINED_OUTPUT + (f"\nReason: {reason}" if reason else "")
            if answer == "all":
                self.approve_all = True
        else:
            self.ui.show_command(command, timeout)
        out_path = session.folder / "out" / f"t{session.meta['turn']:03d}_c{index}.txt"
        try:
            result = shell.run_pwsh(command, timeout, session.cwd, out_path, self.config.tool_output_max_chars)
        except Exception as exc:
            text = f"pwsh: the tool call failed ({type(exc).__name__}: {exc})"
            self.journal("tool_result", exit_code=None, killed=False, duration_s=0, chars=0,
                         output_path=str(out_path))
            return self._call_failed(text)
        head = (f"[killed after {timeout}s timeout]" if result.killed
                else f"[exit {result.exit_code}, {result.duration_s:.1f}s]")
        self.ui.line(f"  {head} {result.chars} chars", "ok" if result.exit_code == 0 and not result.killed else "fail")
        self.journal("tool_result", exit_code=result.exit_code, killed=result.killed,
                     duration_s=round(result.duration_s, 2), chars=result.chars, output_path=str(result.output_path))
        return self._redact(result.text)

    def _call_failed(self, text: str) -> str:
        self.ui.line(f"  [{text}]", "fail")
        return text

    # ------------------------------------------------------------ session commands

    def close(self) -> None:
        session = self.session
        if session is None:
            return
        try:
            self._check_edit()  # keep an edit made since the last save instead of overwriting it
            if session.meta.get("status") == "running":
                session.meta["status"] = "idle"
            self._save()
            self.journal("session", action="closed", name=session.meta.get("name"),
                         forked_from=session.meta.get("forked_from"))
        finally:
            release_lock(session.folder)
            self.session = None

    def _load(self, entry: Entry) -> Session:
        """Open a stored session: check it, lock it, and read its transcript."""
        if entry.damaged:
            raise SessionError(f"session {entry.id} is damaged (its session.json cannot be read); /delete can remove it")
        meta = dict(entry.meta)
        cwd = Path(str(meta.get("cwd") or ""))
        if not meta.get("cwd") or not cwd.is_dir():
            raise SessionError(f"the session's working folder no longer exists: {cwd}")
        acquire_lock(entry.folder)
        try:
            data = (entry.folder / TRANSCRIPT).read_bytes()
            items = read_items(data)
        except (OSError, ValueError) as exc:
            release_lock(entry.folder)
            raise SessionError(f"transcript.json of session {entry.id[:8]} cannot be loaded ({exc})") from None
        meta["id"] = entry.id
        session = Session(entry.id, entry.folder, meta, items, saved_sha=sha256(data), saved_len=len(items))
        if meta.get("transcript_sha256") and meta["transcript_sha256"] != session.saved_sha:
            session.edit_pending = True
        try:
            session.last_good = read_items((entry.folder / LAST_GOOD).read_bytes())
        except (OSError, ValueError):
            session.last_good = None
        self._prepare(session)
        return session

    def _after_open(self, action: str) -> int:
        session = self.session
        repaired = self._repair()
        if repaired:
            session.notes.append(INTERRUPT_NOTE)
        session.meta["status"] = "idle"
        if repaired:
            self._save()
        else:
            self._save_meta()
        self.journal("session", action=action, name=session.meta.get("name"),
                     forked_from=session.meta.get("forked_from"))
        return repaired

    def resume(self, spec: str | None) -> list[str]:
        current = self.session.id if self.session else None
        if spec:
            entry = self.store.resolve(spec)
        else:
            candidates = [entry for entry in self.store.for_folder(self.cwd) if entry.id != current]
            if not candidates:
                raise SessionError("there is no other session for this folder; /sessions all lists every folder")
            entry = candidates[0]
        if entry.id == current:
            raise SessionError("that is already the current session")
        session = self._load(entry)
        try:
            self.close()
        except BaseException:
            release_lock(session.folder)
            raise
        self._activate(session)
        repaired = self._after_open("resumed")
        lines = [f'resumed {session.id[:8]} "{session.meta["name"]}" in {session.cwd}']
        if repaired:
            lines.append(f"{repaired} unanswered tool call(s) were marked interrupted")
        return lines

    def change_folder(self, text: str) -> list[str]:
        """Show or change the working folder; with a session open, the session and the model follow."""
        text = text.strip().strip('"').strip("'")
        if not text:
            return [f"working folder: {self.cwd}"]
        target = Path(os.path.expandvars(os.path.expanduser(text)))
        if not target.is_absolute():
            target = self.cwd / target
        target = target.resolve()
        if not target.is_dir():
            raise SessionError(f"not a folder: {target}")
        if same_folder(target, self.cwd):
            return [f"working folder: {self.cwd}"]
        before = self.cwd
        self.cwd = target
        session = self.session
        if session is None:
            previous = self.previous_session_line()
            return [f"working folder: {target}"] + ([previous] if previous else [])
        session.meta["cwd"] = str(target)
        session.tools = [tool_schema(target, self.config.default_timeout_s)]
        session.notes.append(f"[harness] the user changed the working folder from {before} to {target}; "
                             "commands now run there.")
        self._flush_notes()
        self._save()
        self.journal("setting", key="cwd", value=str(target))
        return [f"working folder: {target} (for this session from now on)"]

    def new(self, name: str | None) -> list[str]:
        self.close()
        self.pending_name = one_line(name, 200) if name and name.strip() else None
        return [f"new session in {self.cwd}; it is created when you send the first message"]

    def rename(self, name: str) -> list[str]:
        name = one_line(name, 200)
        if not name:
            raise SessionError("usage: /rename <name>")
        if self.session is None:
            self.pending_name = name
            return [f'the session will be named "{name}" when it is created']
        self.session.meta["name"] = name
        self.session.meta["named"] = True
        self._save_meta()
        self.journal("session", action="renamed", name=name, forked_from=self.session.meta.get("forked_from"))
        return [f'renamed to "{name}"']

    def fork(self, name: str | None) -> list[str]:
        original = self.session
        if original is None:
            raise SessionError("there is nothing to fork yet; send a message first")
        self._check_edit()
        self._save()
        sid = str(uuid.uuid4())
        folder = self.store.state / sid
        folder.mkdir(parents=True)
        try:
            acquire_lock(folder)
            data = (original.folder / TRANSCRIPT).read_bytes()
            atomic_write_bytes(folder / TRANSCRIPT, data)
            if (original.folder / LAST_GOOD).exists():
                atomic_write_bytes(folder / LAST_GOOD, (original.folder / LAST_GOOD).read_bytes())
            new_name = one_line(name, 200) if name and name.strip() else one_line(f"{original.meta['name']} (fork)", 200)
            meta = self._new_meta(sid, new_name, bool(name and name.strip()), original.cwd, forked_from=original.id)
            items = read_items(data)
            session = Session(sid, folder, meta, items, saved_sha=sha256(data), saved_len=len(items))
            session.last_good = list(original.last_good) if original.last_good is not None else None
            self._prepare(session)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self.close()
        self._activate(session)
        self._save()
        self._after_open("forked")
        return [f'forked {original.id[:8]} into {sid[:8]} "{new_name}"; you are now in the fork']

    def delete(self, spec: str, yes: bool) -> list[str]:
        entry = self.store.resolve(spec)
        if self.session and entry.id == self.session.id:
            raise SessionError("that is the current session; start or resume another one first")
        if entry.holder is not None:
            raise SessionError(f"session {entry.id[:8]} is open in another MiniHarness process (pid {entry.holder})")
        if entry.folder.resolve().parent != self.store.state.resolve():
            raise SessionError(f"{entry.folder} is not a session folder")
        label = f'{entry.id[:8]} "{entry.name}"' if not entry.damaged else f"{entry.id} (damaged)"
        description = f"{label}, {format_size(folder_size(entry.folder))}, at {entry.folder}"
        if not yes:
            return [f"would delete {description}", "add --yes to delete it"]
        shutil.rmtree(entry.folder)
        return [f"deleted {description}"]

    def prune(self, days: float, dry_run: bool, include_named: bool) -> list[str]:
        cutoff = datetime.now().astimezone() - timedelta(days=days)
        current = self.session.id if self.session else None
        targets = []
        for entry in self.store.entries():
            if entry.damaged or entry.id == current or entry.holder is not None:
                continue
            if entry.meta.get("named") and not include_named:
                continue
            if entry.updated is None or entry.updated > cutoff:
                continue
            targets.append(entry)
        if not targets:
            return ["no sessions to prune"]
        lines = []
        for entry in targets:
            description = f'{entry.id[:8]} "{entry.name}" (updated {relative_time(entry.updated)})'
            if dry_run:
                lines.append(f"would delete {description}")
            else:
                shutil.rmtree(entry.folder, ignore_errors=True)
                lines.append(f"deleted {description}")
        return lines

    def record_setting(self, key: str, value: str) -> None:
        self.journal("setting", key=key, value=value)

    # ------------------------------------------------------------ reports

    def previous_session(self) -> str | None:
        """The most recent session for the working folder, as `id "name" (updated ...)`."""
        entries = self.store.for_folder(self.cwd)
        if not entries:
            return None
        entry = entries[0]
        return f'{entry.id[:8]} "{entry.name}" (updated {relative_time(entry.updated)})'

    def previous_session_line(self) -> str | None:
        previous = self.previous_session()
        return f"Previous session here: {previous}. /resume to continue it." if previous else None

    def sessions_lines(self, show_all: bool) -> list[str]:
        entries = self.store.entries()
        if not show_all:
            entries = [entry for entry in entries if entry.damaged or same_folder(entry.meta.get("cwd", ""), self.cwd)]
        if not entries:
            suffix = "" if show_all else " for this folder; /sessions all lists every folder"
            return [f"no sessions{suffix}"]
        current = self.session.id if self.session else None
        lines = [f"  {'id':<8}  {'name':<28}  {'folder':<22}  {'updated':<13}  {'turns':>5}  {'cost':>6}  {'size':>7}"]
        for entry in entries:
            mark = "*" if entry.id == current else " "
            size = format_size(folder_size(entry.folder))
            if entry.damaged:
                lines.append(f"{mark} {entry.id:<8}  {'damaged':<28}  {'':<22}  {'':<13}  {'':>5}  {'':>6}  {size:>7}")
                continue
            name = entry.name
            if entry.holder is not None:
                name = f"{name[:21]:<21} (open)"
            elif len(name) > 28:
                name = name[:27] + "…"
            meta = entry.meta
            lines.append(
                f"{mark} {entry.id[:8]:<8}  {name:<28}  {str(meta.get('cwd', '')):<22}  "
                f"{relative_time(entry.updated):<13}  {int(meta.get('turn') or 0):>5}  "
                f"{format_cost(meta.get('cost_usd')):>6}  {size:>7}"
            )
        return lines

    def session_lines(self) -> list[str]:
        session = self.session
        if session is None:
            pending = f' (it will be named "{self.pending_name}")' if self.pending_name else ""
            return [f"no session yet; it is created when you send the first message{pending}", f"folder:   {self.cwd}"]
        meta = session.meta
        lines = [
            f"id:       {session.id}",
            f"name:     {meta.get('name')}" + ("  (named)" if meta.get("named") else ""),
            f"folder:   {meta.get('cwd')}",
            f"created:  {meta.get('created')}",
            f"updated:  {meta.get('updated')}",
            f"turns:    {meta.get('turn')}",
            f"tokens:   in {meta['input_tokens']:,} (cached {meta['cached_tokens']:,}) out {meta['output_tokens']:,}",
            f"cost:     {format_cost(meta.get('cost_usd')) or 'prices not configured'}",
            f"on disk:  {session.folder}",
        ]
        if meta.get("forked_from"):
            lines.append(f"forked from: {meta['forked_from']}")
        return lines
