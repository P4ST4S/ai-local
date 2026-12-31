"""Benchmark Ollama local (latence, débit, mémoire et swap) selon num_ctx.

Cible figée : http://127.0.0.1:11434, modèle huihui_ai/qwen3.5-abliterated:9b-q4_K.
Utilise exclusivement la bibliothèque standard Python 3.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

BASE_URL = "http://127.0.0.1:11434"
MODEL = "huihui_ai/qwen3.5-abliterated:9b-q4_K"
CTX_SIZES = (4096, 16384, 32768)
NUM_PREDICT = 256
WARMUP_NUM_PREDICT = 16
TEMPERATURE = 0
SEED = 42
TARGET_PROMPT_TOKENS = 1500
REQUEST_TIMEOUT_S = 300
RSS_POLL_INTERVAL_S = 0.2

# Prompt français de compilation de prompt (~1500 tokens selon le tokenizer cible).
# Un nonce unique est préfixé à chaque exécution mesurée pour neutraliser le cache KV.
BASE_PROMPT = """Rôle : tu es un compilateur de prompts pour un registre local de compétences (Skill Registry).
Ta tâche est de transformer une demande utilisateur brute en un brief agentique clair, actionnable et vérifiable, sans inventer de faits, de versions, d'identifiants ni de mesures.

Contexte système :
L'environnement fonctionne entièrement en local sur une machine macOS dotée de 16 GiB de mémoire unifiée, sans dépendance externe ni accès réseau obligatoire. Les outils locaux disponibles sont des scripts Python 3 utilisant uniquement la bibliothèque standard. Chaque brief produit doit guider un agent d'exécution autonome dans le périmètre strict du dossier assigné, en précisant l'objectif mesurable, les contraintes impératives, les compétences du registre à mobiliser, le découpage en étapes concrètes, les critères d'acceptation et les risques à surveiller.

Règles de compilation :
1. Préserver fidèlement l'intention initiale de l'utilisateur sans élargir le périmètre.
2. Transformer les formulations vagues (« rends ça propre », « améliore », « fais marcher ») en critères vérifiables et concrets.
3. Identifier explicitement les ambiguïtés bloquantes plutôt que de deviner une réponse.
4. Interdire toute action destructive non demandée, toute modification de configuration système et toute exposition de secret.
5. Sélectionner uniquement les compétences pertinentes parmi le catalogue ci-dessous et justifier brièvement chacune d'elles.
6. Respecter les budgets de mémoire et de contexte : éviter de charger des fichiers entiers inutiles, préférer des lectures ciblées et des vérifications légères.
7. Produire une sortie structurée en français correct, avec une ponctuation soignée, sans balise interne parasite ni commentaire méta superflu.

