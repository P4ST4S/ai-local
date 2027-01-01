"""Outils ApplyPatch et RunTest, confinés sous une racine (stdlib uniquement).

L'écriture est bornée par les chemins. L'exécution ne l'est PAS : un test lancé par RunTest exécute
le code du projet, y compris celui qu'ApplyPatch vient d'écrire, avec les droits de l'utilisateur.
"""

from __future__ import annotations

import difflib
import os
import re
import shlex
import signal
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, NamedTuple

import tools_ro
from tools_ro import ToolDenied, ToolError

DEFAULT_ALLOWLIST = [["python3", "-m", "unittest"]]
FLAG = re.compile(r"-[A-Za-z]|--[a-z][a-z-]*")  # ni « -s/chemin » ni « --option=valeur »
GIT_TIMEOUT_S = 10


class Change(NamedTuple):
    path: Path
    before: bytes | None  # None : fichier créé
    after: bytes


def check_target(root: Path, path: str, allow_dotenv: bool, log_dir: Path | None = None) -> Path:
    """Chemin inscriptible : sous `root`, hors .git, hors .env* et hors journaux de session."""
    target = tools_ro.resolve_inside(root, path)
    # nom demandé ET cible réelle ; casefold car APFS ignore la casse par défaut
    parts = [p.casefold() for p in (*Path(path).parts, *target.relative_to(root).parts)]
    if ".git" in parts:
        raise ToolError(f"Écriture refusée dans .git : {path!r}")
    if not allow_dotenv and any(p == ".env" or p.startswith(".env.") for p in parts):
        raise ToolError(f"Écriture refusée sur un fichier .env (--allow-dotenv pour l'autoriser) : {path!r}")
    if log_dir and target.parent == log_dir and target.suffix == ".jsonl":
        raise ToolError(f"Écriture refusée sur un journal de session : {path!r}")
    return target


