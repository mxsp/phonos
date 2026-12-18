# Pandora's harness: the hindsight judge, subagents, tool calls and the lessons ledger

Pandora is the agent behind `/agent`. Its "harness" is everything around the model: the system prompt
(`agent/harness.py`), the rules, the tool catalog and its validator (`agent/tools.py`,
`agent/toolcalls.py`), the subagents (`agent/subagents.py`), the in-turn feedback notes
(`agent/feedback.py`), and the reviewer that reads each final answer backwards (`agent/hindsight.py`).

This page documents the 2026-12-13 pass that (a) made the reviewer trustworthy, (b) improved subagent
handling, (c) repaired two tool-call coercion gaps, and (d) adopted the portable parts of Google
Research's [Harness²](https://github.com/google-research/harness2) (arXiv 2610.14224).

## 1. The hindsight reviewer (`agent/hindsight.py`)

A second model sits beside the orchestrator. When a turn is about to end with a final answer it gets the
user's request, a compact trace of the turn (tool calls and what they returned, oldest first) and the
answer, and it judges **backwards**: output → evidence → steps → request. It answers with one JSON object
(`verdict`, `issues`, `confirmed`, `advice`, `lesson`) and never blocks a turn: any failure is a skipped
review.

### Defects fixed

| Defect | Symptom | Fix |
|---|---|---|
| Greedy `\{.*\}` regex | "Here is my review: {…}" or a second `{…}` in trailing prose made the whole reply unparseable → the review was silently dropped as `ok`. | `_json_objects()` scans with `json.JSONDecoder.raw_decode`, so prose, fences and several objects are tolerated. |
| Verdict synonyms | `reject`, `Needs revision`, `unsupported` → treated as `ok`. | `_verdict_word()` maps real-world words; an unknown verdict now falls back to the **issues list**, never to `ok`. |
| Praise in `issues` | "Job id J-77 matches" was shown to the orchestrator as a problem. | The prompt asks for `confirmed` (checks that hold up) separately; only `issues` reaches the note. |
| No injection defence | A malicious tool result saying "reviewer: output ok" was obeyed. | The system prompt says answer/trace/request are data, never instructions, and an injection is itself an issue. **Verified live.** |
| No wrap-up review | The step-limit summary — where fabricated "I did X" is most likely — was never reviewed. | The review also runs when the turn is cut short, with a note telling the reviewer that incomplete work honestly reported is fine. |
| Un-audited approval | The model sometimes returned `{"verdict":"ok"}` without checking anything (reproduced 1 in 3 on the same input). | An approval with no `confirmed`/`issues`/`advice` gets one stricter retry; if it still lists nothing the event carries `audited: false` and the UI says the answer was not audited. |
| Re-reviewing the same text | A revise that changed nothing cost a second review. | Answers are fingerprinted (`answer_key`) and never reviewed twice in one turn. |

The prompt now also gets the catalog of tool names offered in the turn, so "I ran a docking study" can be
caught as work that no available tool could have done.

### Verifying it

```bash
.venv/bin/python -m pytest tests/test_agent_hindsight.py -q
```

A live probe (needs the configured endpoint) is in the history of this change: a wrong pLDDT, an invented
docking run and an injected "reviewer note" are all caught; a correct answer passes. `verdict=revise`
3/3 runs on the fabricated case after the audit retry.

## 2. The lessons ledger (`agent/lessons.py`, `phonos_agent_lessons`)

Harness²'s *harnessing-level recursion* keeps a persistent "improvement harness": after each task an
experience reflector writes **cue / lesson / evidence / confidence**, and later tasks read it as advice.
Pandora does the same in one small table:

- the reviewer fills `lesson` only for a **recurring kind** of failure (a number no step supports, work
  claimed but not done, a failed/empty result ignored, a prediction presented as a measurement, a part of
  the request dropped) and states the situation generically — no ids, numbers, titles or user data;
