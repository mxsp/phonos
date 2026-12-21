# Phonos Copilot — architecture and tool catalog

Phonos Copilot is the Phonos equivalent of the **Gimel Agent Lab**: a
context-aware assistant that reads the live application through a typed tool
catalog and streams its answer into the UI. It was built after studying the
Gimel implementation; this document records what that implementation does, what
was reused, and how the Phonos version is wired.

## 1. What the Gimel Agent Lab does

The lab (`~/Desktop/Gimel/agentlab`) is a standalone FastAPI process on port
8008 that shares Gimel's accounts, roles and database. It is a plugin, not a
second application:

- `app.py` replaces Gimel's scheduler with an idle loop, registers the plugin,
  and mounts the built React UI at `/lab` and `/voice`.
- `router.py` exposes `/api/agent/*`; `runner.py` owns one assistant turn.
- `tools.py` (≈4,500 lines) is a registry of typed tools with roles, write
  flags, reversibility and a change log; `analysis_tools.py` and `twin_tools.py`
  add read-only analysis and factory-twin tools.
- `llm.py` is a small OpenAI-compatible streaming client with tool-call
  assembly; `providers.py` stores endpoints/keys and caches model lists.
- `page_context.py` sanitises what the browser reports (route, open entity,
  selection, view settings, a few visible facts). It is passed to the model as
  **data**, never instructions.
- Tool calls run in a loop up to a configured step limit. Every write is
  recorded in `agent_changes` and can be reverted compare-and-set; inventory
  and price reversals write compensating history rows instead of deleting.
- SSE events: `start`, `delta`, `reasoning`, `assistant`, `tool_call`,
  `tool_result`, `error`, `done`.
- The UI is a React pane with chat, tool catalog/testing, changes, stats,
  prompts and settings. The main portal embeds the same chat as a right-hand
  sidebar (Ctrl+Shift+A).

Key design rules worth keeping:

1. Model-facing tool descriptions are English; user-facing summaries are the
   product language.
2. Internal facts come only from tools; the model is told not to invent ids,
   prices, counts or statuses.
3. Web pages, file contents, tool results and page context are untrusted data.
4. Writes are explicit, role-checked, logged and reversible where possible.
5. The provider is OpenAI-compatible, so Gemini, OpenCode Go, OpenAI and local
   Ollama/LM Studio all work without a second client.

## 2. What Phonos Copilot reuses

Phonos is Flask + vanilla JS, so the transport and UI are different, but the
contract is the same.

| Gimel concept | Phonos implementation |
| --- | --- |
| FastAPI router | Flask blueprint in `phonos_app/agent/router.py` |
| SQLAlchemy models | additive `phonos_agent_*` tables, created lazily |
| OpenAI streaming client | stdlib `urllib` client in `agent/llm.py` |
| Tool registry | `agent/tools.py` + `agent/bio_tools.py` |
| Page context | `agent/page_context.py` + `static/js/agent-context.js` |
| SSE chat | `POST /api/agent/chats/<id>/messages` |
| Dedicated lab page | `/agent` (`templates/agent.html`) |
| Portal sidebar | right-hand panel mounted by `static/js/agent.js` |
| Change log | not needed yet: every domain tool is read-only; job submission is a separate, user-confirmed action |

The assistant is additive. The rest of Phonos never imports it. If route
registration fails, the application still starts.

## 3. Package layout

```
phonos_app/agent/
  __init__.py       register_agent_routes()
  db.py             tables, row helpers, independent DB connection for SSE
  settings.py       provider endpoint/key/model, env precedence, model cache
  page_context.py   sanitise and render the current view
  tools.py          core catalog: projects, jobs, files, notebooks, ...
  bio_tools.py      model-centric tools: schemas, validation, I/O, run drafts
  llm.py            OpenAI-compatible streaming + tool-call assembly
  runner.py         one turn: prompt, tool loop, persistence, SSE events
  store.py          chats, messages, history, rewind, usage statistics
  viewer_context.py 3D/sequence snapshots (Redis + memory fallback, per user, 1 h TTL)
  locks.py         cross-worker chat lock and cancel flag (Redis + memory fallback)
  router.py         page, JSON API, SSE, settings, tools, viewer snapshot, job confirmation
static/js/agent.js          panel + dedicated page, live voice
static/js/agent-context.js  page + 3D/sequence probe
static/css/agent.css        both surfaces
templates/agent.html        dedicated page
tests/test_agent_lab.py     schema, tools, context, SSE, tool loop
```

Tables (only these, all prefixed):

- `phonos_agent_chats`
- `phonos_agent_messages`
- `phonos_agent_settings`

No existing table is renamed or altered.

## 4. Request flow

1. The page reports context through `PhonosAgentContext.collect()`.
2. `POST /api/agent/chats/<id>/messages` sanitises it with
   `page_context.sanitize()`.
3. `runner.run_stream()` writes the user message, builds the system prompt
   (identity, user/plan, current view, rules, tool count) and streams the
   provider.
4. Each tool call is executed against the same user scope: project access is
   checked with `get_project_assignment`/team membership, and admin status is
   read from the session user.
5. Tool results are truncated, stored as `tool` messages, and fed back to the
   model. The loop stops at `max_steps` (default 8, cap 20).
6. The browser receives SSE events and renders text, tool cards, errors and
   client actions. A `confirm_job` action opens a modal; nothing is queued
   until the user clicks **Run job**.
7. Chat storage keeps provider-reported usage only; the Usage tab aggregates it
   without estimating prices.

The SSE handler uses a dedicated DB connection (`independent_db`) because the
request-scoped connection can be closed when the streaming response starts.
`stream_with_context` keeps the request context for user/chat data, while the
stream connection is closed when the generator ends.

## 5. Context awareness

### Live 3D / sequence snapshot

The Mol* viewer and the sequence panel are part of the context, not a separate
feature. `agent-context.js` reads `Views.molecularVisualizerState` (and
`App.projectVisState`), extracts the current structure text, per-chain
sequences, selected residues, ligand and analysis, and posts the snapshot to
`PUT /api/agent/viewer-context`. The snapshot is per user, capped at 8 MB,
stored in Redis (shared by all workers, compressed) with an in-process fallback when Redis is absent; never logged, expires after one hour.

The chat carries a small summary (name, format, chain lengths, selection,
ligand). The full PDB/mmCIF and sequences are available to the model through
`read_viewer_structure`, `viewer_sequence`, `viewer_selection` and
`find_in_viewer_structure`. This is the “full access if selected” path: no
megabytes in every prompt, but the assistant can read the entire selected
object when it needs to.

The Copilot context bar above the composer shows what is attached (`3D ·
demo.pdb · A(412) · ligand ATP · 3 selected · full data attached`). The Context
tab has an attach/detach switch, a refresh button and a structure summary.

### Page probe


`agent-context.js` sends a deliberately small slice:

- `route`: `Views.current` on the SPA, or `from` on `/agent`
- `title`: page title / project name
- `entity`: open project, job or file
- `selection`: checked or selected rows
- `settings`: active tab, visible filters and search values
- `facts`: up to ten short visible statements (stat cards, row count, empty
  state, breadcrumb)

The server enforces text length, key names, control-character removal and a
4 KB cap. The prompt says to resolve “this project/job/file” against it and to
verify numbers with tools anyway.

The entity is also a tool default: `list_jobs`, `get_project`, `read_file_text`,
`propose_job` and similar tools use the open project/file when the id is
omitted.

## 6. Tool catalog (67 tools)

The catalog is grouped in the UI and exposed by `GET /api/agent/tools` with
JSON schemas. The UI can run any tool manually in the Tools tab.

**Context / account** — `get_page_context`, `get_me`, `get_usage`

**Projects** — `list_projects`, `get_project`, `get_project_members`,
`get_project_activity`, `get_project_stats`, `search_projects`

**Jobs** — `list_jobs`, `get_job`, `get_job_logs`, `get_job_artifacts`,
`read_job_output`, `get_job_queue`, `get_job_timeline`

**Bio models** — `list_models`, `get_model`, `get_model_runtime`,
`recommend_model`, `model_input_schema`, `match_models_to_input`,
`model_compatibility_matrix`, `check_model_ready`, `estimate_job_cost`

