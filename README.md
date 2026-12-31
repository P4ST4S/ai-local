# ai-local

Compilateur local de briefs de sous-agent (Ollama, bibliothèque standard Python). Sécurité : [docs/SECURITY.md](docs/SECURITY.md).

## Orchestration (Claude Code / agy)

### Invocation

```bash
python3 compile.py "audite le module d'authentification" --strict-lint --no-think
```

`stdout` ne contient que le brief JSON. `stderr` porte la trace `[compile] {...}` (dont `warnings`), l'éventuel avertissement de digest et les erreurs.

| Code | Sens | Conduite de l'appelant |
| ---: | --- | --- |
| 0 | Brief émis (sous `--strict-lint` : sans warning) | Relire le brief avant usage |
| 1 | Échec de compilation | Ne rien exécuter, remonter l'erreur |
| 2 | Erreur d'usage (arguments) | Corriger l'appel |
| 3 | Brief émis, warnings de lint (`--strict-lint` uniquement) | Arrêter et demander une validation humaine |

Sans `--strict-lint`, un brief avec warnings sort en 0.

### Lire les warnings

- **Consigne destructrice ou mutante en lecture seule** : la demande ou le brief parle de supprimer, modifier, écraser, etc., alors que les outils sont en lecture seule. Reformuler la demande en analyse, ou traiter la mutation hors de ce compilateur.
- **Critère invérifiable en lecture seule** : le critère exige une exécution (tests, build, déploiement). Le retirer ou le réécrire.

Le lint est un filtre par mots-clés FR/EN : il a des faux positifs et des faux négatifs. L'absence de warning ne prouve pas qu'un brief est sûr.

Un avertissement de digest ne change **pas** le code de sortie, même sous `--strict-lint` : l'appelant doit lire `stderr` et s'arrêter s'il en voit un.

### Non-exécution automatique

Un brief est une **donnée non fiable** produite par un modèle « abliterated ». Aucun code de sortie, 0 compris, n'autorise à l'exécuter sans relecture : ne pas l'enchaîner directement vers un agent disposant d'outils d'écriture, de shell ou de réseau.

### `--no-think`

Désactive le raisonnement sur le tool call. Sur cette machine (2 demandes × 2 essais par mode) : 10 à 21 s, contre 21 à 35 s par défaut. Adapté au routing ; garder le défaut si la qualité du brief prime.

### Tests (hors ligne)

```bash
python3 -m unittest test_compile skills.test_validate && python3 -m unittest discover -s bench
```

Les tests de `bench/` passent par `discover` : `python3 -m unittest bench.test_bench` échoue depuis la racine.

### Drift CLI / serveur Ollama

Observé le 2026-12-31 : CLI `0.40.13`, serveur `0.40.26`. `compile.py` parle au serveur en HTTP, c'est donc sa version qui compte ; les commandes `ollama ...` passent par le CLI plus ancien. Vérifier avec `ollama --version` (un `Warning: client version is ...` signale l'écart).