Catalogue du registre de compétences disponibles :
- `prompt-lint` : analyse la clarté d'une consigne brute, détecte les verbes ambigus, les contraintes implicites manquantes et les objectifs non testables. Entrées : texte brut, contexte projet optionnel. Sortie : liste d'alertes priorisées et suggestions de reformulation.
- `scope-guard` : vérifie les frontières de fichiers, les dossiers autorisés en écriture, les permissions interdites et les opérations à risque (suppression, réseau, écriture hors dépôt). Entrées : demande compilée, liste blanche de chemins. Sortie : verdict conforme ou blocage motivé.
- `skill-router` : associe une tâche à un sous-ensemble minimal de compétences compatibles en tenant compte des dépendances déclarées, des conflits connus et du coût en contexte. Entrées : objectif, mots-clés techniques, budget de contexte. Sortie : séquence ordonnée de compétences retenues.
- `schema-check` : valide un objet JSON produit par le modèle contre un schéma strict (types, champs requis, énumérations, interdiction des propriétés supplémentaires) sans bibliothèque tierce. Entrées : charge utile JSON, schéma déclaratif. Sortie : booléen de conformité et liste détaillée des écarts.
- `brief-builder` : assemble le brief agentique final contenant résumé, objectif, contraintes, compétences, plan d'exécution minimal, livrables attendus et critères de validation. Entrées : résultat de routage, alertes résolues, niveau de priorité. Sortie : document structuré prêt à transmettre à l'agent exécutant.
- `test-planner` : propose un plan de vérification minimale sans effet de bord (tests unitaires purs, vérifications de syntaxe, cas limites essentiels) adapté au périmètre réel du changement. Entrées : livrables déclarés, contraintes d'environnement. Sortie : liste concise de vérifications reproductibles.
- `risk-register` : recense les hypothèses fragiles, les régressions possibles, les cas d'échec réseau ou mémoire et les garde-fous de repli associés. Entrées : plan d'exécution, contraintes matérielles. Sortie : tableau synthétique risque, impact et parade.
- `doc-french` : harmonise la rédaction technique en français avec les accents corrects, un vocabulaire cohérent et des phrases concises sans anglicismes inutiles. Entrées : brouillon markdown ou commentaires de code. Sortie : texte révisé prêt à livrer.
- `diff-minimal` : encourage le plus petit changement suffisant en signalant toute abstraction spéculative, tout fichier superflu ou toute duplication évitable avant l'exécution. Entrées : liste de fichiers prévus, architecture cible. Sortie : recommandations de simplification.
- `error-budget` : définit le comportement attendu face aux erreurs récupérables (dépassement de délai, erreur HTTP, réponse vide, JSON tronqué) afin d'éviter un arrêt brutal non diagnostiqué. Entrées : points d'appel externes, mode de sortie. Sortie : matrice d'erreurs et actions de repli.
- `artifact-audit` : contrôle après production que chaque fichier promis existe au bon emplacement, respecte les formats exigés et ne contient ni jeton secret ni donnée fabriquée. Entrées : manifeste de livrables, règles de conformité. Sortie : rapport de contrôle synthétique.
- `handoff-note` : génère un résumé de passage de relais court pour un orchestrateur ou un humain pressé, listant ce qui a été décidé, ce qui reste ouvert et la prochaine commande à lancer. Entrées : brief validé, statut d'exécution. Sortie : note factuelle de cinq lignes maximum.

Format de sortie attendu :
Rédige directement le brief agentique compilé avec les sections suivantes :
1. Objectif (une à deux phrases précises et mesurables)
2. Contraintes impératives (liste à puces)
3. Compétences retenues (identifiant et justification brève)
4. Plan d'exécution (3 à 5 étapes ordonnées)
5. Critères d'acceptation et vérifications
6. Questions ouvertes ou hypothèses explicites

Demande utilisateur brute à compiler :
« Je veux un petit outil local en Python qui lit un dossier de fiches de compétences au format JSON, vérifie que chaque fiche est valide sans installer de paquet externe, puis compile une demande courte en un brief structuré prêt à donner à un agent local. Ajoute aussi des tests simples qui tournent hors ligne et une doc claire en français. »

