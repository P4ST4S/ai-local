"""Vérification des sorties structurées (/api/chat) : tools et JSON schema.

Cible figée : http://127.0.0.1:11434, modèle huihui_ai/qwen3.5-abliterated:9b-q4_K.
Utilise exclusivement la bibliothèque standard Python 3.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
from pathlib import Path
import sys
from typing import Any
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:11434"
MODEL = "huihui_ai/qwen3.5-abliterated:9b-q4_K"
NUM_CTX = 4096
NUM_PREDICT = 2048
TEMPERATURE = 0.7
BASE_SEED = 100
REQUEST_TIMEOUT_S = 300

MODES = ("tools", "format")
THINK_OPTIONS = (True, False)
STREAM_OPTIONS = (True, False)
LEAK_TAGS = ("<think>", "</think>", "<tool_call>", "</tool_call>")

BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "objective": {"type": "string"},
        "constraints": {
            "type": "array",
            "items": {"type": "string"},
        },
        "priority": {
            "type": "string",
            "enum": ["low", "medium", "high"],
        },
    },
    "required": ["objective", "constraints", "priority"],
    "additionalProperties": False,
}

SUBMIT_BRIEF_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "submit_brief",
        "description": "Soumet un brief agentique structuré compilé à partir de la demande utilisateur.",
        "parameters": BRIEF_SCHEMA,
    },
}

TOOLS_PROMPT = (
    "Compile la demande suivante en un brief structuré et appelle obligatoirement "
    "l'outil submit_brief (priorité attendue : high).\n\n"
    "Demande : Créer un script Python 3 utilisant uniquement la bibliothèque standard "
    "pour valider des fiches JSON locales sans accès réseau ni modification système."
)

FORMAT_PROMPT = (
    "Compile la demande suivante en un brief structuré (priorité attendue : high). "
    "Réponds uniquement avec l'objet JSON conforme au schéma fourni, sans texte ni bloc Markdown.\n\n"
    "Demande : Créer un script Python 3 utilisant uniquement la bibliothèque standard "
    "pour valider des fiches JSON locales sans accès réseau ni modification système."
)


def validate_schema(value: Any, schema: dict[str, Any], path: str = "racine") -> list[str]:
    """Valide strictement une valeur JSON contre un sous-ensemble minimal de JSON Schema."""
    errors: list[str] = []
    expected_type = schema.get("type")

    if expected_type == "object":
        if not isinstance(value, dict):
            return [f"{path} doit être un objet (reçu {type(value).__name__})"]
        properties = schema.get("properties", {})
        for key in schema.get("required", ()):
            if key not in value:
                errors.append(f"{path}.{key} manquant")
        if schema.get("additionalProperties") is False:
            extras = sorted(k for k in value.keys() if k not in properties)
            if extras:
                errors.append(f"{path} contient des clés interdites : {', '.join(extras)}")
        for key, sub_schema in properties.items():
            if key in value:
                errors.extend(validate_schema(value[key], sub_schema, f"{path}.{key}"))
    elif expected_type == "array":
        if not isinstance(value, list):
            return [f"{path} doit être un tableau (reçu {type(value).__name__})"]
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                errors.extend(validate_schema(item, item_schema, f"{path}[{idx}]"))
    elif expected_type == "string":
        if not isinstance(value, str):
            return [f"{path} doit être une chaîne (reçu {type(value).__name__})"]

    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(repr(item) for item in schema["enum"])
        errors.append(f"{path} vaut {value!r} (attendu parmi {allowed})")

    return errors


def find_leak_tags(text: str) -> list[str]:
    """Retourne les balises internes de raisonnement ou d'outil détectées dans content."""
    return [tag for tag in LEAK_TAGS if tag in text]


