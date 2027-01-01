"""Outils de lecture seule, horloge, environnement et compression de sortie (stdlib uniquement).

Tout chemin est résolu sous la racine ; les symlinks et les fichiers `.env` sont refusés en lecture
et ignorés dans les parcours.
"""

from __future__ import annotations

import ast
import os
import platform
import re
import signal
import warnings
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

MAX_FILE_BYTES = 1_000_000
MAX_MATCHES = 100
MAX_LINE_CHARS = 200
TIMEOUT_S = 5.0
SKIP_DIRS = {
    ".git",
    ".venv",
    "node_modules",
    "__pycache__",
    "logs",
    ".agy-sdd",
    "bench",
    ".ai-local",
}  # sauf si visés explicitement
HINT = "N'invente pas de chemin : appelle Grep sans path pour chercher dans toute la racine."
WEEKDAYS_FR = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
OUTLINE_EXTS = {".py", ".ts", ".tsx", ".js", ".jsx"}
JS_OUTLINE = re.compile(
    r"^(?:import\b"
    r"|export\b"
    r"|(?:async\s+)?function\*?\s+\w+"
    r"|class\s+\w+"
    r"|interface\s+\w+"
    r"|type\s+\w+\s*[=<]"
    r"|enum\s+\w+"
    r"|const\s+\w+(?:\s*:[^=\n]+)?\s*=\s*(?:async\s+)?(?:<[^>\n]*>\s*)?(?:\([^)\n]*\)|\w+)(?:\s*:[^=\n]*)?\s*=>)"
)
HEAD_LINES = 20
MATCH_LINES = 20
TAIL_LINES = 30
SUMMARY_LINE_CHARS = 300
SUMMARY_MAX_CHARS = 8000
ERROR_LINE = re.compile(r"error|fail|traceback|exception|erreur|échec", re.IGNORECASE)


class ToolError(Exception):
    """Échec d'un appel d'outil ; le message est renvoyé au modèle."""


class ToolDenied(ToolError):
    """Outil absent de l'allowlist du brief."""


class ToolNotFound(ToolError):
    """Fichier introuvable lors d'une lecture explicite."""


def is_dotenv(parts: Iterable[str]) -> bool:
    """Vrai si un segment (insensible à la casse) est « .env » ou commence par « .env. »."""
    return any((cf := part.casefold()) == ".env" or cf.startswith(".env.") for part in parts)


def resolve_inside(root: Path, path: str) -> Path:
    """Résout `path` (relatif ou absolu) et refuse tout ce qui sort de `root`."""
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ToolError(f"Chemin hors de la racine refusé : {path!r}")
    return target


def resolve_safe(root: Path, path: str, allow_dotenv: bool = False) -> Path:
    """Résout `path` sous `root` en refusant les fichiers .env (sauf exception) et les symlinks."""
    target = resolve_inside(root, path)
    if not allow_dotenv and (is_dotenv(Path(path).parts) or is_dotenv(target.relative_to(root).parts)):
        raise ToolError(f"Chemin .env refusé : {path!r}")
    if target != Path(os.path.normpath(root / path)):
        raise ToolError(f"Lien symbolique refusé : {path!r}")
    return target


def _has_symlink(root: Path, path: Path) -> bool:
    """Vrai si `path` ou l'un de ses dossiers parents sous `root` est un lien symbolique."""
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


