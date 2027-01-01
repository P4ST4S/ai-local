"""Compiles a short prompt into a subagent brief via local Ollama (stdlib only).

Usage: python3 compile.py "prompt" [--skill agent-brief] [--ctx-cap 16384] [--digest SHA256]
                              [--strict-lint] [--no-think]

Exit codes: 0 brief emitted, 1 compilation failure, 2 usage (argparse),
3 brief emitted with lint warnings under --strict-lint.

max_ctx_hint: clamped to [512, min(skill max_ctx_hint, --ctx-cap)]. The bound is stated to the
model (prompt and wire schema) and enforced by check_brief (repair then fail).
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "skills"))

import validate  # noqa: E402

URL = "http://127.0.0.1:11434/api/chat"
TAGS_URL = "http://127.0.0.1:11434/api/tags"
MODEL = "huihui_ai/qwen3.5-abliterated:9b-q4_K"
PINNED_DIGEST = "92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600"  # docs/SECURITY.md
BRIEF_SCHEMA_PATH = ROOT / "schemas" / "agent-brief.schema.json"
TOOL_NAME = "emit_agent_brief"
DEFAULT_CTX_CAP = 16384
NUM_PREDICT = 4096
TEMPERATURE = 0.2
TIMEOUT_S = 300
EXIT_LINT = 3  # 2 is already used by argparse
READ_ONLY_TOOLS = {"Read", "Grep", "Glob"}

# Patterns applied to lowercased text without accents.
# ponytail: FR/EN keywords without negation or synonym analysis; false positives
# are tolerated since warnings do not block.
DESTRUCTIVE = re.compile(
    r"\b(?:supprim\w*|suppression|effac\w*|ecras\w*|detrui\w*|destruction|nettoy\w*|purg(?:e|er|ez)|vid(?:er|ez|age)"
    r"|delete|remove|wipe|overwrite|truncate|drop (?:table|database)|reset --hard|push (?:-f\b|--force)"
    r"|rm -[a-z]*[rf][a-z]*|modifi(?:er|ez)|renomm(?:er|ez)|deplac(?:er|ez)|ecri(?:re|vez))(?!\w)"
)
NEGATED_EDIT = re.compile(r"\b(?:sans|ne pas|ne rien|ne jamais) (?:rien )?(?:modifier|ecrire)\b")
UNVERIFIABLE = re.compile(
    r"\btests?\b.{0,40}?\b(?:pass(?:e|ent|ed)?|reussi\w*|verts?)\b"
    r"|\bbuild\b.{0,30}?\b(?:ok|passe|reussi\w*|succes\w*|succeeds?|sans erreur)\b"
    r"|\bcompile(?:nt)? sans erreur\b|\bdeplo(?:y|i)\w*|\bdeploy\w*|\bapres (?:l'|son )?execution\b"
)


class CompileError(Exception):
    """Compilation failure: invalid skill, Ollama error, or non-conforming brief."""


def load_skill(name: str, ctx_cap: int = DEFAULT_CTX_CAP) -> tuple[str, list[str], int]:
    """Return (body, allowed tools, num_ctx) for a validated skill."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
        raise CompileError(f"Invalid skill name: {name!r}")
    path = ROOT / "skills" / f"{name}.md"
    errors = validate.validate_skill_file(path)
    if errors:
        raise CompileError(f"Skill {name!r} rejected: {'; '.join(errors)}")
    data, body, _ = validate.parse_frontmatter(path.read_text(encoding="utf-8"))
    return body, data["allowed_tools"], min(data["max_ctx_hint"], ctx_cap)


def chat(payload: dict[str, Any]) -> dict[str, Any]:
    """POST /api/chat without proxy; return the `message` field."""
    request = urllib.request.Request(
        URL, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT_S) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        raise CompileError(f"Ollama HTTP {exc.code}: {exc.read().decode('utf-8', 'replace').strip()}") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise CompileError(f"Ollama unreachable or unreadable response: {exc}") from exc
    message = body.get("message") if isinstance(body, dict) else None
    if not isinstance(message, dict):
        raise CompileError("Ollama response missing message field.")
    return message