def _current(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def _decode(path: Path, data: bytes) -> str:
    if len(data) > tools_ro.MAX_FILE_BYTES:
        raise ToolError(f"Fichier de plus de {tools_ro.MAX_FILE_BYTES} octets : {path.name!r}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = "\0"
    if "\0" in text:
        raise ToolError(f"Fichier binaire ou non UTF-8 : {path.name!r}")
    return text


def _parse_diff(diff: str) -> list[tuple[str, bool, list[tuple[list[str], list[str]]]]]:
    """(chemin, création, hunks) ; les numéros de ligne des « @@ » sont ignorés (souvent faux)."""
    lines = diff.rstrip("\n").split("\n")
    files: list[tuple[str, bool, list]] = []
    hunks: list | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        header = lines[index : index + 3]
        # les trois lignes : « --- x » seul peut être la suppression d'une ligne « -- x » dans un hunk
        if len(header) == 3 and all(map(str.startswith, header, ("--- ", "+++ ", "@@"))):
            old, new = (row[4:].split("\t")[0].strip() for row in header[:2])
            if new == "/dev/null":
                raise ToolError("Suppression de fichier non prise en charge.")
            creating = old == "/dev/null"
            if (creating or old.startswith("a/")) and new.startswith("b/"):
                old, new = old.removeprefix("a/"), new[2:]
            if not creating and old != new:
                raise ToolError("Renommage non pris en charge.")
            hunks = []
            files.append((new, creating, hunks))
            index += 2
            continue
        if line.startswith(("diff --git", "index ", "new file mode")):
            hunks = None
        elif line.startswith("@@") and hunks is not None:
            hunks.append(([], []))
        elif hunks:
            before, after = hunks[-1]
            tag = line[:1]
            if tag in (" ", ""):
                before.append(line[1:])
                after.append(line[1:])
            elif tag == "-":
                before.append(line[1:])
            elif tag == "+":
                after.append(line[1:])
            elif tag != "\\":
                raise ToolError(f"Ligne de diff invalide : {line[:80]!r}")
        index += 1
    if not files or not all(hunks for _, _, hunks in files):
        raise ToolError("Diff unifié invalide : « --- », « +++ » puis au moins un « @@ » par fichier.")
    return files


def _apply_hunks(name: str, text: str, hunks: list[tuple[list[str], list[str]]]) -> str:
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(eol)
    for before, after in hunks:
        size = len(before)
        hits = [i for i in range(len(lines) - size + 1) if lines[i : i + size] == before] if size else []
        if len(hits) != 1:
            raise ToolError(f"Hunk introuvable ou ambigu dans {name!r} ({len(hits)} correspondances) : relis le fichier.")
        lines[hits[0] : hits[0] + size] = after
    return eol.join(lines)


def plan_patch(root: Path, args: Any, allow_dotenv: bool = False, log_dir: Path | None = None) -> list[Change]:
    """Calcule les écritures sans rien toucher ; `args` : {diff} ou {path, old, new}."""
    if not isinstance(args, dict) or not all(isinstance(v, str) for v in args.values()):
        raise ToolError("Arguments invalides : un objet de chaînes est attendu.")
    changes: dict[Path, Change] = {}

    def load(path: str) -> tuple[Path, str | None]:
        target = check_target(root, path, allow_dotenv, log_dir)
        data = changes[target].after if target in changes else _current(target)
        return target, None if data is None else _decode(target, data)

    def stage(target: Path, text: str) -> None:
        before = changes[target].before if target in changes else _current(target)
        changes[target] = Change(target, before, text.encode("utf-8"))

    try:
        if set(args) == {"diff"}:
            for path, creating, hunks in _parse_diff(args["diff"]):
                target, text = load(path)
                if creating:
                    if text is not None:
                        raise ToolError(f"Le fichier existe déjà : {path!r}")
                    stage(target, "".join(f"{row}\n" for _, after in hunks for row in after))
                else:
                    if text is None:
                        raise ToolError(f"Fichier introuvable : {path!r}")
                    stage(target, _apply_hunks(path, text, hunks))
        elif set(args) == {"path", "old", "new"}:
            path, old, new = args["path"], args["old"], args["new"]
            target, text = load(path)
            if text is None and not old:
                stage(target, new)
            elif text is None:
                raise ToolError(f"Fichier introuvable : {path!r}")
            else:
                if "\r\n" in text:
                    old, new = (s.replace("\r\n", "\n").replace("\n", "\r\n") for s in (old, new))
                if not old or text.count(old) != 1:
                    raise ToolError(f"« old » doit apparaître exactement une fois dans {path!r}.")
                stage(target, text.replace(old, new))
        else:
            raise ToolError("Fournir soit « diff », soit « path », « old » et « new ».")
    except (OSError, ValueError, RuntimeError) as exc:
        raise ToolError(f"Patch invalide : {exc}") from exc
    if all(c.before == c.after for c in changes.values()):
        raise ToolError("Patch sans effet.")
    return list(changes.values())


def preview(root: Path, changes: list[Change]) -> str:
    """Diff de ce qui sera réellement écrit (et non les arguments du modèle)."""
    rows: list[str] = []
    for change in changes:
        name = str(change.path.relative_to(root))
        old = (change.before or b"").decode("utf-8", "replace").splitlines()
        new = change.after.decode("utf-8", "replace").splitlines()
        source = "/dev/null" if change.before is None else f"a/{name}"
        diff = list(difflib.unified_diff(old, new, source, f"b/{name}", lineterm=""))
        rows += diff or [f"(fins de ligne ou fichier vide : {name})"]
    return "\n".join(rows)


def _write(path: Path, data: bytes) -> None:
    """Écriture atomique : un lien physique vers l'extérieur est rompu, pas modifié."""
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o644
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".cli-")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def git(root: Path, *args: str) -> str | None:
    """Sortie d'une commande git de lecture, ou None (hors dépôt, git absent, délai)."""
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args]
    try:
        proc = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def apply_changes(root: Path, changes: list[Change], max_chars: int) -> str:
    """Écrit, relit, puis rapporte ce que git voit."""
    try:
        if any(_current(c.path) != c.before for c in changes):
            raise ToolError("Fichier modifié depuis la préparation du patch : relis-le et recommence.")
        for change in changes:
            _write(change.path, change.after)
        if any(_current(c.path) != c.after for c in changes):
            raise ToolError("Relecture différente de l'écriture.")
    except OSError as exc:
        raise ToolError(f"Écriture impossible : {exc}") from exc
    paths = [str(c.path.relative_to(root)) for c in changes]
    report = f"Patch appliqué : {', '.join(paths)}."
    status = git(root, "status", "--porcelain", "--untracked-files=all", "--", *paths)
    if status is None:
        return f"{report}\n(hors dépôt git : vérifié par relecture seulement)"
    diff = git(root, "diff", "--no-ext-diff", "--no-textconv", "--", *paths) or ""
    seen = status + diff or "aucune différence (fichier ignoré ou identique à l'index)"
    return f"{report}\ngit :\n{seen}"[:max_chars]


