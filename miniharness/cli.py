"""The REPL: input, slash commands, approval prompts, and console output."""

from __future__ import annotations

import math
import os
import shutil
import sys
import urllib.parse
from pathlib import Path
from typing import Callable, TextIO

from . import config as config_module
from .agent import Agent, SessionError, format_cost, remembered_folder
from .config import Config, ConfigError, REQUIRED_KEYS
from .editor import LineEditor, cells, console_editor

PROMPT = "> "
CONTINUATION_PROMPT = "... "
APPROVAL_QUESTION = "Run this command?  y = yes   n = no   a = yes to the rest of this turn "
REASON_PROMPT = "Reason (optional, sent to the model): "

RESET = "\x1b[0m"
BAR_STYLE = "\x1b[48;5;236m\x1b[97m"  # bright white on dark gray
BAR_HINT = "/?"
STYLES = {
    "user": "\x1b[96m",            # bright cyan: your input
    "slash": "\x1b[32m",           # green: slash command output
    "command": "\x1b[38;5;208m",   # orange: a command the model wants to run
    "ask": "\x1b[93m",             # bright yellow: the approval question
    "ok": "\x1b[32m",              # green: exit 0
    "fail": "\x1b[31m",            # red: non-zero exit, killed, or not run
    "meter": "\x1b[90m",           # dark gray: meter and waiting status
    "error": "\x1b[31m",           # red: errors and warnings
    "title": "\x1b[1;97m",         # bold bright white: the help title
    "heading": "\x1b[1;93m",       # bold bright yellow: help section headings
    "plain": "\x1b[0m",            # the console color, inside slash output
}

HELP_SECTIONS = [
    ("General", [
        ("/help, /?", "this help"),
        ("/cls", "clear the screen"),
        ("/status", "model, folder, settings, session, and usage"),
        ("/approve [on|off]", "command approval, now and in .env"),
        ("/cd [folder]", "show or change the working folder (relative, ~ and %VAR% work)"),
        ("/exit, /quit, /q", "quit"),
    ]),
    ("Sessions", [
        ("/session", "the current session"),
        ("/sessions [all]", "sessions for this folder (all: every folder)"),
        ("/new [name]", "start a new session in this folder"),
        ("/resume [sessionid]", "continue another session (alias /continue)"),
        ("/rename <name>", "rename the current session"),
        ("/fork [name]", "copy the current session and switch to the copy"),
        ("/delete <session> [--yes]", "delete a session (without --yes, only show it)"),
        ("/prune --older-than <days>", "delete sessions idle for <days> days"),
        ("", "  --dry-run lists them, --include-named also removes named ones"),
    ]),
    ("Keys", [
        ("Enter", "send"),
        ("Ctrl+Enter, \\ at line end", "new line; pasted text keeps its line breaks"),
        ("Up, Down", "move between lines, then through earlier messages"),
        ("Esc", "clear the input"),
        ("Ctrl+C", "stop the running turn"),
        ("Ctrl+Z", "quit, on an empty line (plain input: Ctrl+Z, then Enter)"),
        ("//text", "send text that starts with a slash (//etc/hosts sends /etc/hosts)"),
    ]),
]
HELP_FOOTER = "A session is named by its full id, a unique id prefix of 4+ characters, or its exact name."
HELP_WIDTH = 28


def compact(count: int) -> str:
    """12345 -> 12.3k, 1234567 -> 1.2M."""
    if count < 1000:
        return str(count)
    if count < 1_000_000:
        return f"{count / 1000:.1f}k"
    return f"{count / 1_000_000:.1f}M"


def fit(text: str, width: int) -> str:
    """Cut text to at most `width` console columns."""
    used = 0
    for index, ch in enumerate(text):
        used += cells(ch)
        if used > width:
            return text[:index]
    return text


