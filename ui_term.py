"""Ergonomie terminal : commandes slash, couleurs ANSI, complétion Tab et splash."""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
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
_MENU_POLL_S = 0.03
_MENU_CLEAR = "\0337\r\033[B\033[J\0338"
_menu_active = False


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
    if _menu_active:
        return None
    try:
        import readline
    except ImportError:
        line = text
    else:
        line = readline.get_line_buffer()
    sys.stdout.write(f"\n{banner(matches)}\n{PROMPT}{line}")
    sys.stdout.flush()
    return None


def menu_frame(text: str, shown: bool, size: os.terminal_size) -> str:
    """Construit la séquence ANSI du menu des commandes slash sous le prompt (sans couleur)."""
    max_cols = max(size.columns - 1, 0)
    max_lines = max(size.lines - 2, 0)
    lines = [line[:max_cols] for line in banner(suggest(text)).splitlines()[:max_lines]]
    if not lines:
        return _MENU_CLEAR if shown else ""
    count = len(lines)
    return "\033D" * count + f"\033[{count}A\0337\r\033[B\033[J" + "\r\n".join(lines) + "\0338"


def read_line(prompt: str) -> str:
    """Lit une ligne via ``input`` en affichant un menu live des commandes slash si possible."""
    if not (sys.stdin.isatty() and use_color(sys.stdout)):
        return input(prompt)
    try:
        import readline
    except ImportError:
        return input(prompt)

    global _menu_active
    stream = sys.stdout
    stop = threading.Event()
    lock = threading.Lock()
    # Après Ctrl+C, libedit garde l'ancien texte jusqu'à la frappe suivante : ne pas le redessiner.
    # ponytail: libedit ne signale pas une ligne vidée, le menu reste alors jusqu'à la touche suivante.
    last = readline.get_line_buffer()
    shown = False
    failed = False

    def poll() -> None:
        nonlocal last, shown
        while not stop.is_set():
            buf = readline.get_line_buffer()
            if "\n" not in buf and buf != last:
                last = buf
                frame = menu_frame(buf, shown, shutil.get_terminal_size())
                if frame:
                    with lock:
                        if stop.is_set():
                            return
                        try:
                            stream.write(frame)
                            stream.flush()
                        except (OSError, ValueError):
                            return
                        shown = frame != _MENU_CLEAR
            if stop.wait(_MENU_POLL_S):
                return

    _menu_active = True
    threading.Thread(target=poll, daemon=True).start()
    try:
        return input(prompt)
    except BaseException:
        failed = True
        raise
    finally:
        stop.set()
        _menu_active = False
        with lock:
            if shown:
                try:
                    stream.write("\033[J" if failed else "\r\033[J")
                    stream.flush()
                except (OSError, ValueError):
                    pass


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


class Thinking:
    """Affiche une ligne d'animation sur ``stream`` pendant un appel bloquant."""

    def __init__(self, stream: Any, label: str = "réflexion…", enabled: bool = True) -> None:
        self._stream = stream
        self._label = label
        self._enabled = enabled
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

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
            self._thread = threading.Thread(target=self._run, args=(time.monotonic(),), daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        if self._thread is None:
            return
        self._stop.set()
        with self._lock:
            try:
                self._stream.write("\r\033[K")
                self._stream.flush()
            except (OSError, ValueError):
                pass
