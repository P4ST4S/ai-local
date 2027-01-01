# Security hygiene — Local prompt compiler

Reference document to validate before connecting any tool or MCP server. No system change is made here: this file only states recommendations.

## Facts observed on this machine (2026-12-31)

- Ollama `0.40.26`, listening on `127.0.0.1:11434` only; `OLLAMA_HOST` and `OLLAMA_ORIGINS` are not set in `launchctl`.
- `GET /api/tags` returns `403` with `Origin: http://example.com` and `403` with `Host: example.com`.
- Model digest (from `/api/tags`): `92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600`.
- `Modelfile`: `TEMPLATE {{ .Prompt }}`, `RENDERER qwen3.5`, `PARSER qwen3.5`, `temperature 1`, `top_k 20`, `top_p 0.95`, no `SYSTEM` directive; Apache 2.0 license text included.

## 1. Risks of `huihui_ai` and of an "abliterated" model

- **Refusal directions removed**: an "abliterated" model has been modified to remove its internal refusal mechanisms. It is therefore not a reliable safeguard against abusive or out-of-scope requests.
- **Prompt injection with tools attached**: when the model compiles briefs for an agent equipped with tools or MCP servers, untrusted external data (file, page, tool output) can hijack its instructions. Without built-in refusals, the risk of executing or relaying destructive, exfiltrating or unauthorised calls rises sharply.
- **Provenance cannot be verified from the name**: the third-party namespace `huihui_ai` proves neither the publisher's real identity, nor the integrity of the weights, nor the absence of further modifications compared with the original model.
- **Mutable tags**: a tag can be rewritten remotely during an update. Always pin and verify the observed digest (`92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600`) before any automated use.
- **`Modelfile` inspection**: the observed version has no `SYSTEM` line and uses `TEMPLATE {{ .Prompt }}`, `RENDERER qwen3.5` and `PARSER qwen3.5`, with `temperature 1`. Any update may introduce a `SYSTEM` directive, a different template or a different parser: inspect it again after every change.
- **Declarative license**: the license shown (here Apache 2.0) is only the one shipped by the model's publisher; it is not an independent verification of the upstream chain of rights.

## 2. The `127.0.0.1` boundary: what it protects and its limits

### What it protects

- It restricts direct access to port `11434` to the loopback interface: hosts on the local network or the Internet cannot reach Ollama directly without a relay.
- In the observed state, the `403` responses on `Origin: http://example.com` and `Host: example.com` add a default barrier against simple cross-origin browser requests and requests carrying a non-local `Host` header on `GET /api/tags`.

### What it does not protect

- **No authentication**: the local API requires neither a key nor an identity; any caller reaching `127.0.0.1:11434` can query, load or exploit the models.
- **Local processes and MCP servers**: any process, script, extension or MCP server running on the machine can call Ollama freely.
- **Changes to `OLLAMA_HOST` / `OLLAMA_ORIGINS`**: setting `OLLAMA_HOST` to another interface (e.g. `0.0.0.0`) exposes the API to the network; widening `OLLAMA_ORIGINS` (e.g. `*`) weakens or removes the `Origin` header barrier.
- **Tunnels and reverse proxies**: a tunnel (SSH, port forwarding, local proxy) can expose `11434` outside the machine and bypass loopback isolation.
- **Containers**: a container sharing the host network or with a route to the host can reach the local service and widen the exposed surface.
- **DNS rebinding**: a third-party domain can be resolved to `127.0.0.1` so that the browser issues requests. The `403` observed with `Host: example.com` reduces this risk on `GET /api/tags` in the current configuration, but a local proxy or a settings change can reopen this vector.

## 3. Checklist before connecting any MCP server