def touched(changes: list[Change]) -> bool:
    """Vrai si au moins une des écritures prévues est sur le disque."""
    return any(_current(c.path) == c.after for c in changes)


def undo(changes: list[Change]) -> None:
    """Restaure l'état d'avant un patch ; refuse d'écraser une modification faite depuis."""
    for change in changes:
        if _current(change.path) not in (change.after, change.before):
            raise ToolError(f"{change.path.name!r} a changé depuis le patch : annulation refusée.")
    for change in reversed(changes):
        if change.before is None:
            change.path.unlink(missing_ok=True)
        else:
            _write(change.path, change.before)


def plan_test(root: Path, args: Any, allowlist: list[list[str]]) -> list[str]:
    """Retourne l'argv autorisé : préfixe de l'allowlist, puis drapeaux simples et chemins sous la racine."""
    command = args.get("command") if isinstance(args, dict) else None
    if not isinstance(command, str):
        raise ToolError("Arguments invalides : « command » (chaîne) est attendu.")
    try:
        argv = shlex.split(command)
        prefix = next((p for p in allowlist if p and argv[: len(p)] == p), None)
        if prefix is None:
            allowed = " | ".join(shlex.join(p) for p in allowlist)
            raise ToolDenied(f"Commande hors allowlist : {command!r} (autorisées : {allowed}).")
        for arg in argv[len(prefix) :]:
            if arg.startswith("-"):
                if not FLAG.fullmatch(arg):
                    raise ToolDenied(f"Option refusée : {arg!r} (écrire « -s dossier », pas « -sdossier »).")
            elif "=" in arg or arg.startswith("~"):
                raise ToolDenied(f"Argument refusé : {arg!r}")
            else:
                tools_ro.resolve_inside(root, arg)
    except (ValueError, OSError, RuntimeError) as exc:
        raise ToolError(f"Commande illisible : {exc}") from exc
    return argv


def _tail(stream: Any, cap: int) -> str:
    size = stream.seek(0, os.SEEK_END)
    stream.seek(max(0, size - cap))
    text = stream.read().decode("utf-8", "replace")
    return f"[début tronqué]\n{text}" if size > cap else text


def run_test(root: Path, argv: list[str], timeout: float, max_chars: int) -> tuple[int | None, str]:
    """Lance `argv` sans shell ; retourne (code de sortie ou None si délai dépassé, sorties tronquées)."""
    # ponytail: sorties vers des fichiers temporaires non bornés en taille ; le délai limite les dégâts.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,  # pour tuer aussi les petits-enfants
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},  # pas de .pyc périmé après un patch
            )
        except (OSError, ValueError) as exc:
            raise ToolError(f"Lancement impossible : {exc}") from exc
        code: int | None = None
        try:
            code = proc.wait(timeout)
        except subprocess.TimeoutExpired:
            pass
        finally:  # couvre aussi Ctrl+C : le groupe ne reçoit pas le SIGINT du terminal
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        status = f"exit_code={code}" if code is not None else f"délai de {timeout} s dépassé, processus tué"
        report = f"{status}\n--- stdout ---\n{_tail(out, max_chars // 2)}\n--- stderr ---\n{_tail(err, max_chars // 2)}"
    return code, report


def _spec(name: str, description: str, required: list[str], *properties: str) -> dict:
    parameters = {"type": "object", "required": required, "properties": {p: {"type": "string"} for p in properties}}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


SPECS = {
    "ApplyPatch": _spec(
        "ApplyPatch",
        "Modifie des fichiers sous la racine. Soit path + old + new (old apparaît exactement une fois ; "
        "old vide pour créer un fichier), soit diff (diff unifié avec lignes de contexte).",
        [],
        "path",
        "old",
        "new",
        "diff",
    ),
    "RunTest": _spec("RunTest", "Lance une commande de test autorisée, sans shell.", ["command"], "command"),
}
