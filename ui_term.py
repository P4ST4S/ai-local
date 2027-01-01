"""Terminal ergonomics: slash commands, ANSI colors, Tab completion, and splash."""

from __future__ import annotations

import os
import re
import shutil
import sys
import termios
import threading
import time
import unicodedata
from contextlib import suppress
from typing import Any, Callable

PROMPT = "cli> "
RESET = "\033[0m"
COMMANDS: dict[str, tuple[str, str]] = {
    "/help": ("", "this help"),
    "/run": ("<request>", "force the agent loop"),
    "/agent": ("<request>", "alias for /run"),
    "/mode": ("<read-only|workspace-write>", "change approval mode"),
    "/status": ("", "mode, model, digest, num_ctx, log"),
    "/diff": ("", "git status and diff --stat"),
    "/undo": ("", "undo the last patch in this session"),
    "/clear": ("", "clear the conversation"),
    "/exit": ("", "quit (Ctrl+D works too)"),
}
_MODE_LINES = ("/mode read-only", "/mode workspace-write")
STYLES: dict[str, str] = {
    "read-only": "\033[32m",
    "workspace-write": "\033[33m",
    "full-access": "\033[31m",
    "ok": "\033[32m",
    "warning": "\033[33m",
    "error": "\033[31m",
    "dim": "\033[2m",
}
_SPINNER = ("|", "/", "-", "\\")
_SPLASH_LABEL = "ai-local: checking Ollama…"
_FRAME_S = 0.08
LOGO = "\n".join((
    "  ╷ ╷ ╷",
    "╭─┴─┴─┴─╮",
    "┤ ▄▀█ █ ├   ▄▀█ █ ▄▄ █   █▀█ █▀▀ ▄▀█ █",
    "┤ █▀█ █ ├   █▀█ █    █▄▄ █▄█ █▄▄ █▀█ █▄▄",
    "╰─┬─┬─┬─╯   local agent",
    "  ╵ ╵ ╵",
))
_LOGO_RGB = ((0x7C, 0x3A, 0xED), (0xA8, 0x55, 0xF7), (0xC0, 0x84, 0xFC))
_LOGO_256 = (93, 135, 141, 177)
MENU_ROWS = 6
_BOLD = "\033[1m"
_NO_BOLD = "\033[22m"
_DIM = "\033[2m"
_NO_DIM = "\033[22m"
_ITALIC = "\033[3m"
_NO_ITALIC = "\033[23m"
_CODE = "\033[36m"
_NO_CODE = "\033[39m"
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,})[^`]*$")
_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(`{3,})$")
_HEADING_RE = re.compile(r"^#{1,6} (.*)$")
_BULLET_RE = re.compile(r"^([ \t]*)[-*] (.*)$")
_TABLE_BORDER = "\033[2;38;5;141m"
_NO_TABLE_BORDER = "\033[22;39m"
_TABLE_START_RE = re.compile(r"^ {0,3}\|")
_TABLE_DELIM_CELL_RE = re.compile(r"^:?-+:?$")
_SGR_RE = re.compile(r"\033\[[0-9;]*m")
_SGR_CLOSE: dict[str, str] = {
    _BOLD: _NO_BOLD,
    _ITALIC: _NO_ITALIC,
    _CODE: _NO_CODE,
}
_history: Any = None


def _common_prefix(items: list[str]) -> str:
    """Longest common prefix (avoids os.path.commonprefix, deprecated in Python 3.15)."""
    prefix = items[0]
    for item in items[1:]:
        while not item.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def suggest(text: str) -> list[str]:
    """Suggest slash commands (or /mode subcommands) starting with ``text``."""
    if not text.startswith("/"):
        return []
    if text.startswith("/mode "):
        return [line for line in _MODE_LINES if line.startswith(text)]
    return [name for name in COMMANDS if name.startswith(text)]


def banner(names: list[str]) -> str:
    """Format suggestions on aligned lines, without color or trailing newline."""
    rows: list[tuple[str, str]] = []
    for name in names:
        if name in COMMANDS:
            sig, desc = COMMANDS[name]
            rows.append((f"{name} {sig}" if sig else name, desc))
        else:
            rows.append((name, ""))
    width = max((len(left) for left, desc in rows if desc), default=0)
    return "\n".join(f"{left.ljust(width)}  {desc}" if desc else left for left, desc in rows)