def accumulate_stream_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Agrège une suite de chunks NDJSON (ou une réponse unique) en un message complet."""
    content_parts: list[str] = []
    thinking_parts: list[str] = []
    tool_calls: list[Any] = []
    done_reason: str | None = None

    for chunk in chunks:
        msg = chunk.get("message")
        if isinstance(msg, dict):
            content = msg.get("content")
            if isinstance(content, str) and content:
                content_parts.append(content)
            thinking = msg.get("thinking")
            if isinstance(thinking, str) and thinking:
                thinking_parts.append(thinking)
            chunk_tools = msg.get("tool_calls")
            if isinstance(chunk_tools, list) and chunk_tools:
                tool_calls.extend(chunk_tools)
        if chunk.get("done") is True:
            done_reason = chunk.get("done_reason")

    return {
        "content": "".join(content_parts),
        "thinking": "".join(thinking_parts),
        "tool_calls": tool_calls,
        "done_reason": done_reason,
    }


def evaluate_result(mode: str, think: bool, result: dict[str, Any]) -> list[str]:
    """Vérifie toutes les assertions attendues pour un essai donné."""
    errors: list[str] = []
    content = result.get("content")
    thinking = result.get("thinking")
    tool_calls = result.get("tool_calls")

    content_str = content if isinstance(content, str) else ""
    thinking_str = thinking if isinstance(thinking, str) else ""

    leaks = find_leak_tags(content_str)
    if leaks:
        errors.append(f"balise parasite dans content : {', '.join(leaks)}")

    has_thinking = bool(thinking_str.strip())
    if think and not has_thinking:
        errors.append("thinking absent alors que think=true")
    elif not think and has_thinking:
        errors.append("thinking présent alors que think=false")

    if mode == "tools":
        if not isinstance(tool_calls, list) or len(tool_calls) == 0:
            errors.append("tool_calls absent")
        elif len(tool_calls) != 1:
            errors.append(f"attendu 1 tool_call, reçu {len(tool_calls)}")
        else:
            call = tool_calls[0]
            fn = call.get("function") if isinstance(call, dict) else None
            if not isinstance(fn, dict):
                errors.append("tool_call.function invalide")
            else:
                name = fn.get("name")
                if name != "submit_brief":
                    errors.append(f"nom d'outil invalide : {name!r}")
                args = fn.get("arguments")
                errors.extend(validate_schema(args, BRIEF_SCHEMA, path="arguments"))
    elif mode == "format":
        try:
            parsed = json.loads(content_str)
        except json.JSONDecodeError as exc:
            errors.append(f"content n'est pas du JSON pur : {exc.msg}")
        else:
            errors.extend(validate_schema(parsed, BRIEF_SCHEMA, path="content"))
    else:
        raise ValueError(f"Mode inconnu : {mode!r}")

    return errors


def _call_chat(mode: str, think: bool, stream: bool, seed: int) -> dict[str, Any]:
    prompt = TOOLS_PROMPT if mode == "tools" else FORMAT_PROMPT
    payload: dict[str, Any] = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": stream,
        "think": think,
        "keep_alive": "5m",
        "options": {
            "num_ctx": NUM_CTX,
            "num_predict": NUM_PREDICT,
            "temperature": TEMPERATURE,
            "seed": seed,
        },
    }
    if mode == "tools":
        payload["tools"] = [SUBMIT_BRIEF_TOOL]
    else:
        payload["format"] = BRIEF_SCHEMA

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            if stream:
                chunks: list[dict[str, Any]] = []
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    chunk = json.loads(line)
                    if chunk.get("error"):
                        raise RuntimeError(f"Erreur Ollama : {chunk['error']}")
                    chunks.append(chunk)
                return accumulate_stream_chunks(chunks)

            body = resp.read().decode("utf-8", errors="replace")
            response = json.loads(body)
            if response.get("error"):
                raise RuntimeError(f"Erreur Ollama : {response['error']}")
            return accumulate_stream_chunks([response])
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}: {detail}") from exc


def unload_model() -> None:
    """Décharge le modèle de la mémoire Ollama (messages vide et keep_alive 0)."""
    payload = {
        "model": MODEL,
        "messages": [],
        "stream": False,
        "keep_alive": 0,
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        resp.read()


def _escape_md(text: str) -> str:
    return text.replace("\n", " ").replace("|", "\\|")


def render_markdown(rows: list[dict[str, Any]], runs: int, timestamp_utc: str) -> str:
    """Génère le tableau Markdown des résultats de check_tools."""
    lines = [
        "# Vérification des appels structurés Ollama",
        "",
        f"- Date (UTC) : `{timestamp_utc}`",
        f"- Endpoint : `{BASE_URL}`",
        f"- Modèle : `{MODEL}`",
        f"- Paramètres : `runs={runs}`, `num_ctx={NUM_CTX}`, `num_predict={NUM_PREDICT}`, "
        f"`temperature={TEMPERATURE}`, seeds `[{BASE_SEED}..{BASE_SEED + runs - 1}]`",
        "",
        "| Mode | think | stream | Succès | Première raison d'échec |",
        "| --- | --- | --- | ---: | --- |",
    ]
    for row in rows:
        reason = _escape_md(row["first_failure"]) if row["first_failure"] else "—"
        lines.append(
            f"| {row['mode']} | {str(row['think']).lower()} | {str(row['stream']).lower()} | "
            f"{row['passed']}/{row['total']} | {reason} |"
        )
    lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Vérifie tools et format JSON sur /api/chat avec think et stream."
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=3,
        help="Nombre d'essais par cas (défaut : 3).",
    )
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs doit être >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    bench_dir = Path(__file__).resolve().parent
    rows: list[dict[str, Any]] = []

    try:
        for mode in MODES:
            for think in THINK_OPTIONS:
                for stream in STREAM_OPTIONS:
                    passed = 0
                    first_failure = ""
                    print(
                        f"[check_tools] mode={mode} think={think} stream={stream}",
                        flush=True,
                    )
                    for idx in range(args.runs):
                        seed = BASE_SEED + idx
                        try:
                            result = _call_chat(mode=mode, think=think, stream=stream, seed=seed)
                            errors = evaluate_result(mode=mode, think=think, result=result)
                        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, http.client.HTTPException, RuntimeError) as exc:
                            errors = [str(exc)]

                        if not errors:
                            passed += 1
                        elif not first_failure:
                            first_failure = f"essai {idx + 1} (seed={seed}) : {errors[0]}"

                    rows.append(
                        {
                            "mode": mode,
                            "think": think,
                            "stream": stream,
                            "passed": passed,
                            "total": args.runs,
                            "first_failure": first_failure,
                        }
                    )
    finally:
        try:
            unload_model()
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, RuntimeError) as exc:
            print(f"[check_tools] Déchargement final impossible : {exc}", file=sys.stderr, flush=True)

    timestamp_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    markdown = render_markdown(rows=rows, runs=args.runs, timestamp_utc=timestamp_utc)
    (bench_dir / "check_tools.md").write_text(markdown, encoding="utf-8")
    print("\n" + markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
