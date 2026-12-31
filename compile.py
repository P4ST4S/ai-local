"""Compile une demande courte en brief de sous-agent via Ollama local (stdlib uniquement).

Usage : python3 compile.py "demande" [--skill agent-brief] [--ctx-cap 16384]
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "skills"))

import validate  # noqa: E402

URL = "http://127.0.0.1:11434/api/chat"
MODEL = "huihui_ai/qwen3.5-abliterated:9b-q4_K"
BRIEF_SCHEMA_PATH = ROOT / "schemas" / "agent-brief.schema.json"
TOOL_NAME = "emit_agent_brief"
DEFAULT_CTX_CAP = 16384
NUM_PREDICT = 4096
TEMPERATURE = 0.2
TIMEOUT_S = 300


class CompileError(Exception):
    """Échec de compilation : skill invalide, erreur Ollama ou brief non conforme."""


def load_skill(name: str, ctx_cap: int = DEFAULT_CTX_CAP) -> tuple[str, list[str], int]:
    """Retourne (corps, outils autorisés, num_ctx) d'un skill validé."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name):
        raise CompileError(f"Nom de skill invalide : {name!r}")
    path = ROOT / "skills" / f"{name}.md"
    errors = validate.validate_skill_file(path)
    if errors:
        raise CompileError(f"Skill {name!r} rejeté : {' ; '.join(errors)}")
    data, body, _ = validate.parse_frontmatter(path.read_text(encoding="utf-8"))
    return body, data["allowed_tools"], min(data["max_ctx_hint"], ctx_cap)


def chat(payload: dict[str, Any]) -> dict[str, Any]:
    """POST /api/chat sans proxy ; retourne le champ `message`."""
    request = urllib.request.Request(
        URL, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT_S) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        raise CompileError(f"Ollama HTTP {exc.code} : {exc.read().decode('utf-8', 'replace').strip()}") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise CompileError(f"Ollama injoignable ou réponse illisible : {exc}") from exc
    message = body.get("message") if isinstance(body, dict) else None
    if not isinstance(message, dict):
        raise CompileError("Réponse Ollama sans champ message.")
    return message


def _wire_schema(node: Any) -> Any:
    """Retire ce que le convertisseur en grammaire d'Ollama gère mal (vérifié côté Python)."""
    if isinstance(node, dict):
        return {k: _wire_schema(v) for k, v in node.items() if k not in ("$schema", "title", "pattern")}
    if isinstance(node, list):
        return [_wire_schema(v) for v in node]
    return node


def _payload(messages: list[dict], schema: dict, num_ctx: int, use_tool: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "think": use_tool,  # format + think=true échoue (0/6, bench/check_tools.md)
        "truncate": False,  # erreur explicite plutôt que troncature silencieuse
        "options": {"num_ctx": num_ctx, "num_predict": NUM_PREDICT, "temperature": TEMPERATURE},
    }
    if use_tool:
        function = {"name": TOOL_NAME, "description": "Émet le brief du sous-agent.", "parameters": schema}
        payload["tools"] = [{"type": "function", "function": function}]
    else:
        payload["format"] = schema
    return payload


def _tool_arguments(message: dict) -> Any:
    """Arguments du premier appel à emit_agent_brief, sinon None."""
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
        return content  # sera rejeté comme « pas un objet »


def check_brief(brief: Any, schema: dict, allowed_tools: list[str], num_ctx: int) -> list[str]:
    """Contrat du brief, puis bornes propres au skill."""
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
) -> tuple[dict, dict]:
    """Retourne (brief validé, trace). Au plus : tool call, fallback format, 1 réparation."""
    body, allowed, num_ctx = load_skill(skill, ctx_cap)
    schema = json.loads(BRIEF_SCHEMA_PATH.read_text(encoding="utf-8"))

    wire = _wire_schema(schema)
    tools_field = wire["properties"]["allowed_tools"]
    if allowed:
        tools_field["items"]["enum"] = allowed
    else:
        tools_field["maxItems"] = 0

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
        brief = _tool_arguments(send(_payload(messages, wire, num_ctx, use_tool=True)))
        tool_error = None
    except CompileError as exc:  # ex. HTTP 500 sur un tool call mal formé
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

    return brief, {"mode": mode, "repaired": repaired, "num_ctx": num_ctx, "tool_error": tool_error}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile une demande en brief de sous-agent.")
    parser.add_argument("prompt")
    parser.add_argument("--skill", default="agent-brief")
    parser.add_argument(
        "--ctx-cap", type=int, default=DEFAULT_CTX_CAP, help="plafond de num_ctx (défaut : %(default)s)"
    )
    args = parser.parse_args(argv)
    if args.ctx_cap < 512:
        parser.error("--ctx-cap doit être >= 512")
    try:
        brief, trace = compile_brief(args.prompt, args.skill, args.ctx_cap)
    except CompileError as exc:
        print(f"ÉCHEC : {exc}", file=sys.stderr)
        return 1
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    print(f"[compile] {json.dumps(trace, ensure_ascii=False)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