def menu_rows(names: list[str], selected: int) -> list[tuple[bool, str]]:
    """Build at most ``MENU_ROWS`` (active, plain text) pairs around ``selected``."""
    if not names:
        return []
    selected %= len(names)
    start = max(0, min(selected - MENU_ROWS + 1, len(names) - MENU_ROWS))
    width = max(len(name) for name in names)
    rows: list[tuple[bool, str]] = []
    for idx in range(start, min(start + MENU_ROWS, len(names))):
        name = names[idx]
        desc = COMMANDS[name][1] if name in COMMANDS else ""
        text = f"{name.ljust(width)}  {desc}" if desc else name
        rows.append((idx == selected, text))
    return rows


def use_color(stream: Any) -> bool:
    """Return whether ANSI sequences may be written to ``stream``."""
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return False
    return bool(stream.isatty())


def paint(text: str, style: str, stream: Any) -> str:
    """Wrap each non-empty line in an ANSI SGR code and reset if the terminal supports it."""
    code = STYLES[style]
    if not use_color(stream):
        return text
    return "\n".join(f"{code}{line}{RESET}" if line else "" for line in text.split("\n"))


def _logo_codes(width: int, *, truecolor: bool) -> list[str]:
    """Compute one foreground ANSI code per column for the logo gradient."""
    if truecolor:
        left, mid, right = _LOGO_RGB
        span = max(width - 1, 1)
        codes: list[str] = []
        for col in range(width):
            pos = col / span
            if pos <= 0.5:
                a, b, t = left, mid, pos * 2
            else:
                a, b, t = mid, right, (pos - 0.5) * 2
            r, g, bl = (round(a[i] + (b[i] - a[i]) * t) for i in range(3))
            codes.append(f"\033[38;2;{r};{g};{bl}m")
        return codes
    return [
        f"\033[38;5;{_LOGO_256[min(col * len(_LOGO_256) // max(width, 1), len(_LOGO_256) - 1)]}m"
        for col in range(width)
    ]


def logo() -> str:
    """Return the startup logo tinted with a purple gradient, without trailing newline."""
    lines = LOGO.split("\n")
    width = max(len(line) for line in lines)
    truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    codes = _logo_codes(width, truecolor=truecolor)
    out: list[str] = []
    for line in lines:
        parts: list[str] = []
        prev = ""
        for col, ch in enumerate(line):
            code = codes[col]
            if code != prev:
                parts.append(code)
                prev = code
            parts.append(ch)
        parts.append(RESET)
        out.append("".join(parts))
    return "\n".join(out)


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _code_span(text: str, start: int) -> tuple[str | None, int]:
    """Read the inline code opened at ``start``: (content, end), or (None, end of backticks) if unclosed."""
    body = start
    while body < len(text) and text[body] == "`":
        body += 1
    marker = text[start:body]
    end = text.find(marker, body)
    return (None, body) if end == -1 else (text[body:end], end + len(marker))


def _find_closing(text: str, start: int, marker: str) -> int:
    """Find the valid closing marker on the line while skipping inline code."""
    n = len(text)
    mlen = len(marker)
    j = start
    while j <= n - mlen:
        if text[j] == "`":
            j = _code_span(text, j)[1]
            continue
        if text.startswith(marker, j) and j > start and not text[j - 1].isspace():
            if mlen == 2:
                if text[j - 1] != "*":
                    return j
            elif (
                text[j - 1] != marker
                and (j + 1 >= n or (text[j + 1] != marker and not _is_word_char(text[j + 1])))
            ):
                return j
        j += 1
    return -1


