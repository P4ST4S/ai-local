# Benchmark Ollama local

- Date (UTC) : `2026-12-31T20:03:22+00:00`
- Endpoint : `http://127.0.0.1:11434`
- Modèle : `huihui_ai/qwen3.5-abliterated:9b-q4_K`
- Paramètres : `think=false`, `runs=3`, `num_predict=256`, `temperature=0`, `seed=42`
- Cible de taille de prompt : ~1500 tokens (vérifiée via `prompt_eval_count`)

| num_ctx | Statut | Load warmup (s) | Prompt (tok) | Cached (tok) | TTFT méd. (s) | Prompt (tok/s) | Gén. (tok/s) | RSS pic méd. (MiB) | /api/ps size / vram (MiB) | /api/ps ctx | Swap avant→après (MiB) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- |
| 4096 | OK (3/3) | 7.72 | 1456 | 0 | 7.625 | 191.6 | 17.0 | 6145.0 | 5276.8 / 5276.8 | 4096 | 1874.8 → 4870.5 |
| 16384 | OK (3/3) | 3.93 | 1458 | 0 | 7.348 | 198.7 | 17.4 | 6674.2 | 5672.8 / 5672.8 | 16384 | 4870.5 → 5663.6 |
| 32768 | OK (3/3) | 3.93 | 1457 | 0 | 8.300 | 176.0 | 16.4 | 7036.1 | 6328.8 / 6328.8 | 32768 | 5663.6 → 5717.6 |

## Notes de mesure

- **TTFT** : délai côté client entre l'envoi de la requête et la réception du premier chunk contenant `message.content`, `message.thinking` ou `message.tool_calls` non vide.
- **Cache KV** : un nonce unique (`[NONCE:...]`) est inséré tout au début de chaque prompt mesuré afin d'empêcher la réutilisation du cache de préfixe ; `prompt_eval_cached_count` est affiché s'il est fourni par Ollama (`n/d` s'il est absent).
- **Mémoire** : RSS cumulé des processus `ollama` sondé pendant la génération via `ps -Ao rss=,command=` (converti de KiB en MiB), complété par `/api/ps` (`size`, `size_vram`, `context_length`) et `sysctl vm.swapusage` avant/après chaque palier `num_ctx`.
- **Débits** : calculés à partir de `prompt_eval_count / (prompt_eval_duration / 1e9)` et `eval_count / (eval_duration / 1e9)` (médiane par `num_ctx`).
