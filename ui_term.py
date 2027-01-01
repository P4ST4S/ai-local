"""Ergonomie terminal : commandes slash, couleurs ANSI, complétion Tab et splash."""

from __future__ import annotations

import os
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
    try:
        import readline
    except ImportError:
        line = text
    else:
        line = readline.get_line_buffer()
    sys.stdout.write(f"\n{banner(matches)}\n{PROMPT}{line}")
    sys.stdout.flush()
    return None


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