def _render_inline(text: str, *, in_bold: bool = False) -> str:
    """Format a single line with SGR codes and no full reset."""
    n = len(text)
    out: list[str] = []
    failed: set[str] = set()
    i = 0
    while i < n:
        ch = text[i]
        if ch == "`":
            content, end = _code_span(text, i)
            out.append(text[i:end] if content is None else f"{_CODE}{content}{_NO_CODE}")
            i = end
            continue
        if ch == "*" and i + 1 < n and text[i + 1] == "*":
            if (
                "**" not in failed
                and i + 2 < n
                and not text[i + 2].isspace()
                and text[i + 2] != "*"
            ):
                close = _find_closing(text, i + 2, "**")
                if close != -1:
                    inner = _render_inline(text[i + 2 : close], in_bold=True)
                    out.append(inner if in_bold else f"{_BOLD}{inner}{_NO_BOLD}")
                    i = close + 2
                    continue
                failed.add("**")
            # Advance past the whole star run to avoid a bogus inner italic.
            end = i + 2
            while end < n and text[end] == "*":
                end += 1
            out.append(text[i:end])
            i = end
            continue
        if ch in ("*", "_"):
            if (
                ch not in failed
                and (i == 0 or (text[i - 1] != ch and not _is_word_char(text[i - 1])))
                and i + 1 < n
                and text[i + 1] != ch
                and not text[i + 1].isspace()
            ):
                close = _find_closing(text, i + 1, ch)
                if close != -1:
                    inner = _render_inline(text[i + 1 : close], in_bold=in_bold)
                    out.append(f"{_ITALIC}{inner}{_NO_ITALIC}")
                    i = close + 1
                    continue
                failed.add(ch)
            end = i + 1
            while end < n and text[end] == ch:
                end += 1
            out.append(text[i:end])
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _char_width(ch: str) -> int:
    """Return terminal column width of a single Unicode character."""
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _visible_width(text: str) -> int:
    """Measure terminal column width ignoring ANSI SGR sequences."""
    plain = _SGR_RE.sub("", text) if "\033" in text else text
    if plain.isascii():
        return len(plain)
    total = 0
    prev_w = 0
    for ch in plain:
        if ch == "\ufe0f":
            if prev_w == 1:
                total += 1
                prev_w = 2
            continue
        w = _char_width(ch)
        total += w
        if w > 0:
            prev_w = w
    return total


def _split_table_row(line: str) -> list[str]:
    """Split a Markdown table row on unescaped ``|`` and normalize cells."""
    body = line.lstrip(" ")[1:].rstrip(" \t")
    cells: list[str] = []
    buf: list[str] = []
    ended_with_pipe = False
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n and body[i + 1] == "|":
            buf.append("|")
            ended_with_pipe = False
            i += 2
            continue
        if ch == "|":
            cells.append("".join(buf).replace("\t", " ").strip())
            buf.clear()
            ended_with_pipe = True
            i += 1
            continue
        buf.append(ch)
        ended_with_pipe = False
        i += 1
    if not ended_with_pipe:
        cells.append("".join(buf).replace("\t", " ").strip())
    return cells


def _cell_align(delim: str) -> str:
    left = delim.startswith(":")
    right = delim.endswith(":")
    if left and right:
        return "center"
    if right:
        return "right"
    return "left"


def _fit_widths(natural: list[int], max_width: int) -> list[int] | None:
    """Compute column widths fitting in ``max_width``, shrinking widest columns first."""
    ncols = len(natural)
    budget = max_width - (3 * ncols + 1)
    mins = [min(w, 3) for w in natural]
    if budget < sum(mins):
        return None
    if sum(natural) <= budget:
        return list(natural)
    widths = list(natural)
    excess = sum(widths) - budget
    order = sorted(range(ncols), key=lambda idx: widths[idx], reverse=True)
    end = 0
    target = 0
    while excess > 0:
        cur = widths[order[end]]
        while end < ncols and widths[order[end]] == cur:
            end += 1
        next_level = max(widths[order[end]] if end < ncols else 3, 3)
        step = cur - next_level
        max_drop = step * end
        if max_drop <= excess:
            excess -= max_drop
            target = next_level
        else:
            q, r = divmod(excess, end)
            for k, idx in enumerate(order[:end]):
                widths[idx] = cur - q - (1 if k < r else 0)
            return widths
    for idx in order[:end]:
        widths[idx] = target
    return widths


