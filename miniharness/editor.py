"""A small multi-line line editor for the Windows console.

Enter sends. Ctrl+Enter, or a line ending in a backslash, starts a new line, and pasted multi-line text stays one
message (a pasted line break arrives with more keys already waiting). Up and Down move between lines and through
the messages sent earlier in this run.
"""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from typing import Callable, TextIO

ENABLE_PROCESSED_INPUT = 0x0001
ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
STD_INPUT_HANDLE = -10
STD_OUTPUT_HANDLE = -11


def cells(text: str) -> int:
    """Terminal columns taken by text: wide East Asian characters take two, combining marks none."""
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


SPECIAL_CODES = frozenset("KMHPGOSst")  # left, right, up, down, home, end, delete, Ctrl+Left, Ctrl+Right


class LineEditor:
    def __init__(self, out: TextIO, getwch: Callable[[], str], kbhit: Callable[[], bool],
                 width: Callable[[], int] | None = None):
        self.out = out
        self.getwch = getwch
        self.kbhit = kbhit
        self.width = width or (lambda: shutil.get_terminal_size().columns)
        self.history: list[str] = []
        self._pending: list[str] = []
        self.color = ""  # an SGR sequence for the prompt and typed text; empty means no color
        self.footer: Callable[[], str] | None = None  # drawn after each render, e.g. a status bar

    # ------------------------------------------------------------ public

    def read(self, prompt: str, continuation: str) -> str:
        self.prompt, self.continuation = prompt, continuation
        self.lines, self.row, self.col = [""], 0, 0
        self.place = len(self.history)
        self.draft: list[str] | None = None
        self.rows_above = 0
        self.end_below = 0
        with _raw_console():
            while True:
                self._render()
                result = self._handle(self._key())
                while result is None and self._has_key():
                    result = self._handle(self._key())
                if result is not None:
                    self._finish()
                    text = "\n".join(self.lines)
                    if text.strip() and (not self.history or self.history[-1] != text):
                        self.history.append(text)
                    return text

    # ------------------------------------------------------------ keys

    def _has_key(self) -> bool:
        return bool(self._pending) or self.kbhit()

    def _read(self) -> str:
        return self._pending.pop(0) if self._pending else self.getwch()

    def _key(self) -> str:
        ch = self._read()
        if ch == "\x00":
            return "special:" + self._read()
        if ch == "\xe0":
            # Prefix of an arrow or editing key, or the letter "à" itself.
            if self._has_key():
                code = self._read()
                if code in SPECIAL_CODES:
                    return "special:" + code
                self._pending.insert(0, code)
            return ch
        if "\ud800" <= ch <= "\udbff" and self._has_key():
            low = self._read()
            if "\udc00" <= low <= "\udfff":
                return (ch + low).encode("utf-16", "surrogatepass").decode("utf-16")
            self._pending.insert(0, low)
        if "\ud800" <= ch <= "\udfff":
            return "\ufffd"
        return ch

    def _handle(self, key: str) -> str | None:
        """Apply one key. Returns "submit" when the message is complete."""
        line = self.lines[self.row]
        if key == "\r":
            if self._has_key():
                self._newline()  # part of a paste
            elif self.row == len(self.lines) - 1 and self.col == len(line) and line.endswith("\\"):
                self.lines[self.row] = line[:-1]
                self.col -= 1
                self._newline()
            else:
                return "submit"
        elif key == "\n":
            self._newline()
        elif key == "\x03":
            self._finish()
            raise KeyboardInterrupt
        elif key in ("\x1a", "\x04"):
            if self.lines == [""]:
                self._finish()
                raise EOFError
        elif key == "\x1b":
            self.lines, self.row, self.col = [""], 0, 0
        elif key in ("\x08", "\x7f"):
            self._backspace()
        elif key == "\t":
            self._insert("    ")
        elif key == "\x01":
            self.col = 0
        elif key == "\x05":
            self.col = len(line)
        elif key == "\x15":
            self.lines[self.row] = line[self.col:]
            self.col = 0
        elif key.startswith("special:"):
            self._special(key[8:])
        elif key >= " ":
            self._insert(key)
        return None

    def _special(self, code: str) -> None:
        line = self.lines[self.row]
        if code == "K":  # left
            if self.col > 0:
                self.col -= 1
            elif self.row > 0:
                self.row -= 1
                self.col = len(self.lines[self.row])
        elif code == "M":  # right
            if self.col < len(line):
                self.col += 1
            elif self.row < len(self.lines) - 1:
                self.row += 1
                self.col = 0
        elif code == "H":  # up
            if self.row > 0:
                self.row -= 1
                self.col = min(self.col, len(self.lines[self.row]))
            else:
                self._history(-1)
        elif code == "P":  # down
            if self.row < len(self.lines) - 1:
                self.row += 1
                self.col = min(self.col, len(self.lines[self.row]))
            else:
                self._history(1)
        elif code == "G":  # home
            self.col = 0
        elif code == "O":  # end
            self.col = len(line)
        elif code == "S":  # delete
            if self.col < len(line):
                self.lines[self.row] = line[:self.col] + line[self.col + 1:]
            elif self.row < len(self.lines) - 1:
                self.lines[self.row] = line + self.lines.pop(self.row + 1)
        elif code == "s":  # Ctrl+Left
            self.col = _word_left(line, self.col)
        elif code == "t":  # Ctrl+Right
            self.col = _word_right(line, self.col)

    def _insert(self, text: str) -> None:
        line = self.lines[self.row]
        self.lines[self.row] = line[:self.col] + text + line[self.col:]
        self.col += len(text)

    def _newline(self) -> None:
        line = self.lines[self.row]
        self.lines[self.row] = line[:self.col]
        self.lines.insert(self.row + 1, line[self.col:])
        self.row += 1
        self.col = 0

    def _backspace(self) -> None:
        line = self.lines[self.row]
        if self.col > 0:
            self.lines[self.row] = line[:self.col - 1] + line[self.col:]
            self.col -= 1
        elif self.row > 0:
            previous = self.lines[self.row - 1]
            self.lines[self.row - 1] = previous + self.lines.pop(self.row)
            self.row -= 1
            self.col = len(previous)

    def _history(self, step: int) -> None:
        target = self.place + step
        if target < 0 or target > len(self.history):
            return
        if self.place == len(self.history):
            self.draft = list(self.lines)
        self.place = target
        self.lines = list(self.draft or [""]) if target == len(self.history) else self.history[target].split("\n")
        self.row = 0 if step > 0 else len(self.lines) - 1
        self.col = len(self.lines[self.row])

    # ------------------------------------------------------------ drawing

    def _render(self) -> None:
        width = max(self.width(), 10)
        parts = ["\x1b[?25l"]
        if self.rows_above:
            parts.append(f"\x1b[{self.rows_above}A")
        parts.append("\r\x1b[J")
        starts, row = [], 0
        last = len(self.lines) - 1
        for index, line in enumerate(self.lines):
            prefix = self.prompt if index == 0 else self.continuation
            used = cells(prefix) + cells(line)
            starts.append(row)
            parts.append(self.color + prefix + line + "\x1b[0m" if self.color else prefix + line)
            if index < last:
                parts.append("\r\n")
                row += max(1, -(-used // width))
            else:
                if used and used % width == 0:
                    parts.append("\r\n")  # leave the pending-wrap position so the row arithmetic holds
                end_row = row + used // width
        prefix = self.prompt if self.row == 0 else self.continuation
        position = cells(prefix) + cells(self.lines[self.row][:self.col])
        target_row = starts[self.row] + position // width
        if end_row > target_row:
            parts.append(f"\x1b[{end_row - target_row}A")
        parts.append(f"\x1b[{position % width + 1}G")
        if self.footer is not None:
            parts.append(self.footer())
        parts.append("\x1b[?25h")
        self.out.write("".join(parts))
        self.out.flush()
        self.rows_above = target_row
        self.end_below = end_row - target_row

    def _finish(self) -> None:
        """Show the final text, then leave the cursor on a fresh line below it."""
        self._render()
        self._render_end()
        self.out.write("\r\n")
        self.out.flush()

    def _render_end(self) -> None:
        if self.end_below:
            self.out.write(f"\x1b[{self.end_below}B")
        self.rows_above += self.end_below
        self.end_below = 0


def _word_left(line: str, col: int) -> int:
    while col > 0 and line[col - 1] == " ":
        col -= 1
    while col > 0 and line[col - 1] != " ":
        col -= 1
    return col


def _word_right(line: str, col: int) -> int:
    while col < len(line) and line[col] != " ":
        col += 1
    while col < len(line) and line[col] == " ":
        col += 1
    return col


class _raw_console:
    """Deliver Ctrl+C as a key while editing, so it can be handled like other keys."""

    def __enter__(self):
        self.handle = self.mode = None
        if os.name != "nt":
            return self
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        mode = wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            if kernel32.SetConsoleMode(handle, mode.value & ~ENABLE_PROCESSED_INPUT):
                self.kernel32, self.handle, self.mode = kernel32, handle, mode.value
        return self

    def __exit__(self, *exc):
        if self.handle is not None:
            self.kernel32.SetConsoleMode(self.handle, self.mode)
        return False


def console_editor(out: TextIO) -> LineEditor | None:
    """An editor for an interactive Windows console, or None (then plain input() is used)."""
    if os.name != "nt" or out is not sys.stdout:
        return None
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return None
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return None
        if not mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            if not kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING):
                return None
    except (OSError, AttributeError, ValueError, ImportError):
        return None
    return LineEditor(out, msvcrt.getwch, msvcrt.kbhit)