**Bio analysis** — `sequence_analysis`, `translate_sequence`,
`reverse_complement`, `find_orfs`, `structure_summary`,
`extract_structure_sequence`, `structure_ligands`, `validate_ligand`

**Live 3D / sequence** — `get_viewer_context`, `read_viewer_structure`,
`viewer_sequence`, `viewer_selection`, `find_in_viewer_structure`

**Running models** — `propose_job` (confirmation draft), `propose_pipeline`
(plan only), `summarize_job_result`

**Files / notebooks / pipelines / flows** — `list_files`, `search_files`,
`get_file`, `read_file_text`, `list_notebooks`, `get_notebook`,
`list_notebook_runs`, `list_pipelines`, `get_pipeline`, `list_flows`,
`get_flow`

**Teams / activity / support** — `list_teams`, `get_team`, `get_activity`,
`get_notifications`, `list_tickets`, `get_ticket`

**Search / actions** — `global_search`, `calculate`, `open_project`,
`open_job`, `open_file`, `open_view`, `prepare_job`

**Web (optional)** — `web_search`, `fetch_url`

The model tools use the same sources as the product:

- `Config.SUPPORTED_MODELS` for the catalog
- `helpers.model_io` for payload kinds, format detection, FASTA/structure
  parsing and the compatibility matrix
- `helpers.sequence_utils` for validation, composition, translation, GC,
  molecular weight, pI and ORFs
- RDKit (already a Phonos dependency) for ligand validation
- `helpers.paths` for safe job-output and project-file reads

## 7. Running a real bio-model job

`propose_job` validates the model, project, sequence/file, required custom
fields, then returns a `confirm_job` client action with a
draft. The chat renders a modal with model, project, input summary and
files. On **Run job**, the browser calls:

```
POST /api/agent/jobs   { "draft": { ... } }
```

The endpoint re-checks project access and delegates to the existing
`routes.api_jobs._handle_job_submission()`. That means the assistant does not
reimplement role checks, model availability, adaptive cost, output paths,
Redis queueing or socket notifications. The result is a normal job in the Jobs
tab and in `job_logs`.

`prepare_job` remains the non-writing alternative: it opens the project’s job
wizard with the model and sequence prefilled and clears nothing.

**Confirmation and auto-run.** The confirmation modal lets the user change the
project, shows the model, cost, input summary and any used files, then submits
through the normal job path. A per-chat **Auto-run** toggle (default off) grants
permission to skip the second click: only then does `propose_job` return a
signed, short-lived token, and `POST /api/agent/jobs` accepts an automatic run
only with a token matching the user, chat and exact draft. The chat then polls
`GET /api/agent/jobs/<job_id>` and renders status, input file, artifacts and
output files in a run card. A matching submitted/running job suppresses
auto-run and shows a duplicate warning; the user can still confirm manually.

## 8. Configuration (Copilot → Settings)

Settings has four admin sections:

- **Provider & model**: a provider preset or any OpenAI-compatible base URL, and
  a searchable model list fetched from the endpoint (non-chat models such as
  embeddings, TTS and image models are hidden unless "show non-chat" is ticked).
  `api.anthropic.com` uses Anthropic's native Messages API automatically
  (`phonos_app/agent/providers.py`, `llm.py`); everything else uses
  `/chat/completions`. Editing the base URL updates the provider label and the
  derived models URL (`<base>/models`). An optional *endpoint key* overrides the
  provider key.
- **API keys**: one sealed key per cloud provider (Gemini, OpenAI, Anthropic,
  OpenRouter, OpenCode Go, DeepSeek, Groq, Mistral, xAI) with Save / Test / Remove.
  The UI only ever shows the last four characters.
- **OpenCode Go**: the preset uses `https://opencode.ai/inference/go/openai/v1`
  (OpenAI Chat Completions, which serves every Go text model) and lists models from
  `https://opencode.ai/inference/go/v1/models`. Use a Console API key. Go only serves
  clients that send a stable session id, so every request carries
  `x-opencode-session` (`phonos-agent-<chat id>` for chats, `phonos-sub-<id>` for
  subagents, a random id for one-off calls). The plan's 5-hour, weekly and monthly
  limits show up as HTTP 429. Models whose `api` entry in the model list names only
  `responses` (for example `subq-savant-1.4-free`) are called through the native
  `/openai/v1/responses` endpoint, because OpenCode's translation from Chat
  Completions into the Responses API drops tool results (HTTP 400
  `input/N/output: must be string`). The model list is cached for ten minutes;
  if it cannot be read, Chat Completions is used.
- **Harness & tool calling**: tool-calling mode, max tool steps, max output
  tokens, temperature, timeout, history length, web tools, the editable
  **harness instruction** with *Reset to default*, an operator instruction and
  *Preview system prompt* (the exact assembled prompt for the open chat).
- **Endpoint profiles** and **Agent behaviour** (subagents, effort, terminal, permissions).

Key resolution for an endpoint (`settings.provider()`):

