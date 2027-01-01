# ai-local

Compilateur local de briefs de sous-agent, agent en lecture seule et CLI interactif (Ollama, bibliothèque standard Python). Sécurité : [docs/SECURITY.md](docs/SECURITY.md).

## Lancer l'agent

`agent.py` exécute un brief avec trois outils en lecture seule (`Read`, `Grep`, `Glob`, voir `tools_ro.py`), confinés sous `--root`.

```bash
python3 agent.py --root . "trouve où est lu le digest du modèle"
python3 agent.py --root . --brief brief.json --num-ctx 8192   # brief déjà relu
```

`stdout` ne contient que la réponse finale ; `stderr` porte le brief, les warnings et la trace `[agent] {...}`.

| Code | Sens |
| ---: | --- |
| 0 | Réponse finale. Au dernier tour, les outils sont retirés pour forcer une réponse (`forced_final` dans la trace) : elle peut être incomplète |
| 1 | Échec (compilation, brief invalide, erreur Ollama, réponse vide) |
| 2 | Erreur d'usage |
| 3 | Brief refusé par le lint (défaut) ; `--no-strict-lint` passe outre après relecture |
| 4 | Arrêt sans réponse : `--max-steps` atteint (défaut 5, plafond 10) ou deux fois le même appel en échec |

- **Contexte** : `num_ctx` = `--num-ctx`, sinon `max_ctx_hint` du brief relevé à 8192 au minimum (le compilateur propose parfois 2048, trop peu pour plusieurs tours), le tout plafonné à `--ctx-cap` (16384). Un dépassement produit une erreur explicite (`truncate: false`).
- **Lint** : un mot de la demande peut être un nom de code (`truncate`, `delete`) et déclencher un faux positif.
- **Journal** : `logs/agent-<horodatage>.jsonl`, une ligne par appel d'outil et par arrêt. Les arguments (abrégés) sont écrits, les sorties jamais (seulement leur taille).
- **Limites** : la sandbox borne les chemins, pas le contenu (un `.env` sous `--root` reste lisible). La réponse vient d'un modèle non fiable : vérifier les `fichier:ligne`.

## Harness CLI

`harness.py` est le point d'entrée quotidien : il lance `agent.py` (qui compile le brief via `compile.py`), lit le journal du run et vérifie les citations.

```bash
python3 harness.py ask "où est vérifié le digest du modèle ?"
python3 harness.py ask --brief brief.json --root ../projet --max-steps 8
python3 harness.py ask "..." --no-think --json      # sortie machine (scripts, Claude Code)
```

Flags : `--root` (défaut `.`), `--brief` (à la place de la demande), `--no-think`, `--strict-lint`, `--num-ctx`, `--max-steps`, `--json`.

Le rapport va sur `stdout` ; le `stderr` de l'agent (brief, warnings, digest) est relayé tel quel. Avec `--json` :