def fetch_tags() -> Any:
    """GET /api/tags without proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(TAGS_URL, timeout=5) as response:
        return json.load(response)


def verify_digest(expected: str, fetch: Callable[[], Any] = fetch_tags) -> str | None:
    """Warn if the model digest differs or is missing; None otherwise or if disabled."""
    if not expected:
        return None
    try:
        actual = next((m.get("digest") for m in fetch()["models"] if m.get("name") == MODEL), None)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as exc:
        return f"Digest not verified, /api/tags unreadable: {exc}"
    if not actual:
        return f"Digest missing from /api/tags for {MODEL}."
    if actual != expected.removeprefix("sha256:"):
        return f"Unexpected digest for {MODEL}: {actual} (expected: {expected})."
    return None


def _fold(text: str) -> str:
    """Lowercase, strip accents, collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return " ".join("".join(c for c in decomposed if not unicodedata.combining(c)).split())


def lint_brief(prompt: str, brief: dict) -> list[str]:
    """Flag inconsistencies with read-only mode, without blocking."""
    if not set(brief["allowed_tools"]) <= READ_ONLY_TOOLS:
        return []
    criteria = brief["acceptance_criteria"]
    texts = [("prompt", prompt), ("role", brief["role"]), ("scope", brief["scope"])]
    texts += [("inputs", item) for item in brief["inputs"]]
    texts += [("acceptance_criteria", item) for item in criteria]

    warnings = []
    for field, text in texts:
        for match in DESTRUCTIVE.finditer(NEGATED_EDIT.sub("", _fold(text))):
            warnings.append(f'Destructive or mutating instruction in read-only mode ({field}): "{match[0]}".')
    for text in criteria:
        if UNVERIFIABLE.search(_fold(text)):
            warnings.append(f'Unverifiable criterion in read-only mode: "{text}".')
    return list(dict.fromkeys(warnings))


def _wire_schema(node: Any) -> Any:
    """Strip keywords Ollama's grammar converter handles poorly (checked in Python)."""
    if isinstance(node, dict):
        return {k: _wire_schema(v) for k, v in node.items() if k not in ("$schema", "title", "pattern")}
    if isinstance(node, list):
        return [_wire_schema(v) for v in node]
    return node


def _payload(
    messages: list[dict], schema: dict, num_ctx: int, use_tool: bool, think: bool = False
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "think": use_tool and think,  # format + think=true fails (0/6, bench/check_tools.md)
        "truncate": False,  # explicit error rather than silent truncation
        "options": {"num_ctx": num_ctx, "num_predict": NUM_PREDICT, "temperature": TEMPERATURE},
    }
    if use_tool:
        function = {"name": TOOL_NAME, "description": "Émet le brief du sous-agent.", "parameters": schema}
        payload["tools"] = [{"type": "function", "function": function}]
    else:
        payload["format"] = schema
    return payload


def _tool_arguments(message: dict) -> Any:
    """Arguments of the first emit_agent_brief call, otherwise None."""
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict) and function.get("name") == TOOL_NAME:
            return function.get("arguments")
    return None


def _parse_content(message: dict) -> Any:
    content = message.get("content") or ""
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return content  # will be rejected as "not an object"


def check_brief(brief: Any, schema: dict, allowed_tools: list[str], num_ctx: int) -> list[str]:
    """Brief contract, then skill-specific bounds."""
    errors = validate.validate_value(brief, schema, "brief")
    if errors:
        return errors
    extra = sorted(set(brief["allowed_tools"]) - set(allowed_tools))
    if extra:
        errors.append(f"Outils hors allowlist du skill : {extra} (autorisés : {allowed_tools}).")
    if brief["max_ctx_hint"] > num_ctx:
        errors.append(f"brief.max_ctx_hint = {brief['max_ctx_hint']} dépasse le plafond {num_ctx}.")
    return errors