1. `PHONOS_AGENT_API_KEY` (environment override, main endpoint only)
2. the key stored on the endpoint (main settings or profile)
3. the provider key from **API keys** (`key:<provider>` rows)
4. the provider's environment variable (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
   `GEMINI_API_KEY`/`GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, `OPENCODE_API_KEY`, `DEEPSEEK_API_KEY`,
   `GROQ_API_KEY`, `MISTRAL_API_KEY`, `XAI_API_KEY`)
5. none: local hosts (localhost, private LAN, `.local`) work keyless.

`PHONOS_AGENT_BASE_URL`, `PHONOS_AGENT_MODELS_URL` and `PHONOS_AGENT_MODEL`
still override the main endpoint. Secrets are sealed with `helpers.data_crypto`
and never returned. Model lists are cached for ten minutes per endpoint and key.

### Scientific databases: keys and limits (`phonos_app/helpers/service_keys.py`)

Copilot's database tools work without keys at the public limits. Under **Copilot settings → Scientific
databases** an administrator can store one key per service for the whole server (Save / Test / Remove;
`/api/agent/db-keys`). Keys are encrypted like the model provider keys (`production/vault_crypto.py`,
rows `dbkey:<service>`), never returned, and win over the environment variable. A server without an
encryption key refuses to store them.

| Service | Environment variable | Without | With |
|---|---|---|---|
| NCBI (PubMed, Gene, ClinVar, GenBank, GEO, SRA) | `NCBI_API_KEY` | 3 requests/s | 10 requests/s |
| OpenAlex | `OPENALEX_API_KEY` | small daily budget shared per IP address | own free daily budget, ten times larger |
| Semantic Scholar | `SEMANTIC_SCHOLAR_API_KEY` | shared pool, often HTTP 429 | 1 request/s of your own |
| CORE | `CORE_API_KEY` | 10 requests/min | larger allowance |
| Crossref + Unpaywall | `PHONOS_CONTACT_EMAIL` (an address, not a key) | 1 search/s, no Unpaywall | 3 searches/s, Unpaywall PDFs |
| openFDA | `OPENFDA_API_KEY` | 1,000 requests/day | 120,000 requests/day |
| BioGRID | `BIOGRID_API_KEY` | – | required |
| OMIM | `OMIM_API_KEY` | – | required |

`agent/websearch.py` and `helpers/public_databases.py` apply this by host. Requests are spaced to the
service's limit for the whole process, HTTP 429/502/503 is retried twice with the service's `Retry-After`, and the key
is added on the wire only: over https, for the service's own host, and never for a URL the model chose
(`fetch_url`). It does not appear in tool results, error messages or redirects. The limit is per
process; several server processes share one key without knowing of each other.

The tools behind it (`agent/biodb_tools.py`) hang on the tool tree under `omics`: `omics.genes` (`ncbi_gene`,
`ncbi_search`, `ncbi_fetch`, `gene_expression`, `gene_constraint`), `omics.variants` (`clinvar_search`,
`variant_annotate`, `gwas_associations`), `omics.pathways` (`reactome_lookup`, `kegg_lookup`, `go_annotations`,
`protein_domains`), `omics.drugs` (`opentargets_search`, `clinical_trials`, `drug_label`, `bindingdb_ligands`)
and `omics.interactions` (`biogrid_interactions`, `omim_search`). KEGG's API is free for academic use only.

### Harness (`phonos_app/agent/harness.py`)

The system prompt is assembled per turn from: the **harness instruction**
(`DEFAULT_HARNESS`, or the admin's override; placeholders `{max_steps}`,
`{permission}`, `{tool_count}`, `{model}`, `{date}`, `{project}`), the **session**
block (user, date, project, DB-only model fleet snapshot of NVIDIA key / running
Model Library containers / active custom models, current page, memory, plan), the
fixed **rules** block (data integrity, prompt-injection, permissions, terminal and
web access) and the optional **operator instruction**. `GET /api/agent/harness`
returns the default, the override and a preview.

Default harness parameters (`phonos_app/agent/settings.py`): `max_steps=16` (cap
40), `max_tokens=16384`, `timeout_s=180`, `history_messages=40` (cap 120),
`temperature=0.2`, subagents `SUB_MAX_STEPS=10` with tool-free wrap-up.

### Tool calling (`phonos_app/agent/toolcalls.py`, `runner.py`)

- Arguments are parsed leniently (code fences, trailing commas, double-encoded
  JSON, stringified objects, dicts); hopeless JSON, unknown tools (with "did you
  mean"), missing required parameters (with close-key hints), enum mismatches and
  wrong types become an error *result* the model can correct; nothing runs with
  silently defaulted `{}` arguments.
- Names such as `functions.calculate` / `default_api:calculate` are normalised.
- A call that failed twice with the same arguments is blocked for the turn.
- **Tool mode** `auto` (default) starts with native function calling; when the
  endpoint answers that the model has no tool support (Ollama, OpenRouter …)
  the turn switches to the **text protocol** (`<tool_call>{…}</tool_call>`,
  `<function_call>`, Mistral `[TOOL_CALLS]`, or fenced JSON in text mode) and
  the model is remembered for the process. `native` and `text` force one mode.
- **Context compaction & recovery:** bulky older tool outputs are compacted
  proactively on long turns and reactively on context-window errors; empty
  post-tool replies receive one harness nudge; at the step limit the model gets
  one tool-free step to summarise.
- **OpenAI-compatible `max_tokens` & inline `<think>` blocks:** `max_tokens`
  (or `max_completion_tokens` for reasoning models) is sent and dropped on 400
  for strict servers; inline `<think>…</think>` blocks from local reasoning
  models (DeepSeek-R1, Qwen3, QwQ) stream into the collapsible reasoning block.
- **Bio models, Custom Models (BYOM) & Model Library:** `list_models`,
  `get_model`, `model_input_schema`, `recommend_model`, `check_model_ready`,
  `estimate_job_cost`, `match_models_to_input`, `propose_job` and
  `summarize_job_result` all work across built-in models, custom BYOM models
  (`user-model-<id>`, slug, library key or name), and Model Library entries.
  Dedicated tools (`phonos_app/agent/model_tools.py`): `list_custom_models`,
  `get_custom_model`, `test_custom_model_endpoint`, `get_custom_model_job_result`,
  `propose_custom_model_job`, `list_model_library`, `get_library_model`,
  `check_model_providers`, `get_model_deploy_status`, and admin tools
  `get_library_model_logs`, `deploy_library_model`, `manage_library_model`.
  Deep 3D & workflow tools: `analyze_structure_deep`,
  `analyze_protein_ligand_interactions`, `compare_structures_rmsd`, `compare_jobs`.
- Gemini 3 thought signatures (`tool_calls[].extra_content`) are kept and sent
  back, and index-less parallel tool calls are separated by their id.
- Anthropic thinking blocks are replayed unchanged within a tool loop; effort is
  sent as `output_config.effort`. Transient HTTP errors (408/409/429/5xx/529)
  are retried before any output streams.

## 9. UI surfaces

- **Dedicated page `/agent`**: left chat sidebar, main tabs (Chat, Models,
  Tools, Context, Usage, Settings), right context rail.
- **Right-hand panel** in the dashboard: launcher, Ctrl+Shift+A, tabs (Chat,
  Models, Chats, Tools, Context, Usage, Settings), expand-to-page button.
- **Navigation**: Tools → Copilot opens the panel; the header has a Copilot
  button; the page can be opened directly.
- **Models tab**: active bio models with accepted payloads, cost, readiness,
  input schema and an “Ask Copilot” prompt.
- **Runs tab**: recent jobs with status, model, project, cost and a live output
  card (input file, artifacts, structure/sequence output).
- **Model picker** in the composer: switch the model for the current chat; the
  choice is stored on the chat.
- **Auto-run** toggle in the composer: off by default; on makes Copilot submit
  a proposed job after a short visible countdown, with a signed token and a
  server-side check of the chat permission.
- **Tools tab**: grouped catalog with filters (All/Models/Bio/Run/Read/Actions/
  Web), schema details and a manual test form.
- **Job modal**: confirmation before any real submission, with a project
  selector, used files, cost, balance and a live output card after submission.
- **Live voice** (ported from Gimel Voice): the Live button listens hands-free. With
  the optional `voice` extra (`pip install -e ".[voice]"`: faster-whisper, PyAV,
  Piper) the server recognises (`POST /api/agent/transcribe`, raw audio body, one
  recognition at a time, 120 s / 10 MB cap, container sniffed from the first bytes)
  and speaks (`POST /api/agent/speech`, WAV, sentence by sentence with prefetch; the
  first chunk is one sentence so playback starts early). No audio or text leaves the
  machine. The page cuts an utterance on silence, and speaking over the answer
  interrupts it (echo cancellation on).
- **Phonos Voice** (`deploy/voice`, `helpers/voice_container.py`): the preferred
  speech output, a sidecar container an admin builds once with **Copilot → Settings →
  Harness & tool calling → Prepare voice** (about 1.2 GB; weights baked in and checked
  against SHA-256, no network needed at runtime). It runs **Kokoro-82M** (Apache-2.0)
  for English, Spanish, French, Italian, Portuguese and Hindi and **Piper** for German
  (Thorsten high / medium) and as a light English stand-in (LJ Speech). It exists
  because onnxruntime and espeak-ng publish no wheels for Alpine/musl or very new
  Pythons, and it keeps their GPL parts out of the Phonos process. The container
  starts on first use (or when the Speak toggle is on), `127.0.0.1` only, all
  capabilities dropped, read-only root, 1.5 GB memory limit, random token, and it is
  stopped when Phonos exits. The **Voice (Read aloud)** setting chooses: *Auto*
  (default) times each voice once per container start and uses the natural one only
  if it speaks faster than 0.7 x real time on this CPU, else the Piper voice; *Natural*
  always Kokoro / Thorsten high; *Fast* always Piper. `GET /api/agent/voice` warms the
  voice for the browser language in the background and reports the voices, the
  choice per language and the measured speeds. `PHONOS_VOICE_TTS_URL` (+
  `PHONOS_VOICE_TTS_TOKEN`) points Phonos at a sidecar elsewhere instead.
  `GET /api/agent/voice` reports what is installed. Without a server voice the page falls
  back to the browser SpeechRecognition / speechSynthesis, which may use the browser
  vendor's service. Piper voices for the in-process `[voice]` extra live in `PHONOS_VOICE_PIPER_DIR`
  (default `~/.local/share/phonos/piper-voices`, e.g. `en_US-lessac-medium` and `de_DE-thorsten-medium`; the voice matching the browser language is chosen, `python -m piper.download_voices
  --download-dir <dir> en_US-lessac-medium`); `PHONOS_VOICE_STT_MODEL` (default
  `small`) and `PHONOS_VOICE_STT_THREADS` tune recognition. A per-answer
  "Read aloud" link is always available. Gimel's opt-in Microsoft edge-tts path was
  deliberately not ported (it sends the answer text to a third party).

## 10. Security boundaries

- No arbitrary HTTP or SQL from the model. Shell commands run only in the administrator's own Phonos Shell container, each one approved in the chat (section 13).
- Tools are allow-listed and typed; arguments are parsed and validated.
- Every project/file/job read passes the same membership checks as the UI.
- Web fetch blocks loopback/private/link-local addresses, credentials in URLs,
  non-standard ports and redirects to blocked hosts; no proxy bypass.
- Page context and tool results are framed as data in the system prompt.
- No API key, password or token is exposed to the model or the browser.
- CSRF protection on every mutating endpoint.
- Chat content is per user; deleted chats are soft-deleted for the audit trail.
- Job submission is a separate, user-confirmed action, not a model write tool.

## 11. Testing and deployment

```
cd ~/Desktop/phonos
ENCRYPTION_KEY="a-secure-test-key-for-dev-use-32" \
  ./venv/bin/python -m pytest tests/test_agent_lab.py -q
