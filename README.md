# ai-local

Compilateur local de briefs de sous-agent, agent en lecture seule et CLI interactif (Ollama, bibliothèque standard Python). Sécurité : [docs/SECURITY.md](docs/SECURITY.md).

## Lancer l'agent

`agent.py` exécute un brief avec les trois outils de lecture autorisés par son schéma (`Read`, `Grep`, `Glob`), confinés sous `--root`. `tools_ro.py` fournit en plus `Outline`, `Clock`, `EnvInfo` et `compress_output` (utilisés par `cli.py`).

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
- **Journal** : `logs/agent-<horodatage>.jsonl`, une ligne par appel d'outil et par arrêt. Les arguments (abrégés à 300 car.) et le message d'erreur (≤ 200 car. en cas d'échec ou de blocage) sont écrits ; la sortie réussie n'y figure pas (seulement `output_chars`).
- **Limites** : la sandbox borne les chemins et refuse les liens symboliques ainsi que `.env` et `.env.*` (insensible à la casse), y compris dans `agent.py`. Un secret présent dans tout autre fichier sous `--root` reste toutefois lisible. La réponse vient d'un modèle non fiable : vérifier les `fichier:ligne`.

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
| `read-only` (défaut) | `Read`, `Grep`, `Glob`, `Outline`, `Clock`, `EnvInfo`, `GitInspect`, `TaskState`, `MemoryRead`, `MemoryAppend`, `DelegateSubagent` (`TaskState` et `MemoryAppend` en mémoire seulement) | — |
| `workspace-write` | + `ApplyPatch`, `RunTest`, et `McpCall` si `--mcp-config` est fourni ; `TaskState` et `MemoryAppend` persistent dans `.ai-local/` | `[y/N]` à chaque appel de `ApplyPatch`, `RunTest`, `McpCall` et `MemoryAppend`, sauf `--yes` |
| `full-access` (exige `--allow-danger`) | les mêmes | aucune ; les bornes ci-dessous restent actives |

Commandes : `/help`, `/run <demande>`, `/agent <demande>`, `/mode <read-only|workspace-write>`, `/status`, `/diff`, `/undo`, `/clear`, `/exit`. `Ctrl+C` annule le tour en cours sans fermer la session.

Autres flags : `--allow-dotenv` (écriture `.env*` via `ApplyPatch` uniquement, la lecture reste refusée), `--allow-test CMD` (répétable), `--test-timeout` (60 s, utilisé aussi par `McpCall`), `--max-steps` (8, plafond 10), `--num-ctx` (16384, plancher 8192), `--think` / `--no-think` (mutuellement exclusifs), `--digest`, `--no-color`, `--no-splash`, `--mcp-config FILE`, `--log-dir`.

Exemple de fichier `--mcp-config` (obligatoirement **hors** de `--root`, noms et outils explicites sans `*`, aucune clé supplémentaire) :

```json
{
  "servers": {
    "mon-serveur": {
      "command": ["python3", "/chemin/absolu/serveur_mcp.py"],
      "tools": ["outil_autorise"]
    }
  }
}
```

### Outils

| Outil | Rôle | Droit requis |
| --- | --- | --- |
| `Read` | Lit un fichier texte sous `--root` (`path`, `offset`, `limit`) ou un journal compressé de session | aucun (`read-only`) |
| `Grep` | Cherche une regex Python (repli texte littéral) sous `path` ; délai 5 s, 100 résultats max | aucun (`read-only`) |
| `Glob` | Liste les fichiers selon un motif sous `path` ; délai 5 s | aucun (`read-only`) |
| `Outline` | Structure `.py`, `.ts`, `.tsx`, `.js`, `.jsx` (`ast` Python, regex JS/TS) ; délai 5 s | aucun (`read-only`) |
| `Clock` | Date/heure locales ISO (décalage UTC + jour en français) | aucun (`read-only`) |
| `EnvInfo` | OS, architecture, Python, racine, mode, modèle, branche git | aucun (`read-only`) |
| `GitInspect` | Git en lecture fixe (`status`, `diff --stat`, `log -n 5 --oneline`) | aucun (`read-only`) |
| `TaskState` | Tâches locales (`list`, `add`, `update`) | `read-only` (mémoire) / écriture (`.ai-local/tasks.json`) |
| `MemoryRead` | Lit les notes locales (marquées comme données non vérifiées) | aucun (`read-only`) |
| `MemoryAppend` | Ajoute une note datée (filtre anti-secret) | `read-only` (mémoire) / écriture + `[y/N]` sauf `--yes` |
| `DelegateSubagent` | Délègue une recherche en lecture seule à un sous-agent isolé | aucun (`read-only`) |
| `ApplyPatch` | Crée/modifie des fichiers sous `--root` (`path`+`old`+`new` ou `diff` unifié) | `workspace-write` + `[y/N]` sauf `--yes` / `full-access` |
| `RunTest` | Lance une commande de test allowlistée sans shell | `workspace-write` + `[y/N]` sauf `--yes` / `full-access` |
| `McpCall` | Appelle un outil MCP explicite d'un serveur stdio configuré | `--mcp-config` + `workspace-write` + `[y/N]` sauf `--yes` / `full-access` |

### Routage conversationnel et garde-fous

- **Fast-path chat** : un message entièrement composé de salutations ou formules courtes (`hello`, `bonjour`, `merci`, `ok`, `d'accord`, `?`...) part en un seul appel sans `tools` et avec `think: false` (tout appel d'outil spontané est ignoré). `--think` réactive le raisonnement en chat ; hors chat, `think` reste `true` sauf `--no-think`.
- **Fast-path `Clock` / `EnvInfo`** : une question courte sur l'heure/date (`quelle heure`, `quel jour`, `quelle date`, `what time is it`…) ou l'environnement (`quel os`, `version de python`, `quel modèle`, `quel dossier`, `environnement`…) appelle directement `tools_ro.clock()` ou `EnvInfo`, puis effectue un seul appel sans `tools` contraint à ces seules données.
- **`/run <demande>` et `/agent <demande>`** : synonymes qui forcent la boucle agentique complète même pour une salutation ou une question horloge/environnement ; le préfixe est retiré avant l'envoi et dans l'historique (REPL et `--prompt`).
- **Exclusions par défaut** : `.git`, `.venv`, `node_modules`, `__pycache__`, `logs`, `.agy-sdd`, `bench` et `.ai-local` sont ignorés par défaut par `Grep`, `Glob` et `Outline`, sauf ciblage explicite (`path` ou segment de motif `Glob`). `Read` explicite reste possible sur ces dossiers, mais `.env`, `.env.*` (insensible à la casse) et les liens symboliques sont toujours refusés ou ignorés en lecture.
- **Règle d'ancrage** : le prompt système impose que la date courante, l'environnement et l'état du dépôt viennent uniquement de `Clock`, `EnvInfo` et `GitInspect`, et que `bench/` et `logs/` sont des archives. En `post_tool`, toute sortie de `Read`/`Grep`/`Glob`/`Outline` ciblant `bench/` ou `logs/` à la racine (hors journaux compressés de la session) est préfixée par `[archive : jamais une source d'état courant ou temporel]`.
- **Garde-fou `Read`** : deux `Read` consécutifs introuvables dans le même dossier résolu (même identiques, ou séparés par un `Grep`/`Glob`) forcent l'étape suivante en synthèse sans outils (`forced_final`), sauf si `--max-steps` est déjà atteint.

### Hooks `pre_tool` / `post_tool` et compression

- **`pre_tool`** : exécuté avant chaque outil dans `Session.call`. Bloque `McpCall` sans `--mcp-config`, les outils d'écriture en `read-only`, tout outil absent de l'allowlist et les arguments non-objet ; valide tout argument `path` via `tools_ro.resolve_safe` (hors journal compressé enregistré pour `Read`, et avec `allow_dotenv=True` uniquement pour `ApplyPatch` + `--allow-dotenv`).
- **`post_tool`** : exécuté après chaque appel d'outil dans la boucle. Compresse la sortie (sauf `Read`), ajoute le préfixe d'archive sur `bench/` et `logs/`, affiche la sortie d'un `RunTest` approuvé sur `stderr`, puis écrit la trace JSONL.
- **Compression (`tools_ro.compress_output` / `CompressOutput`, hook interne non exposé comme outil)** : si la sortie dépasse **120 lignes** ou **16 000 caractères** (`num_ctx` s'il est plus petit), la sortie brute intégrale est écrite dans `<log_dir>/<journal_sans_suffixe>/<NNN>-<outil>.log` en mode **`0600`** (lisible ensuite par `Read` avec `offset`/`limit` pendant la session, hors symlinks). Contrairement au journal JSONL, ces fichiers `.log` contiennent la sortie brute complète. Le résumé envoyé au modèle garde l'en-tête, les **20** premières lignes, jusqu'à **20** lignes d'erreur (`error|fail|traceback|exception|erreur|échec`) et les **30** dernières lignes (chaque ligne tronquée à **300** car., total borné à **8 000** car.). Pour `RunTest`, le journal garde au plus les 450 000 derniers caractères de chaque flux.

### Persistance d'état, sous-agent et `McpCall`

- **État local (`.ai-local/`)** : `tasks.json` (max **30** tâches, titre 1 à **200** car., statuts `todo`/`doing`/`done` ; la plus ancienne `done` est purgée au-delà) et `memory.md` (max **50** notes datées, texte 1 à **300** car., les plus anciennes sont supprimées). En `read-only`, les écritures restent en mémoire de session (les fichiers existants sont lus sans rien créer). Les notes prises en `read-only` ne partent sur disque qu'avec une note confirmée ensuite, et la question les affiche. Hors `read-only`, la persistance crée `.ai-local/.gitignore` (`*`) par écriture atomique ; les liens symboliques et fichiers corrompus sont refusés. `MemoryRead` préfixe toujours les notes comme données non vérifiées. `looks_secret` refuse les titres/notes ressemblant à un secret.
- **Sous-agent (`DelegateSubagent`)** : au plus **2** délégations par tour, `task` non vide de **1 à 2 000** caractères, `max_steps` défaut **3** (borné à **1..4**), historique vide, prompt système de lecture seule avec règle d'ancrage, outils limités à `Read`, `Grep`, `Glob`, `Outline`, `GitInspect` (pas de récursion ni d'écriture). Les traces JSONL portent `"subagent": true`.
- **Limites de `McpCall`** : le processus serveur s'exécute **avec les droits de l'utilisateur** (aucune sandbox OS) ; **seul son environnement est réduit** à `PATH`, `HOME`, `LANG`, `TMPDIR`. Transport **stdio uniquement** (`shell=False`, `stderr` ignoré, un processus par appel tué par `SIGKILL` du groupe en fin d'appel ou à expiration de `--test-timeout`). Deux époques de protocole : tentative `2026-07-28` (`server/discover`, délai plafonné à `min(3 s, timeout / 3)`), puis repli `2025-11-25` (`initialize` + `notifications/initialized`). Réponse lue jusqu'à **4 Mo** (blocs `text` uniquement), erreurs tronquées à **500** car.

### Terminal

- **Propositions** : en TTY couleur avec `prompt_toolkit` (dépendance facultative :
  `python3 -m venv .venv && .venv/bin/pip install prompt_toolkit`, puis `.venv/bin/python cli.py`), taper `/` ouvre un
  menu déroulant (6 lignes max) juste sous la saisie (`↑`/`↓` déplacent la sélection en boucle, `Tab` complète sans
  valider, `Entrée` valide — ou ajoute une espace pour `/run`, `/agent`, `/mode`, ouvrant le sous-menu des modes —,
  `Échap` ferme le menu). Menu fermé, `↑`/`↓` rappellent l'historique de session. Avec `NO_COLOR`, `--no-color`,
  `TERM=dumb`, hors TTY ou sans `prompt_toolkit`, repli sur `input()` (`Tab` via `readline` et `/` ou commande
  partielle suivi d'`Entrée`, sans rien exécuter).
- **Couleurs** : désactivées par `NO_COLOR` (même vide), `--no-color`, `TERM=dumb` ou une sortie qui n'est pas un TTY, chaque flux étant évalué séparément (également pour `harness.py`).
- **Rendu Markdown** : les réponses finales de `cli.py` sur `stdout` (REPL et `--prompt`) sont formatées en ANSI sobre (gras, italique, code inline, titres, puces, blocs clôturés) lorsque la couleur est active ; hors TTY, avec `NO_COLOR`, `--no-color` ou `TERM=dumb`, le texte brut est affiché tel quel (le journal JSONL garde toujours le Markdown brut).
- **Logo de démarrage** : affiché sur `stdout` avant l'animation de démarrage en REPL interactif couleur (`stdin` et `stdout` TTY, largeur de terminal > 40 colonnes), avec un dégradé violet truecolor (`COLORTERM=truecolor` ou `24bit`) ou 256 couleurs. Désactivé par `--no-splash`, `--no-color`, `NO_COLOR`, `TERM=dumb`, `--prompt` ou hors TTY ; indépendant de `--digest` et `stderr`.
- **Animation de démarrage** : affichée entre 0,4 et 0,8 s pendant la vérification d'Ollama et du digest. Si la vérification est plus longue, elle continue en arrière-plan et son avertissement s'affiche avant le prompt suivant. `--no-splash` la désactive ; elle n'apparaît jamais avec `--prompt`, un `--digest` vide ou sans TTY (la vérification est alors synchrone).
- **Animation de réflexion** : affichée sur `stderr` (temps écoulé, étape en mode agent), puis effacée en fin d'appel ;
  désactivée par `--no-splash`, `--no-color`, `NO_COLOR` ou hors TTY.

### Bornes des outils d'écriture

- **`ApplyPatch`** : `path` + `old` + `new` (`old` présent exactement une fois ; vide pour créer un fichier) ou `diff` unifié (les numéros de ligne des `@@` sont ignorés, le contexte doit être unique). Refus : hors de `--root` (symlinks compris), `.git/`, `.ai-local/`, `.env` et `.env.*` sauf `--allow-dotenv`, journaux de session. Ni suppression ni renommage. Le diff affiché avant confirmation est celui qui sera écrit ; après écriture, le fichier est relu puis passé à `git status` / `git diff`.
- **`RunTest`** : la commande doit commencer par `python3 -m unittest` (ou un préfixe `--allow-test`), suivi de drapeaux simples et de chemins sous `--root`. Pas de shell, délai strict (le groupe de processus est tué), sorties tronquées à la fin.
- **`/undo`** : annule les patchs de la session un par un ; refuse si le fichier a changé depuis. Il n'annule pas les effets d'un test. La pile est perdue à la sortie.

### Ce que ces bornes ne protègent pas

- **Lancer un test, c'est exécuter du code**, y compris celui qu'`ApplyPatch` vient d'écrire, avec vos droits (réseau, fichiers hors `--root`). L'allowlist borne la commande, pas ce que le code fait. Avec `--yes` ou `full-access`, un modèle non fiable peut donc exécuter n'importe quoi : à réserver à un environnement jetable.
- `.env` et `.env.*` (ainsi que les liens symboliques) sont refusés en lecture sous `--root`, **mais** un secret stocké dans tout autre fichier sous `--root` reste lisible par les outils de lecture.
- La détection de secrets (`looks_secret`) est une **heuristique** par regex (clés privées PEM, `sk-`, `ghp_`, `github_pat_`, `AKIA`, `xox[bp]-`, `Bearer`, JWT, affectations `password`/`secret`/`token`/`api_key`…) : elle comporte des faux négatifs et des faux positifs.
- Un serveur MCP lancé par `McpCall` s'exécute aussi avec vos droits (seul son environnement est réduit).

### Session et journal

- Entre deux demandes, seuls la demande et la réponse sont gardées (pas les sorties d'outils). Si le contexte sature (`truncate: false`), utiliser `/clear`.
- Chaque tour affiche `[cli] {...}` sur `stderr` ; `needs_verification` vaut `true` dès que l'arrêt n'est pas une réponse finale normale (`forced_final`, `max_steps`, erreur, interruption).
- `logs/cli-<horodatage>.jsonl` : une ligne par appel d'outil, `/undo` et fin de tour, avec `approval_mode`, `tool_name`, `approved`, `exit_code`, `status`. Les arguments abrégés (remplacés par `[masqué]` si `looks_secret`) et le champ `error` (≤ 200 car. sur `blocked`, `error` ou `model_error`, jamais la sortie d'un `RunTest` ni le détail d'une erreur `McpCall` ou `DelegateSubagent`) sont écrits ; la sortie réussie n'est pas dans le JSONL (seulement `output_chars`). **En revanche**, les fichiers de compression `<log_dir>/<journal_sans_suffixe>/<NNN>-<outil>.log` (mode `0600`) contiennent les sorties brutes intégrales.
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

## Licence

[MIT](LICENSE)