Produis maintenant le brief agentique compilé, concis et directement exploitable.
"""

WARMUP_PROMPT = "Réponds uniquement par OK."

SWAP_USED_RE = re.compile(
    r"used\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)",
    re.IGNORECASE,
)


def compute_median(values: list[float | int | None]) -> float | None:
    """Calcule la médiane des valeurs non nulles (None si la liste est vide)."""
    clean = sorted(v for v in values if v is not None)
    if not clean:
        return None
    n = len(clean)
    mid = n // 2
    if n % 2 == 1:
        return float(clean[mid])
    return (clean[mid - 1] + clean[mid]) / 2.0


def compute_rate_tok_s(count: int | None, duration_ns: int | None) -> float | None:
    """Calcule un débit en tokens/s à partir d'un compteur et d'une durée en ns."""
    if count is None or duration_ns is None or duration_ns <= 0:
        return None
    return count / (duration_ns / 1_000_000_000.0)


def has_non_empty_payload(chunk: dict[str, Any]) -> bool:
    """Vérifie si un chunk NDJSON contient content, thinking ou tool_calls non vides."""
    msg = chunk.get("message")
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    thinking = msg.get("thinking")
    tool_calls = msg.get("tool_calls")
    return (
        (isinstance(content, str) and len(content) > 0)
        or (isinstance(thinking, str) and len(thinking) > 0)
        or (isinstance(tool_calls, list) and len(tool_calls) > 0)
    )


def parse_swap_used_mb(output: str) -> float | None:
    """Extrait le swap utilisé en MiB depuis la sortie de `sysctl vm.swapusage`."""
    match = SWAP_USED_RE.search(output)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2).upper()
    if unit == "K":
        return value / 1024.0
    if unit == "G":
        return value * 1024.0
    if unit == "T":
        return value * 1024.0 * 1024.0
    return value


def is_ollama_command(command: str) -> bool:
    """Identifie une ligne de commande appartenant à un processus Ollama."""
    stripped = command.strip()
    if not stripped:
        return False
    first_token = stripped.split()[0]
    exe = os.path.basename(first_token).lower()
    if exe == "ollama":
        return True
    return stripped.lower().startswith("/applications/ollama.app/")


def sum_ollama_rss_kib(ps_output: str) -> int:
    """Additionne le RSS (en KiB) des processus Ollama depuis `ps -Ao rss=,command=`."""
    total = 0
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        rss_str, cmd = parts
        if not is_ollama_command(cmd):
            continue
        try:
            total += int(rss_str)
        except ValueError:
            continue
    return total


def extract_run_metrics(
    final_chunk: dict[str, Any],
    ttft_s: float | None,
    total_s: float,
    peak_rss_kib: int | None,
    ps_info: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble les métriques normalisées d'une exécution mesurée."""
    load_ns = final_chunk.get("load_duration")
    prompt_count = final_chunk.get("prompt_eval_count")
    prompt_cached = final_chunk.get("prompt_eval_cached_count")
    prompt_ns = final_chunk.get("prompt_eval_duration")
    eval_count = final_chunk.get("eval_count")
    eval_ns = final_chunk.get("eval_duration")
    ps_data = ps_info or {}

    return {
        "done_reason": final_chunk.get("done_reason"),
        "load_duration_ns": load_ns,
        "load_duration_s": (load_ns / 1_000_000_000.0) if isinstance(load_ns, (int, float)) else None,
        "prompt_eval_count": prompt_count,
        "prompt_eval_cached_count": prompt_cached,
        "prompt_eval_duration_ns": prompt_ns,
        "prompt_tok_s": compute_rate_tok_s(prompt_count, prompt_ns),
        "eval_count": eval_count,
        "eval_duration_ns": eval_ns,
        "gen_tok_s": compute_rate_tok_s(eval_count, eval_ns),
        "ttft_s": ttft_s,
        "total_s": total_s,
        "peak_rss_kib": peak_rss_kib,
        "peak_rss_mib": (peak_rss_kib / 1024.0) if peak_rss_kib is not None else None,
        "ps_size_bytes": ps_data.get("size"),
        "ps_size_vram_bytes": ps_data.get("size_vram"),
        "ps_context_length": ps_data.get("context_length"),
    }