node --check static/js/agent.js
node --check static/js/agent-context.js
```

Production deploy goes through the existing dev/prod split:

```
~/bin/fyrefly-sync --only phonos          # dry run
~/bin/fyrefly-sync --only phonos --apply  # owner-approved
```

The deploy script ships only git-tracked files, never `.env`, and restarts
`phonos-web`, `phonos-mrs` and `phonos-workers.target`. The assistant needs no
new Python package.

## 12. Known limits

(The limits below predate section 13; the workspace, terminal and project features there lift several of them.)

- Tool outputs are truncated to keep prompts bounded; large PDBs and FASTA
  files return summaries or the first requested characters. The live 3D
  snapshot bypasses prompt size by staying on the server and is read on demand.
- `propose_job` covers sequence-input and file-input models, but the file must
  already be a project file; it does not upload new files.
- Pipelines are planned, not submitted by the assistant; the existing pipeline
  UI remains the place to confirm multi-stage runs.
- The agent has no background scheduler and no automatic retries.
- If `GEMINI_API_KEY` is absent and no admin key is stored, the assistant
  answers with a clear configuration error instead of guessing.


## 13. Cowork features (mxgpt parity) and project scope

Phonos Copilot now follows the agent design of [mxgpt / mx-Cowork](https://github.com/mxsp/mxgpt):
endpoint profiles, subagents, memory, a writable workspace, approval-gated terminal
commands, plans and thinking effort. It also lives *inside projects*.

### Enabling it

`ENABLE_COPILOT=true|false` in the environment still decides when set. Without it,
Copilot is off for users but administrators always see the Copilot tab (with a
"setup" badge) and switch it on in **Copilot → Settings → Enable Copilot for all users**.

**Where it appears.** Once Copilot is on for a user (administrators: always, with the
"setup" badge while it is off), the dashboard shows the sidebar item and a header button
that open the right-hand panel (`Ctrl+Shift+A`; ↗ in the panel opens the full `/agent`
page), plus the project tab/button and the `.mxt` "open" badge. `PHONOS_SHOW_COPILOT=0`
hides all of these; `/agent` and its API keep working.

### Projects

Every chat belongs to a Phonos project (a "Personal" chat without project still works).

| What | Where |
| --- | --- |
| Chat transcript | `<project>/chat/<title>-<id>.mxt` — JSON (`"format": "phonos-copilot-transcript"`), rewritten after every turn, registered as a project file |
| Copilot workspace | `<project>/copilot/` — files written by Copilot or the user in the Workspace tab become project files (job inputs, downloads) |
| Database imports | `<project>/database-imports/` via `database_import` |

- Access is the project's own: anyone who can open the project can chat; only
  Project Managers / Contributors (and admins) may write. Viewers get a read-only
  workspace; archived projects are read-only.
- Tools default to the chat's project (jobs, files, models, outputs). Job outputs and
  project files are copied into the workspace with `ws_import_job_output` /
  `ws_import_project_file`; originals stay untouched.
- Every workspace write is logged in `phonos_agent_changes` (now with `project_id`)
  and can be undone compare-and-set from the Changes list.
- UI: project picker in the Copilot sidebar; a **Copilot** tab and button on every
  project page (the tab embeds `/agent?project=<id>&embed=1`); `.mxt` files in the
  project's Files have **Open in Copilot** (`/agent/transcript/<file_id>` resumes your
  chat, or imports a copy of a colleague's).

### New tools (catalog now ~105)

- **Workspace**: `ws_list`, `ws_read`, `ws_write`, `ws_edit`, `ws_search`, `ws_delete`,
  `ws_import_project_file`, `ws_import_job_output`
- **Memory**: `save_note`, `list_notes`, `read_note`, `delete_note` (pinned notes are in
  every prompt; Memory tab)
- **Terminal** (admins with Docker): `run_command`, `run_python`, `phonos_cli` — run in
  the user's Phonos Shell container with the workspace synced to `~/copilot` and back
- **Planning**: `update_plan` (live plan card), `delegate_task`, `delegate_parallel`
  (2–4 subagents with read-only tools, streamed as role cards)
- **Science**: `pubmed_search`, `pubmed_abstract`, `uniprot_search`, `uniprot_entry`,
  `pdb_search`, `pdb_entry`, `pubchem_compound`, `wiki_lookup`, `deep_research`
- **Phonos databases**: `database_list`, `database_search`, `database_import`
- **Lab maths**: `convert_units` (incl. mM↔mg/mL with MW, kcal/mol↔kJ/mol, Å…),
  `solution_calc`, `protein_extinction`, `statistics_summary` (with Welch t-test),
  `get_datetime`

### Approvals

`run_command`, `run_python` and `phonos_cli` pause the turn and show an approval card
with the exact command. The decision (`POST /api/agent/approvals/<id>`) is mirrored in
Redis so it works across Gunicorn workers. A chat can be switched to *auto* (admins only);
the server default is in Settings. Every run is written to the audit log (`agent.shell`).

### Endpoint profiles

Besides the main endpoint, admins add named OpenAI-compatible profiles (local Ollama /
LM Studio / vLLM, OpenRouter, Groq, …) with sealed keys and an optional fast model.
Each chat picks one in the composer; the orchestrator default and the agents can each use their
own endpoint and model (next section).
Thinking effort (low/medium/high) is sent as `reasoning_effort` and dropped automatically
for endpoints that reject it.

### Model routing: orchestrator and agents (`agent/routing.py`)

Two roles each get an *endpoint profile + model*, and the two may be on different providers:
the **orchestrator** (the main chat model) and the **agents** (the subagents behind
`delegate_task` / `delegate_parallel`: coder, researcher, analyst, summarizer, general).
Administrators set them under Copilot → Settings → Agent behaviour:

| Setting | Meaning |
|---|---|
| `orchestrator_profile` + `orchestrator_model` | Default for chats that pick nothing; empty profile = main endpoint, empty model = that endpoint's default model |
| `subagent_profile` + `subagent_model` | The default agent; empty profile = the chat's endpoint |
| `subagent_roles` | Optional per-role override `{"coder": {"profile": "local", "model": "qwen3:8b"}, …}` (the "Different model per agent role" list) |

The orchestrator is chosen per chat, highest priority first:

1. **The chat's own choice** — endpoint and model picked in the composer (`chat.provider` /
   `prefs.profile`, `chat.model`). Changing them on a chat always wins.
2. **The orchestrator default** — a *new* chat starts on it when the composer picked nothing
   (`POST /api/agent/chats` resolves and stores it, so later changes of the default do not move
   existing chats). "Default model" on that endpoint is the default's model. The composer can
   switch any chat to another endpoint or model at any time; a named endpoint picked last in this
   browser is remembered for the next new chat, and `POST /api/agent/chats` with `provider: "default"`
   starts a chat on the main endpoint explicitly.
3. **The main endpoint** and its `model`.

Each agent role is resolved the same way, highest priority first:

1. `subagent_roles[role]` — an entry replaces the default as a unit: a model alone runs on the
   default agent's endpoint; an endpoint alone uses that endpoint's fast model (else its model).
2. The default agent (`subagent_profile` / `subagent_model`).
3. No `subagent_model`: the endpoint's **fast model**; else, on the chat's own endpoint, the chat's
   model; else the endpoint's default model. A model id is never sent to a different provider than the
   one it was configured on — a removed profile is ignored (and clearing it from the settings also
   clears every setting that named it, with its model).
4. No `subagent_profile`: the agents follow the chat's endpoint.

The settings screen shows the effective result ("Effective for a new chat"); `GET /api/agent/config`
returns it as `routes` (labels and model ids only).

**Credentials, base URL and tool mode follow the route.** Every agent resolves its endpoint through
`settings.provider` on its own database connection: the profile's sealed key (else the provider key from
API keys, else the provider's environment variable, else keyless for local servers), its base URL and
API kind (OpenAI-compatible or Anthropic). Keys exist only inside that call: events, tool results,
stored messages, `/config` and `/settings` carry labels such as `Local · qwen3:1.7b`, never keys.
The tool-calling mode honours the **Tool calling** setting per endpoint: `text` uses the text protocol
from the first call, `native` never switches, `auto` switches an endpoint/model to the text protocol
after it rejects native tools and remembers that for this process, keyed by profile, base URL and
model (the orchestrator shares the same memory).

**Fallback.** If an agent's endpoint fails before the agent produced any text — no key, unreachable,
401/403, unknown model, rate limit, overload, timeout, 5xx — that agent retries once on the
orchestrator's route (the chat's endpoint and model; if the turn itself switched to the fallback
endpoint, that one) and streams a `subagent_notice` (`fallback: true`); its result then carries
`model`, `endpoint` and `fallback: {from, to, reason}`. If that fails too the result is
`ok: false` and `error` names both endpoints; the turn continues and the orchestrator decides.
A failure after text started streaming is reported, not repeated on another model (it would show
the answer twice). A context-length error is never retried elsewhere.

### Streaming fix

eventlet's WSGI server batches response writes until 4 KB, so SSE events used to
arrive only at the end of a turn. The chat stream now sets
`eventlet.minimum_write_chunk_size = 0` on the server environ (`agent/__init__.py`),
and JSON GETs marked `no-store` keep that header (`app.py`), so chat lists are never
served from the browser cache.

### Tests

`tests/test_agent_cowork.py` covers workspace + undo, privacy, memory, lab maths, plans,
approvals (deny/approve/auto), parallel subagents, profiles, the enable gate, shell
sync/demux, project chats + `.mxt`, viewer read-only access and database import.

## 14. Artifacts, knowledge graph, workflows and connections (Dec 2026)

Argument repair, schema validation, tool-name suggestions, the failing-call loop guard and provider
retries live in `toolcalls.py` and `llm.py` (see the harness section). This section adds:

### Context budget and turn stats (`agent/context_budget.py`, `runner.py`)

- `context_chars` (default 160 000, Settings → Agent behaviour): older whole turns are dropped
  first so tool calls and their results stay paired; a `context` event says so.
- Every `tool_result` carries `duration_ms`; the `done` event carries `stats` (tool calls, errors,
  tokens, seconds), shown under each answer.
- Keys starting with `_` in a tool result are runner side-channels and never reach the model or
  the Tools tab.

### Artifacts (`agent/artifacts.py`, table `phonos_agent_artifacts`)

`create_artifact` / `update_artifact` / `list_artifacts` / `read_artifact`. Kinds: markdown, csv,
json, svg, html, mermaid, code, pdb, cif, fasta, smiles, sdf, text. Every update is a new version
(max 50 per artifact, 512 KB each). The runner streams an `artifact` event; the chat shows a card
and the **Artifacts** tab shows list + viewer (version picker, copy, download, open, save to
workspace, refine, delete). HTML renders in `<iframe sandbox>` without scripts and SVG via `<img>`;
`/raw` and downloads are served with `Content-Security-Policy: sandbox`.

Routes: `GET /api/agent/chats/<id>/artifacts`, `GET /api/agent/artifacts[?project=]`,
`GET|DELETE /api/agent/artifacts/<uid>[?version=&download=1]`, `GET /api/agent/artifacts/<uid>/raw`,
`POST /api/agent/artifacts/<uid>/save`.

### Knowledge graph (`agent/graph.py`)

A property graph per project (`project:<id>`) or personal scope (`user:<id>`), stored in
`phonos_agent_graph_nodes` / `phonos_agent_graph_edges` (SQLite and PostgreSQL). Node keys are
`<type>:<id>` (`protein:P00533`, `compound:CID176870`, `paper:PMID…`, `job:<job_id>`).
Tools: `graph_upsert` (missing edge endpoints become stubs, props merge), `graph_query`
(search / node / neighbors depth 1-3 / shortest path / stats), `graph_import_project` (project,
jobs, models, files, pipelines, flows; idempotent), `graph_delete` (approval), `graph_cypher`.
The graph lives in the **Project page** (Graph tab, after Jobs) and in Copilot's own Graph tab. Both mount the same
view, `static/js/phonos_graph.js` (`PhonosGraph.mount(host, {projectId, onOpenJob, onOpenFile, onAsk})`, styles in
`static/css/phonos_graph.css`): force layout, pan/zoom, label filter, search, node details. On the Project page,
*Open job* / *Open file* use the normal job panel and file preview, and *Ask Copilot* switches to the project's
Copilot tab and fills its composer (a `phonos-agent-ask` message to the embedded page). A button only appears when
its callback is given, so users without Copilot see the graph without the Copilot buttons. The graph routes
(`/api/agent/graph...`) are exempt from the Copilot on/off gate because they serve project data; everything else
under `/api/agent`, including the graph *tools*, stays behind it.

**Neo4j (optional)**: Settings → Connections (admin) or `PHONOS_NEO4J_URL`, `PHONOS_NEO4J_USER`,
`PHONOS_NEO4J_PASSWORD`, `PHONOS_NEO4J_DATABASE`. Writes are mirrored as
`(:PhonosNode {scope, key, label, name, props})-[:PHONOS_REL {rel}]->()`; `graph_cypher` (administrators
only, because Neo4j holds every project's mirror) runs read-only Cypher (write clauses and admin procedures are refused, `access-mode: READ` is sent, a
`LIMIT` is added). The password is sealed with `data_crypto` and never returned.

Routes: `GET /api/agent/graph[?project=&label=&limit=&hide_labels=&hide_sources=&hide_rels=]`,
`GET /api/agent/graph/node?key=&depth=`, `POST /api/agent/graph/import`,
`DELETE /api/agent/graph` (body `{"confirm": true}`), `GET|PUT /api/agent/graph/policy`.

**Selective graph (`agent/graph_policy.py`)**: every graph scope has a small policy that decides what is
*stored* and what is *shown*. Everything is on by default, so existing graphs behave as before.

* **Selective ingest** (`ingest.labels_off`, `ingest.sources_off`): enforced in `graph.upsert`, so the project
  importer, `graph_upsert` and `graph_enrich` all honor it. Nodes of a turned-off type are not written, and
  relationships that would touch one (including stubs it would create) are skipped. Turning a *source* off
  (`phonos` = project import, `enrich` = public databases, `copilot` = assistant) blocks that writer entirely;
  `graph_enrich` then refuses before making any network request. Results report `skipped_nodes` /
  `skipped_edges`, and tool summaries tell Copilot not to retry. `graph_query` with `mode: "policy"` shows the rules.
  Saving a policy never deletes data; `PUT .../policy` with `{"prune": true}` also removes stored nodes and
  relationships of turned-off types and sources (the UI asks for confirmation).
* **Selective display** (`display.labels_off`, `.sources_off`, `.rels_off`): the default filter of
  `GET /api/agent/graph`; the `hide_*` query parameters override it for one request. It only hides things in
  the view and `stats` still describes the whole graph, so hidden types can be switched back on.

The Graph toolbar has two dropdowns of checkboxes (tick = shown / stored; a badge counts what is hidden or off):

* **Show** (instant, reversible): node types grouped by layer (Phonos project data, Proteins & genomics, Small
  molecules, Literature, plus any other type found in the graph), relationship types and *Added by*; *All* / *None*
  per long list, *Save as default* and *Show all* in the footer.
* **Store**: every node type by layer and the sources; *Also delete stored data of turned-off types* is a separate
  box (with a confirmation); *Save storage rules* applies it. Changing storage rules needs write access to the project.

Menus close on an outside click or Escape, and opening one closes the other.

### Workflows and platform access

- `workflow_status` and `GET /api/agent/workflows[?project=]`: pipelines and flow runs with
  progress, jobs by status. The **Workflows** tab refreshes every 15 s while open.
- `platform_status` and `GET /api/agent/connections`: Copilot endpoint, profiles, Docker/Shell,
  model containers (admins), graph backend, science providers (key present + source, never the
  value). Admin-only read tools `list_containers` and `container_logs`.
- Keys are still set only in the UI (Server Settings → Providers, Copilot Settings); the system
  prompt tells the model never to ask for keys in the chat.

### Tests

`tests/test_agent_platform.py` (context budget, artifact lifecycle and sandbox headers, runner
events and stats, graph upsert/query/path/import/access, Cypher guard, connections).

## 15. Artifact integration and lab tools (Dec 2026)

Nine more tools (catalog now 130) connect artifacts with jobs, the workspace, the project and the
graph. Modules: `agent/artifact_tools.py`, `agent/lab_tools.py`, pure helpers `agent/tabular.py`
(CSV engine) and `agent/charts.py` (SVG charts). Every artifact a tool creates streams to the chat as
an `artifact` event; a tool may return one (`_artifact_event`) or several (`_artifact_events`).

| Tool | What it does | Flags |
|---|---|---|
| `artifact_from_job` | Job output (PDB/CIF/FASTA/CSV/JSON/SDF/SMILES/text) → artifact of the matching kind; job id, model and file name in the version note. Default output: structure first. | mutates |
| `artifact_from_workspace` | Workspace text file → artifact (kind from the extension). | mutates |
| `save_artifact_to_project` | Artifact version → `<project>/copilot/artifacts/<file>`, registered in `files` (job input, quota, undo in Changes). Needs a project chat or `project_id` and a writable role. | mutates |
| `artifact_diff` | Unified diff between two versions (default previous → latest) or two artifacts; `save=true` keeps it as a `diff` code artifact. | read |
| `table_query` | Filter / select / group by + count, sum, mean, median, min, max, std, distinct / sort / limit over a CSV artifact or workspace CSV/TSV; `save_as` stores the full result as a CSV artifact. | read (subagents may query, not save) |
| `make_chart` | Bar, line, scatter or histogram as an SVG artifact from inline data or a CSV (artifact or workspace). Text is escaped, no scripts; own background with light and dark palettes (`prefers-color-scheme`). | mutates |
| `compare_jobs` | 2-5 jobs side by side: status, model, runtime, outputs, numeric metrics from JSON outputs and the mean CA B-factor of PDB outputs → Markdown or CSV artifact. | mutates |
| `cellgemma_predict` | One CellGemma prediction through the Studio relay (`api_cellgemma.build_request` / `call_predict` / `enrich`, same URL resolution); saves a CSV of all genes and a Markdown summary. Clear error when no server is connected; timeout capped at 600 s. | mutates |
| `graph_enrich` | UniProt facts for `protein:<accession>` (+ `ENCODED_BY` gene and `HAS_STRUCTURE` PDB nodes) and PubChem facts for `compound:CID<n>` / `compound:<name>`, merged as props (`enriched_at`). Without keys: up to 10 unenriched Protein/Compound nodes. | network, mutates |

`delegate_task` / `delegate_parallel` take `save_as_artifacts: true`: each successful subagent answer
is stored as a Markdown artifact (title `<Role>: <task>`). Subagents run with
`extras["subagent"] = True`, and `artifact_tools.new_artifact` refuses to create artifacts for them.
The harness rules mention the new tools in two short lines.

Tests: `tests/test_agent_artifact_tools.py` (CSV engine, SVG escaping and validity for all chart
types, job/workspace → artifact with provenance and access checks, project file registration and the
viewer role, diffs, table queries, charts from tables, job comparison, CellGemma with and without a
server, graph enrichment with mocked UniProt/PubChem, delegation → artifacts).

## 16. Harness v3: model calling, long-horizon work, sandbox, browser (Dec 2026)

Four outside-view reviews (model calling, long-horizon reliability, code execution and browser,
system prompt and tools) shaped this round. What changed:

### Model calling (`agent/llm.py`, `providers.py`)

- OpenAI-compatible requests send `max_tokens` (or `max_completion_tokens` for reasoning models,
  with automatic retry without either when an endpoint rejects them). Usage is normalised to
  `input/output/cache_read/reasoning_tokens` for both APIs.
- Anthropic prompt caching: `cache_control` breakpoints on the system prompt, the last tool and the
  last message (max 4). The system prompt puts the stable parts first and the per-turn session block
  last so the prefix stays cacheable. A `cache_control` 400 is retried without markers.
- Retries honour `Retry-After` / `retry-after-ms`, use jittered backoff with a total-wait cap, never
  retry auth / context / tools-unsupported / not-found errors, and retry a mid-stream drop once when
  no text had streamed yet.
- The wrap-up step at the step limit keeps the tool definitions and sends `tool_choice: none`
  (Anthropic rejects tool_use history without tools).
- Tool calls cut off by the output limit (`finish_reason=length` / `stop_reason=max_tokens` with
  unparseable arguments) are flagged `truncated` and never executed; the model is told to retry
  with smaller arguments.
- **Fallback endpoint** (`fallback_profile`, `fallback_model`): on overload, rate limit, timeout or
  5xx the turn switches once to the fallback; provider-specific `_raw` thinking blocks are dropped.
  This is for the orchestrator; agents have their own fallback (see Model routing).
- A context-length error halves the in-turn budget, compacts history and retries.

### Long-horizon work (`agent/feedback.py`, `context_budget.py`, `runner.py`, `store.py`)

- History is loaded by **user turns** (`history_turns`, default 8), so a long tool loop never cuts a
  turn in half. Inside a turn, `compact_turn` elides old tool results (keeping a head excerpt and a
  note) once the turn exceeds its budget; the newest six messages stay intact.
- **System feedback**: `TurnMonitor` watches every step and, when something goes wrong, appends a
  `[harness] System feedback (from Phonos, not from the user)` message and streams a
  `harness_feedback` event. Signals: identical results repeated, a job polled without progress,
  several different failing calls, an error streak, steps without new information, two steps left,
  context above 75 %, and a plan not updated for six steps. Notes are throttled.
- Every tool error carries an `error_kind` (`invalid_args`, `truncated`, `unknown_tool`,
  `blocked_repeat`, `denied`, `timeout`, `not_found`, `permission`, `unavailable`, `tool_crash` …)
  and a recovery hint; truncated tool output says how much was shown and how to narrow it.
- **Auto-continue** (`auto_continue`): an answer cut off by the output limit continues up to twice.
- An open plan gets one reminder before the turn ends. At the step limit the wrap-up answer follows
  Done / Findings / Remaining / Next, is stored as a **checkpoint** and shown in the next turn's
  system prompt ("Unfinished work from the last turn"); `done` carries `can_continue`.
- `max_steps` may go up to 60; subagents get 8 steps and a forced tool-free last step.

### Deferred tool loading (`agent/tools.py`)

With `tool_loading = deferred` (default) each request carries the core tools plus the **packs**
(research, bio, 3d, graph, collab, browser, admin) that the prompt or page suggests or that earlier
turns loaded (`tools_loaded` pref). `tool_search` finds and loads more packs; calling a deferred tool
by name loads its pack automatically. `all` restores the old behaviour.

### Sandboxed code execution (`helpers/sandbox_container.py`, `deploy/sandbox/`)

`exec_backend = sandbox` (default) runs `run_command`, `run_python` and the new **`python_session`**
in a per-user container `phonos-sbx-u<id>` built from `deploy/sandbox` (Python 3.12 with numpy,
pandas, scipy, matplotlib, seaborn, Biopython, RDKit, scikit-learn, statsmodels …):

- no network (`NetworkMode: none`) unless `sandbox_network` is on (bridge, never host — note that a
  bridge can still reach the Docker host, so keep it off unless needed);
- no Phonos token or URL in the environment; read-only root filesystem, `/tmp` tmpfs, the workspace on
  a volume at `/home/phonos`; all capabilities dropped, `no-new-privileges`, uid 1000, memory, CPU and
  PID limits; idle sandboxes are removed after 30 minutes.
- The image builds in the background on first use (the tool answers "being prepared").
- `python_session` keeps variables between calls (a REPL server over a Unix socket,
  `deploy/sandbox/repl.py`), echoes the last expression and saves matplotlib figures automatically.
- New PNG/JPEG/SVG/CSV files from a run become artifacts (new artifact kind `image`, strict
  `data:image/(png|jpeg|webp);base64` only).
- `phonos_cli` always uses the Phonos Shell; `exec_backend = shell` restores the old behaviour.

### Integrated browser (`agent/browser.py`, `helpers/browser_container.py`, `deploy/browser/`)

`browser_enabled` (off by default, needs web tools) adds `browser_open`, `browser_snapshot`,
`browser_click` (approval), `browser_type` (approval), `browser_scroll`, `browser_back`,
`browser_screenshot` (image artifact) and `browser_close`. A Playwright sidecar keeps one browser
context per chat and checks **every** request the page makes: public addresses on ports 80/443 only
(blocked requests are reported). Snapshots list numbered interactive elements that click/type address.
Run it managed (Phonos builds and starts `phonos-browser` on its own bridge network, control port on
127.0.0.1 with a random token) or point `PHONOS_BROWSER_URL` / `PHONOS_BROWSER_TOKEN` at a
docker-compose service built from `deploy/browser`.

`fetch_url` was hardened too: every resolved address must be public (IPv4-mapped, 6to4 and Teredo
included), the connection is pinned to the checked IP when no proxy is used, redirects are checked
again, the main content is extracted, PDFs are read with pypdf, and `offset` pages through long text.

### New analysis tools (`agent/analysis_tools.py`, bio pack)

| Tool | What it does |
|---|---|
| `align_sequences` | Global/local pairwise alignment (BLOSUM62 for protein): identity, similarity, gaps, coverage, alignment text. |
| `structure_compare` | Superimpose two structures on paired CA atoms: RMSD, TM-score and GDT_TS approximations, largest deviations, sequence identity. |
| `structure_contacts` | Ligand pocket residues, H-bond candidates and clashes, or the residue interface between chains. |
| `molecule_similarity` | RDKit Morgan fingerprints: ranking against a query, similarity matrix, diversity, SMARTS matches. |

`ws_search` gained `regex`, `glob`, `context_lines`, `case_sensitive` and `limit`.

### System prompt (`agent/harness.py`)

The default harness was rewritten around how to work: plan and verify, long multi-step work with
checkpoints, how to treat `[harness]` feedback and error kinds, running bio models, and answer style.
Part order: harness, rules, tools (loaded packs), operator, protocol, session (last, for caching).

### Settings

Copilot → Settings → Harness & tool calling has the new controls: history turns, fallback profile and
model, code execution backend, tool loading, integrated browser, sandbox network and auto-continue.

### Tests

`tests/test_agent_longhorizon.py` (payloads, usage, caching, retries, compaction, feedback,
continuation, truncated calls, fallback, context retry, deferred packs, settings),
`tests/test_agent_model_routing.py` (settings validation, orchestrator/agent precedence with two
providers, credentials per route, tool mode per endpoint, agent fallback, no keys in output),
`tests/test_agent_sandbox.py` (container lock-down, background build, reaping, no token, REPL state,
figure artifacts), `tests/test_agent_browser.py` (sidecar guard, container isolation, tool shaping
and approvals, IP rules, pinned fetch, redirects, PDFs), `tests/test_agent_analysis.py`.

## 17. Notebook connection, live platform vision and explicit start (Dec 2026)

### Copilot in the Notebook IDE (`agent/notebook_tools.py`, `socket_handlers_notebook.py`)

Copilot is now on the notebook page too (launcher bottom right). It sees the open notebook, the selected
cell (id, index, first 300 characters), the kernel state and which cells show errors (`agent-context.js`
→ `page_context`). Error outputs have an **Ask Copilot to fix** button.

| Tool | What it does | Flags |
|---|---|---|
| `notebook_read` | Cells with their **live** outputs (the kernel session's replay buffer, i.e. what the user sees after their last runs) or the saved ones; stdout, results, errors (ANSI removed), plots attached as images. | read |
| `notebook_edit` | insert / replace / delete / move cells. A history commit (`copilot_edit`) is made first, so Notebook → History restores the previous version; every open tab reloads the cells at once (`notebook:copilot_edit`), so no stale autosave undoes the edit. | approval, mutates |
| `notebook_run` | Runs one cell in the notebook's **running** kernel through the same dispatch as the Run button (`_dispatch_kernel_cell`): the output appears live in the user's notebook, and the tool returns it (waits up to `timeout_s`). Copilot never starts a kernel. | approval, mutates |

Write access follows the IDE (owner, Project Manager, Project Contributor). The output listeners start
on the first Copilot run even when no tab is open (`_ensure_kernel_listeners`).

### Live platform vision (`agent/live_view.py`, `agent-context.js`)

- The page posts its (sanitised, 4 KB) context to `PUT /api/agent/page-context` whenever it changes.
  **`see_page`** reads it: Copilot can look again mid-task and notice what changed.
- `see_page(capture=true, what=viewer|plot|chart|auto)`: the page sees the `tool_call` in the chat stream,
  renders a picture (Mol*'s screenshot renderer for the 3D viewer, the selected cell's figure, the largest
  canvas/SVG chart), downsizes it (≤ 1280 px) and posts it to `POST /api/agent/page-capture`; the tool
  waits up to 8 s. Captures must be real PNG/JPEG/WebP (magic bytes), expire after 5 minutes.
- **Images in tool results.** Tools may return `_images`; the runner attaches them to the model's view of
  the tool result (never stored in the chat history): Anthropic gets image blocks inside `tool_result`,
  OpenAI-compatible endpoints a user message with `image_url` parts after the tool batch. At most the 4
  newest images per request. Sources: `notebook_read` / `notebook_run` plots, `browser_screenshot`,
  sandbox figures (`run_python`, `python_session`), `see_page` captures.
- Setting **Vision** (`vision`: auto/off). An endpoint that rejects images is detected from the error,
  remembered for the process, and the step is retried without them.

### Explicit start (`helpers/autostart.py`)

Nothing of Phonos runs unless someone started it or put it in autostart: every Phonos container uses
Docker restart policy `no`; Phonos starts the containers in its autostart list (and Model Library
deployments marked autostart) when Phonos starts; the launcher never re-deploys missing models; the
Copilot sandbox and browser images are built only when an admin presses *Prepare*; the sandbox and
browser containers stop with Phonos. Details: `deploy/models/README.md` → *Explicit Start*.

### Tests

`tests/test_agent_notebook.py`, `tests/test_agent_vision.py`, `tests/test_autostart.py`.


---

## Project Coworking (`v1.9.220`): Direct Project Chat `@copilot` & Graph Auto-Map

### Direct Project Chat (`@copilot` & Reference Images)
Project members can collaborate in real time inside each project's **Chat** tab (with an inside-project `[ Chat | Copilot ]` toggle and a `Full Window` dedicated Team Chat view at `/dashboard#chat/project/<id>`):

