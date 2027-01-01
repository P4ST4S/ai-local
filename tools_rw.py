"""Outils ApplyPatch et RunTest, confinés sous une racine (stdlib uniquement).

L'écriture est bornée par les chemins. L'exécution ne l'est PAS : un test lancé par RunTest exécute
le code du projet, y compris celui qu'ApplyPatch vient d'écrire, avec les droits de l'utilisateur.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import select
import shlex
import signal
import subprocess
import tempfile
import time
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import Any, NamedTuple

import tools_ro
from tools_ro import ToolDenied, ToolError

DEFAULT_ALLOWLIST = [["python3", "-m", "unittest"]]
FLAG = re.compile(r"-[A-Za-z]|--[a-z][a-z-]*")  # ni « -s/chemin » ni « --option=valeur »
GIT_TIMEOUT_S = 10
STATE_DIR = ".ai-local"
TASKS_FILE = "tasks.json"
MEMORY_FILE = "memory.md"
MAX_TASKS = 30
MAX_TITLE_CHARS = 200
MAX_NOTES = 50
MAX_NOTE_CHARS = 300
TASK_STATUSES = ("todo", "doing", "done")
GIT_OPS = {
    "status": ("status", "--short", "--", "."),
    "diff": ("diff", "--no-ext-diff", "--no-textconv", "--stat", "--", "."),
    "log": ("log", "-n", "5", "--oneline", "--no-decorate", "--", "."),
}
MCP_MODERN_VERSION = "2026-07-28"
MCP_LEGACY_VERSION = "2025-11-25"
MCP_CLIENT_INFO = {"name": "ai-local", "version": "1"}
MCP_MAX_BYTES = 4 * 1024 * 1024
MCP_ENV_KEYS = ("PATH", "HOME", "LANG", "TMPDIR")
MCP_ERROR_CHARS = 500
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(r"\bxox[bp]-[A-Za-z0-9-]{8,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]*)?"),
    re.compile(
        r"(?<![A-Za-z0-9])"
        r"(?:password|passwd|mot[\s_-]+de[\s_-]+passe|secret|token|api[\s_-]?key)"
        r"(?:[_.-][A-Za-z0-9]+)*"
        r"[\"']?\s*[:=]\s*"
        r"(?:[\"']\s*[^\"'\s]|[^\"'\s,}\]])",
        re.IGNORECASE,
    ),
)


class Change(NamedTuple):
    path: Path
    before: bytes | None  # None : fichier créé
    after: bytes


def check_target(root: Path, path: str, allow_dotenv: bool, log_dir: Path | None = None) -> Path:
    """Chemin inscriptible : sous `root`, sans lien symbolique, hors .git, .ai-local, .env* et journaux."""
    target = tools_ro.resolve_safe(root, path, allow_dotenv=allow_dotenv)
    # nom demandé ET cible réelle ; casefold car APFS ignore la casse par défaut
    parts = [p.casefold() for p in (*Path(path).parts, *target.relative_to(root).parts)]
    if ".git" in parts:
        raise ToolError(f"Écriture refusée dans .git : {path!r}")
    if ".ai-local" in parts:
        raise ToolError(f"Écriture refusée dans .ai-local : {path!r}")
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
                tools_ro.resolve_safe(root, arg)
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


def looks_secret(text: str) -> bool:
    """Vrai si `text` ressemble à un identifiant, une clé privée ou un jeton secret."""
    return any(pattern.search(text) for pattern in _SECRET_PATTERNS)


def _collapse_line(value: Any, limit: int, label: str) -> str:
    if not isinstance(value, str):
        raise ToolError(f"Arguments invalides : « {label} » (chaîne) est attendu.")
    collapsed = " ".join(value.split())
    if looks_secret(value) or looks_secret(collapsed):
        raise ToolError(f"Refusé : {label} ressemble à un secret.")
    if not 1 <= len(collapsed) <= limit:
        raise ToolError(f"Arguments invalides : « {label} » doit faire entre 1 et {limit} caractères.")
    return collapsed


def _parse_task_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ToolError("Arguments invalides : « id » doit être un entier positif.")
    if isinstance(value, int):
        task_id = value
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        task_id = int(value.strip())
    else:
        raise ToolError("Arguments invalides : « id » doit être un entier positif.")
    if task_id < 1:
        raise ToolError("Arguments invalides : « id » doit être un entier positif.")
    return task_id


class State:
    """État local borné (tâches et notes), optionnellement persisté dans `<root>/.ai-local/`."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self._tasks: list[dict[str, Any]] = []
        self._notes: list[str] = []
        self.unsaved: list[str] = []  # notes de session jamais montrées à une confirmation d'écriture
        self._tasks_loaded = False
        self._notes_loaded = False
        self._next_id = 1

    def _state_file(self, name: str) -> Path:
        directory = self.root / STATE_DIR
        if directory.is_symlink():
            raise ToolError(f"Lien symbolique refusé : {STATE_DIR!r}")
        if directory.exists() and not directory.is_dir():
            raise ToolError(f"Le chemin {STATE_DIR!r} n'est pas un dossier.")
        path = directory / name
        if path.is_symlink():
            raise ToolError(f"Lien symbolique refusé dans {STATE_DIR} : {name!r}")
        if path.exists() and not path.is_file():
            raise ToolError(f"Pas un fichier régulier dans {STATE_DIR} : {name!r}")
        return path

    def _ensure_gitignore(self) -> None:
        gitignore = self._state_file(".gitignore")
        if not gitignore.exists():
            _write(gitignore, b"*\n")

    def _load_tasks(self) -> None:
        path = self._state_file(TASKS_FILE)
        if not path.exists():
            self._tasks = []
            self._next_id = 1
            self._tasks_loaded = True
            return
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ToolError(f"Fichier {TASKS_FILE} corrompu ou illisible : {exc}") from exc
        if not isinstance(data, list) or len(data) > MAX_TASKS:
            raise ToolError(f"Fichier {TASKS_FILE} invalide : une liste d'au plus {MAX_TASKS} tâches est attendue.")
        loaded: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for item in data:
            if not isinstance(item, dict) or set(item) != {"id", "title", "status"}:
                raise ToolError(f"Fichier {TASKS_FILE} invalide : entrée de tâche malformée.")
            task_id, title, status = item["id"], item["title"], item["status"]
            if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id < 1 or task_id in seen_ids:
                raise ToolError(f"Fichier {TASKS_FILE} invalide : identifiant de tâche invalide.")
            if not isinstance(title, str) or not title.strip() or status not in TASK_STATUSES:
                raise ToolError(f"Fichier {TASKS_FILE} invalide : titre ou statut invalide.")
            seen_ids.add(task_id)
            loaded.append({"id": task_id, "title": title, "status": status})
        self._tasks = loaded
        self._next_id = max(seen_ids, default=0) + 1
        self._tasks_loaded = True

    def _save_tasks(self) -> None:
        path = self._state_file(TASKS_FILE)
        try:
            self._ensure_gitignore()
            payload = (json.dumps(self._tasks, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            _write(path, payload)
        except OSError as exc:
            raise ToolError(f"Impossible d'enregistrer {TASKS_FILE} : {exc}") from exc

    def _load_notes(self) -> None:
        path = self._state_file(MEMORY_FILE)
        if not path.exists():
            self._notes = []
            self._notes_loaded = True
            return
        try:
            text = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ToolError(f"Fichier {MEMORY_FILE} illisible : {exc}") from exc
        self._notes = [line for line in text.splitlines() if line.strip()]
        self._notes_loaded = True

    def _save_notes(self) -> None:
        path = self._state_file(MEMORY_FILE)
        try:
            self._ensure_gitignore()
            data = ("\n".join(self._notes) + "\n").encode("utf-8")
            _write(path, data)
        except OSError as exc:
            raise ToolError(f"Impossible d'enregistrer {MEMORY_FILE} : {exc}") from exc

    def _format_tasks(self) -> str:
        return "\n".join(f"#{t['id']} [{t['status']}] {t['title']}" for t in self._tasks) or "(aucune tâche)"

    def tasks(self, args: Any, persist: bool) -> str:
        """Liste, ajoute ou met à jour des tâches locales (au plus 30)."""
        if not isinstance(args, dict):
            raise ToolError("Arguments invalides : un objet JSON est attendu.")
        action = args.get("action")
        if not isinstance(action, str) or action not in ("list", "add", "update"):
            raise ToolError("Arguments invalides : « action » doit être list, add ou update.")
        expected = {"list": {"action"}, "add": {"action", "title"}, "update": {"action", "id", "status"}}[action]
        if set(args) != expected:
            raise ToolError(f"Arguments invalides pour « {action} ».")
        if not self._tasks_loaded:
            self._load_tasks()
        if action == "add":
            title = _collapse_line(args["title"], MAX_TITLE_CHARS, "title")
            if len(self._tasks) >= MAX_TASKS:
                done_idx = next((i for i, t in enumerate(self._tasks) if t["status"] == "done"), None)
                if done_idx is None:
                    raise ToolError(f"Limite de {MAX_TASKS} tâches atteinte : aucune tâche terminée à purger.")
                del self._tasks[done_idx]
            self._tasks.append({"id": self._next_id, "title": title, "status": "todo"})
            self._next_id += 1
            if persist:
                self._save_tasks()
        elif action == "update":
            task_id = _parse_task_id(args["id"])
            status = args["status"]
            if not isinstance(status, str) or status not in TASK_STATUSES:
                raise ToolError("Arguments invalides : « status » doit être todo, doing ou done.")
            target = next((t for t in self._tasks if t["id"] == task_id), None)
            if target is None:
                raise ToolError(f"Tâche introuvable : #{task_id}")
            target["status"] = status
            if persist:
                self._save_tasks()
        return self._format_tasks()

    def append(self, args: Any, persist: bool) -> str:
        """Ajoute une note datée à la mémoire locale (au plus 50, la plus ancienne est supprimée)."""
        if not isinstance(args, dict) or set(args) != {"text"}:
            raise ToolError("Arguments invalides : seul « text » (chaîne) est attendu.")
        text = _collapse_line(args["text"], MAX_NOTE_CHARS, "text")
        if not self._notes_loaded:
            self._load_notes()
        line = f"- {date.today().isoformat()} {text}"
        self._notes.append(line)
        if len(self._notes) > MAX_NOTES:
            self._notes = self._notes[-MAX_NOTES:]
        if persist:
            self._save_notes()
            self.unsaved.clear()
        else:
            self.unsaved = [*self.unsaved, line][-MAX_NOTES:]
        return line

    def read_notes(self, persist: bool) -> str:
        """Retourne les notes locales connues (charge le fichier existant sans rien créer)."""
        del persist
        if not self._notes_loaded:
            self._load_notes()
        return "\n".join(self._notes) or "(aucune note)"


def git_inspect(root: Path, args: Any) -> str:
    """Exécute une opération git de lecture fixe (status, diff ou log) sous `root`."""
    if not isinstance(args, dict) or set(args) != {"op"} or not isinstance(args["op"], str):
        raise ToolError("Arguments invalides : seul « op » (status, diff ou log) est attendu.")
    argv = GIT_OPS.get(args["op"])
    if argv is None:
        raise ToolError(f"Opération git refusée : {args['op']!r} (autorisées : {', '.join(GIT_OPS)}).")
    output = git(root, *argv)
    if output is None:
        raise ToolError("Commande git impossible (hors dépôt, absent ou délai dépassé).")
    return output.rstrip("\n") or "(rien à signaler)"


def load_mcp_config(path: Path, root: Path) -> dict[str, dict]:
    """Charge et valide strictement la configuration MCP hors de `root`."""
    resolved = path.resolve()
    if resolved.is_relative_to(root.resolve()):
        raise ToolError("Configuration MCP sous la racine refusée.")
    try:
        data = json.loads(resolved.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolError(f"Configuration MCP invalide : {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"servers"} or not isinstance(data["servers"], dict):
        raise ToolError("Configuration MCP invalide : objet {\"servers\": {...}} attendu.")
    servers: dict[str, dict] = {}
    for name, cfg in data["servers"].items():
        if not isinstance(name, str) or not name.strip() or "*" in name:
            raise ToolError("Configuration MCP invalide : nom de serveur invalide.")
        if not isinstance(cfg, dict) or set(cfg) != {"command", "tools"}:
            raise ToolError(f"Configuration MCP invalide pour le serveur {name!r}.")
        command, tools = cfg["command"], cfg["tools"]
        if not isinstance(command, list) or not command or not all(isinstance(c, str) and c for c in command):
            raise ToolError(f"Configuration MCP invalide pour {name!r} : « command » non vide attendu.")
        if (
            not isinstance(tools, list)
            or not tools
            or not all(isinstance(t, str) and t and "*" not in t for t in tools)
        ):
            raise ToolError(f"Configuration MCP invalide pour {name!r} : « tools » explicites attendus.")
        servers[name] = {"command": list(command), "tools": list(tools)}
    return servers


def plan_mcp(servers: dict, args: Any) -> tuple[str, str, dict]:
    """Vérifie qu'un appel MCP cible un serveur et un outil exactement autorisés."""
    if not servers:
        raise ToolDenied("McpCall désactivé : aucune configuration MCP fournie.")
    if not isinstance(args, dict):
        raise ToolError("Arguments invalides : un objet JSON est attendu.")
    unknown = set(args) - {"server", "tool", "arguments"}
    if unknown:
        raise ToolError(f"Arguments MCP inconnus : {', '.join(sorted(unknown))}")
    server, tool = args.get("server"), args.get("tool")
    arguments = args.get("arguments", {})
    if not isinstance(server, str) or not isinstance(tool, str):
        raise ToolError("Arguments invalides : « server » et « tool » (chaînes) sont attendus.")
    if not isinstance(arguments, dict):
        raise ToolError("Arguments invalides : « arguments » doit être un objet JSON.")
    cfg = servers.get(server)
    if cfg is None:
        raise ToolDenied(f"Serveur MCP refusé : {server!r}")
    if tool not in cfg["tools"]:
        raise ToolDenied(f"Outil MCP refusé sur {server!r} : {tool!r}")
    return server, tool, arguments


def _mcp_error_text(error: Any) -> str:
    message = error.get("message", error) if isinstance(error, dict) else error
    return f"Erreur MCP : {message}"[:MCP_ERROR_CHARS]


def _format_mcp_result(result: Any) -> str:
    if not isinstance(result, dict):
        raise ToolError("Résultat MCP invalide.")
    content = result.get("content")
    if not isinstance(content, list):
        if result.get("isError"):
            raise ToolError("Erreur MCP : erreur signalée par l'outil."[:MCP_ERROR_CHARS])
        raise ToolError("Résultat MCP sans liste « content ».")
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            parts.append("[contenu inconnu ignoré]")
        elif item.get("type") == "text":
            text = item.get("text")
            parts.append(text if isinstance(text, str) else "")
        else:
            parts.append(f"[contenu {item.get('type', 'inconnu')} ignoré]")
    joined = "\n".join(parts)
    if result.get("isError"):
        raise ToolError(f"Erreur MCP : {joined}"[:MCP_ERROR_CHARS])
    return joined


def mcp_call(command: list[str], tool: str, arguments: dict, cwd: Path, timeout: float) -> str:
    """Lance un serveur MCP stdio pour un seul appel (protocole 2026-07-28 puis repli 2025-11-25)."""
    if timeout <= 0:
        raise ToolError("Délai MCP invalide.")
    env = {key: os.environ[key] for key in MCP_ENV_KEYS if key in os.environ}
    try:
        proc = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            start_new_session=True,
            env=env,
        )
    except (OSError, ValueError) as exc:
        raise ToolError(f"Lancement MCP impossible : {exc}") from exc

    overall_deadline = time.monotonic() + timeout
    buffer = bytearray()
    total_bytes = 0

    def send(message: dict[str, Any]) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            assert proc.stdin is not None
            proc.stdin.write(data)
            proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as exc:
            raise ToolError(f"Erreur d'écriture vers le serveur MCP : {exc}") from exc

    def recv_response(req_id: int, req_deadline: float) -> dict[str, Any] | None:
        nonlocal total_bytes
        assert proc.stdout is not None
        stdout_fd = proc.stdout.fileno()
        while True:
            newline = buffer.find(b"\n")
            if newline != -1:
                raw_line = bytes(buffer[:newline])
                del buffer[: newline + 1]
                try:
                    msg = json.loads(raw_line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(msg, dict) or "method" in msg:
                    continue
                msg_id = msg.get("id")
                if type(msg_id) is int and msg_id == req_id:
                    return msg
                continue
            now = time.monotonic()
            remaining = min(req_deadline, overall_deadline) - now
            if remaining <= 0:
                if now >= overall_deadline:
                    raise ToolError(f"Délai MCP de {timeout} s dépassé.")
                return None
            ready, _, _ = select.select([stdout_fd], [], [], remaining)
            if not ready:
                if time.monotonic() >= overall_deadline:
                    raise ToolError(f"Délai MCP de {timeout} s dépassé.")
                return None
            try:
                chunk = os.read(stdout_fd, 65536)
            except OSError as exc:
                raise ToolError(f"Erreur de lecture MCP : {exc}") from exc
            if not chunk:
                raise ToolError("Le serveur MCP a fermé stdout avant de répondre.")
            total_bytes += len(chunk)
            if total_bytes > MCP_MAX_BYTES:
                raise ToolError("Réponse MCP dépassant 4 Mo.")
            buffer.extend(chunk)

    try:
        meta = {
            "io.modelcontextprotocol/protocolVersion": MCP_MODERN_VERSION,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": MCP_CLIENT_INFO,
        }
        send({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": meta}})
        discover_deadline = min(overall_deadline, time.monotonic() + min(3.0, timeout / 3))
        discover = recv_response(1, discover_deadline)
        use_modern = False
        if discover is not None and "result" in discover and "error" not in discover:
            result = discover["result"]
            supported = result.get("supportedVersions") if isinstance(result, dict) else None
            use_modern = isinstance(supported, list) and MCP_MODERN_VERSION in supported

        if use_modern:
            call_id = 2
            call_params: dict[str, Any] = {"name": tool, "arguments": arguments, "_meta": meta}
        else:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": MCP_LEGACY_VERSION,
                        "capabilities": {},
                        "clientInfo": MCP_CLIENT_INFO,
                    },
                }
            )
            init = recv_response(2, overall_deadline)
            if init is None:
                raise ToolError(f"Délai MCP de {timeout} s dépassé.")
            if "error" in init:
                raise ToolError(_mcp_error_text(init["error"]))
            if not isinstance(init.get("result"), dict):
                raise ToolError("Réponse initialize MCP invalide.")
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            call_id = 3
            call_params = {"name": tool, "arguments": arguments}

        send({"jsonrpc": "2.0", "id": call_id, "method": "tools/call", "params": call_params})
        response = recv_response(call_id, overall_deadline)
        if response is None:
            raise ToolError(f"Délai MCP de {timeout} s dépassé.")
        if "error" in response:
            raise ToolError(_mcp_error_text(response["error"]))
        return _format_mcp_result(response.get("result"))
    finally:
        with suppress(OSError, ValueError):
            if proc.stdin:
                proc.stdin.close()
        with suppress(OSError, ValueError):
            if proc.stdout:
                proc.stdout.close()
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _spec(
    name: str,
    description: str,
    required: list[str],
    *properties: str,
    enums: dict[str, list[str]] | None = None,
) -> dict:
    types = {"id": "integer", "arguments": "object"}
    props = {p: {"type": types.get(p, "string")} for p in properties}
    for key, values in (enums or {}).items():
        props[key]["enum"] = values
    parameters = {"type": "object", "required": required, "properties": props}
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
    "McpCall": _spec(
        "McpCall",
        "Appelle un outil autorisé sur un serveur MCP configuré.",
        ["server", "tool"],
        "server",
        "tool",
        "arguments",
    ),
}
STATE_SPECS = {
    "TaskState": _spec(
        "TaskState",
        "Gère la liste de tâches locales (list, add avec title, update avec id et status).",
        ["action"],
        "action",
        "title",
        "id",
        "status",
        enums={"action": ["list", "add", "update"], "status": list(TASK_STATUSES)},
    ),
    "MemoryRead": _spec("MemoryRead", "Lit les notes locales enregistrées.", []),
    "MemoryAppend": _spec("MemoryAppend", "Ajoute une courte note locale sans secret.", ["text"], "text"),
    "GitInspect": _spec(
        "GitInspect",
        "Inspecte le dépôt git en lecture seule (status, diff ou log).",
        ["op"],
        "op",
        enums={"op": list(GIT_OPS)},
    ),
}