def _sample_ollama_rss_kib() -> int | None:
    try:
        proc = subprocess.run(
            ["ps", "-Ao", "rss=,command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return sum_ollama_rss_kib(proc.stdout)


def get_swap_used_mb() -> float | None:
    """Lit le swap utilisé sur macOS via `sysctl vm.swapusage`."""
    try:
        proc = subprocess.run(
            ["sysctl", "vm.swapusage"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return parse_swap_used_mb(proc.stdout)


class RssSampler:
    """Échantillonne le RSS cumulé des processus Ollama dans un thread dédié."""

    def __init__(self, interval_s: float = RSS_POLL_INTERVAL_S) -> None:
        self._interval_s = interval_s
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.peak_rss_kib: int | None = None

    def _record_once(self) -> None:
        rss = _sample_ollama_rss_kib()
        if rss is not None and (self.peak_rss_kib is None or rss > self.peak_rss_kib):
            self.peak_rss_kib = rss

    def _run(self) -> None:
        self._record_once()
        while not self._stop_event.wait(self._interval_s):
            self._record_once()

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> int | None:
        self._stop_event.set()
        self._thread.join(timeout=2.0)
        return self.peak_rss_kib


def _post_json(path: str, payload: dict[str, Any], timeout_s: int = REQUEST_TIMEOUT_S) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}{path}",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body) if body.strip() else {}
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
    _post_json("/api/chat", payload, timeout_s=60)


def fetch_ps_info() -> dict[str, Any] | None:
    """Interroge GET /api/ps et retourne size, size_vram et context_length du modèle."""
    req = urllib.request.Request(f"{BASE_URL}/api/ps", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, http.client.HTTPException):
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return None
    for entry in models:
        if not isinstance(entry, dict):
            continue
        if entry.get("name") == MODEL or entry.get("model") == MODEL:
            return {
                "size": entry.get("size"),
                "size_vram": entry.get("size_vram"),
                "context_length": entry.get("context_length"),
            }
    return None


def run_streaming_chat(
    prompt: str,
    num_ctx: int,
    num_predict: int,
    think: bool,
    measure_rss: bool,
) -> tuple[dict[str, Any], float | None, float, int | None]:
    """Envoie POST /api/chat en NDJSON et mesure TTFT, durée totale et RSS pic."""
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "think": think,
        "keep_alive": "5m",
        "options": {
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "temperature": TEMPERATURE,
            "seed": SEED,
        },
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    sampler = RssSampler() if measure_rss else None
    ttft_s: float | None = None
    final_chunk: dict[str, Any] = {}
    start = time.perf_counter()

    if sampler is not None:
        sampler.start()
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                chunk = json.loads(line)
                if chunk.get("error"):
                    raise RuntimeError(f"Erreur Ollama : {chunk['error']}")
                if ttft_s is None and has_non_empty_payload(chunk):
                    ttft_s = time.perf_counter() - start
                if chunk.get("done") is True:
                    final_chunk = chunk
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}: {detail}") from exc
    finally:
        total_s = time.perf_counter() - start
        peak_rss_kib = sampler.stop() if sampler is not None else None

    if not final_chunk:
        raise RuntimeError("Flux NDJSON terminé sans chunk final done=true")

    return final_chunk, ttft_s, total_s, peak_rss_kib


def benchmark_context(num_ctx: int, runs: int, think: bool) -> dict[str, Any]:
    """Exécute déchargement, warmup et N exécutions mesurées pour un num_ctx donné."""
    entry: dict[str, Any] = {
        "num_ctx": num_ctx,
        "warmup": None,
        "runs": [],
        "errors": [],
        "medians": {},
        "ps_after_warmup": None,
        "ps_after_runs": None,
        "swap_before_mb": get_swap_used_mb(),
        "swap_after_mb": None,
    }

    try:
        unload_model()
        warmup_chunk, warmup_ttft, warmup_total, _ = run_streaming_chat(
            prompt=WARMUP_PROMPT,
            num_ctx=num_ctx,
            num_predict=WARMUP_NUM_PREDICT,
            think=think,
            measure_rss=False,
        )
        ps_warmup = fetch_ps_info()
        entry["ps_after_warmup"] = ps_warmup
        entry["warmup"] = extract_run_metrics(
            warmup_chunk, warmup_ttft, warmup_total, None, ps_warmup
        )
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, http.client.HTTPException, RuntimeError) as exc:
        entry["errors"].append(f"warmup: {exc}")
        entry["swap_after_mb"] = get_swap_used_mb()
        return entry

    for idx in range(1, runs + 1):
        nonce = f"{num_ctx}-{idx}-{uuid.uuid4().hex}"
        prompt = f"[NONCE:{nonce}]\n\n{BASE_PROMPT}"
        try:
            final_chunk, ttft_s, total_s, peak_rss_kib = run_streaming_chat(
                prompt=prompt,
                num_ctx=num_ctx,
                num_predict=NUM_PREDICT,
                think=think,
                measure_rss=True,
            )
            ps_info = fetch_ps_info()
            run_metrics = extract_run_metrics(
                final_chunk, ttft_s, total_s, peak_rss_kib, ps_info
            )
            run_metrics["run"] = idx
            run_metrics["nonce"] = nonce
            entry["runs"].append(run_metrics)
            if ps_info is not None:
                entry["ps_after_runs"] = ps_info
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, http.client.HTTPException, RuntimeError) as exc:
            entry["errors"].append(f"run {idx}: {exc}")

    entry["swap_after_mb"] = get_swap_used_mb()
    measured = entry["runs"]
    entry["medians"] = {
        "prompt_eval_count": compute_median([r["prompt_eval_count"] for r in measured]),
        "prompt_eval_cached_count": compute_median(
            [r["prompt_eval_cached_count"] for r in measured]
        ),
        "ttft_s": compute_median([r["ttft_s"] for r in measured]),
        "prompt_tok_s": compute_median([r["prompt_tok_s"] for r in measured]),
        "gen_tok_s": compute_median([r["gen_tok_s"] for r in measured]),
        "eval_count": compute_median([r["eval_count"] for r in measured]),
        "peak_rss_mib": compute_median([r["peak_rss_mib"] for r in measured]),
        "total_s": compute_median([r["total_s"] for r in measured]),
    }
    return entry