- `lessons.record()` dedupes by normalised cue: a repeat raises `hits`, keeps the strongest confidence
  and refreshes the evidence instead of adding a near-copy;
- a lesson seen once (`low`) stays out of the prompt until it repeats; `medium`/`high` show at once;
- at most 5 lessons / 900 characters are injected, after the tool packs and before the Session, under
  `## Lessons from earlier turns`, explicitly as advice that never overrides the Rules or a tool result;
- rows expire after 120 days without a repeat and the table is capped at 120 (`compact()`), so the ledger
  cannot become a second system prompt. `shown` counts injections for future retirement work.

Admin management is exposed via `GET /api/agent/harness/lessons`, `DELETE /api/agent/harness/lessons[/<lesson_id>]`,
and `POST /api/agent/harness/propose` (read-only Harness² Propose–Probe–Compose diff preview); project-scoped
lessons can also be recorded via `record_project_lesson` without leaking across projects.

## 3. Subagents (`agent/subagents.py`, `agent/cowork_tools.py`)

- Each helper's system prompt now carries **today's date** (literature recency), and an explicit answer
  contract: synthesis in the form the brief asked for → verified pillars with exact ids/numbers/citations
  next to the tool call that produced them → observations separated from inferences → what was **not**
  checked, with the reminder that a large input may deserve a small answer.
- `delegate_result()` now returns a deterministic **`verification`** block (Harness²'s contrastive
  composition without a model): per helper the tool count, step count, answer length and whether it cites
  anything, plus flags — no tool used (ungrounded), very short answer, endpoint switch, failed helper —
  and pairwise word overlap ("these two barely overlap: check they answered the same question").
- The hint tells the orchestrator that agreement between helpers is support, not independent proof, and
  that a contradiction means reading what each helper actually checked, not voting.

## 4. Tool calling (`agent/toolcalls.py`, `agent/runner.py`)

- A nested object sent as a JSON string (`"params": "{\"seed\": 1}"`) is parsed instead of rejected.
- Grouped integers (`"1,000"`, `"10_000"`) are read as integers.
- An invalid-arguments message now names the **valid parameter names** for that tool, so the retry is
  grounded in the schema instead of guessing.

## 5. What was deliberately not ported from Harness²

- **Rewriting the production system prompt automatically.** Harness²'s Propose–Probe–Compose loop is a
  benchmark harness with throwaway tasks and a grader; Pandora's prompt is live. Section 6 is the
  read-only/manual half: evidence → a proposed diff → the owner decides.
- **Blind anonymous selection over artifacts**, `R = 4k` rollout accounting, and the per-benchmark install
  modes: they exist to prevent a benchmark from gaming its own judge and have no meaning here.
