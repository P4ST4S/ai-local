"""Outils Read, Grep et Glob en lecture seule, confinés sous une racine (stdlib uniquement).

Tout chemin est résolu (symlinks compris) puis doit rester sous la racine. La sandbox borne les
chemins, pas le contenu : un secret présent sous la racine reste lisible.
"""

from __future__ import annotations

import os
import re
import signal
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

MAX_FILE_BYTES = 1_000_000
MAX_MATCHES = 100
MAX_LINE_CHARS = 200
TIMEOUT_S = 5.0
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", "logs", ".agy-sdd"}  # sauf si visés explicitement
HINT = "N'invente pas de chemin : appelle Grep sans path pour chercher dans toute la racine."


class ToolError(Exception):
    """Échec d'un appel d'outil ; le message est renvoyé au modèle."""


class ToolDenied(ToolError):
    """Outil absent de l'allowlist du brief."""


class ToolNotFound(ToolError):
    """Fichier introuvable lors d'une lecture explicite."""


def resolve_inside(root: Path, path: str) -> Path:
    """Résout `path` (relatif ou absolu) et refuse tout ce qui sort de `root`."""
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ToolError(f"Chemin hors de la racine refusé : {path!r}")
    return target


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
    lines = _text(resolve_inside(root, path)).splitlines()
    start = max(int(offset), 1)
    end = start - 1 + int(limit) if int(limit) > 0 else len(lines)
    rows = [f"{n}: {line}" for n, line in enumerate(lines[start - 1 : end], start)]
    text, kept = _cap(rows, max_chars)
    if kept < len(rows):
        text += f"\n[tronqué : reprendre avec offset={start + kept}]"
    return text or "(aucune ligne)"


def _files(root: Path, base: Path) -> Iterator[Path]:
    """Fichiers sous `base`, sans suivre les dossiers symlinkés ni les liens sortants."""
    if base.is_file():
        yield base
        return
    if not base.is_dir():
        raise ToolError(f"Chemin introuvable : {str(base.relative_to(root))!r}. {HINT}")
    for current, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            path = Path(current, name)
            if path.resolve().is_relative_to(root):
                yield path


def grep(root: Path, max_chars: int, /, pattern: str, path: str = ".") -> str:
    base = resolve_inside(root, path)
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
    base = resolve_inside(root, path)
    parts = Path(pattern).parts
    if Path(pattern).is_absolute() or ".." in parts:
        raise ToolError(f"Motif absolu ou contenant « .. » refusé : {pattern!r}")
    skip = SKIP_DIRS - set(parts)
    with _deadline():
        rows = sorted(
            str(found.relative_to(root))
            for found in base.glob(pattern)
            if found.is_file()
            and found.resolve().is_relative_to(root)
            and not skip.intersection(found.relative_to(base).parts[:-1])
        )
    text, kept = _cap(rows, max_chars)
    if kept < len(rows):
        text += f"\n[tronqué : {len(rows) - kept} chemins de plus]"
    return text or "(aucun fichier)"


def _spec(name: str, description: str, required: str, **properties: str) -> dict:
    parameters = {
        "type": "object",
        "required": [required],
        "properties": {key: {"type": kind} for key, kind in properties.items()},
    }
    if name != "Read":
        parameters["properties"]["path"]["description"] = "Optionnel : sans path, toute la racine est parcourue."
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


TOOLS = {"Read": read, "Grep": grep, "Glob": glob}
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