- **Endpoints (`phonos_app/routes/api_messages.py`)**:
  - `GET /api/projects/<project_id>/chat/context` — Returns project members (for `@member` autocomplete), project files (for `Project File` references), and `@copilot` readiness status.
  - `POST /api/projects/<project_id>/messages/upload` — Uploads reference images/files into project-scoped attachment storage, returning safe tokens and preview URLs without exposing server filesystem paths.
  - `GET /api/projects/<project_id>/messages/uploads/<filename>` & `GET /api/projects/<project_id>/messages/attachments/<attachment_id>` (`?thumb=1`, `?download=1`) — Authenticated project-member serving with `X-Content-Type-Options: nosniff`.
  - `POST /api/projects/<project_id>/messages` — Stores member messages with optional `attachments`, `file_id` project file references, `parent_message_id` replies, and triggers `_generate_project_copilot_reply` whenever `@copilot` is mentioned (or `invoke_copilot=True`). Attached reference images are forwarded as multimodal vision inputs when the configured Copilot LLM supports vision; if no LLM key is configured, a project-grounded fallback reply is posted.
- **Real-Time SocketIO (`phonos_app/socket_handlers.py`)**: Authenticated `join_project`, `leave_project`, and `project_chat_typing` events broadcast new messages, Copilot replies, reactions, and typing indicators to `project_<id>`.