- [ ] **Digest pinning**: check that the digest returned by `/api/tags` exactly matches `92a443adb124f5e805bbdee23fdb38fcd22a7bf00a1016b53f764e741369c600` (or an explicitly approved digest).
- [ ] **`Modelfile` review**: confirm that there is no unexpected `SYSTEM` directive, that `TEMPLATE`, `RENDERER` and `PARSER` are consistent, and decide whether `temperature 1` should be bounded on the caller side.
- [ ] **Local exposure**: confirm that Ollama listens only on `127.0.0.1:11434` and that `OLLAMA_HOST` and `OLLAMA_ORIGINS` remain unset (or strictly restricted and documented).
- [ ] **`Origin` / `Host` checks**: reconfirm that `GET /api/tags` with an external `Origin` or `Host` still returns `403`.
- [ ] **No relay**: check that no tunnel, port forwarding, reverse proxy or host-network container exposes port `11434`.
- [ ] **Strict output validation**: treat every generated brief as untrusted input; validate its schema on the Python side before passing it to an agent or MCP server.
- [ ] **MCP least privilege**: enable only the necessary tools (read-only by default), restrict accessible directories and block unauthorised destructive or network commands.
- [ ] **Human validation**: require explicit confirmation before any irreversible action, change outside the workspace, shell execution or access to secrets.
- [ ] **Data / instruction separation**: do not inject raw external content without clear delimiters; document the trust boundaries.
- [ ] **Secret-free logging**: trace the briefs produced and the tools invoked for auditing, without logging keys, tokens or sensitive data.
- [ ] **Secret isolation**: check that no secret is present in the MCP server's environment or passed to the model.
- [ ] **Explicit risk acceptance**: record in writing that the "abliterated" model has no refusal safeguards, or choose a model with verified provenance before processing any untrusted data.

## 4. `McpCall` limits

- **Privileges**: the MCP server process runs with the user's permissions (no OS sandbox, the user's file and network access). Only its environment is reduced, to the `PATH`, `HOME`, `LANG` and `TMPDIR` variables.
- **Configuration and approval**: `--mcp-config` requires a strict JSON file located outside `--root`, with explicit server and tool names (no `*`). `McpCall` stays disabled in `read-only` and requires a `[y/N]` confirmation showing the server, tool and arguments (unless `--yes` or `full-access`).
- **Transport and protocol**: stdio only (`shell=False`, `stderr` ignored), a new process per call, killed (group `SIGKILL`) at the end of the call or when `--test-timeout` expires. The client tries `2026-07-28` (`server/discover`), then falls back to `2025-11-25` (`initialize` + `notifications/initialized`). Responses are read up to 4 MB (`text` blocks only) and errors truncated to 500 characters.
- **Outputs and secrets**: if the output exceeds the compression thresholds, the complete raw result is archived in `<log_dir>/<log_name_without_suffix>/<NNN>-McpCall.log` (mode `0600`). Masking (`looks_secret`) remains a heuristic.

## 5. `WebFetch` limits

- **Exfiltration risk**: `WebFetch` is disabled by default and requires `--allow-net` (never passed to sub-agents). Without `--net-domains`, a hijacked or prompt-injected model can leak file contents or secrets it read by embedding them in a URL sent to any public host. Always prefer an explicit `--net-domains` allowlist; `looks_secret` URL filtering is only a heuristic.
- **No JavaScript or session state**: `GET` only, no cookies, no authentication, no JavaScript execution, default ports only (`80`/`443`). Redirects (max 3) are re-validated per hop; HTTPS-to-HTTP downgrades are refused, and cross-host redirects are refused unless `--net-domains` allows the target.
- **Timeouts and bounds**: bounded to 15 s, 1,000,000 bytes, 200,000 characters of extracted text, 2,048-character URLs, and 300-character wrapped lines. DNS resolution (`socket.getaddrinfo`) is blocking C code and is not interrupted by the 15 s deadline.
- **Archives and logs**: `WebFetch` error details are not written to the JSONL log (`WebFetch failed (details not logged)`), and redirect failures emit fixed messages; `blocked` reasons stay logged. When compressed, `<log_dir>/<log_name_without_suffix>/<NNN>-WebFetch.log` (mode `0600`) holds the full page text.