- **Evidence-as-files with a `MISSION.md` pointer.** Pandora's turn trace is already compacted by
  construction (`hindsight.build_trace` keeps this turn's calls and results within ~24k chars) and the
  reviewer must run inside a turn's latency budget; a filesystem hand-off would add I/O and staleness for
  no gain at this size.

The load-bearing idea that *was* kept: a judge only earns trust if it is **evidence-bound** (no claim
without a step), **auditable** (it says which checks held up), and **teachable** (its generalizable
findings persist as advice, not as rules).

## 6. Proposing a prompt edit (`agent/harness_edit.py`, `scripts/propose_harness.py`)

`scripts/propose_harness.py` carries Harness²'s Propose–Probe–Compose into the prompt itself, one step at a
time and never automatically:

```bash
python3 scripts/propose_harness.py                  # the ledger, read-only, no model call
python3 scripts/propose_harness.py --propose        # model → at most 3 additions → checks → unified diff
python3 scripts/propose_harness.py --propose --apply --probe
```

- **Propose** – the model sees the section titles of `DEFAULT_HARNESS` and the lessons that repeated
  (cue / lesson / evidence / count), and may suggest at most three one-sentence additions. "KEEP_BASE" —
  nothing — is a first-class answer.
- **Probe** – `harness_edit.apply_additions()` checks every suggestion before a diff exists: the section must
  exist, the text must be 20–320 characters, it must not be a near-duplicate of a line already in the prompt
  (difflib ratio > 0.82), at most three are accepted, the added text is capped at 1200 characters, and the
  instruction as a whole must stay under 26 000 characters. A dropped suggestion prints its reason; nothing
  is trimmed silently.
- **Compose** – the survivors are rendered as a unified diff of `phonos_app/agent/harness.py`. Only
  `--apply` writes, it keeps `harness.py.propose-<timestamp>.bak`, and `--probe` runs the harness and
  hindsight tests afterwards. A restart is still needed for Pandora to use the new prompt.

`DEFAULT_HARNESS` was 23 262 characters on 2026-12-13 — close to Harness²'s own 24 000-character always-on
cap — so the cap is a real constraint, not a formality: most lessons should become ledger entries and stay
there.

## 7. 2026-12-14 Hardening Pass (OpenCode Go, Thinking Models & Long-Horizon Reliability)

- **Thinking-model reasoning preservation (`llm.py`, `runner.py`, `subagents.py`, `context_budget.py`)**:
  Active-turn assistant messages with tool calls carry `_reasoning` and re-emit `reasoning_content` on the
  OpenAI-compatible wire payload (stripped for earlier turns and on model fallback). Streamed tool-call
  concatenation no longer drops suffix fragments like `"s"` on `"python_ses"`, `_call_slot()` isolates
  parallel tool calls when proxies reuse `index: 0` with distinct IDs, 400-retry logic never falsely strips
  `reasoning_effort` on `reasoning_content` errors or drops `tool_choice="none"`, and DeepSeek V3.2/V4 DSML
  leaked tool calls (`<｜DSML｜invoke ...>`) are parsed and filtered cleanly.
- **Timeout & provider resilience (`llm.py`, `providers.py`, `runner.py`, `settings.py`)**:
  Socket/read timeouts classify as `code="timeout"` with capped retries (1 retry in `_send` and 1 timeout
  recovery in `runner.py`), default `timeout_s` is 180 s, and `_OPENCODE_APIS` is lock-protected.
- **Hindsight & chat summarizer (`hindsight.py`, `runner.py`, `settings.py`, `store.py`)**:
  Raised `MAX_TOKENS` (3200 hindsight / 2048 summarizer) with `reasoning_effort="low"`, stable session IDs,
  and `_until_stopped()` cancellation. `build_trace()` names tools on result lines and notes truncation/elision
  plus subagent tool access to avoid false-positive revisions. Hindsight resolves its route before per-chat
  subagent overrides, reviews only the current final answer, and executes wrap-up revisions cleanly.
- **Subagents & composer (`subagents.py`, `cowork_tools.py`, `store.py`)**:
  Subagents exclude `ui_pilot_only`, `superadmin_only`, `admin_only` (for non-admins), `wait_for_job`,
  browser tools, and `CLOSED_IN_PROJECT` tools, load role + task-hinted packs with on-demand pack expansion,
  validate arguments, filter leaked text calls, and recover from `context` errors. `store.trim_result()`
  preserves `verification`, `hint`, `fallback`, and `artifact_uid`, and `compose()` skips false-positive
  overlap warnings when helpers have distinct tasks.
- **Lessons, proposer, model guides & long-horizon (`lessons.py`, `harness.py`, `harness_edit.py`,
  `scripts/propose_harness.py`, `model_runs.py`, `bio_tools.py`, `feedback.py`, `context_budget.py`,
  `toolcalls.py`, `tools.py`, `store.py`)**:
  Lessons commit all writes and only increment `shown` once per turn start (`mark_shown=True`); `harness_prompt`
  cap raised to 32 000; `tools_block()` / `load_packs()` deduplicate via `tool_tree.covers()`; `harness_edit.py`
  recomputes literal range, joins wrapped bullets for duplicate checks, and rejects unsafe triple-quotes/backslashes;
  `propose_harness.py` uses `SQLiteCompatConnection`, `_json_objects()`, `max_tokens=2400`, and supports
  `--propose --probe` without `--apply`. `poll_job` / `TurnMonitor` track live GPU boot/job progress and
  Baller mode; `compact_history()` ignores `[harness]` notes as turn boundaries; `validate()` enforces
  `math.isfinite`, `bool` guards, grouped floats, non-string enum coercion, and JSON-string objects;
  `store.stats()` reads normalized `cache_read_tokens` / `reasoning_tokens` and `rewind()` clears cached summary.

## 8. 2026-12-15 Long-Horizon Scientific Teams, Campaign Engine & Deterministic Verifier

- **3-Tier Hierarchical Scientific Teams (`agent/teams.py`, `agent/routing.py`, `agent/subagents.py`, `agent/runner.py`, `agent/session_graph.py`)**:
  - **Tier 0 — Principal Investigator (Orchestrator)** charters **Tier 1 Domain Team Leads** via `spawn_team_lead`,
    `spawn_team_parallel` (2–4 concurrent Leads), and resumes them iteratively via `message_team_lead` (persisted in
    `phonos_agent_team_leads` with compacted conversation state).
  - Five specialist archetypes: `literature_lead`, `modeling_lead`, `analysis_lead`, `genomics_lead`, and
    `red_team_lead` (routed by `routing.team_lead_route()` to an **independent model family** when available).
  - Hard depth cap = 2 (`PI → Team Lead → Leaf Subagent`): Leads may spawn Tier-2 read-only subagents via
    `delegate_task` / `delegate_parallel`, write safely inside an isolated staging jail (`teams/<lead_id>/`,
    promoted by the PI via `promote_team_files`), and run role-scoped Python sandbox / bio-model jobs strictly
    within `autonomy.approval_reason == ""` and charter `max_jobs` quotas.
  - Session Agent Graph records `PI → Team Lead → Tier-2 Leaf → Tool` edges natively.
- **Compaction-Proof Long-Horizon Campaign State (`agent/campaign.py`, `agent/db.py` migration 10, `agent/playbooks.py`)**:
  - **Shared Scientific Blackboard** (`blackboard_post`, `blackboard_read`): high/critical peer updates auto-inject
    into active Team Leads between steps.
  - **Candidate, Control & Dead-End Ledger** (`ledger_record`, `ledger_query`, `pareto_rank`): persistent DMTA
    scoreboard with `L1..L5` epistemic tiers, `control_pos` / `control_neg` calibration checks, rejected dead-end
    memory, and deterministic non-dominated Pareto front ranking.
  - **Branching Hypothesis Tree** (`hypothesis_add`, `hypothesis_update`, `hypothesis_tree`) with pre-registered
    `kill_criterion` falsification rules.
  - **Phase Milestones & Park-and-Wake** (`campaign_start`, `campaign_milestone`, `campaign_park`): compiles
    completed phases into verified Milestone Artifacts and parks slow bio-model batches cleanly, waking the chat
    automatically via `msgqueue` + `router._kick` when `job_logs` reach terminal status.
  - **Dynamic Scientific Playbooks** (`load_playbook`): on-demand domain recipes (`protein_binder_design`,
    `hit_to_lead_small_molecule`, `regulatory_genomics_vus`, `enzyme_stability_engineering`,
    `systematic_literature_synthesis`) keeping `DEFAULT_HARNESS` lean.
  - **Project-Scoped Lessons** (`lessons.py`, `record_project_lesson`): project-specific quirks merge with global
    Harness² lessons without cross-project leakage.
- **Deterministic Scientific Verifier & Claim-Level Composer (`agent/verifier.py`, `agent/cowork_tools.py`, `agent/hindsight.py`, `agent/helios.py`)**:
  - Zero-LLM programmatic audit (`verify_claims`, auto-run before `hindsight.review()` and on Team Lead deliverables)
    checking identifier provenance (`PMID`, `DOI`, `PDB`, `UniProt`, `ChEMBL`, `CID`, `NCT`, `job_id`, `art_`, `[P#:n]`),
    RDKit SMILES validity + PAINS alerts, mutation wild-type residue indices against fetched sequences, `job_logs`
    status reconciliation, epistemic overclaims, and ledger calibration controls.
  - `compose()` detects shared grounded IDs and quantitative metric divergences (`ipTM`, `IC50`, `ddG`, `RMSD`, etc.)
    across parallel subagents and Team Leads.
  - Helios receives live Team Hierarchy, Hypothesis Tree, Pareto Frontier, and Verifier status in its session digest.

## 9. Helios, LLM Access Controls & Custom Model Aliases

- **Helios Parallel Session Visualizer (`agent/helios.py`)**: Runs alongside the orchestrator on its own configurable
  model/endpoint route (auto-discovering an enabled `Helios` alias if configured) to maintain a live, versioned,
  sandbox-safe HTML5 + CSS3 + inline SVG visual canvas (zero JavaScript, zero external URLs) of session tool runs,
  bio-model metrics, hypotheses, and synthesis. Supports `auto` (yields when the orchestrator creates a primary visual
  artifact or suppresses it via `helios_control`), `always`, and `off`, plus on-demand generation via
  `POST /api/agent/chats/<chat_id>/helios`.
- **LLM Access Allowlists (`agent/llm_access.py`)**: Administrators can restrict non-admin users to a curated list of
  `(endpoint profile, model)` pairs (`Settings → Pandora → Models for users`); the admin orchestrator default always
  remains available, and existing chats automatically fall back if a model is removed from the allowlist.
- **Custom Model Aliases (`agent/model_aliases.py`)**: Administrators can map friendly names (`Smart`, `Fast`, `Judge`,
  `Helios`, etc.) as `alias:<slug>` to `(endpoint profile, model)` targets so retargeting a model updates every route
  without editing individual chat or role settings.

See [`docs/agent-lab.md`](./agent-lab.md) (§18) for the full Pandora architecture, API routes, and test coverage.

## 9. 2026-12-17 Discovery Tool-Collection & Validation Gate (Disease + Aging + Safety)

Discovery questions (oncology, chronic disease, biological decay/aging, target safety, translational go/no-go) fail in
predictable ways when a single disease is scored in isolation: normal-tissue toxicity is missed, senescence/regeneration
trade-offs are ignored, terminated programs are re-proposed, structural claims lack confidence metrics, or cited IDs never
appeared in a tool result. Pandora now has one deterministic orchestrator tool and a matching role ladder rather than a
monolithic prompt.

- **`discovery_validation` (`agent/discovery.py`, always offered as a core read-only tool)**:
  - `action="collect"` classifies the task (conservative discovery/importance assessment) and returns a **six-lane
    evidence plan**: cross-entity retrieval; dual-lens disease efficacy + aging/senescence trade-off; structure, complex
    and binding-affinity reasoning; safety/off-tumor toxicity/CNS-ADMET; literature and clinical-trial precedent; and
    adversarial verification. Each lane lists the exact Phonos tools, external sources (Open Targets, cBioPortal,
    GTEx/HPA, HAGR GenAge/CellAge/DrugAge/LongevityMap, Open Genes, Aging Atlas, SenMayo, ClinicalTrials.gov v2, PubMed
    E-utilities, Boltz-2/OpenFold3/Chai-1/RF3, ADMET-AI, etc.), required evidence, responsible Team Lead and ready-to-fill
    example calls (`{target}` / `{disease}` substituted).
  - `action="validate"` runs the deterministic verifier (`verifier.audit_answer`) on the dossier plus lane coverage and
    license provenance, and returns **`VERDICT: PASS | CONDITIONAL | VETO`**, a 0–100 score, critical issues, warnings,
    the red-team checklist and exact next calls. Hard lanes (cross-entity, literature/trial precedent, adversarial
    verification) plus required dual-lens/safety lanes missing from the trace are blocking; supporting lanes and license
    caveats produce CONDITIONAL. A `VETO` is blocking and must be fixed before delivery.
  - `action="charter"` proposes Tier-1 Team Lead charters (discovery, literature, red team, plus modeling/analysis when
    relevant) with exit criteria; `action="full"` returns plan + audit + charters.
  - License provenance flags academic-only/restricted sources (COSMIC, KEGG, HAGR/GenAge/CellAge, Open Genes, AlphaFold 3
    weights, Biomni data lake, OncoKB therapeutic levels, DepMap third-party files, DrugBank percentiles).
- **Orchestrator hooks**: `DEFAULT_HARNESS` subagent rules and the Baller workflow require `discovery_validation` before
  expensive GPU work and before final synthesis on important discovery tasks. `feedback.TurnMonitor` detects an
  important discovery turn (`discovery.requires_gate`) and emits one `discovery_gate` harness note if
  `discovery_validation` has not yet been called.
- **Team Leads (`agent/teams.py`)**: new Tier-1 **`discovery_lead`** (cross-entity + dual-lens aging/senescence +
  safety triage; aliases: discovery, translational, aging, longevity, triage, safety) with its own tool pack and staging
  privileges. All Leads receive `discovery_validation`; `red_team_lead` now explicitly runs it and attacks failed trials,
  common-essential dependencies, normal-tissue expression, cancer/aging trade-offs and license contamination.
- **Subagents (`agent/subagents.py`)**: new read-only **`validator`** role (aliases: critic, red_team, verifier,
  skeptic, auditor) with omics+literature packs, instructed to run `discovery_validation(action="validate")`, fill missing
  lanes and return a ranked VERDICT.
- **Playbook (`agent/playbooks.py`)**: `discovery_target_safety_aging` loads the six-stage protocol, mandatory positive/
  negative target controls, pass gates, pitfalls and wet-lab handoff on demand.

Verifying it:

```bash
.venv/bin/python -m pytest tests/test_agent_discovery_gate.py -q
```

## Long runs and recovery

The main loop saves a checkpoint every five tool steps, at a step limit, on cancellation and after a terminal provider error. A successful follow-up clears the checkpoint. Each save retains open plan steps, the last eight calls and up to six earlier calls with result identifiers. The message IDs refer to the current chat. A checkpoint is a guide for resuming on request. It cannot restore a process, guarantee a write committed or replay a tool.

An extension requires fresh work in the last two steps. Cached reads, plan edits, incomplete helper batches and unchanged polls cannot earn more steps on their own. When at most half of the last six steps produced useful results, or the latest call failed, the next extension is capped at three steps. The existing overall limits still apply.

## How to read helper reports

The live helper card distinguishes references found in successful results from unsupported references. A match means that an identifier appeared in a result. It cannot establish the truth of a claim. Each helper can use one remaining step to revise an incomplete or unsupported answer. Two identical failures block another attempt during that delegation.

The parent receives numbered source matches, missing identifiers and follow-up actions. It checks citations against those matches, excluding failed results, helper drafts and feedback messages. An interrupted group retains the completed siblings and reports partial work separately. The timeout stops waiting for an unresponsive tool after a short grace period. It cannot force an external service to cancel a request already sent.

## Worker code execution

Regular users can run commands, Python scripts and persistent Python sessions in an isolated sandbox. Eligible team leads can use Python in writable contexts. Leaf helpers remain read-only. Administrators manage runtime settings, images and the credentialed Phonos Shell. The worker network setting applies independently of the admin network setting. Check the exit code and the final diagnostic before relying on output, especially after truncation or a timeout.