### Project Knowledge Graph Auto-Map
- **Endpoint**: `POST /api/agent/graph/auto-map` (`phonos_app/agent/router_extra.py` → `auto_map_project` in `phonos_app/agent/graph.py`).
- **Deterministic Extraction + Optional LLM Enrichment**:
  - Imports core Phonos project entities (`Project`, `File`, `Job`, `Model`) plus `Member` and `Notebook` nodes (`source="auto_map"` in `phonos_app/agent/graph_policy.py`).
  - Parses PDB/mmCIF headers, chains, resolution, non-solvent `HETATM` ligands, and `REMARK` literature IDs; FASTA UniProt accessions, proteins, genes (`GN=`), and organisms (`OS=`); SMILES/ChEMBL/PubChem compounds; PMID/DOI/arXiv citations across files, jobs, journal entries, and Project Chat messages; and job input/output/chaining edges.
  - Optionally runs an LLM semantic pass (`use_ai=true`) when a Copilot provider is configured.
- **UI**: Triggered via the **Auto-Map** button in `static/js/phonos_graph.js` (Project → **Graph** tab).
- **Tests**: Covered by `tests/test_project_coworking.py` and `tests/test_graph_policy.py`.

---

## 18. Phonos Pandora: Harness², Helios, Scientific Teams, Campaigns & Model Access (Dec 2026)

