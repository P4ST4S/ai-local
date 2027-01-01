"""Ergonomie terminal : commandes slash, couleurs ANSI, complétion Tab et splash."""

from __future__ import annotations

import os
import re
import shutil
import sys
import termios
import threading
import time
from contextlib import suppress
from typing import Any, Callable

PROMPT = "cli> "
RESET = "\033[0m"
COMMANDS: dict[str, tuple[str, str]] = {
    "/help": ("", "cette aide"),
    "/run": ("<demande>", "force la boucle agentique"),
    "/agent": ("<demande>", "synonyme de /run"),
    "/mode": ("<read-only|workspace-write>", "change le mode d'approbation"),
    "/status": ("", "mode, modèle, digest, num_ctx, journal"),
    "/diff": ("", "git status et diff --stat"),
    "/undo": ("", "annule le dernier patch de la session"),
    "/clear": ("", "oublie la conversation"),
    "/exit": ("", "quitte (Ctrl+D aussi)"),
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
_SPLASH_LABEL = "ai-local : vérification d'Ollama…"
_FRAME_S = 0.08
LOGO = "\n".join((
    "  ╷ ╷ ╷",
    "╭─┴─┴─┴─╮",
    "┤ ▄▀█ █ ├   ▄▀█ █ ▄▄ █   █▀█ █▀▀ ▄▀█ █",
    "┤ █▀█ █ ├   █▀█ █    █▄▄ █▄█ █▄▄ █▀█ █▄▄",
    "╰─┬─┬─┬─╯   agent de code local · Ollama",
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
_history: Any = None


def _common_prefix(items: list[str]) -> str:
    """Plus long préfixe commun (évite os.path.commonprefix, déprécié en Python 3.15)."""
    prefix = items[0]
    for item in items[1:]:
        while not item.startswith(prefix):
            prefix = prefix[:-1]
    return prefix


def suggest(text: str) -> list[str]:
    """Propose les commandes slash (ou sous-commandes /mode) qui commencent par ``text``."""
    if not text.startswith("/"):
        return []
    if text.startswith("/mode "):
        return [line for line in _MODE_LINES if line.startswith(text)]
    return [name for name in COMMANDS if name.startswith(text)]


def banner(names: list[str]) -> str:
    """Formate les propositions sur des lignes alignées, sans couleur ni saut final."""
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
    """Construit au plus ``MENU_ROWS`` couples (active, texte sans couleur) autour de ``selected``."""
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
    """Indique si les séquences ANSI peuvent être écrites sur ``stream``."""
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return False
    return bool(stream.isatty())


def paint(text: str, style: str, stream: Any) -> str:
    """Entoure chaque ligne non vide d'un code ANSI SGR et d'un reset si le terminal l'accepte."""
    code = STYLES[style]
    if not use_color(stream):
        return text
    return "\n".join(f"{code}{line}{RESET}" if line else "" for line in text.split("\n"))


def _logo_codes(width: int, *, truecolor: bool) -> list[str]:
    """Calcule un code ANSI de premier plan par colonne pour le dégradé du logo."""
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
    """Retourne le logo de démarrage teinté d'un dégradé violet, sans saut final."""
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


def _find_closing(text: str, start: int, marker: str) -> int:
    """Trouve le marqueur fermant valide sur la ligne en sautant le code inline."""
    n = len(text)
    mlen = len(marker)
    no_backtick = False
    j = start
    while j <= n - mlen:
        if text[j] == "`":
            if not no_backtick:
                end = text.find("`", j + 1)
                if end != -1:
                    j = end + 1
                    continue
                no_backtick = True
            j += 1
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
    """Formate une ligne sans retour chariot avec des codes SGR sans reset global."""
    n = len(text)
    out: list[str] = []
    failed: set[str] = set()
    no_backtick = False
    i = 0
    while i < n:
        ch = text[i]
        if ch == "`":
            if not no_backtick:
                end = text.find("`", i + 1)
                if end == -1:
                    no_backtick = True
                elif end == i + 1:
                    out.append("``")
                    i = end + 1
                    continue
                else:
                    out.append(f"{_CODE}{text[i + 1 : end]}{_NO_CODE}")
                    i = end + 1
                    continue
            out.append(ch)
            i += 1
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
            # Avance sur toute la suite d'étoiles pour éviter un faux italique interne.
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


def render_markdown(text: str, *, color: bool) -> str:
    """Rend un sous-ensemble sobre de Markdown en séquences ANSI si ``color`` est vrai."""
    if not color or not text:
        return text
    out: list[str] = []
    fence_len = 0
    for line in text.split("\n"):
        if fence_len:
            close = _FENCE_CLOSE_RE.match(line)
            if close and len(close.group(1)) >= fence_len:
                fence_len = 0
                out.append(f"{_DIM}{line}{_NO_DIM}")
            else:
                out.append(line)
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            fence_len = len(opening.group(1))
            out.append(f"{_DIM}{line}{_NO_DIM}")
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            content = _render_inline(heading.group(1), in_bold=True)
            out.append(f"{_BOLD}{content}{_NO_BOLD}" if content else "")
            continue
        bullet = _BULLET_RE.match(line)
        if bullet:
            out.append(f"{bullet.group(1)}• {_render_inline(bullet.group(2))}")
            continue
        out.append(_render_inline(line))
    return "\n".join(out)


def complete(text: str, state: int) -> str | None:
    """Compléteur readline : préremplit le préfixe unique ou affiche un bandeau d'aide.

    Remplace volontairement ``set_completion_display_matches_hook``, que libedit sur macOS
    n'appelle jamais.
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
    """Lit une ligne avec menu slash prompt_toolkit si possible, sinon via ``input``."""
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

    # Une commande rappelée de l'historique n'ouvre pas le menu, qui capturerait les ↑/↓ suivants.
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
            if active:  # garde la ligne active visible si le terminal a moins de lignes que le menu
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
    """Configure la complétion Tab sur readline si stdin et stdout sont des TTY."""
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
    """Exécute ``check`` dans un thread démon qui appelle ``on_done``, avec spinner sur ``stream``."""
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
    """Coupe l'écho du clavier (Ctrl+C reste actif) et retourne les réglages à restaurer."""
    with suppress(OSError, ValueError, termios.error):
        saved = termios.tcgetattr(sys.stdin)
        muted = [*saved]
        muted[3] &= ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(sys.stdin, termios.TCSANOW, muted)
        return saved
    return None


class Thinking:
    """Affiche une ligne d'animation sur ``stream`` pendant un appel bloquant."""

    def __init__(self, stream: Any, label: str = "réflexion…", enabled: bool = True) -> None:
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
            self._saved_tty = _mute_echo()  # une frappe se mêlerait à l'animation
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
