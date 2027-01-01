# Hygiène de sécurité — Compilateur de prompts local

Document de référence à valider avant toute connexion d'outils ou de serveurs MCP. Aucune modification système n'est effectuée ici : ce fichier formule uniquement des recommandations.

## Faits observés sur cette machine (2026-12-31)

- Ollama `0.40.26`, à l'écoute sur `127.0.0.1:11434` uniquement ; `OLLAMA_HOST` et `OLLAMA_ORIGINS` ne sont pas définies dans `launchctl`.
- `GET /api/tags` renvoie `403` avec `Origin: http://example.com` et `403` avec `Host: example.com`.
- Digest du modèle (via `/api/tags`) : `92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600`.
- `Modelfile` : `TEMPLATE {{ .Prompt }}`, `RENDERER qwen3.5`, `PARSER qwen3.5`, `temperature 1`, `top_k 20`, `top_p 0.95`, aucune directive `SYSTEM` ; texte de licence Apache 2.0 inclus.

## 1. Risques liés à `huihui_ai` et à un modèle « abliterated »

- **Directions de refus retirées** : un modèle « abliterated » a subi une modification visant à supprimer les mécanismes internes de refus. Il ne constitue donc pas un garde-fou fiable contre des demandes abusives ou hors périmètre.
- **Injection de prompt avec outils branchés** : lorsque le modèle compile des briefs destinés à un agent équipé d'outils ou de serveurs MCP, une donnée externe non fiable (fichier, page, sortie d'outil) peut détourner ses instructions. Sans refus intégrés, le risque d'exécuter ou de relayer des appels destructeurs, d'exfiltration ou non autorisés augmente fortement.
- **Provenance non vérifiable par le nom** : l'espace de noms tiers `huihui_ai` ne prouve ni l'identité réelle de l'éditeur, ni l'intégrité des poids, ni l'absence de modifications supplémentaires par rapport au modèle d'origine.
- **Tags mutables** : un tag peut être réécrit à distance lors d'une mise à jour. Épingler et vérifier systématiquement le digest observé (`92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600`) avant tout usage automatisé.
- **Inspection du `Modelfile`** : la version observée n'a aucune ligne `SYSTEM`, utilise `TEMPLATE {{ .Prompt }}`, `RENDERER qwen3.5` et `PARSER qwen3.5`, avec `temperature 1`. Toute mise à jour peut introduire une directive `SYSTEM`, un gabarit ou un parseur différent : réinspecter après chaque changement.
- **Licence déclarative** : la licence affichée (ici Apache 2.0) est uniquement celle livrée par l'éditeur du modèle ; elle ne constitue pas une vérification indépendante de la chaîne de droits en amont.

## 2. La frontière `127.0.0.1` : ce qu'elle protège et ses limites

### Ce qu'elle protège

- Elle restreint l'accès direct au port `11434` à la boucle locale : les hôtes du réseau local ou d'Internet ne peuvent pas joindre Ollama directement sans relais.
- Dans l'état observé, les réponses `403` sur `Origin: http://example.com` et `Host: example.com` ajoutent une barrière par défaut contre des requêtes navigateur inter-origines simples et des requêtes portant un en-tête `Host` non local sur `GET /api/tags`.

### Ce qu'elle ne protège pas

- **Aucune authentification** : l'API locale n'exige ni clé ni identité ; tout appelant atteignant `127.0.0.1:11434` peut interroger, charger ou exploiter les modèles.
- **Processus locaux et serveurs MCP** : tout processus, script, extension ou serveur MCP exécuté sur la machine peut appeler Ollama librement.
- **Changements de `OLLAMA_HOST` / `OLLAMA_ORIGINS`** : définir `OLLAMA_HOST` sur une autre interface (ex. `0.0.0.0`) expose l'API au réseau ; élargir `OLLAMA_ORIGINS` (ex. `*`) affaiblit ou annule la barrière par en-tête `Origin`.
- **Tunnels et mandataires inverses** : un tunnel (SSH, transfert de port, proxy local) peut exposer `11434` hors de la machine et contourner l'isolation de boucle locale.
- **Conteneurs** : un conteneur partageant le réseau hôte ou disposant d'une route vers l'hôte peut atteindre le service local et élargir la surface d'exposition.
- **DNS rebinding** : un domaine tiers peut être résolu vers `127.0.0.1` pour faire émettre des requêtes par le navigateur. Le `403` observé avec `Host: example.com` réduit ce risque sur `GET /api/tags` dans la configuration actuelle, mais un proxy local ou un changement de réglage peut rouvrir ce vecteur.

