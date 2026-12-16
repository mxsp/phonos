"""Helios — dedicated parallel Session Visualizer & Artifact Agent for Phonos Pandora.

Helios runs alongside the main orchestrator on its own configurable model/endpoint route
(auto-discovering an enabled ``Helios`` model alias if configured, else falling back to the
fast agent/orchestrator route). Its sole job is to turn a session's tool runs, empirical
pillars, bio-model scores, plan progress, and synthesis into a live, versioned, Apple-HIG
interactive HTML+SVG visual canvas beside the chat.

**Orchestrator yield ("if not wanted by the Orchestrator otherwise"):**
- When ``mode == "auto"`` (the default), if the orchestrator already created or updated a
  primary visual artifact (HTML, SVG, Mermaid, image, 3D structure) in the same turn, or
  explicitly suppressed Helios via ``helios_control``, Helios defers cleanly without
  competing with or overwriting the orchestrator's artifact.
- When ``mode == "always"``, Helios refreshes the session canvas every substantive turn.
- Users can also trigger Helios on demand for any chat via ``POST /api/agent/chats/<id>/helios``.

All Helios HTML artifacts are strictly sandbox-safe (pure HTML5 + CSS3 + inline SVG, zero
``<script>`` tags, zero external URLs) so they render crisply inside ``<iframe sandbox="">``
with full CSS interactivity (tabs, accordions, KPI cards, inline SVG charts & flow diagrams).
"""

from __future__ import annotations

import html as _html
import json
import re
from dataclasses import dataclass, field

from . import artifacts, routing
from . import settings as agent_settings

MODES = ("auto", "always", "off")
VISUAL_KINDS = frozenset({"html", "svg", "mermaid", "image", "pdb", "cif", "sdf"})
HELIOS_TAG = "[helios]"
MIN_ANSWER_CHARS = 360
TRACE_CHARS = 16_000
ANSWER_CHARS = 10_000
REQUEST_CHARS = 4_000
MAX_TOKENS = 4_800
TIMEOUT_S = 90

_SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_EVENT_ATTR_RE = re.compile(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_JS_URI_RE = re.compile(r"""((?:href|src|action|xlink:href)\s*=\s*["'])\s*(?:javascript|vbscript|file):[^"']*""", re.IGNORECASE)
_FENCE_HTML_RE = re.compile(r"```(?:html|htm)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)

SYSTEM = """You are **Helios**, the dedicated parallel Session Visualizer of Phonos Pandora (a biotech & scientific AI platform).
You run alongside the main Orchestrator to create and update a crisp, self-contained, Apple Human Interface Guidelines (HIG) visual canvas of the current session.

Design & Technical Rules (STRICT):
1. Output ONE complete, self-contained HTML5 document (`<!DOCTYPE html>...</html>`) and NOTHING ELSE (no markdown fences, no commentary outside HTML).
2. ZERO JavaScript (`<script>`, `onclick`, etc. are forbidden — artifacts render in `<iframe sandbox="">`). Use pure HTML5 + CSS3 + inline `<svg>` only.
3. ZERO external resources (no CDN links, no external fonts/images/stylesheets). Use the Apple system font stack:
   `-apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Inter", system-ui, sans-serif` and `ui-monospace, "SF Mono", Menlo, monospace`.
4. **Apple HIG Visual Craft (Dark Mode native with clean contrast)**:
   - Canvas background `#141416`, grouped surfaces `#1C1C1E` and `#242426`, elevated pills `#2C2C2E`, hairline borders `1px solid rgba(255,255,255,0.10)`.
   - Typography: crisp hierarchy, tight display tracking (`-0.02em`), `font-variant-numeric: tabular-nums` on all numbers/metrics, generous whitespace, rounded corners (`14px` cards, `999px` pills).
   - Palette (restrained semantic accents): Apple Blue `#0A84FF`, Green `#30D158`, Orange `#FF9F0A`, Indigo `#5E5CE6`, Teal `#64D2FF`, Red `#FF453A`.
   - Use **pure-CSS interactive radio tabs** (`input[type="radio"]` + `:checked`) when the session has 2+ distinct views (e.g., `Overview`, `Evidence & Data`, `Workflow`) and `<details><summary>` for expandable sections.
   - Include at least one **custom inline `<svg>` visual** tailored to the session (e.g., horizontal metric bars, score gauge, workflow/pipeline diagram, comparison chart, or evidence coverage ring) using real numbers from the session.
5. **Strict Scientific Grounding (ZERO hallucination)**:
   - Display ONLY facts, metrics, gene/protein IDs, PDB/UniProt/PubChem/PMID/DOI citations, job IDs, tool calls, and conclusions present in the provided SESSION DIGEST.
   - Visibly distinguish **Empirical Pillars** (databases, papers, files), **Bio-Model Predictions** (computational scores with caveats), and **Synthesis / Next Steps**.
   - Never invent numbers, percentages, p-values, accessions, or citations. If a section has no numeric metrics, visualize the workflow stages, entities, or structured comparisons instead.
6. Set a concise, informative `<title>` (max 70 chars, e.g. `Helios · <Topic>`) — Phonos uses `<title>` as the artifact title.
7. Keep the HTML clean, scannable, responsive (`max-width: 980px; margin: 0 auto; padding: 20px;`), and under 28 KB."""


@dataclass
class HeliosResult:
    status: str  # done | deferred | skipped | error
    title: str = ""
    html: str = ""
    summary: str = ""
    uid: str = ""
    version: int = 0
    model: str = ""
    alias_name: str = ""
    reason: str = ""
    detail: str = ""
    usage: dict = field(default_factory=dict)
    fallback_used: bool = False

    def as_event(self) -> dict:
        ev = {
            "type": "helios",
            "status": self.status,
            "title": self.title,
            "summary": self.summary,
            "model": self.model,
            "reason": self.reason,
            "detail": self.detail,
        }
        if self.uid:
            ev["uid"] = self.uid
        if self.version:
            ev["version"] = self.version
        if self.alias_name:
            ev["alias_name"] = self.alias_name
        if self.usage:
            ev["usage"] = dict(self.usage)
        if self.fallback_used:
            ev["fallback"] = True
        return ev


def mode_for(settings: dict | None, prefs: dict | None = None) -> str:
    """Effective Helios mode: per-chat pref overrides server setting (auto | always | off)."""
    chat_mode = str((prefs or {}).get("helios") or "").strip().lower()
    if chat_mode in MODES:
        return chat_mode
    srv_mode = str((settings or {}).get("helios_visualizer") or "auto").strip().lower()
    return srv_mode if srv_mode in MODES else "auto"


DEDICATED_SOURCES = frozenset({"chat helios", "helios visualizer", "helios alias"})


def should_run(
    *,
    mode: str,
    orchestrator_visual_artifacts: int = 0,
    suppressed: bool = False,
    answer_text: str = "",
    tool_steps: int = 0,
    tool_calls: int = 0,
    force: bool = False,
    route_source: str = "",
) -> tuple[bool, str]:
    """Decide whether Helios should run for this turn, respecting orchestrator yield."""
    if force:
        return True, "forced"
    if mode == "off":
        return False, "disabled"
    if suppressed:
        return False, "suppressed_by_orchestrator"
    if mode == "auto" and orchestrator_visual_artifacts > 0:
        return False, "orchestrator_handled_visuals"
    if mode == "auto" and route_source and route_source not in DEDICATED_SOURCES:
        return False, "no_dedicated_route"
    text = (answer_text or "").strip()
    if not text and tool_calls == 0:
        return False, "empty_turn"
    if tool_steps == 0 and tool_calls == 0 and len(text) < MIN_ANSWER_CHARS:
        return False, "trivial_turn"
    return True, "ready"


def route(db, settings: dict, orchestrator: routing.Route, *, prefs: dict | None = None) -> routing.Route | None:
    """Resolve Helios's dedicated model route (auto-picking an enabled 'Helios' alias when present)."""
    return routing.helios_route(db, settings, orchestrator, prefs=prefs)


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit // 2] + "\n…[trimmed]…\n" + text[-limit // 2:]


def build_session_digest(
    *,
    chat_title: str = "",
    request: str = "",
    answer: str = "",
    tool_calls: list[dict] | None = None,
    plan: list[dict] | None = None,
    artifacts_list: list[dict] | None = None,
    stats: dict | None = None,
    focus: str = "",
    previous_summary: str = "",
    campaign_snapshot: dict | None = None,
    verifier_report: dict | None = None,
) -> dict:
    """Build a compact structured digest of the session turn (including Teams/Campaign/Verifier) for Helios."""
    calls = []
    for item in (tool_calls or [])[-24:]:
        if not isinstance(item, dict):
            continue
        calls.append({
            "tool": str(item.get("tool") or item.get("name") or "tool")[:60],
            "ok": bool(item.get("ok", True)),
            "summary": _clip(str(item.get("summary") or ""), 220),
        })
    plan_steps = []
    for step in (plan or [])[:16]:
        if isinstance(step, dict):
            plan_steps.append({
                "step": str(step.get("step") or step.get("title") or "")[:140],
                "status": str(step.get("status") or "pending"),
            })
    arts = []
    for art in (artifacts_list or [])[:16]:
        if isinstance(art, dict):
            arts.append({
                "uid": str(art.get("uid") or ""),
                "kind": str(art.get("kind") or ""),
                "title": str(art.get("title") or "")[:100],
            })
    out = {
        "chat_title": str(chat_title or "Session")[:120],
        "focus": str(focus or "")[:240],
        "request": _clip(request, REQUEST_CHARS),
        "answer": _clip(answer, ANSWER_CHARS),
        "tool_calls": calls,
        "plan": plan_steps,
        "artifacts": arts,
        "stats": {k: v for k, v in (stats or {}).items() if k in ("tool_calls", "tool_errors", "duration_s", "steps")},
        "previous_summary": str(previous_summary or "")[:300],
    }
    if isinstance(campaign_snapshot, dict) and campaign_snapshot:
        out["campaign_snapshot"] = campaign_snapshot
    if isinstance(verifier_report, dict) and verifier_report:
        out["verifier_report"] = verifier_report
    return out


def _digest_prompt(digest: dict, *, existing_title: str = "") -> str:
    parts = [
        f"SESSION TITLE: {digest.get('chat_title') or 'Research Session'}",
    ]
    if existing_title:
        parts.append(f"UPDATING EXISTING CANVAS: {existing_title}")
    if digest.get("focus"):
        parts.append(f"REQUESTED VISUAL FOCUS: {digest['focus']}")
    parts.append("\nUSER REQUEST:\n" + (digest.get("request") or "(none)"))
    calls = digest.get("tool_calls") or []
    if calls:
        lines = [f"- [{'OK' if c.get('ok') else 'ERR'}] {c.get('tool')}: {c.get('summary')}" for c in calls]
        parts.append("\nTOOL CALLS & EMPIRICAL PILLARS:\n" + "\n".join(lines))
    plan = digest.get("plan") or []
    if plan:
        plines = [f"- [{p.get('status')}] {p.get('step')}" for p in plan]
        parts.append("\nSESSION PLAN:\n" + "\n".join(plines))
    snap = digest.get("campaign_snapshot") or {}
    if isinstance(snap, dict) and snap:
        camp = snap.get("campaign") or {}
        if camp:
            parts.append(f"\nSCIENTIFIC CAMPAIGN: {camp.get('title')} (phase={camp.get('phase')}, status={camp.get('status')})")
        leads = snap.get("team_leads") or []
        if leads:
            llines = [
                f"- Tier-1 Lead {l.get('codename')} ({l.get('role')}): status={l.get('status')}, "
                f"steps={l.get('steps_used')}, jobs={l.get('jobs_used')}, tier2_children={l.get('children_spawned')}"
                for l in leads[:8]
            ]
            parts.append("\nHIERARCHICAL TEAM LEADS (PI -> Team Leads -> Tier-2 Subagents):\n" + "\n".join(llines))
        hyps = snap.get("hypotheses") or []
        if hyps:
            hlines = [
                f"- [{h.get('node_key')} · {h.get('status')} · {h.get('evidence_tier')}] {h.get('title')}"
                for h in hyps[:8]
            ]
            parts.append("\nHYPOTHESIS TREE:\n" + "\n".join(hlines))
        lsum = snap.get("ledger_summary") or {}
        pareto = lsum.get("pareto") or []
        if pareto:
            par_lines = [f"- {p.get('entry_key')} ({p.get('name')}, {p.get('evidence_tier')}): {p.get('metrics')}" for p in pareto[:6]]
            parts.append("\nPARETO CANDIDATE FRONTIER:\n" + "\n".join(par_lines))
    ver = digest.get("verifier_report") or {}
    if isinstance(ver, dict) and ver:
        parts.append(f"\nDETERMINISTIC VERIFIER: {ver.get('summary') or ('PASSED' if ver.get('ok') else 'FLAGGED')}")
    arts = digest.get("artifacts") or []
    if arts:
        alines = [f"- {a.get('kind')}: {a.get('title')} ({a.get('uid')})" for a in arts]
        parts.append("\nOTHER SESSION ARTIFACTS:\n" + "\n".join(alines))
    parts.append("\nORCHESTRATOR ANSWER:\n" + (digest.get("answer") or "(in progress)"))
    parts.append(
        "\nBuild a crisp Apple-HIG dark-mode interactive HTML+CSS+SVG Session Canvas (Mission Control when Team "
        "Leads / Hypotheses / Pareto Ledger are present) visualizing findings, metrics, empirical pillars, team "
        "hierarchy, and workflow. Output raw HTML only."
    )
    return _clip("\n".join(parts), TRACE_CHARS)


def sanitize_html(raw: str) -> str:
    """Extract & sanitize HTML for strict CSP iframe sandbox rendering (zero scripts/external refs)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    fence = _FENCE_HTML_RE.search(text)
    if fence and ("<html" in fence.group(1).lower() or "<div" in fence.group(1).lower() or "<section" in fence.group(1).lower()):
        text = fence.group(1).strip()
    # Trim any stray prose before <!DOCTYPE or <html
    m = re.search(r"<!doctype\s+html|<html\b", text, re.IGNORECASE)
    if m:
        text = text[m.start():]
    end = re.search(r"</html>", text, re.IGNORECASE)
    if end:
        text = text[: end.end()]
    text = _SCRIPT_RE.sub("", text)
    text = _EVENT_ATTR_RE.sub("", text)
    text = _JS_URI_RE.sub(r"\1#", text)
    if "<html" not in text.lower():
        if "<div" in text.lower() or "<section" in text.lower() or "<main" in text.lower() or "<svg" in text.lower():
            text = (
                "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Helios · Session Canvas</title></head>"
                "<body style='margin:0;background:#141416;color:#F5F5F7;font-family:-apple-system,BlinkMacSystemFont,sans-serif;padding:20px'>"
                + text
                + "</body></html>"
            )
        else:
            return ""
    if not text.lstrip().lower().startswith("<!doctype"):
        text = "<!DOCTYPE html>\n" + text
    return text


def extract_title(html_doc: str, fallback: str = "Helios · Session Canvas") -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html_doc or "", re.IGNORECASE | re.DOTALL)
    if m:
        title = _html.unescape(" ".join(m.group(1).split())).strip()
        if title:
            if not title.lower().startswith("helios"):
                title = f"Helios · {title}"
            return title[:120]
    return fallback[:120]


def render_fallback_html(digest: dict) -> tuple[str, str]:
    """Deterministic Apple-HIG interactive HTML+SVG session visual canvas (zero-JS, CSP-safe)."""
    e = _html.escape
    raw_title = str(digest.get("chat_title") or "Session Overview").strip()
    title = f"Helios · {raw_title}"[:120]
    calls = digest.get("tool_calls") or []
    plan = digest.get("plan") or []
    ok_calls = sum(1 for c in calls if c.get("ok", True))
    err_calls = len(calls) - ok_calls
    done_plan = sum(1 for p in plan if p.get("status") == "done")
    total_plan = len(plan)
    pct_ok = int(round((ok_calls / len(calls)) * 100)) if calls else 100
    answer = str(digest.get("answer") or "").strip()
    request = str(digest.get("request") or "").strip()

    # Extract concise headline bullets from the answer
    bullets: list[str] = []
    for line in answer.splitlines():
        s = line.strip()
        if not s or s.startswith("```"):
            continue
        if s.startswith(("- ", "* ", "• ")) or re.match(r"^\d+\.\s+", s):
            cleaned = re.sub(r"^(?:[-*•]|\d+\.)\s+", "", s)
            cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned)
            bullets.append(cleaned[:240])
        elif len(bullets) < 3 and len(s) > 35 and not s.startswith("#"):
            cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
            bullets.append(cleaned[:240])
        if len(bullets) >= 6:
            break

    # Extract grounded citations/IDs
    id_hits = sorted(set(re.findall(
        r"\b(?:PDB[:\s]?[0-9][A-Za-z0-9]{3}|UniProt[:\s]?[A-Z0-9]{6,10}|PMID:\d+|CID[:\s]?\d+|CHEMBL\d+|NCT\d+|job_[A-Za-z0-9_-]+|art_[a-f0-9]+)\b",
        answer + "\n" + "\n".join(c.get("summary", "") for c in calls),
    )))[:16]

    # Build inline SVG horizontal tool frequency bar chart
    counts: dict[str, int] = {}
    for c in calls:
        tname = c.get("tool") or "tool"
        counts[tname] = counts.get(tname, 0) + 1
    top_tools = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:7]
    svg_rows = []
    max_v = max((v for _, v in top_tools), default=1)
    bar_h = 26
    svg_h = max(68, len(top_tools) * (bar_h + 10) + 16)
    for idx, (tname, cnt) in enumerate(top_tools):
        y = 10 + idx * (bar_h + 10)
        w = max(18, int((cnt / max_v) * 260))
        svg_rows.append(
            f'<text x="0" y="{y + 17}" fill="#AEAEB2" font-size="12" font-family="ui-monospace,Menlo,monospace">{e(tname[:24])}</text>'
            f'<rect x="195" y="{y + 3}" width="260" height="18" rx="6" fill="rgba(255,255,255,0.06)"/>'
            f'<rect x="195" y="{y + 3}" width="{w}" height="18" rx="6" fill="#0A84FF"/>'
            f'<text x="{203 + w}" y="{y + 16}" fill="#F5F5F7" font-size="11.5" font-weight="600">{cnt}</text>'
        )
    tool_svg = (
        f'<svg viewBox="0 0 500 {svg_h}" width="100%" height="{svg_h}" role="img" aria-label="Tool activity">'
        + "".join(svg_rows)
        + "</svg>"
        if top_tools
        else '<p class="muted">No tool invocations recorded in this turn.</p>'
    )

    # Ring gauge SVG for tool reliability
    circ = 2 * 3.14159 * 26
    dash = round((pct_ok / 100.0) * circ, 1)
    ring_color = "#30D158" if pct_ok >= 85 else ("#FF9F0A" if pct_ok >= 50 else "#FF453A")
    ring_svg = (
        f'<svg viewBox="0 0 68 68" width="64" height="64" aria-label="Tool success rate">'
        f'<circle cx="34" cy="34" r="26" fill="none" stroke="rgba(255,255,255,0.09)" stroke-width="6"/>'
        f'<circle cx="34" cy="34" r="26" fill="none" stroke="{ring_color}" stroke-width="6" '
        f'stroke-dasharray="{dash} {circ:.1f}" stroke-linecap="round" transform="rotate(-90 34 34)"/>'
        f'<text x="34" y="38" text-anchor="middle" fill="#F5F5F7" font-size="13" font-weight="700">{pct_ok}%</text>'
        f'</svg>'
    )

    bullet_html = "".join(f"<li>{e(b)}</li>" for b in bullets) or f"<li>{e(answer[:300] or 'Session active.')}</li>"
    chip_html = "".join(f'<span class="chip">{e(x)}</span>' for x in id_hits) or '<span class="muted">No external accessions detected yet.</span>'
    timeline_html = "".join(
        f'<div class="tl-row"><span class="dot {"ok" if c.get("ok", True) else "err"}"></span>'
        f'<code>{e(c.get("tool", "tool"))}</code><span class="tl-sum">{e(c.get("summary", ""))}</span></div>'
        for c in calls
    ) or '<p class="muted">Direct reasoning turn (no tools invoked).</p>'
    plan_html = "".join(
        f'<div class="plan-row"><span class="badge st-{e(p.get("status", "pending"))}">{e(p.get("status", "pending"))}</span>'
        f'<span>{e(p.get("step", ""))}</span></div>'
        for p in plan
    ) or '<p class="muted">No multi-step plan recorded for this session.</p>'

    # Optional Scientific Mission Control section (Team Leads, Hypotheses, Pareto Ledger, Verifier)
    snap = digest.get("campaign_snapshot") if isinstance(digest.get("campaign_snapshot"), dict) else {}
    ver_rep = digest.get("verifier_report") if isinstance(digest.get("verifier_report"), dict) else {}
    leads = snap.get("team_leads") or []
    hyps = snap.get("hypotheses") or []
    pareto = (snap.get("ledger_summary") or {}).get("pareto") or []
    mission_cards: list[str] = []
    if leads:
        l_rows = "".join(
            f'<div class="plan-row"><span class="badge st-in_progress">★ {e(l.get("role", "lead"))}</span>'
            f'<span><strong>{e(l.get("codename", l.get("lead_id", "")))}</strong> · '
            f'{int(l.get("steps_used") or 0)} steps · {int(l.get("jobs_used") or 0)} jobs · '
            f'{int(l.get("children_spawned") or 0)} Tier-2 subagents</span></div>'
            for l in leads[:8]
        )
        mission_cards.append(f'<section class="card"><h2>Hierarchical Scientific Team (PI → Team Leads → Subagents)</h2>{l_rows}</section>')
    if hyps:
        h_rows = "".join(
            f'<div class="plan-row"><span class="badge">{e(h.get("node_key", "H"))} · {e(h.get("status", "open"))} · {e(h.get("evidence_tier", "L5"))}</span>'
            f'<span>{e(h.get("title", ""))}</span></div>'
            for h in hyps[:8]
        )
        mission_cards.append(f'<section class="card"><h2>Hypothesis Tree</h2>{h_rows}</section>')
    if pareto:
        p_rows = "".join(
            f'<div class="plan-row"><span class="badge st-done">{e(p.get("entry_key", "C"))} · {e(p.get("evidence_tier", "L4"))}</span>'
            f'<span><strong>{e(p.get("name", ""))}</strong> · {e(json.dumps(p.get("metrics") or {}))}</span></div>'
            for p in pareto[:6]
        )
        mission_cards.append(f'<section class="card"><h2>Pareto Candidate Frontier</h2>{p_rows}</section>')
    if ver_rep:
        v_cls = "st-done" if ver_rep.get("ok") else ""
        mission_cards.append(
            f'<section class="card"><h2>Deterministic Scientific Audit</h2>'
            f'<div class="plan-row"><span class="badge {v_cls}">{"PASS" if ver_rep.get("ok") else "AUDIT FLAG"}</span>'
            f'<span>{e(ver_rep.get("summary", ""))}</span></div></section>'
        )
    mission_html = "".join(mission_cards)

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #141416; --surface: #1C1C1E; --elev: #2C2C2E;
    --line: rgba(255,255,255,0.10); --text: #F5F5F7; --sec: #AEAEB2; --muted: #8E8E93;
    --blue: #0A84FF; --green: #30D158; --orange: #FF9F0A; --red: #FF453A; --indigo: #5E5CE6;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; background: radial-gradient(900px 420px at 10% -10%, rgba(10,132,255,0.12), transparent 60%), var(--bg);
    color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "Inter", system-ui, sans-serif;
    line-height: 1.5; -webkit-font-smoothing: antialiased; font-variant-numeric: tabular-nums;
  }}
  .wrap {{ max-width: 960px; margin: 0 auto; padding: 22px 20px 32px; display: grid; gap: 16px; }}
  .hero {{
    display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap;
    padding: 18px 20px; border-radius: 18px; background: rgba(28,28,30,0.88);
    border: 1px solid var(--line); box-shadow: 0 12px 32px rgba(0,0,0,0.34);
  }}
  .eyebrow {{
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: 999px;
    background: rgba(10,132,255,0.16); color: #64D2FF; font-size: 11px; font-weight: 600; letter-spacing: 0.03em; text-transform: uppercase;
  }}
  h1 {{ margin: 8px 0 4px; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }}
  .sub {{ margin: 0; color: var(--sec); font-size: 13px; max-width: 64ch; }}
  .kpis {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }}
  .kpi {{
    padding: 14px 16px; border-radius: 14px; background: var(--surface); border: 1px solid var(--line);
    display: flex; flex-direction: column; gap: 4px;
  }}
  .kpi-label {{ font-size: 11.5px; color: var(--muted); font-weight: 500; }}
  .kpi-val {{ font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }}
  .tabs {{ display: grid; gap: 14px; }}
  .tabs input[type="radio"] {{ position: absolute; opacity: 0; pointer-events: none; }}
  .tab-bar {{
    display: inline-flex; gap: 4px; padding: 4px; border-radius: 12px;
    background: rgba(44,44,46,0.75); border: 1px solid var(--line); width: fit-content;
  }}
  .tab-bar label {{
    padding: 6px 14px; border-radius: 8px; font-size: 12.5px; font-weight: 600;
    color: var(--sec); cursor: pointer; transition: background 140ms ease, color 140ms ease;
  }}
  #t1:checked ~ .tab-bar label[for="t1"],
  #t2:checked ~ .tab-bar label[for="t2"],
  #t3:checked ~ .tab-bar label[for="t3"] {{ background: var(--blue); color: #fff; }}
  .pane {{ display: none; gap: 14px; }}
  #t1:checked ~ .p1, #t2:checked ~ .p2, #t3:checked ~ .p3 {{ display: grid; }}
  .card {{
    padding: 16px 18px; border-radius: 16px; background: var(--surface); border: 1px solid var(--line);
  }}
  .card h2 {{ margin: 0 0 10px; font-size: 14px; font-weight: 600; color: var(--text); letter-spacing: -0.01em; }}
  ul.pts {{ margin: 0; padding-left: 18px; display: grid; gap: 7px; color: var(--sec); font-size: 13.5px; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 7px; }}
  .chip {{
    padding: 4px 10px; border-radius: 999px; background: rgba(94,92,230,0.18);
    border: 1px solid rgba(94,92,230,0.35); color: #C7C6FF;
    font-family: ui-monospace, Menlo, monospace; font-size: 11.5px;
  }}
  .tl-row, .plan-row {{
    display: flex; align-items: baseline; gap: 10px; padding: 8px 0;
    border-bottom: 1px solid rgba(255,255,255,0.06); font-size: 12.5px;
  }}
  .tl-row:last-child, .plan-row:last-child {{ border-bottom: none; }}
  .dot {{ width: 8px; height: 8px; border-radius: 50%; flex: none; margin-top: 4px; }}
  .dot.ok {{ background: var(--green); }} .dot.err {{ background: var(--red); }}
  code {{ font-family: ui-monospace, Menlo, monospace; color: #64D2FF; font-size: 12px; flex: none; }}
  .tl-sum {{ color: var(--sec); }}
  .badge {{
    padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; text-transform: capitalize;
    background: var(--elev); color: var(--sec);
  }}
  .st-done {{ background: rgba(48,209,88,0.16); color: var(--green); }}
  .st-in_progress {{ background: rgba(10,132,255,0.18); color: #64D2FF; }}
  .muted {{ color: var(--muted); font-size: 12.5px; margin: 0; }}
</style>
</head>
<body>
<div class="wrap">
  <header class="hero">
    <div>
      <span class="eyebrow">✦ Helios Session Canvas</span>
      <h1>{e(raw_title)}</h1>
      <p class="sub">{e(request[:220] or 'Live visual synthesis of your Phonos Pandora session.')}</p>
    </div>
    <div>{ring_svg}</div>
  </header>

  <section class="kpis">
    <div class="kpi"><span class="kpi-label">Tool Calls</span><span class="kpi-val">{len(calls)}</span></div>
    <div class="kpi"><span class="kpi-label">Succeeded / Errors</span><span class="kpi-val">{ok_calls} / {err_calls}</span></div>
    <div class="kpi"><span class="kpi-label">Plan Progress</span><span class="kpi-val">{done_plan}/{total_plan if total_plan else '—'}</span></div>
    <div class="kpi"><span class="kpi-label">Grounded IDs</span><span class="kpi-val">{len(id_hits)}</span></div>
  </section>

  <div class="tabs">
    <input type="radio" name="htab" id="t1" checked>
    <input type="radio" name="htab" id="t2">
    <input type="radio" name="htab" id="t3">
    <div class="tab-bar" role="tablist">
      <label for="t1">Overview</label>
      <label for="t2">Workflow &amp; Tools</label>
      <label for="t3">Plan &amp; IDs</label>
    </div>

    <div class="pane p1">
      <section class="card">
        <h2>Key Findings &amp; Synthesis</h2>
        <ul class="pts">{bullet_html}</ul>
      </section>
      <section class="card">
        <h2>Tool Activity Distribution</h2>
        {tool_svg}
      </section>
      {mission_html}
    </div>

    <div class="pane p2">
      <section class="card">
        <h2>Execution Timeline</h2>
        {timeline_html}
      </section>
    </div>

    <div class="pane p3">
      <section class="card">
        <h2>Grounded Accessions &amp; Citations</h2>
        <div class="chips">{chip_html}</div>
      </section>
      <section class="card">
        <h2>Session Plan</h2>
        {plan_html}
      </section>
    </div>
  </div>
</div>
</body>
</html>"""
    return title, doc


def visualize(
    db,
    chosen_route: routing.Route | None,
    *,
    digest: dict,
    existing_title: str = "",
    should_stop=None,
    session_id: str = "",
    allow_fallback: bool = False,
    provider: dict | None = None,
) -> HeliosResult:
    """Call the Helios route to synthesize an Apple-HIG HTML+SVG session visual canvas."""
    from . import llm

    if chosen_route is None or not chosen_route.model:
        if allow_fallback:
            title, doc = render_fallback_html(digest)
            return HeliosResult(
                status="done", title=title, html=doc,
                summary="Rendered deterministic Helios Session Canvas (no model route configured).",
                fallback_used=True,
            )
        return HeliosResult(status="skipped", reason="no_model", detail="No model configured for Helios.")

    provider = provider if provider is not None else agent_settings.provider(db, chosen_route.profile_arg)
    prompt_text = _digest_prompt(digest, existing_title=existing_title)
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": prompt_text},
    ]
    text_parts: list[str] = []
    done_content = ""
    usage: dict = {}
    try:
        from .llm import stream_completion

        for ev in stream_completion(
            db=db,
            model=chosen_route.model,
            info=provider,
            profile_id=chosen_route.profile_arg,
            messages=messages,
            tools=None,
            temperature=0.25,
            max_tokens=MAX_TOKENS,
            timeout_s=TIMEOUT_S,
            deadline_s=TIMEOUT_S,
            reasoning_effort="low",
            session_id=session_id or "phonos-helios",
        ):
            if should_stop and should_stop():
                return HeliosResult(
                    status="skipped", reason="stopped",
                    model=chosen_route.model, alias_name=chosen_route.alias_name,
                )
            etype = ev.get("type")
            if etype in ("text", "delta") and ev.get("text"):
                text_parts.append(str(ev["text"]))
            elif etype == "done":
                if ev.get("content"):
                    done_content = str(ev["content"])
                if isinstance(ev.get("usage"), dict):
                    usage = dict(ev["usage"])
    except Exception as exc:  # noqa: BLE001 - Helios never breaks the main turn
        if allow_fallback:
            title, doc = render_fallback_html(digest)
            return HeliosResult(
                status="done", title=title, html=doc,
                summary=f"Rendered fallback Helios Session Canvas ({type(exc).__name__}).",
                model=chosen_route.model, alias_name=chosen_route.alias_name,
                detail=str(exc)[:200], fallback_used=True,
            )
        return HeliosResult(
            status="skipped", reason="provider_error",
            model=chosen_route.model, alias_name=chosen_route.alias_name,
            detail=str(exc)[:240],
        )

    cleaned = sanitize_html("".join(text_parts) or done_content)
    if not cleaned:
        if allow_fallback:
            title, doc = render_fallback_html(digest)
            return HeliosResult(
                status="done", title=title, html=doc,
                summary="Rendered fallback Helios Session Canvas (model output was not valid HTML).",
                model=chosen_route.model, alias_name=chosen_route.alias_name,
                usage=usage, fallback_used=True,
            )
        return HeliosResult(
            status="skipped", reason="invalid_html",
            model=chosen_route.model, alias_name=chosen_route.alias_name,
            usage=usage, detail="Helios returned empty or non-HTML output.",
        )

    title = extract_title(cleaned, fallback=existing_title or f"Helios · {digest.get('chat_title') or 'Session Canvas'}")
    return HeliosResult(
        status="done",
        title=title,
        html=cleaned,
        summary=f"Updated {title}",
        model=chosen_route.model,
        alias_name=chosen_route.alias_name,
        usage=usage,
    )


def save_canvas(
    db,
    *,
    user_id: int,
    chat_id: int,
    project_id: int | None,
    title: str,
    html_doc: str,
    model_label: str = "",
    existing_uid: str | None = None,
) -> tuple[dict, dict]:
    """Create or version-update the chat's persistent Helios Session Canvas artifact."""
    note = f"{HELIOS_TAG} Parallel session visual canvas" + (f" · {model_label}" if model_label else "")
    if existing_uid:
        current = artifacts.get(db, user_id, existing_uid)
        if current and current.get("kind") == "html":
            try:
                item = artifacts.update(
                    db, user_id=user_id, uid=existing_uid,
                    content=html_doc, title=title, note=note,
                )
                ev = artifacts.event_payload(item, action="updated")
                ev["source"] = "helios"
                return item, ev
            except artifacts.ArtifactError:
                pass
    item = artifacts.create(
        db, user_id=user_id, chat_id=chat_id, project_id=project_id,
        kind="html", title=title, content=html_doc, note=note,
    )
    ev = artifacts.event_payload(item, action="created")
    ev["source"] = "helios"
    return item, ev