@contextmanager
def _deadline() -> Iterator[None]:
    """Interrompt une regex ou un parcours trop coûteux.

    ponytail: SIGALRM, donc Unix et thread principal seulement ; passer par `rg` sinon.
    """

    def expired(signum: int, frame: Any) -> None:
        raise ToolError(f"Interrompu après {TIMEOUT_S} s (motif ou arborescence trop coûteux).")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT_S)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _text(path: Path) -> str:
    if not path.exists():
        raise ToolNotFound(f"Fichier introuvable : {path.name!r}.")
    if not path.is_file():
        raise ToolError(f"Pas un fichier régulier : {path.name!r}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ToolError(f"Fichier de plus de {MAX_FILE_BYTES} octets : {path.name!r}")
    data = path.read_bytes()
    if b"\0" in data:
        raise ToolError(f"Fichier binaire : {path.name!r}")
    return data.decode("utf-8", "replace")


def _cap(rows: list[str], max_chars: int) -> tuple[str, int]:
    """Concatène des lignes jusqu'à `max_chars` ; retourne (texte, nombre de lignes gardées)."""
    kept: list[str] = []
    size = 0
    for row in rows:
        row = row[:max_chars]
        size += len(row) + 1
        if kept and size > max_chars:
            break
        kept.append(row)
    return "\n".join(kept), len(kept)


def read(root: Path, max_chars: int, /, path: str, offset: int = 1, limit: int = 0) -> str:
    lines = _text(resolve_safe(root, path)).splitlines()
    start = max(int(offset), 1)
    end = start - 1 + int(limit) if int(limit) > 0 else len(lines)
    rows = [f"{n}: {line}" for n, line in enumerate(lines[start - 1 : end], start)]
    text, kept = _cap(rows, max_chars)
    if kept < len(rows):
        text += f"\n[tronqué : reprendre avec offset={start + kept}]"
    return text or "(aucune ligne)"


def _files(root: Path, base: Path) -> Iterator[Path]:
    """Fichiers sous `base`, en ignorant silencieusement les liens symboliques et les fichiers .env."""
    if base.is_file():
        yield base
        return
    if not base.is_dir():
        raise ToolError(f"Chemin introuvable : {str(base.relative_to(root))!r}. {HINT}")
    for current, dirs, names in os.walk(base):
        dirs[:] = sorted(
            d for d in dirs if d not in SKIP_DIRS and not is_dotenv((d,)) and not Path(current, d).is_symlink()
        )
        for name in sorted(names):
            path = Path(current, name)
            if not path.is_symlink() and not is_dotenv((name,)) and path.resolve().is_relative_to(root):
                yield path


def grep(root: Path, max_chars: int, /, pattern: str, path: str = ".") -> str:
    base = resolve_safe(root, path)
    try:
        regex = re.compile(pattern)
    except re.error:  # motif non valide : recherche de texte simple
        regex = re.compile(re.escape(pattern))
    rows: list[str] = []
    with _deadline():
        for file in _files(root, base):
            try:
                lines = _text(file).splitlines()
            except (ToolError, OSError):
                if file == base:
                    raise
                continue  # binaire, trop gros ou illisible
            for number, line in enumerate(lines, 1):
                if regex.search(line):
                    rows.append(f"{file.relative_to(root)}:{number}: {line.strip()[:MAX_LINE_CHARS]}")
            if len(rows) > MAX_MATCHES:
                break
    text, kept = _cap(rows[:MAX_MATCHES], max_chars)
    if kept < len(rows):
        text += "\n[tronqué : préciser le motif ou le chemin]"
    return text or "(aucune correspondance)"


def glob(root: Path, max_chars: int, /, pattern: str, path: str = ".") -> str:
    base = resolve_safe(root, path)
    parts = Path(pattern).parts
    if Path(pattern).is_absolute() or ".." in parts:
        raise ToolError(f"Motif absolu ou contenant « .. » refusé : {pattern!r}")
    skip = SKIP_DIRS - set(parts)
    with _deadline():
        rows = sorted(
            str(found.relative_to(root))
            for found in base.glob(pattern)
            if found.is_file()
            and not _has_symlink(root, found)
            and not is_dotenv(found.relative_to(root).parts)
            and found.resolve().is_relative_to(root)
            and not skip.intersection(found.relative_to(base).parts[:-1])
        )
    text, kept = _cap(rows, max_chars)
    if kept < len(rows):
        text += f"\n[tronqué : {len(rows) - kept} chemins de plus]"
    return text or "(aucun fichier)"


def clock() -> str:
    """Date et heure locales au format ISO (secondes + décalage UTC), suivies du jour en français."""
    now = datetime.now().astimezone()
    return f"{now.isoformat(timespec='seconds')} ({WEEKDAYS_FR[now.weekday()]})"


def env_info(root: Path, **extra: str) -> str:
    """Informations d'environnement sûres (OS, architecture, Python, racine, puis compléments)."""
    rows = [
        f"os : {platform.system()} {platform.release()}",
        f"architecture : {platform.machine()}",
        f"python : {platform.python_version()}",
        f"racine : {root}",
        *(f"{key} : {value}" for key, value in extra.items()),
    ]
    return "\n".join(rows)


def _outline_py(source: str) -> list[str]:
    """Extrait les imports, classes, méthodes et fonctions (hors fonctions imbriquées) via `ast`."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # les SyntaxWarning du code lu pollueraient le terminal
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        return [f"(syntaxe invalide, ligne {getattr(exc, 'lineno', None) or '?'})"]
    items: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            names = ", ".join(alias.name for alias in node.names)
            items.append(f"{node.lineno}: import {names}")
        elif isinstance(node, ast.ImportFrom):
            module = f"{'.' * node.level}{node.module or ''}"
            names = ", ".join(alias.name for alias in node.names)
            items.append(f"{node.lineno}: from {module} import {names}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            items.append(f"{node.lineno}: {prefix} {node.name}")
        elif isinstance(node, ast.ClassDef):
            items.append(f"{node.lineno}: class {node.name}")
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    prefix = "async def" if isinstance(member, ast.AsyncFunctionDef) else "def"
                    items.append(f"{member.lineno}:   {prefix} {member.name}")
    return items


def _outline_js(source: str) -> list[str]:
    """Extrait les déclarations principales d'un fichier TS/TSX/JS/JSX par regex légère."""
    return [
        f"{number}: {line.strip()[:MAX_LINE_CHARS]}"
        for number, line in enumerate(source.splitlines(), 1)
        if JS_OUTLINE.match(line)
    ]


def _outline_file(path: Path, source: str) -> list[str]:
    if path.suffix.lower() == ".py":
        return _outline_py(source)
    return _outline_js(source)


def outline(root: Path, max_chars: int, /, path: str = ".") -> str:
    """Résume la structure d'un fichier ou d'un dossier (.py, .ts, .tsx, .js, .jsx)."""
    base = resolve_safe(root, path)
    if base.is_file():
        if base.suffix.lower() not in OUTLINE_EXTS:
            raise ToolError(f"Extension non prise en charge pour Outline : {base.name!r}")
        rows = _outline_file(base, _text(base))
        text, kept = _cap(rows, max_chars)
        if kept < len(rows):
            text += f"\n[tronqué : {len(rows) - kept} lignes de plus]"
        return text or "(aucun symbole)"
    rows = []
    with _deadline():
        for file in _files(root, base):
            if file.suffix.lower() not in OUTLINE_EXTS:
                continue
            try:
                source = _text(file)
            except (ToolError, OSError):
                continue  # binaire, trop gros ou illisible
            items = _outline_file(file, source)
            rows.append(f"{file.relative_to(root)}:")
            rows.extend(f"  {item}" for item in items) if items else rows.append("  (aucun symbole)")
    text, kept = _cap(rows, max_chars)
    if kept < len(rows):
        text += f"\n[tronqué : {len(rows) - kept} lignes de plus]"
    return text or "(aucun fichier pris en charge)"


def _fit_summary(
    header: str,
    head: list[str],
    matches: list[tuple[int, str]],
    tail: list[str],
    tail_start: int,
    limit: int = SUMMARY_MAX_CHARS,
) -> str:
    """Assemble le résumé sous `limit` caractères en gardant l'en-tête et la fin en priorité."""

    def render(h: list[str], m: list[tuple[int, str]], t: list[str]) -> str:
        out = [header]
        if h:
            out.extend(h)
        if m:
            if h and m[0][0] > len(h):
                out.append("[…]")
            out.extend(text for _, text in m)
        if t:
            kept_tail_start = tail_start + (len(tail) - len(t))
            if m:
                if kept_tail_start > m[-1][0] + 1:
                    out.append("[…]")
            elif h and kept_tail_start > len(h):
                out.append("[…]")
            out.extend(t)
        return "\n".join(out)

    full = render(head, matches, tail)
    if len(full) <= limit:
        return full
    if len(header) >= limit:
        return header[:limit]

    kept_tail: list[str] = []
    for line in reversed(tail):
        candidate = [line, *kept_tail]
        if len(render([], [], candidate)) <= limit:
            kept_tail = candidate
        else:
            break

    kept_head: list[str] = []
    for line in head:
        candidate = [*kept_head, line]
        if len(render(candidate, [], kept_tail)) <= limit:
            kept_head = candidate
        else:
            break

    kept_matches: list[tuple[int, str]] = []
    for item in matches:
        candidate = [*kept_matches, item]
        if len(render(kept_head, candidate, kept_tail)) <= limit:
            kept_matches = candidate
        else:
            break

    return render(kept_head, kept_matches, kept_tail)[:limit]


def compress_output(text: str, log_path: Path, max_lines: int = 120, max_chars: int = 16000) -> str:
    """Compresse une sortie volumineuse et archive l'intégralité dans `log_path` (mode 0600)."""
    lines = text.splitlines()
    if len(lines) <= max_lines and len(text) <= max_chars:
        return text
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace", newline="") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(text)
    n_lines = len(lines)
    header = (
        f"[compressé : {n_lines} lignes, {len(text)} caractères ; sortie complète : {log_path} "
        "(Read avec offset/limit)]"
    )
    head_end = min(HEAD_LINES, n_lines)
    tail_start = max(head_end, n_lines - TAIL_LINES)
    head = [line[:SUMMARY_LINE_CHARS] for line in lines[:head_end]]
    tail = [line[:SUMMARY_LINE_CHARS] for line in lines[tail_start:]]
    matches: list[tuple[int, str]] = []
    for index in range(head_end, tail_start):
        if ERROR_LINE.search(lines[index]):
            matches.append((index, f"{index + 1}: {lines[index][:SUMMARY_LINE_CHARS]}"))
            if len(matches) >= MATCH_LINES:
                break
    return _fit_summary(header, head, matches, tail, tail_start)


def _spec(name: str, description: str, required: str | None = None, **properties: str) -> dict:
    parameters = {
        "type": "object",
        "required": [required] if required else [],
        "properties": {key: {"type": kind} for key, kind in properties.items()},
    }
    if name != "Read" and "path" in parameters["properties"]:
        parameters["properties"]["path"]["description"] = "Optionnel : sans path, toute la racine est parcourue."
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


TOOLS = {"Read": read, "Grep": grep, "Glob": glob, "Outline": outline}
SPECS = {
    "Read": _spec(
        "Read",
        "Lit un fichier texte, lignes numérotées. offset = première ligne, limit = nombre de lignes.",
        "path",
        path="string",
        offset="integer",
        limit="integer",
    ),
    "Grep": _spec(
        "Grep",
        "Cherche une regex Python (ou un texte simple) ligne par ligne sous path. Rend fichier:ligne: texte.",
        "pattern",
        pattern="string",
        path="string",
    ),
    "Glob": _spec(
        "Glob",
        "Liste les fichiers correspondant à un motif (ex. **/*.py) sous path.",
        "pattern",
        pattern="string",
        path="string",
    ),
    "Outline": _spec(
        "Outline",
        "Liste la structure (.py, .ts, .tsx, .js, .jsx) d'un fichier ou d'un dossier : imports, classes, fonctions.",
        path="string",
    ),
    "Clock": _spec(
        "Clock",
        "Retourne la date et l'heure locales au format ISO avec le jour de la semaine en français.",
    ),
    "EnvInfo": _spec(
        "EnvInfo",
        "Retourne des informations d'environnement sûres (OS, architecture, Python, racine, session).",
    ),
}


def run_tool(root: Path, allowed: list[str], name: str, args: Any, max_chars: int) -> str:
    """Exécute un outil autorisé ; lève ToolDenied ou ToolError."""
    if name not in allowed or name not in TOOLS:
        raise ToolDenied(f"Outil refusé : {name!r} (autorisés : {allowed}).")
    if not isinstance(args, dict):
        raise ToolError("Arguments invalides : un objet JSON est attendu.")
    try:
        return TOOLS[name](root.resolve(), max_chars, **args)
    except (TypeError, ValueError, OSError, RuntimeError, NotImplementedError) as exc:
        raise ToolError(f"Appel {name} invalide : {exc}") from exc