class Cli:
    def __init__(self, config: Config, input_fn: Callable[[str], str] = input, out: TextIO | None = None,
                 cwd: str | os.PathLike | None = None, warnings: list[str] | None = None,
                 editor: LineEditor | None = None):
        self.config = config
        self.input_fn = input_fn
        self.out = out or sys.stdout
        self.editor = editor
        self.warnings = warnings or []
        self._at_line_start = True
        self._status_width = 0
        isatty = getattr(self.out, "isatty", None)
        self._tty = bool(isatty and isatty())
        # The console editor exists only once VT processing is on, so it doubles as the test for color support.
        self._color = self._tty and editor is not None
        self._style: str | None = None
        self._bar_rows = 0  # console rows when the bar's scroll region was set; 0 means not set
        self._bar_note = ""
        if self._color:
            editor.color = STYLES["user"]
            editor.footer = self._bar_sequence
        start = Path(cwd) if cwd else remembered_folder(config.home) or Path(os.getcwd())
        self.agent = Agent(config, self, start)

    # ------------------------------------------------------------ the bar on the bottom row

    def bar_text(self) -> str:
        config = self.config
        session = self.agent.session
        meta = session.meta if session else {}
        parts = ["MiniHarness", config.deployment]
        if self._bar_note:
            parts.append(self._bar_note)
        parts += [f"turn {meta.get('turn', 0)}", f"ctx {compact(meta.get('context_tokens', 0))}",
                  f"in {compact(meta.get('input_tokens', 0))} (cached {compact(meta.get('cached_tokens', 0))})"
                  f" out {compact(meta.get('output_tokens', 0))}"]
        if config.prices_configured:
            parts.append(format_cost(meta.get("cost_usd") or 0.0))
        parts += [session.id[:8] if session else "no session",
                  f"approval {'on' if config.approve_commands else 'off'}"]
        return " │ ".join(parts)

    def _bar_sequence(self) -> str:
        """Draw the bar on the last row, keeping the cursor where it is; the rows above scroll beneath it."""
        if not self._color:
            return ""
        size = shutil.get_terminal_size()
        rows, cols = size.lines, size.columns
        if rows < 3:
            return ""
        prefix = ""
        if rows != self._bar_rows:
            if self._bar_rows:  # resized: erase the old bar, which may now sit inside the scrolling rows
                prefix = f"\x1b7\x1b[{self._bar_rows};1H\x1b[0m\x1b[2K\x1b8"
            # Index down and back up so the cursor is off the last row, then limit scrolling to the rows above it.
            prefix += f"\x1bD\x1bM\x1b7\x1b[1;{rows - 1}r\x1b8"
            self._bar_rows = rows
        # " text ... /? " in cols - 1 columns, so nothing is written to the last column
        text = fit(self.bar_text(), max(cols - 3 - len(BAR_HINT), 0))
        gap = " " * max(cols - 1 - 1 - cells(text) - len(BAR_HINT), 1)
        return f"{prefix}\x1b7\x1b[{rows};1H{BAR_STYLE}\x1b[2K {text}{gap}{BAR_HINT}{RESET}\x1b8"

    def refresh(self) -> None:
        sequence = self._bar_sequence()
        if sequence:
            self.out.write(sequence)
            self.out.flush()

    def _remove_bar(self) -> None:
        if self._bar_rows:
            rows = shutil.get_terminal_size().lines
            self.out.write(f"\x1b7\x1b[r\x1b[{rows};1H\x1b[2K\x1b8")
            self.out.flush()
            self._bar_rows = 0

    # ------------------------------------------------------------ output used by the agent

    def _paint(self, text: str, style: str | None) -> str:
        style = style or self._style
        if not (self._color and style and text):
            return text
        return STYLES[style] + text + RESET

    def write(self, text: str) -> None:
        if not text:
            return
        self.clear_status()
        if self._bar_rows and shutil.get_terminal_size().lines != self._bar_rows:
            self.refresh()  # the window was resized while a reply streams
        self.out.write(text)
        self.out.flush()
        self._at_line_start = text.endswith("\n")

    def line(self, text: str = "", style: str | None = None) -> None:
        self.clear_status()
        if not self._at_line_start:
            self.out.write("\n")
        self.out.write(self._paint(text, style) + "\n")
        self.out.flush()
        self._at_line_start = True

    def end_line(self) -> None:
        if not self._at_line_start:
            self.write("\n")

    def status(self, text: str) -> None:
        if self._color:
            self._bar_note = text
            self.refresh()
            return
        if not self._tty:
            return
        self.out.write("\r" + text.ljust(self._status_width))
        self.out.flush()
        self._status_width = len(text)

    def clear_status(self) -> None:
        if self._bar_note:
            self._bar_note = ""
            self.refresh()
        if self._status_width:
            self.out.write("\r" + " " * self._status_width + "\r")
            self.out.flush()
            self._status_width = 0

    def _header(self, command: str, timeout_s: int) -> None:
        self.line(f"pwsh (timeout {timeout_s}s)", "command")
        for text in command.splitlines() or [""]:
            self.line(f"  {text}", "command")

    def show_command(self, command: str, timeout_s: int) -> None:
        self._header(command, timeout_s)

    def confirm_command(self, command: str, timeout_s: int) -> tuple[str, str | None]:
        self._header(command, timeout_s)
        while True:
            try:
                answer = self._ask(self._paint(APPROVAL_QUESTION, "ask")).strip().lower()
            except EOFError:
                raise KeyboardInterrupt from None
            if answer in ("y", "yes"):
                return "yes", None
            if answer in ("a", "all"):
                return "all", None
            if answer in ("n", "no"):
                try:
                    reason = self._ask(REASON_PROMPT).strip()
                except EOFError:
                    reason = ""
                return "no", reason or None
            if answer.startswith("/"):
                self.line("commands are accepted only at the prompt, not while a turn is running", "error")

    def _ask(self, prompt: str) -> str:
        self.clear_status()
        if not self._at_line_start:
            self.out.write("\n")
        self.out.flush()
        try:
            return self.input_fn(prompt)
        finally:
            self._at_line_start = True

    # ------------------------------------------------------------ the REPL

    def banner(self) -> list[str]:
        # With the bar on screen, its /? hint is the whole introduction.
        return [] if self._color else ["MiniHarness (/? for commands)", ""]

    def status_rows(self) -> list[str]:
        config = self.config
        rows = [
            ("model", f"{config.deployment} (reasoning {config.reasoning_effort})"),
            ("endpoint", urllib.parse.urlsplit(config.endpoint).hostname or config.endpoint),
            ("folder", str(self.agent.cwd)),
            ("approval", "on" if config.approve_commands else "off"),
        ]
        limits = []
        if config.max_turns is not None:
            limits.append(f"{config.max_turns} model calls")
        if config.max_cost_usd is not None:
            limits.append(f"${config.max_cost_usd:g}")
        if limits:
            rows.append(("limits", " or ".join(limits) + " per message"))
        session = self.agent.session
        if session is not None:
            rows.append(("session", f'{session.id[:8]} "{session.meta.get("name", "")}"'))
        else:
            previous = self.agent.previous_session()
            rows.append(("session", "none yet; your first message starts one"))
            if previous:
                rows.append(("previous", f"{previous}; /resume continues it"))
        rows.append(("usage", self.agent.meter(console=True).strip("[]")))
        return [f"  {label:<10} {value}" for label, value in rows]

    def run(self) -> int:
        for warning in self.warnings:
            self.line(f"warning: {warning}", "error")
        self._print(self.banner(), "slash")
        try:
            while True:
                try:
                    text = self._read_message()
                except KeyboardInterrupt:
                    self.line()
                    continue
                except EOFError:
                    break
                if not text.strip():
                    continue
                if text.startswith("//"):
                    self._send(text[1:])
                elif text.startswith("/"):
                    if self.handle_command(text) == "exit":
                        break
                else:
                    self._send(text)
        finally:
            self._remove_bar()
            self.agent.close()
        return 0

    def _read_message(self) -> str:
        if self.editor is not None:
            self.clear_status()
            if not self._at_line_start:
                self.out.write("\n")
            try:
                return self.editor.read(PROMPT, CONTINUATION_PROMPT)
            finally:
                self._at_line_start = True
        lines = []
        text = self._ask(PROMPT)
        while text.endswith("\\"):
            lines.append(text[:-1])
            text = self._ask(CONTINUATION_PROMPT)
        lines.append(text)
        return "\n".join(lines)

    def _send(self, text: str) -> None:
        try:
            self.agent.send(text)
        except KeyboardInterrupt:  # before the turn started, e.g. while preparing the first message
            self.line("[interrupted]", "meter")
        except (SessionError, OSError) as exc:  # e.g. the first message could not create the session
            self.line(f"[error] {exc}", "error")

    def handle_command(self, text: str) -> str | None:
        name, _, rest = text[1:].partition(" ")
        name = name.strip().lower()
        rest = rest.strip()
        if name == "?":
            name = "help"
        handler = getattr(self, f"_cmd_{name}", None) if name.isidentifier() else None
        if handler is None:
            self.line(f"unknown command /{name}; /help lists them", "error")
            return None
        self._style = "slash"
        try:
            return handler(rest)
        except SessionError as exc:
            self.line(str(exc), "error")
        except OSError as exc:
            self.line(f"[error] {exc}", "error")
        except KeyboardInterrupt:
            self.line("[interrupted]", "meter")
        finally:
            self._style = None
        return None

    def _print(self, lines: list[str], style: str | None = None) -> None:
        for text in lines:
            self.line(text, style)

    def _cmd_help(self, rest: str) -> None:
        self.line(self._paint(f"MiniHarness  ·  {self.config.deployment}", "title"))
        for heading, rows in HELP_SECTIONS:
            self.line()
            self.line(self._paint(heading, "heading"))
            for name, text in rows:
                self.line("  " + self._paint(name.ljust(HELP_WIDTH), "slash") + self._paint(text, "plain"))
        self.line()
        self.line(self._paint(HELP_FOOTER, "meter"))

    def _cmd_cls(self, rest: str) -> None:
        self.clear_status()
        self.out.write("\x1b[2J\x1b[3J\x1b[H")  # clear the screen and scrollback, cursor home
        self.out.flush()
        self._at_line_start = True

    def _cmd_exit(self, rest: str) -> str:
        return "exit"

    _cmd_quit = _cmd_q = _cmd_exit

    def _cmd_status(self, rest: str) -> None:
        self._print(self.status_rows())

    def _toggle(self, rest: str, label: str, attribute: str, key: str) -> None:
        value = rest.lower()
        if not value:
            self.line(f"{label} is {'on' if getattr(self.config, attribute) else 'off'}")
            return
        if value not in ("on", "off"):
            self.line(f"usage: /{label} [on|off]")
            return
        enabled = value == "on"
        setattr(self.config, attribute, enabled)
        config_module.set_env_key(self.config.env_path, key, "true" if enabled else "false")
        self.agent.record_setting(key, "true" if enabled else "false")
        self.line(f"{label} {value} (saved to {self.config.env_path})")

    def _cmd_approve(self, rest: str) -> None:
        self._toggle(rest, "approve", "approve_commands", "APPROVE_COMMANDS")

    def _cmd_session(self, rest: str) -> None:
        self._print(self.agent.session_lines())

    def _cmd_cd(self, rest: str) -> None:
        self._print(self.agent.change_folder(rest))

    def _cmd_sessions(self, rest: str) -> None:
        if rest not in ("", "all"):
            self.line("usage: /sessions [all]")
            return
        self._print(self.agent.sessions_lines(rest == "all"))

    def _cmd_new(self, rest: str) -> None:
        self._print(self.agent.new(rest or None))

    def _cmd_resume(self, rest: str) -> None:
        self._print(self.agent.resume(rest or None))

    _cmd_continue = _cmd_resume

    def _cmd_rename(self, rest: str) -> None:
        self._print(self.agent.rename(rest))

    def _cmd_fork(self, rest: str) -> None:
        self._print(self.agent.fork(rest or None))

    def _cmd_delete(self, rest: str) -> None:
        words = rest.split()
        spec = " ".join(word for word in words if word != "--yes")
        if not spec:
            self.line("usage: /delete <session> [--yes]")
            return
        self._print(self.agent.delete(spec, "--yes" in words))

    def _cmd_prune(self, rest: str) -> None:
        words = rest.split()
        usage = "usage: /prune --older-than <days> [--dry-run] [--include-named]"
        days = None
        flags = set()
        index = 0
        while index < len(words):
            word = words[index]
            if word == "--older-than" and index + 1 < len(words):
                try:
                    days = float(words[index + 1])
                except ValueError:
                    days = None
                index += 2
                continue
            if word in ("--dry-run", "--include-named"):
                flags.add(word)
            else:
                self.line(usage)
                return
            index += 1
        if days is None or not math.isfinite(days) or days < 0 or days > 36500:
            self.line(usage + " (days from 0 to 36500)")
            return
        self._print(self.agent.prune(days, "--dry-run" in flags, "--include-named" in flags))


def main(root: str | os.PathLike | None = None, input_fn: Callable[[str], str] | None = None,
         out: TextIO | None = None, cwd: str | os.PathLike | None = None) -> int:
    folder = Path(root) if root else Path(__file__).resolve().parent.parent
    if out is None:
        out = sys.stdout
        try:
            out.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    env_path = folder / ".env"
    example = folder / ".env.example"
    if not env_path.exists():
        if not example.exists():
            out.write(f"Neither {env_path} nor {example} exists.\n")
            return 2
        shutil.copyfile(example, env_path)
        out.write(f"Created {env_path} from .env.example.\n"
                  f"Fill in {', '.join(REQUIRED_KEYS)}, then start MiniHarness again.\n")
        return 2
    try:
        config, warnings = config_module.load_config(env_path)
    except ConfigError as exc:
        out.write(f"Configuration error:\n{exc}\n")
        return 2
    return Cli(config, input_fn or input, out, cwd, warnings,
               editor=console_editor(out) if input_fn is None else None).run()