Discovery Copilot is now branded **Phonos Pandora** across `/agent` and the sidebar, adding four major subsystems (see [`docs/pandora-harness.md`](./pandora-harness.md) for deep technical details):

### Harness², Backpropagation Judge & Deterministic Verifier
- **Deterministic Scientific Verifier (`agent/verifier.py`)**: Runs with zero LLM tokens before the hindsight review and on Team Lead deliverables, auditing identifier provenance (`PMID`, `DOI`, `PDB`, `UniProt`, `ChEMBL`, `CID`, `NCT`, `job_id`, `art_`), RDKit SMILES validity + PAINS alerts, mutation wild-type residue indices against fetched sequences, `job_logs` status reconciliation, epistemic overclaims, and calibration controls.
- **Hindsight (Backpropagation) Reviewer (`agent/hindsight.py`)**: A dedicated second model reviews finished turns backwards (`output → evidence → steps → request`) with injection defense, audit-retry on bare approvals, wrap-up review, and answer fingerprinting.
- **Harness Lessons & Prompt Proposer (`agent/lessons.py`, `agent/harness_edit.py`, `scripts/propose_harness.py`)**: Recurring generalizable lessons persist in `phonos_agent_lessons` (global + project-scoped via `record_project_lesson`) and are injected as bounded advice. Admin endpoints:
  - `GET /api/agent/harness/lessons` — List stored & active lessons.
  - `DELETE /api/agent/harness/lessons[/<lesson_id>]` — Clear one or all lessons.
  - `POST /api/agent/harness/propose` — Read-only Harness² Propose–Probe–Compose candidate prompt diff preview (CLI: `python3 scripts/propose_harness.py --propose [--probe] [--apply]`).
