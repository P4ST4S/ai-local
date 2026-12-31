# Vérification des appels structurés Ollama

- Date (UTC) : `2026-12-31T20:17:10+00:00`
- Endpoint : `http://127.0.0.1:11434`
- Modèle : `huihui_ai/qwen3.5-abliterated:9b-q4_K`
- Paramètres : `runs=3`, `num_ctx=4096`, `num_predict=2048`, `temperature=0.7`, seeds `[100..102]`

| Mode | think | stream | Succès | Première raison d'échec |
| --- | --- | --- | ---: | --- |
| tools | true | true | 3/3 | — |
| tools | true | false | 3/3 | — |
| tools | false | true | 3/3 | — |
| tools | false | false | 3/3 | — |
| format | true | true | 0/3 | essai 1 (seed=100) : content n'est pas du JSON pur : Expecting value |
| format | true | false | 0/3 | essai 1 (seed=100) : content n'est pas du JSON pur : Expecting value |
| format | false | true | 3/3 | — |
| format | false | false | 3/3 | — |