def _tokenize_styled(text: str) -> list[tuple[bool, list[tuple[str, int, tuple[str, ...]]]]]:
    """Split styled text into alternating space-run and word tokens of visual clusters."""
    tokens: list[tuple[bool, list[tuple[str, int, tuple[str, ...]]]]] = []
    cur_is_space: bool | None = None
    cur_clusters: list[tuple[str, int, tuple[str, ...]]] = []
    stack: list[str] = []
    state: tuple[str, ...] = ()

    def _emit_char(ch: str, w: int) -> None:
        nonlocal cur_is_space
        if w == 0:
            if cur_clusters:
                prev_text, prev_w, prev_state = cur_clusters[-1]
                if ch == "\ufe0f" and prev_w == 1:
                    prev_w = 2
                cur_clusters[-1] = (prev_text + ch, prev_w, prev_state)
            else:
                cur_is_space = False
                cur_clusters.append((ch, 0, state))
            return
        is_space = ch == " "
        if cur_is_space is None:
            cur_is_space = is_space
        elif is_space != cur_is_space:
            tokens.append((cur_is_space, cur_clusters[:]))
            cur_clusters.clear()
            cur_is_space = is_space
        cur_clusters.append((ch, w, state))

    pos = 0
    n = len(text)
    has_ansi = "\033" in text
    while pos < n:
        if has_ansi and text[pos] == "\033":
            m = _SGR_RE.match(text, pos)
            if m:
                code = m.group(0)
                if code in _SGR_CLOSE:
                    stack.append(code)
                    state = tuple(stack)
                elif code in (_NO_BOLD, _NO_ITALIC, _NO_CODE):
                    for idx in range(len(stack) - 1, -1, -1):
                        if _SGR_CLOSE[stack[idx]] == code:
                            del stack[idx]
                            break
                    state = tuple(stack)
                pos = m.end()
                continue
        ch = text[pos]
        w = 1 if ord(ch) < 128 else _char_width(ch)
        _emit_char(ch, w)
        pos += 1
    if cur_clusters and cur_is_space is not None:
        tokens.append((cur_is_space, cur_clusters))
    return tokens


def _render_styled_line(clusters: list[tuple[str, int, tuple[str, ...]]]) -> str:
    """Emit a wrapped line with minimal SGR transitions and all active styles closed."""
    out: list[str] = []
    active: tuple[str, ...] = ()
    for ch, _, state in clusters:
        if state != active:
            common = 0
            limit = min(len(active), len(state))
            while common < limit and active[common] == state[common]:
                common += 1
            for code in reversed(active[common:]):
                out.append(_SGR_CLOSE[code])
            for code in state[common:]:
                out.append(code)
            active = state
        out.append(ch)
    for code in reversed(active):
        out.append(_SGR_CLOSE[code])
    return "".join(out)


def _wrap_cell(text: str, col_width: int) -> list[tuple[str, int]] | None:
    """Wrap a styled cell to ``col_width``; return None if a cluster cannot fit."""
    if not text:
        return [("", 0)]
    tokens = _tokenize_styled(text)
    if not tokens:
        return [("", 0)]
    lines: list[tuple[str, int]] = []
    line: list[tuple[str, int, tuple[str, ...]]] = []
    line_w = 0
    pending: list[tuple[str, int, tuple[str, ...]]] = []
    pending_w = 0

    def _flush() -> None:
        nonlocal line, line_w
        lines.append((_render_styled_line(line), line_w))
        line = []
        line_w = 0

    for is_space, clusters in tokens:
        tok_w = sum(w for _, w, _ in clusters)
        if is_space:
            pending.extend(clusters)
            pending_w += tok_w
            continue
        if line and line_w + pending_w + tok_w <= col_width:
            line.extend(pending)
            line.extend(clusters)
            line_w += pending_w + tok_w
            pending = []
            pending_w = 0
            continue
        if line:
            _flush()
            pending = []
            pending_w = 0
        elif pending and pending_w + tok_w <= col_width:
            line.extend(pending)
            line_w += pending_w
            pending = []
            pending_w = 0
        else:
            pending = []
            pending_w = 0
        if tok_w <= col_width:
            line.extend(clusters)
            line_w += tok_w
        else:
            for cl in clusters:
                cw = cl[1]
                if cw > col_width:
                    return None
                if line and line_w + cw > col_width:
                    _flush()
                line.append(cl)
                line_w += cw
    if line:
        _flush()
    return lines or [("", 0)]


def _align_cell(text: str, text_width: int, col_width: int, align: str) -> str:
    pad = col_width - text_width
    if pad <= 0:
        return text
    if align == "right":
        return f"{' ' * pad}{text}"
    if align == "center":
        left = pad // 2
        return f"{' ' * left}{text}{' ' * (pad - left)}"
    return f"{text}{' ' * pad}"


def _border_line(left: str, mid: str, right: str, widths: list[int]) -> str:
    body = mid.join("─" * (w + 2) for w in widths)
    return f"{_TABLE_BORDER}{left}{body}{right}{_NO_TABLE_BORDER}"