def _fmt_num(val: float | int | None, digits: int = 2) -> str:
    if val is None:
        return "n/d"
    if isinstance(val, int):
        return str(val)
    return f"{val:.{digits}f}"


def _fmt_mib_bytes(val: int | None) -> str:
    if val is None:
        return "n/d"
    return f"{val / (1024.0 * 1024.0):.1f}"


def _escape_md(text: str) -> str:
    return text.replace("\n", " ").replace("|", "\\|")


def render_markdown(report: dict[str, Any]) -> str:
    """Génère le rapport Markdown (tableau récapitulatif et notes méthodologiques)."""
    lines = [
        "# Benchmark Ollama local",
        "",
        f"- Date (UTC) : `{report['timestamp_utc']}`",
        f"- Endpoint : `{report['base_url']}`",
        f"- Modèle : `{report['model']}`",
        f"- Paramètres : `think={str(report['think']).lower()}`, `runs={report['runs']}`, "
        f"`num_predict={report['num_predict']}`, `temperature={report['temperature']}`, `seed={report['seed']}`",
        f"- Cible de taille de prompt : ~{TARGET_PROMPT_TOKENS} tokens (vérifiée via `prompt_eval_count`)",
        "",
        "| num_ctx | Statut | Load warmup (s) | Prompt (tok) | Cached (tok) | TTFT méd. (s) | "
        "Prompt (tok/s) | Gén. (tok/s) | RSS pic méd. (MiB) | /api/ps size / vram (MiB) | "
        "/api/ps ctx | Swap avant→après (MiB) |",
        "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |",
    ]

    for entry in report["results"]:
        runs = entry["runs"]
        errors = entry["errors"]
        if runs and not errors:
            status = f"OK ({len(runs)}/{report['runs']})"
        elif runs and errors:
            status = f"PARTIEL ({len(runs)}/{report['runs']})"
        else:
            status = "ERREUR"

        warmup = entry.get("warmup") or {}
        med = entry.get("medians") or {}
        ps_info = entry.get("ps_after_runs") or entry.get("ps_after_warmup") or {}
        ps_sizes = f"{_fmt_mib_bytes(ps_info.get('size'))} / {_fmt_mib_bytes(ps_info.get('size_vram'))}"
        ps_ctx = _fmt_num(ps_info.get("context_length"), digits=0)
        swap = f"{_fmt_num(entry.get('swap_before_mb'), 1)} → {_fmt_num(entry.get('swap_after_mb'), 1)}"

        lines.append(
            f"| {entry['num_ctx']} | {status} | {_fmt_num(warmup.get('load_duration_s'), 2)} | "
            f"{_fmt_num(med.get('prompt_eval_count'), 0)} | "
            f"{_fmt_num(med.get('prompt_eval_cached_count'), 0)} | "
            f"{_fmt_num(med.get('ttft_s'), 3)} | "
            f"{_fmt_num(med.get('prompt_tok_s'), 1)} | "
            f"{_fmt_num(med.get('gen_tok_s'), 1)} | "
            f"{_fmt_num(med.get('peak_rss_mib'), 1)} | "
            f"{ps_sizes} | {ps_ctx} | {swap} |"
        )

    lines.extend(
        [
            "",
            "## Notes de mesure",
            "",
            "- **TTFT** : délai côté client entre l'envoi de la requête et la réception du premier chunk "
            "contenant `message.content`, `message.thinking` ou `message.tool_calls` non vide.",
            "- **Cache KV** : un nonce unique (`[NONCE:...]`) est inséré tout au début de chaque prompt "
            "mesuré afin d'empêcher la réutilisation du cache de préfixe ; `prompt_eval_cached_count` est "
            "affiché s'il est fourni par Ollama (`n/d` s'il est absent).",
            "- **Mémoire** : RSS cumulé des processus `ollama` sondé pendant la génération via "
            "`ps -Ao rss=,command=` (converti de KiB en MiB), complété par `/api/ps` (`size`, `size_vram`, "
            "`context_length`) et `sysctl vm.swapusage` avant/après chaque palier `num_ctx`.",
            "- **Débits** : calculés à partir de `prompt_eval_count / (prompt_eval_duration / 1e9)` et "
            "`eval_count / (eval_duration / 1e9)` (médiane par `num_ctx`).",
        ]
    )

    error_lines = [
        f"- `num_ctx={entry['num_ctx']}` : {_escape_md(err)}"
        for entry in report["results"]
        for err in entry["errors"]
    ]
    if error_lines:
        lines.extend(["", "## Erreurs rencontrées", "", *error_lines])

    lines.append("")
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark Ollama local pour num_ctx 4096, 16384 et 32768."
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=3,
        help="Nombre d'exécutions mesurées par num_ctx (défaut : 3).",
    )
    parser.add_argument(
        "--think",
        action="store_true",
        default=False,
        help="Active think=true (désactivé par défaut).",
    )
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs doit être >= 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    bench_dir = Path(__file__).resolve().parent
    results: list[dict[str, Any]] = []

    try:
        for num_ctx in CTX_SIZES:
            print(f"[bench] num_ctx={num_ctx} (runs={args.runs}, think={args.think})", flush=True)
            entry = benchmark_context(num_ctx=num_ctx, runs=args.runs, think=args.think)
            results.append(entry)
    finally:
        try:
            unload_model()
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, http.client.HTTPException, RuntimeError) as exc:
            print(f"[bench] Déchargement final impossible : {exc}", file=sys.stderr, flush=True)

    report = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "base_url": BASE_URL,
        "model": MODEL,
        "think": args.think,
        "runs": args.runs,
        "num_predict": NUM_PREDICT,
        "temperature": TEMPERATURE,
        "seed": SEED,
        "ctx_sizes": list(CTX_SIZES),
        "results": results,
    }

    markdown = render_markdown(report)
    (bench_dir / "results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (bench_dir / "results.md").write_text(markdown, encoding="utf-8")
    print("\n" + markdown, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