| Champ | Contenu |
| --- | --- |
| `status` | `completed`, `forced_final`, `max_steps`, `empty_answer`, `model_error`, `repeated_error`, `lint_refused` ou `error` (arrêt avant la boucle) |
| `needs_verification` | `true` dès que `status` diffère de `completed` |
| `turns`, `log` | tours de modèle et journal du run |
| `answer` | réponse finale (vide en cas d'échec) |
| `verified_refs`, `unverified_refs` | citations `fichier:ligne` de la réponse, sans effet sur le code de sortie |
| `warnings`, `error`, `exit_code` | warnings de lint et de digest, cause de l'échec, code d'`agent.py` |

- **Citations** : « vérifiée » veut dire que le fichier existe sous `--root` et que la ligne est dans ses bornes, **pas** que l'affirmation est vraie. Un chemin incomplet (`a.py` pour `src/a.py`), un fichier binaire ou de plus de 1 Mo sort en non vérifié. Seule la forme `chemin:ligne` ou `chemin:début-fin`, sans espace, est reconnue.
- **`completed`** n'est pas une preuve d'exactitude non plus : la réponse vient d'un modèle non fiable.
- **Lint** : contrairement à `agent.py`, le harness n'est pas strict par défaut ; les warnings sont signalés et l'agent (lecture seule) s'exécute. `--strict-lint` refuse le brief (code 3).

## CLI interactif

`cli.py` est un REPL agentique : il lit, et selon le mode d'approbation modifie et teste le code sous `--root`. Il ne compile pas de brief (le contrat du brief est en lecture seule) : il réutilise le transport Ollama et la vérification du digest de `compile.py`, les outils de `tools_ro.py` et le journal d'`agent.py`.

```bash
python3 cli.py                                              # lecture seule sur le répertoire courant
python3 cli.py --root ../projet --approval-mode workspace-write
python3 cli.py --prompt "où est lu le digest ?"             # un seul tour, pour les scripts
```

| `--approval-mode` | Outils | Confirmation |
| --- | --- | --- |
| `read-only` (défaut) | `Read`, `Grep`, `Glob` | — |
| `workspace-write` | + `ApplyPatch`, `RunTest` | `[y/N]` à chaque appel, sauf `--yes` |
| `full-access` (exige `--allow-danger`) | les mêmes | aucune ; les bornes ci-dessous restent actives |

Commandes : `/help`, `/run <demande>`, `/agent <demande>`, `/mode <read-only|workspace-write>`, `/status`, `/diff`, `/undo`, `/clear`, `/exit`. `Ctrl+C` annule le tour en cours sans fermer la session.

Autres flags : `--allow-dotenv`, `--allow-test CMD` (répétable), `--test-timeout` (60 s), `--max-steps` (8, plafond 10), `--num-ctx` (16384, plancher 8192), `--think` / `--no-think` (mutuellement exclusifs), `--digest`, `--no-color`, `--no-splash`, `--log-dir`.

### Routage conversationnel et garde-fous

- **Fast-path chat** : un message entièrement composé de salutations ou formules courtes (`hello`, `bonjour`, `merci`, `ok`, `d'accord`, `?`...) part en un seul appel sans `tools` et avec `think: false` (tout appel d'outil spontané est ignoré). `--think` réactive le raisonnement en chat ; hors chat, `think` reste `true` sauf `--no-think`.
- **`/run <demande>` et `/agent <demande>`** : synonymes qui forcent la boucle agentique complète même pour une salutation ; le préfixe est retiré avant l'envoi et dans l'historique (REPL et `--prompt`).
- **Exclusion de `.agy-sdd`** : ignoré par défaut par `Glob` et `Grep` (comme `.git`, `logs`, `__pycache__`), sauf ciblage explicite par `path` ou motif ; `Read` explicite reste possible.
- **Garde-fou `Read`** : deux `Read` consécutifs introuvables dans le même dossier résolu (même identiques, ou séparés par un `Grep`/`Glob`) forcent l'étape suivante en synthèse sans outils (`forced_final`), sauf si `--max-steps` est déjà atteint.

### Terminal

- **Propositions** : en TTY couleur avec `prompt_toolkit` (dépendance facultative :
  `python3 -m venv .venv && .venv/bin/pip install prompt_toolkit`, puis `.venv/bin/python cli.py`), taper `/` ouvre un
  menu déroulant (6 lignes max) juste sous la saisie (`↑`/`↓` déplacent la sélection en boucle, `Tab` complète sans
  valider, `Entrée` valide — ou ajoute une espace pour `/run`, `/agent`, `/mode`, ouvrant le sous-menu des modes —,
  `Échap` ferme le menu). Menu fermé, `↑`/`↓` rappellent l'historique de session. Avec `NO_COLOR`, `--no-color`,
  `TERM=dumb`, hors TTY ou sans `prompt_toolkit`, repli sur `input()` (`Tab` via `readline` et `/` ou commande
  partielle suivi d'`Entrée`, sans rien exécuter).
- **Couleurs** : désactivées par `NO_COLOR` (même vide), `--no-color`, `TERM=dumb` ou une sortie qui n'est pas un TTY, chaque flux étant évalué séparément (également pour `harness.py`).
- **Animation de démarrage** : affichée entre 0,4 et 0,8 s pendant la vérification d'Ollama et du digest. Si la vérification est plus longue, elle continue en arrière-plan et son avertissement s'affiche avant le prompt suivant. `--no-splash` la désactive ; elle n'apparaît jamais avec `--prompt`, un `--digest` vide ou sans TTY (la vérification est alors synchrone).
- **Animation de réflexion** : affichée sur `stderr` (temps écoulé, étape en mode agent), puis effacée en fin d'appel ;
  désactivée par `--no-splash`, `--no-color`, `NO_COLOR` ou hors TTY.

### Bornes des outils d'écriture

- **`ApplyPatch`** : `path` + `old` + `new` (`old` présent exactement une fois ; vide pour créer un fichier) ou `diff` unifié (les numéros de ligne des `@@` sont ignorés, le contexte doit être unique). Refus : hors de `--root` (symlinks compris), `.git/`, `.env` et `.env.*` sauf `--allow-dotenv`, journaux de session. Ni suppression ni renommage. Le diff affiché avant confirmation est celui qui sera écrit ; après écriture, le fichier est relu puis passé à `git status` / `git diff`.
- **`RunTest`** : la commande doit commencer par `python3 -m unittest` (ou un préfixe `--allow-test`), suivi de drapeaux simples et de chemins sous `--root`. Pas de shell, délai strict (le groupe de processus est tué), sorties tronquées à la fin.
- **`/undo`** : annule les patchs de la session un par un ; refuse si le fichier a changé depuis. Il n'annule pas les effets d'un test. La pile est perdue à la sortie.

### Ce que ces bornes ne protègent pas

- **Lancer un test, c'est exécuter du code**, y compris celui qu'`ApplyPatch` vient d'écrire, avec vos droits (réseau, fichiers hors `--root`). L'allowlist borne la commande, pas ce que le code fait. Avec `--yes` ou `full-access`, un modèle non fiable peut donc exécuter n'importe quoi : à réserver à un environnement jetable.
- Les outils de lecture voient tout ce qui est sous `--root`, `.env` compris.

### Session et journal

- Entre deux demandes, seuls la demande et la réponse sont gardées (pas les sorties d'outils). Si le contexte sature (`truncate: false`), utiliser `/clear`.
- Chaque tour affiche `[cli] {...}` sur `stderr` ; `needs_verification` vaut `true` dès que l'arrêt n'est pas une réponse finale normale (`forced_final`, `max_steps`, erreur, interruption).
- `logs/cli-<horodatage>.jsonl` : une ligne par appel d'outil, `/undo` et fin de tour, avec `approval_mode`, `tool_name`, `approved`, `exit_code`, `status`. Les arguments (abrégés) sont écrits, jamais les sorties.
- `--prompt` : codes de sortie d'`agent.py` (0, 1, 2, 4), plus 130 sur `Ctrl+C`. Sans `--yes`, la confirmation est lue sur `stdin` ; fin de flux = refus.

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
python3 -m unittest test_ui_term test_cli test_harness test_agent test_compile skills.test_validate && python3 -m unittest discover -s bench
```

Les tests de `bench/` passent par `discover` : `python3 -m unittest bench.test_bench` échoue depuis la racine.

### Drift CLI / serveur Ollama

Observé le 2026-12-31 : CLI `0.40.13`, serveur `0.40.26`. `compile.py` parle au serveur en HTTP, c'est donc sa version qui compte ; les commandes `ollama ...` passent par le CLI plus ancien. Vérifier avec `ollama --version` (un `Warning: client version is ...` signale l'écart).