def _render_table(
    header_cells: list[str],
    delim_cells: list[str],
    body_lines: list[str],
    max_width: int,
) -> list[str] | None:
    """Render a parsed Markdown table as Unicode box lines, or None if it cannot fit."""
    ncols = len(header_cells)
    aligns = [_cell_align(d) for d in delim_cells]
    styled_header: list[tuple[str, int]] = []
    for cell in header_cells:
        content = _render_inline(cell, in_bold=True)
        styled = f"{_BOLD}{content}{_NO_BOLD}" if content else ""
        styled_header.append((styled, _visible_width(styled)))
    styled_rows: list[list[tuple[str, int]]] = [styled_header]
    for raw in body_lines:
        cells = _split_table_row(raw)
        if len(cells) < ncols:
            cells.extend([""] * (ncols - len(cells)))
        elif len(cells) > ncols:
            cells = [*cells[: ncols - 1], " | ".join(cells[ncols - 1 :])]
        styled_rows.append([(s := _render_inline(cell), _visible_width(s)) for cell in cells])

    natural = [max(row[col][1] for row in styled_rows) for col in range(ncols)]
    widths = _fit_widths(natural, max_width)
    if widths is None:
        return None

    sep = f"{_TABLE_BORDER}│{_NO_TABLE_BORDER}"
    out: list[str] = [_border_line("┌", "┬", "┐", widths)]
    for row_idx, row in enumerate(styled_rows):
        wrapped_row: list[list[tuple[str, int]]] = []
        height = 1
        for col_idx, col_w in enumerate(widths):
            styled, cell_w = row[col_idx]
            if cell_w <= col_w:
                wrapped = [(styled, cell_w)]
            else:
                maybe = _wrap_cell(styled, col_w)
                if maybe is None:
                    return None
                wrapped = maybe
            wrapped_row.append(wrapped)
            if len(wrapped) > height:
                height = len(wrapped)
        for line_idx in range(height):
            parts = [sep]
            for col_idx, col_w in enumerate(widths):
                cell_lines = wrapped_row[col_idx]
                if line_idx < len(cell_lines):
                    cell_text, cell_w = cell_lines[line_idx]
                    aligned = _align_cell(cell_text, cell_w, col_w, aligns[col_idx])
                else:
                    aligned = " " * col_w
                parts.append(f" {aligned} ")
                parts.append(sep)
            out.append("".join(parts))
        if row_idx == 0:
            out.append(_border_line("├", "┼", "┤", widths))
    out.append(_border_line("└", "┴", "┘", widths))
    return out


def render_markdown(text: str, *, color: bool, width: int | None = None) -> str:
    """Render a minimal Markdown subset as ANSI sequences when ``color`` is true."""
    if not color or not text:
        return text
    lines = text.split("\n")
    out: list[str] = []
    fence_len = 0
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if fence_len:
            close = _FENCE_CLOSE_RE.match(line)
            if close and len(close.group(1)) >= fence_len:
                fence_len = 0
                out.append(f"{_DIM}{line}{_NO_DIM}")
            else:
                out.append(line)
            i += 1
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            fence_len = len(opening.group(1))
            out.append(f"{_DIM}{line}{_NO_DIM}")
            i += 1
            continue
        if i + 1 < n and _TABLE_START_RE.match(line) and _TABLE_START_RE.match(lines[i + 1]):
            header_cells = _split_table_row(line)
            delim_cells = _split_table_row(lines[i + 1])
            if header_cells and len(delim_cells) == len(header_cells) and all(
                _TABLE_DELIM_CELL_RE.match(cell) for cell in delim_cells
            ):
                if width is None:
                    width = shutil.get_terminal_size().columns
                end = i + 2
                while end < n and _TABLE_START_RE.match(lines[end]):
                    end += 1
                src_lines = lines[i:end]
                rendered = _render_table(header_cells, delim_cells, src_lines[2:], width)
                out.extend(src_lines if rendered is None else rendered)
                i = end
                continue
        heading = _HEADING_RE.match(line)
        if heading:
            content = _render_inline(heading.group(1), in_bold=True)
            out.append(f"{_BOLD}{content}{_NO_BOLD}" if content else "")
            i += 1
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            out.append(f"{bullet.group(1)}• {_render_inline(bullet.group(2))}")
            i += 1
            continue
        out.append(_render_inline(line))
        i += 1
    return "\n".join(out)