- **Thinking-Model & Tool-Calling Hardening (`agent/llm.py`, `agent/runner.py`, `agent/toolcalls.py`)**: Preserves `reasoning_content` across active-turn tool loops, handles parallel tool-call index collisions and leaked DSML tags, parses JSON-string nested objects and grouped numbers, and enforces `math.isfinite` and enum validation.

### Helios Parallel Session Visualizer (`agent/helios.py`)
- Dedicated parallel visualizer agent that renders a live, versioned, pure HTML5 + CSS3 + inline SVG session canvas (no `<script>`, no external URLs, safe inside `<iframe sandbox="">`).
- Configurable modes (`auto`, `always`, `off`); in `auto` mode, yields cleanly when the orchestrator creates its own primary visual artifact or calls `helios_control`.
- On-demand endpoint: `POST /api/agent/chats/<chat_id>/helios`.
- Versioned artifact comparison endpoint: `GET /api/agent/artifacts/<uid>/diff`.

### Long-Horizon Scientific Campaigns & 3-Tier Hierarchical Teams
- **Hierarchical Teams (`agent/teams.py`, `agent/routing.py`, `agent/session_graph.py`)**: Principal Investigator (Tier 0) charters persistent specialist Team Leads (Tier 1: `literature_lead`, `modeling_lead`, `analysis_lead`, `genomics_lead`, `red_team_lead` routed to an independent model family when available) via `spawn_team_lead`, `spawn_team_parallel`, and `message_team_lead`. Team Leads work in an isolated staging jail (`teams/<lead_id>/`, promoted via `promote_team_files`) and may spawn Tier-2 read-only leaf subagents (hard depth cap = 2).
- **Discovery Tool-Collection & Validation Gate (`agent/discovery.py`)**: Core read-only `discovery_validation` tool with `action=collect|validate|charter|full`. `collect` returns the six-lane discovery evidence plan (cross-entity retrieval, disease-vs-aging/senescence dual lens, structure/affinity, safety/off-tumor/ADMET, literature/trial precedent, adversarial verification) with exact Phonos tools, external sources (Open Targets, cBioPortal, GTEx/HPA, HAGR/GenAge/CellAge/LongevityMap, Open Genes, Aging Atlas, SenMayo, ClinicalTrials.gov v2, PubMed, Boltz-2/OpenFold3/Chai-1, ADMET-AI), required evidence and example calls. `validate` audits a dossier with the deterministic verifier, lane coverage and license provenance and returns `VERDICT: PASS | CONDITIONAL | VETO` plus next calls. Paired with the new `discovery_lead` Team Lead, `validator` Tier-2 subagent role, `red_team_lead` hardening, the `discovery_target_safety_aging` playbook and a TurnMonitor `discovery_gate` nudge.
- **Compaction-Proof Campaign State (`agent/campaign.py`, `agent/playbooks.py`)**:
  - **Shared Scientific Blackboard** (`blackboard_post`, `blackboard_read`) with automatic high/critical peer update injection.
  - **Candidate, Control & Dead-End Ledger** (`ledger_record`, `ledger_query`, `pareto_rank`) with `L1..L5` epistemic tiers and non-dominated Pareto front ranking.
  - **Branching Hypothesis Tree** (`hypothesis_add`, `hypothesis_update`, `hypothesis_tree`) with pre-registered `kill_criterion` rules.
  - **Phase Milestones & Park-and-Wake** (`campaign_start`, `campaign_milestone`, `campaign_park`) that automatically resume chats via `msgqueue` when queued bio-model jobs finish.
  - **Dynamic Scientific Playbooks** (`load_playbook`): `protein_binder_design`, `hit_to_lead_small_molecule`, `regulatory_genomics_vus`, `enzyme_stability_engineering`, and `systematic_literature_synthesis`.

### LLM Access Controls, Custom Model Aliases, User Profile & Sandbox Management
- **Non-Admin Model Allowlist (`agent/llm_access.py`)**: Restrict non-admin model selection in **Settings → Pandora → Models for users** while always preserving the admin orchestrator default.
- **Custom Model Aliases (`agent/model_aliases.py`)**: Admin-managed `alias:<slug>` pointers (e.g., `Smart`, `Fast`, `Judge`, `Helios`) resolved across orchestrator, subagents, hindsight judge, and Helios; non-admins see redacted labels only.
- **Research Profile Context (`helpers/welcome_profile.py`, `routes/api_welcome.py`)**: First-login welcome wizard stores role, field, references, and `pandora_mode` / `submit_mode` preferences and injects them into Pandora strictly marked as data, never instructions.
- **Sandbox Container Lifecycle Route**: `POST /api/agent/runtime/sandbox/<deploy|remove>` (admin-only).

### Tests
`tests/test_agent_discovery_gate.py`, `tests/test_agent_hindsight.py`, `tests/test_agent_lessons.py`, `tests/test_agent_subagent_compose.py`, `tests/test_agent_harness_hardening.py`, `tests/test_harness_propose.py`, `tests/test_pandora_upgrades.py`, `tests/test_agent_helios.py`, `tests/test_agent_scientific_teams.py`, `tests/test_agent_model_utilization.py`, `tests/test_llm_access.py`, `tests/test_welcome_profile.py`.

### Project research registry

The journal tool pack includes four registry tools in a project chat. The project is taken from the chat scope. The browser provides the selected record ID, type and revision. The server verifies project membership and handles all reads and writes through the same registry service as the dashboard.

| Tool | Purpose |
| --- | --- |
| `registry_search` | Search saved records by text or type, 25 matches per page. |
| `registry_get` | Inspect a specific revision and current connections. An explicit preview returns up to ten rows and twelve columns of raw worksheet text. |
| `registry_stats` | Summarize numeric literals across one saved column. Report excluded blanks, formulas and other text. |
| `registry_save` | Create or revise a sample or experiment in a writable project. Edits require the current revision. The harness applies the configured approval policy. |

The registry holds shared records. Use the research journal for hypotheses, decisions and interpretation. Reference the registry ID and revision when recording a conclusion. Save worksheet snapshots through [Analytics](analytics.md#save-an-analysis).