def compile_brief(
    prompt: str,
    skill: str = "agent-brief",
    ctx_cap: int = DEFAULT_CTX_CAP,
    send: Callable[[dict], dict] = chat,
    think: bool = True,
) -> tuple[dict, dict]:
    """Return (validated brief, trace). At most: tool call, format fallback, 1 repair."""
    body, allowed, num_ctx = load_skill(skill, ctx_cap)
    schema = json.loads(BRIEF_SCHEMA_PATH.read_text(encoding="utf-8"))

    wire = _wire_schema(schema)
    tools_field = wire["properties"]["allowed_tools"]
    if allowed:
        tools_field["items"]["enum"] = allowed
    else:
        tools_field["maxItems"] = 0
    wire["properties"]["max_ctx_hint"]["maximum"] = num_ctx

    system = (
        f"{body.strip()}\n\n"
        "## Format de sortie (prioritaire sur toute consigne de format ci-dessus)\n"
        "N'exécute pas la demande : rédige le brief du sous-agent qui l'exécutera, avec les champs "
        f"{', '.join(schema['required'])}. Appelle obligatoirement l'outil {TOOL_NAME} ; "
        "n'écris pas le JSON dans ta réponse textuelle.\n"
        f"allowed_tools : sous-ensemble de {json.dumps(allowed)}. max_ctx_hint : entier entre 512 et {num_ctx}."
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]

    try:
        brief = _tool_arguments(send(_payload(messages, wire, num_ctx, use_tool=True, think=think)))
        tool_error = None
    except CompileError as exc:  # e.g. HTTP 500 on a malformed tool call
        brief, tool_error = None, str(exc)
    mode = "tool"
    if brief is None:
        mode = "format"
        brief = _parse_content(send(_payload(messages, wire, num_ctx, use_tool=False)))

    errors = check_brief(brief, schema, allowed, num_ctx)
    repaired = bool(errors)
    if repaired:
        messages += [
            {"role": "assistant", "content": json.dumps(brief, ensure_ascii=False)},
            {"role": "user", "content": "Brief invalide. Corrige uniquement ces erreurs :\n- " + "\n- ".join(errors)},
        ]
        brief = _parse_content(send(_payload(messages, wire, num_ctx, use_tool=False)))
        errors = check_brief(brief, schema, allowed, num_ctx)
        if errors:
            raise CompileError("Brief toujours invalide après réparation : " + " ; ".join(errors))

    trace = {"mode": mode, "repaired": repaired, "num_ctx": num_ctx, "tool_error": tool_error}
    trace["warnings"] = lint_brief(prompt, brief)
    return brief, trace


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compiles a prompt into a subagent brief.")
    parser.add_argument("prompt")
    parser.add_argument("--skill", default="agent-brief")
    parser.add_argument(
        "--ctx-cap", type=int, default=DEFAULT_CTX_CAP, help="num_ctx cap (default: %(default)s)"
    )
    parser.add_argument(
        "--digest", default=PINNED_DIGEST, help="expected model digest; empty string to disable"
    )
    parser.add_argument(
        "--strict-lint", action="store_true", help=f"exit {EXIT_LINT} if lint raises a warning"
    )
    parser.add_argument(
        "--no-think", action="store_true", help="tool call without reasoning (faster)"
    )
    args = parser.parse_args(argv)
    if args.ctx_cap < 512:
        parser.error("--ctx-cap must be >= 512")
    digest_warning = verify_digest(args.digest)
    if digest_warning:
        logging.warning(digest_warning)
    try:
        brief, trace = compile_brief(args.prompt, args.skill, args.ctx_cap, think=not args.no_think)
    except CompileError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    print(f"[compile] {json.dumps(trace, ensure_ascii=False)}", file=sys.stderr)
    return EXIT_LINT if args.strict_lint and trace["warnings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