def complete(text: str, state: int) -> str | None:
    """Readline completer: fill unique prefix or print a help banner.

    Intentionally replaces ``set_completion_display_matches_hook``, which libedit on macOS
    never calls.
    """
    if state > 0:
        return None
    matches = suggest(text)
    if not matches:
        return None
    if len(matches) == 1:
        return matches[0]
    prefix = _common_prefix(matches)
    if len(prefix) > len(text):
        return prefix
    try:
        import readline
    except ImportError:
        line = text
    else:
        line = readline.get_line_buffer()
    sys.stdout.write(f"\n{banner(matches)}\n{PROMPT}{line}")
    sys.stdout.flush()
    return None


def read_line(prompt: str) -> str:
    """Read a line with a prompt_toolkit slash menu when possible, else via ``input``."""
    if not (sys.stdin.isatty() and use_color(sys.stdout)):
        return input(prompt)
    try:
        import prompt_toolkit  # noqa: F401
        from prompt_toolkit.application import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.document import Document
        from prompt_toolkit.filters import Condition, is_done
        from prompt_toolkit.history import InMemoryHistory
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import ConditionalContainer, FormattedTextControl, HSplit, Layout, Window
        from prompt_toolkit.layout.containers import VerticalAlign
        from prompt_toolkit.layout.controls import BufferControl
        from prompt_toolkit.layout.processors import BeforeInput
    except ImportError:
        return input(prompt)

    global _history
    if _history is None:
        _history = InMemoryHistory()

    *head, label = prompt.split("\n")
    if head:
        sys.stdout.write("\n".join(head) + "\n")
        sys.stdout.flush()

    state = {"selected": 0, "dismissed": False}
    app: Any = None

    def _on_text_changed(_buf: Any) -> None:
        state["selected"] = 0
        state["dismissed"] = False

    def _accept(target: Any) -> bool:
        app.exit(result=target.text)
        return True

    buf = Buffer(
        multiline=False,
        history=_history,
        accept_handler=_accept,
        on_text_changed=_on_text_changed,
    )
    menu_open = ~is_done & Condition(lambda: not state["dismissed"] and bool(suggest(buf.text)))

    def _move(delta: int) -> None:
        matches = suggest(buf.text)
        if matches:
            state["selected"] = (state["selected"] + delta) % len(matches)

    def _apply_choice(execute: bool) -> None:
        matches = suggest(buf.text)
        if not matches:
            return
        choice = matches[state["selected"] % len(matches)]
        takes_arg = bool(COMMANDS.get(choice, ("", ""))[0])
        text = f"{choice} " if takes_arg else choice
        buf.document = Document(text, len(text))
        if execute and not takes_arg:
            buf.validate_and_handle()

    kb = KeyBindings()

    @kb.add("up", filter=menu_open)
    def _up(_event: Any) -> None:
        _move(-1)

    @kb.add("down", filter=menu_open)
    def _down(_event: Any) -> None:
        _move(1)

    # A command recalled from history must not open the menu, or it would capture later ↑/↓.
    @kb.add("up", filter=~menu_open)
    def _history_up(_event: Any) -> None:
        buf.auto_up()
        state["dismissed"] = True

    @kb.add("down", filter=~menu_open)
    def _history_down(_event: Any) -> None:
        buf.auto_down()
        state["dismissed"] = True

    @kb.add("tab")
    def _tab(_event: Any) -> None:
        if not state["dismissed"] and suggest(buf.text):
            _apply_choice(execute=False)

    @kb.add("enter", filter=menu_open)
    def _enter(_event: Any) -> None:
        _apply_choice(execute=True)

    @kb.add("escape", filter=menu_open, eager=True)
    def _escape(_event: Any) -> None:
        state["dismissed"] = True

    @kb.add("c-c")
    def _ctrl_c(event: Any) -> None:
        event.app.exit(exception=KeyboardInterrupt())

    @kb.add("c-d")
    def _ctrl_d(_event: Any) -> None:
        if not buf.text:
            app.exit(exception=EOFError())
        else:
            buf.delete()

    def _menu_fragments() -> list[tuple[str, str]]:
        cols = max(app.output.get_size().columns - 1, 0)
        fragments: list[tuple[str, str]] = []
        for idx, (active, text) in enumerate(menu_rows(suggest(buf.text), state["selected"])):
            if idx:
                fragments.append(("", "\n"))
            if active:  # keep active row visible when the terminal has fewer lines than the menu
                fragments.append(("[SetCursorPosition]", ""))
            fragments.append(("reverse" if active else "dim", text[:cols]))
        return fragments

    input_window = Window(
        BufferControl(buffer=buf, input_processors=[BeforeInput(label)]),
        wrap_lines=True,
        dont_extend_height=True,
    )
    menu_window = ConditionalContainer(
        Window(FormattedTextControl(_menu_fragments), dont_extend_height=True),
        filter=menu_open,
    )
    app = Application(
        layout=Layout(HSplit([input_window, menu_window], align=VerticalAlign.TOP)),
        key_bindings=kb,
        full_screen=False,
    )
    app.ttimeoutlen = 0.05
    return str(app.run())