## 3. Liste de contrôle avant de connecter tout serveur MCP

- [ ] **Épinglage du digest** : vérifier que le digest renvoyé par `/api/tags` correspond exactement à `92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600` (ou à un digest explicitement approuvé).
- [ ] **Revue du `Modelfile`** : confirmer l'absence de directive `SYSTEM` inattendue, la cohérence de `TEMPLATE`, `RENDERER` et `PARSER`, et décider si `temperature 1` doit être bornée côté appelant.
- [ ] **Exposition locale** : confirmer qu'Ollama écoute uniquement sur `127.0.0.1:11434` et que `OLLAMA_HOST` et `OLLAMA_ORIGINS` restent non définies (ou strictement restreintes et documentées).
- [ ] **Contrôles `Origin` / `Host`** : reconfirmer que `GET /api/tags` avec un `Origin` ou un `Host` externe renvoie toujours `403`.
- [ ] **Absence de relais** : vérifier qu'aucun tunnel, transfert de port, proxy inverse ni conteneur en réseau hôte n'expose le port `11434`.
- [ ] **Validation stricte des sorties** : traiter tout brief généré comme une entrée non fiable ; valider son schéma côté Python avant toute transmission à un agent ou serveur MCP.
- [ ] **Moindre privilège MCP** : n'activer que les outils nécessaires (lecture seule par défaut), restreindre les répertoires accessibles et bloquer les commandes destructrices ou réseau non autorisées.
- [ ] **Validation humaine** : exiger une confirmation explicite avant toute action irréversible, modification hors espace de travail, exécution shell ou accès à des secrets.
- [ ] **Séparation données / instructions** : ne pas injecter de contenus externes bruts sans délimitation claire ; documenter les frontières de confiance.
- [ ] **Journalisation sans secrets** : tracer les briefs produits et les outils invoqués pour audit, sans journaliser de clés, jetons ni données sensibles.
- [ ] **Isolation des secrets** : vérifier qu'aucun secret n'est présent dans l'environnement du serveur MCP ni transmis au modèle.
- [ ] **Acceptation explicite du risque** : acter par écrit l'absence de garde-fous de refus du modèle « abliterated », ou choisir un modèle à provenance vérifiée avant tout traitement de données non fiables.

## 4. Limites de `McpCall`

- **Privilèges** : le processus serveur MCP s'exécute avec les droits de l'utilisateur (aucune sandbox OS, accès fichiers et réseau de l'utilisateur). Seul son environnement est réduit aux variables `PATH`, `HOME`, `LANG` et `TMPDIR`.
- **Configuration et approbation** : `--mcp-config` exige un fichier JSON strict situé hors de `--root`, avec des noms de serveurs et d'outils explicites (sans `*`). `McpCall` reste désactivé en `read-only` et exige une confirmation `[y/N]` affichant serveur, outil et arguments (sauf `--yes` ou `full-access`).
- **Transport et protocole** : stdio uniquement (`shell=False`, `stderr` ignoré), un nouveau processus par appel tué (`SIGKILL` du groupe) à la fin de l'appel ou au délai `--test-timeout`. Le client tente `2026-07-28` (`server/discover`), puis se replie sur `2025-11-25` (`initialize` + `notifications/initialized`). Les réponses sont lues jusqu'à 4 Mo (blocs `text` seuls) et les erreurs tronquées à 500 caractères.
- **Sorties et secrets** : si la sortie dépasse les seuils de compression, le résultat brut complet est archivé dans `<log_dir>/<journal_sans_suffixe>/<NNN>-McpCall.log` (mode `0600`). Le masquage (`looks_secret`) reste une heuristique.