def setup_readline() -> None:
    """Configure readline Tab completion if stdin and stdout are TTYs."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    try:
        import readline
    except ImportError:
        return
    readline.set_completer_delims("")
    readline.set_completer(complete)
    if getattr(readline, "backend", "") == "editline":
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")


def splash(
    check: Callable[[], str | None],
    on_done: Callable[[str | None], None],
    stream: Any,
    min_s: float = 0.4,
    max_s: float = 0.8,
) -> bool:
    """Run ``check`` in a daemon thread that calls ``on_done``, with a spinner on ``stream``."""
    done = threading.Event()

    def worker() -> None:
        try:
            result = check()
        except Exception as exc:
            result = str(exc)
        try:
            on_done(result)
        finally:
            done.set()

    started = time.monotonic()
    threading.Thread(target=worker, daemon=True).start()
    frame = 0
    try:
        while True:
            elapsed = time.monotonic() - started
            if elapsed >= max_s or (done.is_set() and elapsed >= min_s):
                break
            stream.write(f"\r{_SPINNER[frame % len(_SPINNER)]} {_SPLASH_LABEL}")
            stream.flush()
            frame += 1
            remaining = max_s - elapsed
            if done.is_set():
                remaining = min(remaining, min_s - elapsed)
            step = min(_FRAME_S, remaining)
            if step > 0:
                if done.is_set():
                    time.sleep(step)
                else:
                    done.wait(step)
    except KeyboardInterrupt:
        pass
    finally:
        stream.write("\r\033[K")
        stream.flush()
    return done.is_set()


def _mute_echo() -> list[Any] | None:
    """Disable keyboard echo (Ctrl+C stays active) and return settings to restore."""
    with suppress(OSError, ValueError, termios.error):
        saved = termios.tcgetattr(sys.stdin)
        muted = [*saved]
        muted[3] &= ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(sys.stdin, termios.TCSANOW, muted)
        return saved
    return None


class Thinking:
    """Show an animated line on ``stream`` during a blocking call."""

    def __init__(self, stream: Any, label: str = "thinking…", enabled: bool = True) -> None:
        self._stream = stream
        self._label = label
        self._enabled = enabled
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._saved_tty: list[Any] | None = None

    def _run(self, started: float) -> None:
        frame = 0
        while True:
            cols = max(shutil.get_terminal_size().columns - 1, 0)
            elapsed = int(time.monotonic() - started)
            text = f"{_SPINNER[frame % len(_SPINNER)]} {self._label} {elapsed}s"[:cols]
            with self._lock:
                if self._stop.is_set():
                    return
                try:
                    self._stream.write(f"\r{text}\033[K")
                    self._stream.flush()
                except (OSError, ValueError):
                    return
            frame += 1
            if self._stop.wait(_FRAME_S):
                return

    def __enter__(self) -> Thinking:
        if self._enabled and use_color(self._stream):
            self._stop.clear()
            self._saved_tty = _mute_echo()  # keystrokes would garble the animation
            self._thread = threading.Thread(target=self._run, args=(time.monotonic(),), daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        if self._thread is None:
            return
        self._stop.set()
        try:
            with self._lock, suppress(OSError, ValueError):
                self._stream.write("\r\033[K")
                self._stream.flush()
        finally:
            if self._saved_tty is not None:
                with suppress(OSError, ValueError, termios.error):
                    termios.tcsetattr(sys.stdin, termios.TCSANOW, self._saved_tty)
