"""Session Agent Graph Database for Phonos Pandora.

Stores a persistent, queryable node-and-edge graph per chat session in
``phonos_agent_session_graph_nodes`` and ``phonos_agent_session_graph_edges``
(SQLite and PostgreSQL compatible — separate from the project knowledge graph).

Every user prompt, attached page/3D-viewer context, model reasoning round,
tool call, delegated subagent (plus every sub-tool the subagent runs — kept
even after subagents finish), public/internal database queried, workspace or
project file touched, bio-model job, artifact, approval gate, plan, and user
annotation is stored as typed nodes and directed edges.

When a user opens the opt-in Agent Graph on a chat that already has history,
:func:`get_graph` automatically backfills nodes and edges from stored messages
and preferences so nothing is lost.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

from .db import as_dict, as_json, ensure_schema, jsonable, load_json

NODES_TABLE = "phonos_agent_session_graph_nodes"
EDGES_TABLE = "phonos_agent_session_graph_edges"

# ---------------------------------------------------------------------------
# Tool classification & entity extraction
# ---------------------------------------------------------------------------
_PUBLIC_DB_TOOLS: dict[str, tuple[str, str]] = {
    "pubmed_search": ("pubmed", "PubMed"),
    "pubmed_abstract": ("pubmed", "PubMed"),
    "europepmc_search": ("europepmc", "Europe PMC"),
    "semantic_scholar_search": ("semantic_scholar", "Semantic Scholar"),
    "arxiv_search": ("arxiv", "arXiv"),
    "biorxiv_search": ("biorxiv", "bioRxiv"),
    "crossref_lookup": ("crossref", "Crossref"),
    "paper_search": ("literature", "Literature DB"),
    "paper_ingest": ("literature", "Literature DB"),
    "paper_read": ("literature", "Literature DB"),
    "uniprot_search": ("uniprot", "UniProt"),
    "uniprot_entry": ("uniprot", "UniProt"),
    "pdb_search": ("pdb", "RCSB PDB"),
    "pdb_entry": ("pdb", "RCSB PDB"),
    "pubchem_compound": ("pubchem", "PubChem"),
    "chembl_search": ("chembl", "ChEMBL"),
    "chembl_target": ("chembl", "ChEMBL"),
    "chembl_activities": ("chembl", "ChEMBL"),
    "alphafold_entry": ("alphafold", "AlphaFold DB"),
    "ensembl_lookup": ("ensembl", "Ensembl"),
    "ncbi_gene": ("ncbi", "NCBI Gene"),
    "clinvar_search": ("clinvar", "ClinVar"),
    "opentargets_search": ("opentargets", "Open Targets"),
    "string_interactions": ("stringdb", "STRING DB"),
    "kegg_lookup": ("kegg", "KEGG"),
    "reactome_lookup": ("reactome", "Reactome"),
    "ncbi_search": ("ncbi", "NCBI Entrez"),
    "ncbi_fetch": ("ncbi", "NCBI Entrez"),
    "gene_expression": ("expression", "Protein Atlas & GTEx"),
    "gene_constraint": ("gnomad", "gnomAD"),
    "variant_annotate": ("ensembl", "Ensembl VEP"),
    "gwas_associations": ("gwas", "GWAS Catalog"),
    "go_annotations": ("quickgo", "Gene Ontology"),
    "protein_domains": ("interpro", "InterPro"),
    "clinical_trials": ("clinicaltrials", "ClinicalTrials.gov"),
    "drug_label": ("openfda", "openFDA"),
    "bindingdb_ligands": ("bindingdb", "BindingDB"),
    "biogrid_interactions": ("biogrid", "BioGRID"),
    "omim_search": ("omim", "OMIM"),
    "wiki_lookup": ("wikipedia", "Wikipedia"),
    "deep_research": ("deep_research", "Literature & Web"),
    "paper_search": ("literature", "Scientific Literature"),
    "paper_details": ("literature", "Scientific Literature"),
    "citation_graph": ("literature", "Scientific Literature"),
    "crispr_list_libraries": ("crispr", "CRISPR Libraries DB"),
    "crispr_safety_check": ("crispr", "CRISPR Libraries DB"),
    "crispr_select_cas_system": ("crispr", "CRISPR Libraries DB"),
    "crispr_design_sgrna": ("crispr", "CRISPR Libraries DB"),
    "crispr_scan_pams": ("crispr", "CRISPR Libraries DB"),
    "crispr_off_target_plan": ("crispr", "CRISPR Libraries DB"),
    "web_search": ("web", "Web Search"),
    "fetch_url": ("web", "Web Page"),
    "browser_open": ("web", "Web Browser"),
    "browser_snapshot": ("web", "Web Browser"),
    "browser_click": ("web", "Web Browser"),
    "browser_type": ("web", "Web Browser"),
    "browser_scroll": ("web", "Web Browser"),
    "browser_back": ("web", "Web Browser"),
    "browser_screenshot": ("web", "Web Browser"),
    "browser_close": ("web", "Web Browser"),
    "see_page": ("web", "Web Browser"),
}

_PHONOS_DB_TOOLS: dict[str, tuple[str, str]] = {
    "list_projects": ("phonos_projects", "Phonos Projects DB"),
    "get_project": ("phonos_projects", "Phonos Projects DB"),
    "open_project": ("phonos_projects", "Phonos Projects DB"),
    "get_project_members": ("phonos_projects", "Phonos Projects DB"),
    "get_project_activity": ("phonos_projects", "Phonos Projects DB"),
    "get_project_stats": ("phonos_projects", "Phonos Projects DB"),
    "search_projects": ("phonos_projects", "Phonos Projects DB"),
    "list_jobs": ("phonos_jobs", "Phonos Jobs DB"),
    "get_job": ("phonos_jobs", "Phonos Jobs DB"),
    "open_job": ("phonos_jobs", "Phonos Jobs DB"),
    "get_job_logs": ("phonos_jobs", "Phonos Jobs DB"),
    "get_job_artifacts": ("phonos_jobs", "Phonos Jobs DB"),
    "get_job_queue": ("phonos_jobs", "Phonos Jobs DB"),
    "get_job_timeline": ("phonos_jobs", "Phonos Jobs DB"),
    "job_scores": ("phonos_jobs", "Phonos Jobs DB"),
    "compare_jobs": ("phonos_jobs", "Phonos Jobs DB"),
    "get_custom_model_job_result": ("phonos_jobs", "Phonos Jobs DB"),
    "list_models": ("phonos_models", "Phonos Models DB"),
    "get_model": ("phonos_models", "Phonos Models DB"),
    "get_model_runtime": ("phonos_models", "Phonos Models DB"),
    "recommend_model": ("phonos_models", "Phonos Models DB"),
    "list_custom_models": ("phonos_models", "Phonos Models DB"),
    "get_custom_model": ("phonos_models", "Phonos Models DB"),
    "test_custom_model_endpoint": ("phonos_models", "Phonos Models DB"),
    "model_input_schema": ("phonos_models", "Phonos Models DB"),
    "match_models_to_input": ("phonos_models", "Phonos Models DB"),
    "model_compatibility_matrix": ("phonos_models", "Phonos Models DB"),
    "check_model_ready": ("phonos_models", "Phonos Models DB"),
    "estimate_job_cost": ("phonos_models", "Phonos Models DB"),
    "list_model_library": ("phonos_models", "Phonos Models DB"),
    "get_library_model": ("phonos_models", "Phonos Models DB"),
    "check_model_providers": ("phonos_models", "Phonos Models DB"),
    "get_model_deploy_status": ("phonos_models", "Phonos Models DB"),
    "get_library_model_logs": ("phonos_models", "Phonos Models DB"),
    "deploy_library_model": ("phonos_models", "Phonos Models DB"),
    "manage_library_model": ("phonos_models", "Phonos Models DB"),
    "model_guide": ("phonos_models", "Phonos Models DB"),
    "design_recipe": ("phonos_models", "Phonos Models DB"),
    "check_model_run": ("phonos_models", "Phonos Models DB"),
    "list_files": ("phonos_files", "Phonos Files DB"),
    "search_files": ("phonos_files", "Phonos Files DB"),
    "get_file": ("phonos_files", "Phonos Files DB"),
    "open_file": ("phonos_files", "Phonos Files DB"),
    "read_file_text": ("phonos_files", "Phonos Files DB"),
    "list_notebooks": ("phonos_notebooks", "Phonos Notebooks DB"),
    "get_notebook": ("phonos_notebooks", "Phonos Notebooks DB"),
    "list_notebook_runs": ("phonos_notebooks", "Phonos Notebooks DB"),
    "notebook_read": ("phonos_notebooks", "Phonos Notebooks DB"),
    "notebook_edit": ("phonos_notebooks", "Phonos Notebooks DB"),
    "notebook_run": ("phonos_notebooks", "Phonos Notebooks DB"),
    "list_pipelines": ("phonos_pipelines", "Phonos Pipelines DB"),
    "get_pipeline": ("phonos_pipelines", "Phonos Pipelines DB"),
    "list_flows": ("phonos_flows", "Phonos Flows DB"),
    "get_flow": ("phonos_flows", "Phonos Flows DB"),
    "list_teams": ("phonos_teams", "Phonos Teams DB"),
    "get_team": ("phonos_teams", "Phonos Teams DB"),
    "get_activity": ("phonos_activity", "Phonos Activity DB"),
    "get_notifications": ("phonos_activity", "Phonos Activity DB"),
    "list_tickets": ("phonos_tickets", "Phonos Tickets DB"),
    "get_ticket": ("phonos_tickets", "Phonos Tickets DB"),
    "global_search": ("phonos_search", "Phonos Workspace DB"),
    "get_me": ("phonos_account", "Phonos Account DB"),
    "get_usage": ("phonos_account", "Phonos Account DB"),
    "platform_status": ("phonos_runtime", "Phonos Runtime"),
    "workflow_status": ("phonos_runtime", "Phonos Runtime"),
    "list_containers": ("phonos_runtime", "Phonos Runtime"),
    "container_logs": ("phonos_runtime", "Phonos Runtime"),
    "graph_query": ("phonos_kg", "Knowledge Graph DB"),
    "graph_search": ("phonos_kg", "Knowledge Graph DB"),
    "graph_upsert": ("phonos_kg", "Knowledge Graph DB"),
    "graph_link": ("phonos_kg", "Knowledge Graph DB"),
    "graph_merge": ("phonos_kg", "Knowledge Graph DB"),
    "graph_import_project": ("phonos_kg", "Knowledge Graph DB"),
    "graph_delete": ("phonos_kg", "Knowledge Graph DB"),
    "graph_cypher": ("phonos_kg", "Knowledge Graph DB"),
    "graph_enrich": ("phonos_kg", "Knowledge Graph DB"),
    "library_search": ("phonos_library", "Paper Library DB"),
    "library_list": ("phonos_library", "Paper Library DB"),
    "library_add": ("phonos_library", "Paper Library DB"),
    "library_read": ("phonos_library", "Paper Library DB"),
    "library_update": ("phonos_library", "Paper Library DB"),
    "library_remove": ("phonos_library", "Paper Library DB"),
    "library_cite": ("phonos_library", "Paper Library DB"),
    "journal_list": ("phonos_journal", "Research Journal DB"),
    "journal_add": ("phonos_journal", "Research Journal DB"),
    "journal_update": ("phonos_journal", "Research Journal DB"),
    "evidence_add": ("phonos_journal", "Research Journal DB"),
    "evidence_list": ("phonos_journal", "Research Journal DB"),
    "blackboard_post": ("phonos_journal", "Scientific Blackboard"),
    "blackboard_read": ("phonos_journal", "Scientific Blackboard"),
    "ledger_record": ("phonos_journal", "Candidate Ledger DB"),
    "ledger_query": ("phonos_journal", "Candidate Ledger DB"),
    "pareto_rank": ("phonos_journal", "Candidate Ledger DB"),
    "hypothesis_add": ("phonos_journal", "Hypothesis Tree DB"),
    "hypothesis_update": ("phonos_journal", "Hypothesis Tree DB"),
    "hypothesis_tree": ("phonos_journal", "Hypothesis Tree DB"),
    "campaign_start": ("phonos_journal", "Scientific Campaign DB"),
    "campaign_milestone": ("phonos_journal", "Scientific Campaign DB"),
    "campaign_park": ("phonos_journal", "Scientific Campaign DB"),
    "verify_claims": ("phonos_journal", "Deterministic Verifier"),
    "load_playbook": ("phonos_journal", "Scientific Playbooks"),
    "record_project_lesson": ("phonos_journal", "Project Lessons DB"),
    "list_artifacts": ("phonos_artifacts", "Session Artifacts"),
}

_DB_PRETTY = {
    "pdb": "RCSB PDB",
    "rcsb": "RCSB PDB",
    "uniprot": "UniProt",
    "alphafold": "AlphaFold DB",
    "pubchem": "PubChem",
    "chembl": "ChEMBL",
    "ncbi_protein": "NCBI Protein",
    "ncbi_nucleotide": "NCBI Nucleotide",
    "pubmed": "PubMed",
    "europepmc": "Europe PMC",
    "ensembl": "Ensembl",
    "clinvar": "ClinVar",
    "opentargets": "Open Targets",
    "stringdb": "STRING DB",
    "kegg": "KEGG",
    "reactome": "Reactome",
    "wikipedia": "Wikipedia",
    "web": "Web Search",
    "deep_research": "Deep Research",
}

_WORKSPACE_TOOLS = {
    "ws_list", "ws_read", "ws_write", "ws_edit", "ws_search", "ws_delete",
    "ws_import_project_file", "ws_import_job_output",
}

_BIO_JOB_TOOLS = {
    "propose_job", "propose_custom_model_job", "prepare_job", "wait_for_job",
    "propose_pipeline", "summarize_job_result", "read_job_output", "run_model",
    "run_models", "run_alphagenome", "run_cellgemma", "cellgemma_predict", "submit_job",
    "job_scores", "compare_jobs", "check_model_run",
}

_VIEWER_TOOLS = {
    "get_viewer_context", "read_viewer_structure", "viewer_sequence",
    "viewer_selection", "find_in_viewer_structure",
}

_SHELL_TOOLS = {"run_command", "run_python", "phonos_cli", "python_session"}
_NOTE_TOOLS = {"save_note", "list_notes", "read_note", "delete_note"}
_DELEGATE_TOOLS = {"delegate_task", "delegate_parallel", "spawn_team_lead", "spawn_team_parallel", "message_team_lead", "spawn_subgoals"}


def _clip(value: Any, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return (text[: max(1, limit - 1)] + "…") if len(text) > limit else text


def _safe_slug(value: Any, limit: int = 80) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.:/-]+", "_", str(value or "").strip())
    return cleaned[:limit] or "item"


def _safe_json_preview(value: Any, limit: int = 4000) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return value[:limit]
    try:
        raw = json.dumps(jsonable(value), ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        return str(value)[:limit]
    if len(raw) <= limit:
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            return raw
    return raw[:limit] + "…"


def tool_category(name: str) -> str:
    if name in _DELEGATE_TOOLS:
        return "subagent"
    if name in _PUBLIC_DB_TOOLS or name in ("database_list", "database_search", "database_import", "database_fetch", "database_bulk_import"):
        return "database"
    if name in _PHONOS_DB_TOOLS or name.startswith(("graph_", "library_", "journal_")):
        return "phonos_db"
    if name in _WORKSPACE_TOOLS:
        return "workspace"
    if name in _BIO_JOB_TOOLS or name.startswith(("run_model", "propose_", "alphagenome_", "cellgemma_")):
        return "bio_job"
    if name in _VIEWER_TOOLS:
        return "viewer"
    if name in _SHELL_TOOLS:
        return "shell"
    if name in _NOTE_TOOLS:
        return "memory"
    if name == "update_plan":
        return "plan"
    return "analysis"


def _tool_subtitle(name: str, args: dict | None) -> str:
    args = args if isinstance(args, dict) else {}
    for key in ("query", "identifier", "path", "database", "model", "model_id",
                "job_id", "pdb_id", "accession", "pmid", "gene", "title", "command",
                "url", "task", "name", "project_id", "file_id"):
        val = args.get(key)
        if val not in (None, "", [], {}):
            if key == "database" and args.get("query"):
                return f"{val}: {_clip(args.get('query'), 64)}"
            if key == "database" and args.get("identifier"):
                return f"{val}: {_clip(args.get('identifier'), 64)}"
            return _clip(f"{key}={val}", 80)
    if name == "delegate_parallel" and isinstance(args.get("tasks"), list):
        return f"{len(args['tasks'])} parallel subagents"
    return tool_category(name).replace("_", " ")


def _node_out(row) -> dict:
    item = as_dict(row) or {}
    return {
        "id": item.get("id"),
        "chat_id": item.get("chat_id"),
        "node_key": item.get("node_key"),
        "kind": item.get("kind"),
        "label": item.get("label") or "",
        "subtitle": item.get("subtitle") or "",
        "status": item.get("status") or "done",
        "turn_index": int(item.get("turn_index") or 0),
        "parent_key": item.get("parent_key") or None,
        "data": load_json(item.get("data"), {}) or {},
        "created_at": jsonable(item.get("created_at")),
        "updated_at": jsonable(item.get("updated_at")),
    }


def _edge_out(row) -> dict:
    item = as_dict(row) or {}
    return {
        "id": item.get("id"),
        "chat_id": item.get("chat_id"),
        "edge_key": item.get("edge_key"),
        "source_key": item.get("source_key"),
        "target_key": item.get("target_key"),
        "relation": item.get("relation") or "linked",
        "label": item.get("label") or "",
        "data": load_json(item.get("data"), {}) or {},
        "created_at": jsonable(item.get("created_at")),
    }


def upsert_node(
    db,
    chat_id: int,
    node_key: str,
    *,
    kind: str,
    label: str,
    subtitle: str = "",
    status: str = "done",
    turn_index: int = 0,
    parent_key: str | None = None,
    data: dict | None = None,
    merge_data: bool = True,
    commit: bool = True,
) -> dict:
    ensure_schema(db)
    existing = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, node_key),
    ).fetchone()
    existing_dict = as_dict(existing) if existing else None
    merged_data: dict[str, Any] = {}
    if existing_dict:
        prev = load_json(existing_dict.get("data"), {})
        if isinstance(prev, dict):
            if merge_data:
                merged_data.update(prev)
            else:
                for keep in ("user_note", "user_tags", "pinned_pos", "collapsed"):
                    if keep in prev:
                        merged_data[keep] = prev[keep]
    if isinstance(data, dict):
        for k, v in data.items():
            if v is not None:
                merged_data[k] = v

    clean_label = _clip(label, 140) or node_key
    clean_sub = _clip(subtitle, 160)
    data_text = as_json(merged_data) or "{}"

    if existing_dict:
        db.execute(
            f"UPDATE {NODES_TABLE} SET kind = %s, label = %s, subtitle = %s, "
            "status = %s, turn_index = %s, parent_key = %s, data = %s, updated_at = CURRENT_TIMESTAMP "
            "WHERE chat_id = %s AND node_key = %s",
            (
                kind or existing_dict.get("kind") or "tool",
                clean_label,
                clean_sub,
                status or existing_dict.get("status") or "done",
                int(turn_index if turn_index is not None else (existing_dict.get("turn_index") or 0)),
                parent_key if parent_key is not None else existing_dict.get("parent_key"),
                data_text,
                chat_id,
                node_key,
            ),
        )
    else:
        db.execute(
            f"INSERT INTO {NODES_TABLE} "
            "(chat_id, node_key, kind, label, subtitle, status, turn_index, parent_key, data, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (
                chat_id,
                node_key,
                kind,
                clean_label,
                clean_sub,
                status,
                int(turn_index or 0),
                parent_key,
                data_text,
            ),
        )
    if commit:
        db.commit()
    row = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, node_key),
    ).fetchone()
    return _node_out(row)


def upsert_edge(
    db,
    chat_id: int,
    source_key: str,
    target_key: str,
    relation: str,
    *,
    label: str = "",
    data: dict | None = None,
    edge_key: str | None = None,
    commit: bool = True,
) -> dict:
    ensure_schema(db)
    ekey = edge_key or f"{source_key}->{relation}->{target_key}"
    existing = db.execute(
        f"SELECT * FROM {EDGES_TABLE} WHERE chat_id = %s AND edge_key = %s",
        (chat_id, ekey),
    ).fetchone()
    clean_label = _clip(label or relation.replace("_", " "), 80)
    data_text = as_json(data or {}) or "{}"
    if existing:
        db.execute(
            f"UPDATE {EDGES_TABLE} SET label = %s, data = %s WHERE chat_id = %s AND edge_key = %s",
            (clean_label, data_text, chat_id, ekey),
        )
    else:
        db.execute(
            f"INSERT INTO {EDGES_TABLE} "
            "(chat_id, edge_key, source_key, target_key, relation, label, data, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)",
            (chat_id, ekey, source_key, target_key, relation, clean_label, data_text),
        )
    if commit:
        db.commit()
    row = db.execute(
        f"SELECT * FROM {EDGES_TABLE} WHERE chat_id = %s AND edge_key = %s",
        (chat_id, ekey),
    ).fetchone()
    return _edge_out(row)


def next_turn_index(db, chat_id: int) -> int:
    ensure_schema(db)
    row = db.execute(
        f"SELECT MAX(turn_index) AS m FROM {NODES_TABLE} WHERE chat_id = %s",
        (chat_id,),
    ).fetchone()
    val = (as_dict(row) or {}).get("m")
    return int(val or 0) + 1


# ---------------------------------------------------------------------------
# High-level lifecycle recorders
# ---------------------------------------------------------------------------
def ensure_session_node(db, chat: dict, *, model: str = "", commit: bool = True) -> dict:
    chat_id = int(chat["id"])
    subtitle_parts = []
    if chat.get("project_name"):
        subtitle_parts.append(f"Project: {chat['project_name']}")
    elif chat.get("project_id"):
        subtitle_parts.append(f"Project #{chat['project_id']}")
    else:
        subtitle_parts.append("Personal Session")
    if model or chat.get("model"):
        subtitle_parts.append(str(model or chat.get("model")))
    return upsert_node(
        db,
        chat_id,
        f"session:{chat_id}",
        kind="session",
        label=chat.get("title") or "Pandora Session",
        subtitle=" · ".join(subtitle_parts),
        status="ok",
        turn_index=0,
        parent_key=None,
        data={
            "chat_id": chat_id,
            "title": chat.get("title") or "New chat",
            "project_id": chat.get("project_id"),
            "project_name": chat.get("project_name"),
            "model": model or chat.get("model") or "",
        },
        commit=commit,
    )


def record_turn_start(
    db,
    chat: dict,
    user_message: dict,
    context: dict | None,
    *,
    model: str = "",
    turn_index: int | None = None,
) -> dict:
    chat_id = int(chat["id"])
    t_idx = turn_index if turn_index is not None else next_turn_index(db, chat_id)
    nodes: list[dict] = []
    edges: list[dict] = []

    sess = ensure_session_node(db, chat, model=model, commit=False)
    nodes.append(sess)

    msg_id = user_message.get("id")
    input_key = f"input:{msg_id}" if msg_id is not None else f"input:t{t_idx}"
    prompt_text = str(user_message.get("content") or "")
    inp = upsert_node(
        db,
        chat_id,
        input_key,
        kind="input",
        label=_clip(prompt_text, 72) or f"Turn {t_idx}",
        subtitle=f"User prompt · Turn {t_idx}",
        status="done",
        turn_index=t_idx,
        parent_key=sess["node_key"],
        data={
            "message_id": msg_id,
            "prompt": prompt_text[:12000],
            "turn_index": t_idx,
            "model": model,
            "context": _safe_json_preview(context, 3000) if context else None,
        },
        commit=False,
    )
    nodes.append(inp)
    edges.append(upsert_edge(
        db, chat_id, sess["node_key"], input_key, "prompted",
        label=f"turn {t_idx}", commit=False,
    ))
    if t_idx > 1:
        prev_row = db.execute(
            f"SELECT node_key FROM {NODES_TABLE} WHERE chat_id = %s AND kind = 'input' AND node_key != %s "
            "ORDER BY turn_index DESC, id DESC LIMIT 1",
            (chat_id, input_key),
        ).fetchone()
        prev_key = (as_dict(prev_row) or {}).get("node_key")
        if prev_key:
            edges.append(upsert_edge(
                db, chat_id, str(prev_key), input_key, "next_turn",
                label=f"turn {t_idx}", commit=False,
            ))

    if isinstance(context, dict):
        viewer = context.get("viewer")
        if isinstance(viewer, dict) and viewer.get("attached"):
            vname = viewer.get("name") or "3D Structure"
            vkey = f"context:viewer:{_safe_slug(vname, 48)}"
            vnode = upsert_node(
                db, chat_id, vkey, kind="context",
                label=f"3D Viewer: {vname}", subtitle="Attached structure context",
                status="ok", turn_index=t_idx, parent_key=input_key,
                data={"context_type": "viewer", "viewer": _safe_json_preview(viewer, 3000)},
                commit=False,
            )
            nodes.append(vnode)
            edges.append(upsert_edge(
                db, chat_id, vkey, input_key, "attached_context",
                label="3D context", commit=False,
            ))
        entity = context.get("entity")
        if isinstance(entity, dict) and entity.get("type"):
            etype = str(entity.get("type"))
            eid = entity.get("id")
            elabel = entity.get("label") or (f"{etype} #{eid}" if eid is not None else etype)
            ekey = f"context:{_safe_slug(etype, 24)}:{_safe_slug(eid if eid is not None else elabel, 40)}"
            enode = upsert_node(
                db, chat_id, ekey, kind="context",
                label=str(elabel), subtitle=f"Context · {etype}",
                status="ok", turn_index=t_idx, parent_key=input_key,
                data={"context_type": etype, "entity": _safe_json_preview(entity, 1000)},
                commit=False,
            )
            nodes.append(enode)
            edges.append(upsert_edge(
                db, chat_id, ekey, input_key, "attached_context",
                label=etype, commit=False,
            ))

    db.commit()
    return {"nodes": nodes, "edges": edges, "input_key": input_key, "turn_index": t_idx}


def record_model_step_start(
    db,
    chat_id: int,
    *,
    source_key: str,
    model: str,
    turn_index: int = 1,
    step: int = 1,
) -> dict:
    """Create a live 'running' model step node as soon as the model begins thinking/streaming."""
    mkey = f"model:live:{turn_index}:{step}"
    label = model.split("/")[-1] if model else "Model"
    mnode = upsert_node(
        db, chat_id, mkey, kind="model",
        label=label, subtitle=f"Step {step} · thinking…", status="running",
        turn_index=turn_index, parent_key=source_key,
        data={
            "model": model,
            "step": step,
            "live": True,
        },
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, source_key, mkey, "responded",
        label=f"step {step}", commit=False,
    )
    db.commit()
    return {"nodes": [mnode], "edges": [edge], "model_key": mkey}


def clear_live_model_step(db, chat_id: int, live_key: str) -> dict:
    """Remove an unfinished live model placeholder node (e.g. on cancellation/error)."""
    if not live_key:
        return {"nodes": [], "edges": []}
    ensure_schema(db)
    db.execute(
        f"DELETE FROM {EDGES_TABLE} WHERE chat_id = %s AND (source_key = %s OR target_key = %s)",
        (chat_id, live_key, live_key),
    )
    db.execute(
        f"DELETE FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, live_key),
    )
    db.commit()
    return {"nodes": [], "edges": [], "remove_nodes": [live_key]}


def record_model_step(
    db,
    chat_id: int,
    *,
    message_id: int | str,
    source_key: str,
    model: str,
    content: str = "",
    tool_calls: list | None = None,
    usage: dict | None = None,
    turn_index: int = 1,
    step: int = 1,
    status: str = "done",
    live_key: str | None = None,
    fed_from: list[str] | None = None,
) -> dict:
    mkey = f"model:{message_id}"
    replace_nodes: dict[str, str] = {}
    if live_key and live_key != mkey:
        ensure_schema(db)
        db.execute(
            f"DELETE FROM {EDGES_TABLE} WHERE chat_id = %s AND (source_key = %s OR target_key = %s)",
            (chat_id, live_key, live_key),
        )
        db.execute(
            f"DELETE FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
            (chat_id, live_key),
        )
        replace_nodes[live_key] = mkey
    n_calls = len(tool_calls or [])
    usage = usage if isinstance(usage, dict) else {}
    tokens = usage.get("total_tokens") or (
        int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    )
    sub_bits = [f"Step {step}"]
    if n_calls:
        sub_bits.append(f"{n_calls} tool call" + ("s" if n_calls != 1 else ""))
    else:
        sub_bits.append("final answer")
    if tokens:
        sub_bits.append(f"{tokens} tok")

    label = model.split("/")[-1] if model else "Model"
    mnode = upsert_node(
        db, chat_id, mkey, kind="model",
        label=label, subtitle=" · ".join(sub_bits), status=status,
        turn_index=turn_index, parent_key=source_key,
        data={
            "message_id": message_id,
            "model": model,
            "step": step,
            "tool_call_count": n_calls,
            "usage": _safe_json_preview(usage, 1000),
            "answer_preview": str(content or "")[:6000],
        },
        commit=False,
    )
    edges = [upsert_edge(
        db, chat_id, source_key, mkey, "responded",
        label=f"step {step}", commit=False,
    )]
    for fkey in (fed_from or []):
        if fkey and fkey != mkey and fkey != source_key:
            edges.append(upsert_edge(
                db, chat_id, fkey, mkey, "fed_into",
                label="result", commit=False,
            ))
    db.commit()
    out = {"nodes": [mnode], "edges": edges, "model_key": mkey}
    if replace_nodes:
        out["replace_nodes"] = replace_nodes
    return out


def _extract_linked_entities(
    db,
    chat_id: int,
    tool_node_key: str,
    name: str,
    args: dict | None,
    result: dict | None,
    *,
    turn_index: int,
) -> tuple[list[dict], list[dict]]:
    args = args if isinstance(args, dict) else {}
    result = result if isinstance(result, dict) else {}
    nodes: list[dict] = []
    edges: list[dict] = []

    if name in ("database_search", "database_import", "database_list", "database_fetch", "database_bulk_import"):
        db_id = str(args.get("database") or result.get("database") or "public_databases").lower()
        db_title = _DB_PRETTY.get(db_id, db_id.upper() if len(db_id) <= 6 else db_id.title())
        db_key = f"db:{_safe_slug(db_id, 40)}"
        query = args.get("query") or args.get("identifier") or ""
        n_res = len(result.get("results") or []) if isinstance(result.get("results"), list) else None
        sub = f"Database · {n_res} hits" if n_res is not None else "Public Bio Database"
        dnode = upsert_node(
            db, chat_id, db_key, kind="database", label=db_title, subtitle=sub, status="ok",
            turn_index=turn_index, parent_key=tool_node_key,
            data={
                "database": db_id,
                "last_query": _clip(query, 240),
                "last_summary": _clip(result.get("summary") or "", 400),
                "sample_results": _safe_json_preview((result.get("results") or [])[:8], 3000),
            },
            commit=False,
        )
        nodes.append(dnode)
        rel = "imported_from" if "import" in name else "queried_db"
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, db_key, rel,
            label=_clip(query or rel.replace("_", " "), 40), commit=False,
        ))
    elif name in _PUBLIC_DB_TOOLS:
        db_id, db_title = _PUBLIC_DB_TOOLS[name]
        db_key = f"db:{db_id}"
        query = args.get("query") or args.get("pmid") or args.get("accession") or args.get("pdb_id") or args.get("gene") or args.get("name") or args.get("url") or args.get("topic") or ""
        dnode = upsert_node(
            db, chat_id, db_key, kind="database", label=db_title, subtitle="External Knowledge / DB", status="ok",
            turn_index=turn_index, parent_key=tool_node_key,
            data={
                "database": db_id,
                "tool": name,
                "last_query": _clip(query, 240),
                "last_summary": _clip(result.get("summary") or "", 400),
            },
            commit=False,
        )
        nodes.append(dnode)
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, db_key, "queried_db",
            label=_clip(query or name.replace("_", " "), 40), commit=False,
        ))
    elif name in _PHONOS_DB_TOOLS or name.startswith(("graph_", "library_", "journal_")):
        db_id, db_title = _PHONOS_DB_TOOLS.get(name, (
            "phonos_kg" if name.startswith("graph_") else ("phonos_library" if name.startswith("library_") else "phonos_journal"),
            "Knowledge Graph DB" if name.startswith("graph_") else ("Paper Library DB" if name.startswith("library_") else "Research Journal DB"),
        ))
        db_key = f"db:{db_id}"
        dnode = upsert_node(
            db, chat_id, db_key, kind="database", label=db_title, subtitle="Phonos Database", status="ok",
            turn_index=turn_index, parent_key=tool_node_key,
            data={
                "database": db_id,
                "last_tool": name,
                "last_summary": _clip(result.get("summary") or "", 400),
            },
            commit=False,
        )
        nodes.append(dnode)
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, db_key, "queried_db",
            label=name.replace("_", " "), commit=False,
        ))

    # Shared workspace file connections across ANY tool (ws_*, analysis, bio runs, artifacts)
    ws_path = result.get("workspace_path") or args.get("workspace_path") or (
        (result.get("path") or args.get("path"))
        if name in ("ws_write", "ws_edit", "ws_read", "ws_delete", "ws_import_project_file",
                    "ws_import_job_output", "fasta_patch", "table_query", "artifact_from_workspace")
        else None
    )
    if ws_path:
        fkey = f"artifact:ws:{_safe_slug(ws_path, 70)}"
        action = {
            "ws_write": "wrote_file", "ws_edit": "wrote_file", "fasta_patch": "wrote_file",
            "ws_read": "read_file", "table_query": "read_file", "artifact_from_workspace": "read_file",
            "ws_delete": "deleted_file", "ws_import_project_file": "imported_file",
            "ws_import_job_output": "imported_file",
        }.get(name, "used_file")
        fnode = upsert_node(
            db, chat_id, fkey, kind="artifact",
            label=str(ws_path).rsplit("/", 1)[-1] or str(ws_path),
            subtitle=f"Workspace · {ws_path}",
            status="error" if name == "ws_delete" else "ok",
            turn_index=turn_index, parent_key=tool_node_key,
            data={
                "artifact_type": "workspace_file",
                "path": str(ws_path),
                "bytes": result.get("bytes"),
                "change_id": result.get("change_id"),
            },
            commit=False,
        )
        nodes.append(fnode)
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, fkey, action,
            label=action.replace("_", " "), commit=False,
        ))

    # Project file connections (imported files, read_file_text, structure tools, bio inputs)
    file_id = result.get("file_id") or args.get("file_id")
    if file_id or (name in ("database_import", "database_bulk_import") and result.get("name")):
        fref = file_id or result.get("name")
        fkey = f"artifact:file:{_safe_slug(fref, 64)}"
        fname = result.get("name") or result.get("filename") or args.get("filename") or f"File #{file_id}"
        fsub = (f"Imported · {result.get('folder') or 'database-imports'}"
                if name in ("database_import", "database_bulk_import") else "Project File")
        fnode = upsert_node(
            db, chat_id, fkey, kind="artifact",
            label=str(fname),
            subtitle=fsub,
            status="ok", turn_index=turn_index, parent_key=tool_node_key,
            data={
                "artifact_type": "project_file",
                "file_id": file_id,
                "name": str(fname),
                "bytes": result.get("bytes"),
                "project_id": result.get("project_id"),
            },
            commit=False,
        )
        nodes.append(fnode)
        frel = "created_artifact" if name in ("database_import", "database_bulk_import", "save_artifact_to_project") else "used_file"
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, fkey, frel,
            label="saved file" if frel == "created_artifact" else "project file", commit=False,
        ))

    # Shared PDB structure entity across database lookups, structure tools, and bio-model runs
    pdb_id = result.get("pdb_id") or args.get("pdb_id")
    if isinstance(pdb_id, str) and 3 <= len(pdb_id.strip()) <= 8:
        pcode = pdb_id.strip().upper()
        pkey = f"artifact:pdb:{_safe_slug(pcode, 24)}"
        pnode = upsert_node(
            db, chat_id, pkey, kind="artifact",
            label=f"PDB {pcode}", subtitle="3D Structure Entity",
            status="ok", turn_index=turn_index, parent_key=tool_node_key,
            data={"artifact_type": "pdb_structure", "pdb_id": pcode},
            commit=False,
        )
        nodes.append(pnode)
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, pkey, "analyzed_structure",
            label=pcode, commit=False,
        ))

    # Bio-model jobs & multi-stage campaign chaining (source_job_id -> job_id)
    job_id = result.get("job_id") or args.get("job_id")
    job_ids_list = result.get("job_ids") or args.get("job_ids")
    source_job_id = args.get("source_job_id") or result.get("source_job_id")
    draft = (result.get("client_action") or {}).get("draft") if isinstance(result.get("client_action"), dict) else None
    created_job_keys: list[str] = []
    if job_id or draft or (isinstance(job_ids_list, list) and job_ids_list):
        jmodel = (draft or {}).get("model") or result.get("model") or args.get("model") or args.get("model_id") or name
        refs = []
        if job_id:
            refs.append(job_id)
        if isinstance(job_ids_list, list):
            for jid in job_ids_list[:8]:
                if jid and jid not in refs:
                    refs.append(jid)
        if not refs and draft:
            refs.append(f"{jmodel}_{tool_node_key}")
        jstatus = str(result.get("status") or ("pending" if draft else "ok")).lower()
        norm_status = "error" if jstatus in ("failed", "error") else (
            "running" if jstatus in ("running", "processing", "queued", "pending") else "ok"
        )
        for jref in refs:
            jkey = f"artifact:job:{_safe_slug(jref, 64)}"
            jnode = upsert_node(
                db, chat_id, jkey, kind="artifact",
                label=str((draft or {}).get("name") or result.get("name") or f"Job #{jref}"),
                subtitle=f"Bio-Model · {jmodel}",
                status=norm_status, turn_index=turn_index, parent_key=tool_node_key,
                data={
                    "artifact_type": "bio_job",
                    "job_id": jref,
                    "model": jmodel,
                    "status": jstatus,
                    "draft": _safe_json_preview(draft, 2000) if draft else None,
                },
                commit=False,
            )
            nodes.append(jnode)
            created_job_keys.append(jkey)
            jrel = "submitted_job" if name in ("run_model", "run_models", "propose_job", "propose_custom_model_job", "submit_job", "run_alphagenome", "run_cellgemma") else "inspected_job"
            edges.append(upsert_edge(
                db, chat_id, tool_node_key, jkey, jrel,
                label=str(jmodel), commit=False,
            ))
    if source_job_id:
        s_jkey = f"artifact:job:{_safe_slug(source_job_id, 64)}"
        s_jnode = upsert_node(
            db, chat_id, s_jkey, kind="artifact",
            label=f"Job #{source_job_id}", subtitle="Source Bio-Model Job",
            status="ok", turn_index=turn_index, parent_key=tool_node_key,
            data={"artifact_type": "bio_job", "job_id": source_job_id},
            commit=False,
        )
        nodes.append(s_jnode)
        edges.append(upsert_edge(
            db, chat_id, s_jkey, tool_node_key, "fed_job",
            label="source job", commit=False,
        ))
        for dst_jkey in created_job_keys:
            if dst_jkey != s_jkey:
                edges.append(upsert_edge(
                    db, chat_id, s_jkey, dst_jkey, "fed_job",
                    label="next stage", commit=False,
                ))

    if name in ("create_artifact", "update_artifact", "show_artifact", "read_artifact", "artifact_diff",
                "save_artifact_to_project", "artifact_from_job", "artifact_from_workspace", "make_chart", "research_report"):
        art = result.get("artifact") if isinstance(result.get("artifact"), dict) else {}
        aid = art.get("uid") or art.get("id") or result.get("uid") or result.get("artifact_id") or args.get("uid") or args.get("artifact_id")
        atitle = art.get("title") or result.get("title") or args.get("title")
        if aid or atitle:
            akey = f"artifact:doc:{_safe_slug(aid or atitle, 64)}"
            akind = art.get("kind") or result.get("kind") or args.get("kind") or "artifact"
            anode = upsert_node(
                db, chat_id, akey, kind="artifact",
                label=str(atitle or f"Artifact #{aid}"),
                subtitle=f"Artifact · {akind}",
                status="ok", turn_index=turn_index, parent_key=tool_node_key,
                data={
                    "artifact_type": "copilot_artifact",
                    "artifact_id": aid,
                    "title": str(atitle or ""),
                    "kind": str(akind),
                },
                commit=False,
            )
            nodes.append(anode)
            edges.append(upsert_edge(
                db, chat_id, tool_node_key, akey, "created_artifact",
                label="updated" if name == "update_artifact" else ("opened" if name in ("show_artifact", "read_artifact") else "created"),
                commit=False,
            ))

    # Notebook entity links
    nb_id = result.get("notebook_id") or args.get("notebook_id")
    if nb_id:
        nb_key = f"artifact:nb:{_safe_slug(nb_id, 64)}"
        nb_node = upsert_node(
            db, chat_id, nb_key, kind="artifact",
            label=str(result.get("title") or result.get("name") or f"Notebook #{nb_id}"),
            subtitle="Phonos Notebook",
            status="ok", turn_index=turn_index, parent_key=tool_node_key,
            data={"artifact_type": "notebook", "notebook_id": nb_id},
            commit=False,
        )
        nodes.append(nb_node)
        edges.append(upsert_edge(
            db, chat_id, tool_node_key, nb_key, "touched_notebook",
            label=name.replace("_", " "), commit=False,
        ))

    if name in ("save_note", "read_note", "delete_note"):
        ntitle = (result.get("note") or {}).get("title") if isinstance(result.get("note"), dict) else None
        ntitle = ntitle or args.get("title")
        if ntitle:
            nkey = f"artifact:note:{_safe_slug(ntitle, 64)}"
            nnode = upsert_node(
                db, chat_id, nkey, kind="artifact",
                label=f"Note: {ntitle}", subtitle="Pandora Memory",
                status="ok", turn_index=turn_index, parent_key=tool_node_key,
                data={"artifact_type": "memory_note", "title": ntitle},
                commit=False,
            )
            nodes.append(nnode)
            edges.append(upsert_edge(
                db, chat_id, tool_node_key, nkey, "saved_note" if name == "save_note" else "read_note",
                label=name.replace("_", " "), commit=False,
            ))

    return nodes, edges


def record_tool_call(
    db,
    chat_id: int,
    *,
    parent_key: str,
    call_id: str,
    name: str,
    arguments: dict | None,
    turn_index: int = 1,
    write: bool = False,
    approval: bool = False,
) -> dict:
    tkey = f"tool:{call_id}"
    cat = tool_category(name)
    node = upsert_node(
        db, chat_id, tkey, kind="tool",
        label=name.replace("_", " "),
        subtitle=_tool_subtitle(name, arguments),
        status="pending" if approval else "running",
        turn_index=turn_index, parent_key=parent_key,
        data={
            "call_id": call_id,
            "tool_name": name,
            "category": cat,
            "write": bool(write),
            "approval": bool(approval),
            "arguments": _safe_json_preview(arguments or {}, 4000),
        },
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, parent_key, tkey, "called_tool",
        label=cat.replace("_", " "), commit=False,
    )
    extra_nodes, extra_edges = _extract_linked_entities(
        db, chat_id, tkey, name, arguments or {}, {}, turn_index=turn_index,
    )
    db.commit()
    return {"nodes": [node] + extra_nodes, "edges": [edge] + extra_edges, "tool_key": tkey}


def record_tool_result(
    db,
    chat_id: int,
    *,
    call_id: str,
    name: str,
    arguments: dict | None,
    result: dict | None,
    ok: bool,
    summary: str = "",
    preview: str = "",
    duration_s: float | None = None,
    turn_index: int = 1,
) -> dict:
    tkey = f"tool:{call_id}"
    cat = tool_category(name)
    res_dict = result if isinstance(result, dict) else {}
    sub = _tool_subtitle(name, arguments)
    if duration_s is not None:
        sub = f"{sub} · {round(float(duration_s), 2)}s"
    node = upsert_node(
        db, chat_id, tkey, kind="tool",
        label=name.replace("_", " "), subtitle=sub,
        status="ok" if ok else "error", turn_index=turn_index,
        data={
            "call_id": call_id,
            "tool_name": name,
            "category": cat,
            "ok": bool(ok),
            "summary": _clip(summary or res_dict.get("summary") or res_dict.get("error") or "", 600),
            "preview": (preview or "")[:6000] if preview else _safe_json_preview(res_dict, 4000),
            "duration_s": round(float(duration_s), 2) if duration_s is not None else None,
        },
        commit=False,
    )
    extra_nodes, extra_edges = _extract_linked_entities(
        db, chat_id, tkey, name, arguments or {}, res_dict, turn_index=turn_index,
    )
    db.commit()
    return {"nodes": [node] + extra_nodes, "edges": extra_edges}


def used_subagent_codenames(db, chat_id: int) -> set[str]:
    """Return codenames already assigned to subagents in this chat session."""
    ensure_schema(db)
    rows = db.execute(
        f"SELECT label, data FROM {NODES_TABLE} WHERE chat_id = %s AND kind = 'subagent'",
        (chat_id,),
    ).fetchall()
    used: set[str] = set()
    for row in rows or []:
        item = as_dict(row) or {}
        data = load_json(item.get("data"), {}) or {}
        cname = data.get("codename") or item.get("label")
        if cname:
            used.add(str(cname))
    return used


def record_subagent_start(
    db,
    chat_id: int,
    *,
    parent_call_id: str,
    sub_id: str,
    role: str,
    role_label: str,
    task: str,
    model: str = "",
    codename: str = "",
    turn_index: int = 1,
    parent_sub_id: str = "",
    is_team_lead: bool = False,
    tier: int | None = None,
) -> dict:
    from .subagents import pick_codename

    skey = f"subagent:{sub_id}"
    parent_key = f"subagent:{parent_sub_id}" if parent_sub_id else f"tool:{parent_call_id}"
    role_title = role_label or role or "Helper"
    cname = (codename or "").strip() or pick_codename(
        used_subagent_codenames(db, chat_id),
        seed_key=f"{chat_id}:{sub_id}",
    )
    display_label = f"★ {cname}" if is_team_lead and not cname.startswith("★") else cname
    tier_tag = "Lead · " if is_team_lead else ("Tier-2 · " if parent_sub_id else "")
    node = upsert_node(
        db, chat_id, skey, kind="subagent",
        label=display_label,
        subtitle=_clip(f"{tier_tag}{role_title} · {task}" if task else f"{tier_tag}{role_title}", 96),
        status="running",
        turn_index=turn_index, parent_key=parent_key,
        data={
            "sub_id": sub_id,
            "codename": cname,
            "parent_call_id": parent_call_id,
            "parent_sub_id": parent_sub_id or "",
            "is_team_lead": bool(is_team_lead),
            "tier": int(tier) if tier is not None else (1 if is_team_lead else 2),
            "role": role or "general",
            "role_label": role_title,
            "task": str(task or "")[:2000],
            "model": model,
            "tools_used": [],
        },
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, parent_key, skey, "delegated_to",
        label=("team_lead" if is_team_lead else (role or "helper")), commit=False,
    )
    db.commit()
    return {"nodes": [node], "edges": [edge], "subagent_key": skey}


def record_subagent_tool(
    db,
    chat_id: int,
    *,
    sub_id: str,
    tool_index: int,
    name: str,
    arguments: dict | None = None,
    result: dict | None = None,
    ok: bool = True,
    summary: str = "",
    preview: str = "",
    duration_s: float | None = None,
    turn_index: int = 1,
) -> dict:
    skey = f"subagent:{sub_id}"
    tkey = f"subtool:{sub_id}:{tool_index}"
    cat = tool_category(name)
    sub = _tool_subtitle(name, arguments)
    if duration_s is not None:
        sub = f"{sub} · {round(float(duration_s), 2)}s"
    node = upsert_node(
        db, chat_id, tkey, kind="tool",
        label=name.replace("_", " "), subtitle=sub,
        status="ok" if ok else "error",
        turn_index=turn_index, parent_key=skey,
        data={
            "sub_id": sub_id,
            "tool_index": tool_index,
            "tool_name": name,
            "category": cat,
            "from_subagent": True,
            "ok": bool(ok),
            "arguments": _safe_json_preview(arguments or {}, 3000),
            "summary": _clip(summary, 500),
            "preview": (preview or "")[:4000] if preview else _safe_json_preview(result, 3000),
            "duration_s": round(float(duration_s), 2) if duration_s is not None else None,
        },
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, skey, tkey, "subagent_called",
        label=cat.replace("_", " "), commit=False,
    )
    extra_nodes, extra_edges = _extract_linked_entities(
        db, chat_id, tkey, name, arguments or {}, result or {"summary": summary}, turn_index=turn_index,
    )
    db.commit()
    return {"nodes": [node] + extra_nodes, "edges": [edge] + extra_edges}


def record_subagent_done(
    db,
    chat_id: int,
    *,
    sub_id: str,
    ok: bool,
    answer: str = "",
    error: str = "",
    duration_s: float | None = None,
    steps: int = 0,
    tools_used: Any = None,
    turn_index: int = 1,
) -> dict:
    skey = f"subagent:{sub_id}"
    existing = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, skey),
    ).fetchone()
    prev = _node_out(existing) if existing else {}
    prev_data = prev.get("data") or {}
    role_label = prev_data.get("role_label") or prev.get("label") or "Subagent"
    tool_count = len(tools_used) if isinstance(tools_used, list) else int(tools_used or 0)
    meta_bits = ["finished" if ok else "failed"]
    if duration_s is not None:
        meta_bits.append(f"{duration_s}s")
    if tool_count:
        meta_bits.append(f"{tool_count} tool" + ("s" if tool_count != 1 else ""))
    if steps:
        meta_bits.append(f"{steps} step" + ("s" if steps != 1 else ""))

    node = upsert_node(
        db, chat_id, skey, kind="subagent",
        label=prev.get("label") or str(role_label),
        subtitle=" · ".join(meta_bits),
        status="done" if ok else "error",
        turn_index=prev.get("turn_index") or turn_index,
        parent_key=prev.get("parent_key"),
        data={
            "ok": bool(ok),
            "finished": True,
            "answer": str(answer or "")[:10000],
            "error": str(error or "")[:1000],
            "duration_s": duration_s,
            "steps": int(steps or 0),
            "tools_count": tool_count,
            "tools_used": tools_used if isinstance(tools_used, list) else prev_data.get("tools_used", []),
        },
        commit=True,
    )
    return {"nodes": [node], "edges": []}


def record_approval(
    db,
    chat_id: int,
    *,
    call_id: str,
    approval_id: str,
    name: str,
    summary: str = "",
    decision: str | None = None,
    turn_index: int = 1,
) -> dict:
    akey = f"approval:{approval_id}"
    tkey = f"tool:{call_id}"
    status = "pending"
    if decision == "approve":
        status = "ok"
    elif decision in ("deny", "timeout", "stopped"):
        status = "error"
    node = upsert_node(
        db, chat_id, akey, kind="approval",
        label=f"Approval: {name}",
        subtitle=f"Decision: {decision}" if decision else "Waiting for user approval",
        status=status, turn_index=turn_index, parent_key=tkey,
        data={
            "approval_id": approval_id,
            "call_id": call_id,
            "tool_name": name,
            "summary": str(summary or "")[:2000],
            "decision": decision or "pending",
        },
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, tkey, akey, "gated_by",
        label=decision or "awaiting approval", commit=False,
    )
    db.commit()
    return {"nodes": [node], "edges": [edge]}


def record_plan(db, chat_id: int, steps: list[dict], *, turn_index: int = 0) -> dict:
    pkey = f"artifact:plan:{chat_id}"
    skey = f"session:{chat_id}"
    done = sum(1 for s in (steps or []) if isinstance(s, dict) and s.get("status") in ("done", "skipped"))
    total = len(steps or [])
    node = upsert_node(
        db, chat_id, pkey, kind="artifact",
        label="Session Plan", subtitle=f"{done}/{total} steps complete",
        status="ok" if total and done == total else "running",
        turn_index=turn_index, parent_key=skey,
        data={"artifact_type": "plan", "steps": _safe_json_preview(steps or [], 4000)},
        commit=False,
    )
    edge = upsert_edge(
        db, chat_id, skey, pkey, "updated_plan",
        label=f"{done}/{total}", commit=False,
    )
    db.commit()
    return {"nodes": [node], "edges": [edge]}


# ---------------------------------------------------------------------------
# Backfill & Queries
# ---------------------------------------------------------------------------
def _recover_subagent_rows(call_id: str, args: dict | None, result: dict | None) -> list[dict]:
    """Extract subagent rows from a delegate tool result, even if an older message was trimmed."""
    res = result if isinstance(result, dict) else {}
    if isinstance(res.get("results"), list) and res["results"]:
        return [r for r in res["results"] if isinstance(r, dict)]

    # Fallback for older chats whose delegate_parallel result was truncated into {"_truncated": true, "preview": "..."}
    preview = str(res.get("preview") or "")
    parsed_by_id: dict[str, dict] = {}
    if preview:
        # Split preview by each sub_id entry
        matches = list(re.finditer(r'"sub_id"\s*:\s*"([^"]+)"', preview))
        for idx, m in enumerate(matches):
            sid = m.group(1)
            chunk = preview[m.start(): (matches[idx + 1].start() if idx + 1 < len(matches) else len(preview))]

            def _str_field(fname: str) -> str:
                fm = re.search(r'"' + fname + r'"\s*:\s*"((?:[^"\\]|\\.)*)"', chunk)
                if not fm:
                    return ""
                try:
                    return json.loads('"' + fm.group(1) + '"')
                except Exception:  # noqa: BLE001
                    return fm.group(1)

            tools_list: list[str] = []
            tm = re.search(r'"tools_used"\s*:\s*(\[[^\]]*\])', chunk)
            if tm:
                try:
                    loaded = json.loads(tm.group(1))
                    if isinstance(loaded, list):
                        tools_list = [str(x) for x in loaded if x]
                except Exception:  # noqa: BLE001
                    pass
            ok_m = re.search(r'"ok"\s*:\s*(true|false)', chunk)
            dur_m = re.search(r'"duration_s"\s*:\s*([0-9.]+)', chunk)
            steps_m = re.search(r'"steps"\s*:\s*([0-9]+)', chunk)
            parsed_by_id[sid] = {
                "sub_id": sid,
                "codename": _str_field("codename"),
                "role": _str_field("role") or "general",
                "task": _str_field("task"),
                "answer": _str_field("answer"),
                "error": _str_field("error"),
                "model": _str_field("model"),
                "tools_used": tools_list,
                "ok": (ok_m.group(1) == "true") if ok_m else bool(res.get("ok", True)),
                "duration_s": float(dur_m.group(1)) if dur_m else None,
                "steps": int(steps_m.group(1)) if steps_m else 0,
            }

    # Merge with the original delegated tasks from assistant tool_calls args so truncated trailing subagents are still recovered!
    arg_tasks: list[dict] = []
    if isinstance(args, dict):
        if isinstance(args.get("tasks"), list):
            arg_tasks = [t for t in args["tasks"] if isinstance(t, dict)]
        elif args.get("task"):
            arg_tasks = [{"role": args.get("role") or "general", "task": args.get("task")}]

    if arg_tasks:
        rows: list[dict] = []
        for sidx, tspec in enumerate(arg_tasks):
            sid = f"{call_id}-{sidx + 1}"
            recovered = parsed_by_id.pop(sid, None)
            if recovered:
                if not recovered.get("task"):
                    recovered["task"] = str(tspec.get("task") or "")[:400]
                rows.append(recovered)
            else:
                rows.append({
                    "sub_id": sid,
                    "codename": "",
                    "role": str(tspec.get("role") or "general"),
                    "task": str(tspec.get("task") or "")[:400],
                    "ok": bool(res.get("ok", True)),
                    "answer": "",
                    "tools_used": [],
                    "steps": 0,
                })
        rows.extend(parsed_by_id.values())
        return rows
    return list(parsed_by_id.values())


def backfill_from_history(db, chat: dict, messages: list[dict], prefs: dict | None = None) -> dict:
    chat_id = int(chat["id"])
    ensure_session_node(db, chat, commit=False)

    tool_results: dict[str, dict] = {}
    for msg in messages:
        if msg.get("role") == "tool" and msg.get("tool_call_id"):
            parsed = load_json(msg.get("content"), None)
            if not isinstance(parsed, dict):
                parsed = {"ok": True, "summary": _clip(msg.get("content") or "", 400)}
            tool_results[str(msg["tool_call_id"])] = parsed

    turn_index = 0
    current_source = f"session:{chat_id}"
    step_in_turn = 0
    prev_input_key: str | None = None
    pending_fed_from: list[str] = []

    for msg in messages:
        role = msg.get("role")
        if role == "user":
            turn_index += 1
            step_in_turn = 0
            pending_fed_from = []
            res = record_turn_start(db, chat, msg, None, model=chat.get("model") or "", turn_index=turn_index)
            if prev_input_key and prev_input_key != res["input_key"]:
                upsert_edge(db, chat_id, prev_input_key, res["input_key"], "next_turn", label=f"turn {turn_index}", commit=True)
            prev_input_key = res["input_key"]
            current_source = res["input_key"]
        elif role == "assistant":
            step_in_turn += 1
            calls = msg.get("tool_calls") or []
            mres = record_model_step(
                db, chat_id,
                message_id=msg.get("id") or f"h_{turn_index}_{step_in_turn}",
                source_key=current_source,
                model=msg.get("model") or chat.get("model") or "Assistant",
                content=msg.get("content") or "",
                tool_calls=calls,
                usage=msg.get("usage") or {},
                turn_index=max(1, turn_index),
                step=step_in_turn,
                status="error" if msg.get("interrupted") else "done",
                fed_from=pending_fed_from,
            )
            pending_fed_from = []
            model_key = mres["model_key"]
            last_tool_key = None
            step_fed: list[str] = []
            for idx, call in enumerate(calls):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                name = str(fn.get("name") or "tool")
                call_id = str(call.get("id") or f"hist_{msg.get('id')}_{idx}")
                raw_args = fn.get("arguments")
                args = load_json(raw_args, {}) if isinstance(raw_args, str) else (raw_args if isinstance(raw_args, dict) else {})
                record_tool_call(
                    db, chat_id, parent_key=model_key, call_id=call_id,
                    name=name, arguments=args, turn_index=max(1, turn_index),
                )
                step_fed.append(f"tool:{call_id}")
                result = tool_results.get(call_id)
                if result is not None:
                    ok = bool(result.get("ok", True))
                    record_tool_result(
                        db, chat_id, call_id=call_id, name=name, arguments=args,
                        result=result, ok=ok,
                        summary=str(result.get("summary") or result.get("error") or ""),
                        turn_index=max(1, turn_index),
                    )
                    if name in _DELEGATE_TOOLS:
                        sub_rows = _recover_subagent_rows(call_id, args, result)
                        for sidx, srow in enumerate(sub_rows):
                            if not isinstance(srow, dict):
                                continue
                            sid = str(srow.get("sub_id") or f"{call_id}-{sidx + 1}")
                            srole = str(srow.get("role") or "general")
                            record_subagent_start(
                                db, chat_id, parent_call_id=call_id, sub_id=sid,
                                role=srole, role_label=srole.title(),
                                task=str(srow.get("task") or ""),
                                model=str(srow.get("model") or ""),
                                codename=str(srow.get("codename") or ""),
                                turn_index=max(1, turn_index),
                            )
                            step_fed.append(f"subagent:{sid}")
                            traces = srow.get("tool_traces")
                            if isinstance(traces, list) and traces:
                                for tidx, tr in enumerate(traces):
                                    if not isinstance(tr, dict):
                                        continue
                                    record_subagent_tool(
                                        db, chat_id, sub_id=sid, tool_index=tidx + 1,
                                        name=str(tr.get("name") or "tool"),
                                        arguments=tr.get("arguments") if isinstance(tr.get("arguments"), dict) else {},
                                        result={"summary": tr.get("summary") or ""},
                                        ok=bool(tr.get("ok", True)),
                                        summary=str(tr.get("summary") or ""),
                                        preview=str(tr.get("preview") or ""),
                                        duration_s=tr.get("duration_s"),
                                        turn_index=max(1, turn_index),
                                    )
                            else:
                                for tidx, tname in enumerate(srow.get("tools_used") or []):
                                    record_subagent_tool(
                                        db, chat_id, sub_id=sid, tool_index=tidx + 1,
                                        name=str(tname), ok=True, turn_index=max(1, turn_index),
                                    )
                            record_subagent_done(
                                db, chat_id, sub_id=sid, ok=bool(srow.get("ok", True)),
                                answer=str(srow.get("answer") or ""),
                                error=str(srow.get("error") or ""),
                                duration_s=srow.get("duration_s"),
                                steps=int(srow.get("steps") or 0),
                                tools_used=srow.get("tools_used") or [],
                                turn_index=max(1, turn_index),
                            )
                last_tool_key = f"tool:{call_id}"
            if last_tool_key:
                current_source = model_key
                pending_fed_from = step_fed

    plan = (prefs or {}).get("plan")
    if isinstance(plan, list) and plan:
        record_plan(db, chat_id, plan, turn_index=max(0, turn_index))

    return read_graph(db, chat_id)


def read_graph(db, chat_id: int) -> dict:
    ensure_schema(db)
    node_rows = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s ORDER BY id ASC",
        (chat_id,),
    ).fetchall()
    edge_rows = db.execute(
        f"SELECT * FROM {EDGES_TABLE} WHERE chat_id = %s ORDER BY id ASC",
        (chat_id,),
    ).fetchall()
    nodes = [_node_out(r) for r in node_rows]
    edges = [_edge_out(r) for r in edge_rows]
    counts: dict[str, int] = {}
    running = 0
    for n in nodes:
        counts[n["kind"]] = counts.get(n["kind"], 0) + 1
        if n["status"] in ("running", "pending"):
            running += 1
    return {
        "chat_id": chat_id,
        "nodes": nodes,
        "edges": edges,
        "stats": {
            "total_nodes": len(nodes),
            "total_edges": len(edges),
            "running": running,
            "by_kind": counts,
        },
    }


LITE_CHARS = 200


def version(db, chat_id: int) -> str:
    """Changes whenever a node or edge of the chat's graph does."""
    ensure_schema(db)
    n = as_dict(db.execute(
        "SELECT COUNT(*) AS n, MAX(id) AS m, MAX(updated_at) AS u, SUM(LENGTH(COALESCE(data, '')) + "
        "LENGTH(COALESCE(subtitle, '')) + LENGTH(COALESCE(label, ''))) AS s, "
        f"SUM(CASE WHEN status IN ('running', 'pending') THEN 1 ELSE 0 END) AS r FROM {NODES_TABLE} WHERE chat_id = %s",
        (chat_id,)).fetchone()) or {}
    e = as_dict(db.execute(f"SELECT COUNT(*) AS n, MAX(id) AS m FROM {EDGES_TABLE} WHERE chat_id = %s",
                           (chat_id,)).fetchone()) or {}
    return ".".join(re.sub(r"[^0-9]", "", str(v or 0)) or "0" for v in
                    (n.get("n"), n.get("m"), n.get("u"), n.get("s"), n.get("r"), e.get("n"), e.get("m")))


def _lite_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        return (value[:LITE_CHARS] + "…", True) if len(value) > LITE_CHARS else (value, False)
    if isinstance(value, (dict, list)) and len(json.dumps(value, default=str)) > LITE_CHARS:
        return None, True
    return value, False


def lite(graph: dict) -> dict:
    """The graph without long texts. A long chat carries megabytes of prompts, arguments and results; the
    view needs names and links, and fetches one node's details when it is opened (``data.partial``)."""
    nodes = []
    for node in graph["nodes"]:
        data, partial = {}, False
        for key, value in (node.get("data") or {}).items():
            short, cut = _lite_value(value)
            partial = partial or cut
            if short is not None:
                data[key] = short
        if partial:
            data["partial"] = True
        nodes.append({**node, "data": data})
    edges = [{k: e[k] for k in ("edge_key", "source_key", "target_key", "relation", "label")} for e in graph["edges"]]
    return {**graph, "nodes": nodes, "edges": edges}


def read_node(db, chat_id: int, node_key: str) -> dict | None:
    ensure_schema(db)
    row = db.execute(f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s", (chat_id, node_key)).fetchone()
    return _node_out(row) if row else None


def _graph_missing_history_nodes(graph: dict, messages: list[dict]) -> bool:
    """Return True if completed messages contain inputs, tools, or finished subagents missing from the saved graph."""
    if not messages:
        return False
    nodes = graph.get("nodes") or []
    existing_keys = {n["node_key"] for n in nodes}
    subagent_parents = {n.get("parent_key") for n in nodes if n.get("kind") == "subagent"}
    tool_result_ids = {
        str(m.get("tool_call_id")) for m in messages
        if m.get("role") == "tool" and m.get("tool_call_id")
    }
    for msg in messages:
        if msg.get("role") == "user" and msg.get("id") and f"input:{msg['id']}" not in existing_keys:
            return True
        if msg.get("role") == "assistant":
            for idx, call in enumerate(msg.get("tool_calls") or []):
                if not isinstance(call, dict):
                    continue
                fn = call.get("function") or {}
                cname = str(fn.get("name") or "")
                cid = str(call.get("id") or f"hist_{msg.get('id')}_{idx}")
                tkey = f"tool:{cid}"
                if cid in tool_result_ids:
                    if tkey not in existing_keys:
                        return True
                    if cname in _DELEGATE_TOOLS and tkey not in subagent_parents:
                        return True
    return False


def get_graph(db, chat: dict, messages: list[dict] | None = None, prefs: dict | None = None) -> dict:
    chat_id = int(chat["id"])
    graph = read_graph(db, chat_id)
    if not graph["nodes"]:
        if messages:
            return backfill_from_history(db, chat, messages, prefs)
        ensure_session_node(db, chat, commit=True)
        return read_graph(db, chat_id)
    if messages and _graph_missing_history_nodes(graph, messages):
        return backfill_from_history(db, chat, messages, prefs)
    return graph


def rebuild_graph(db, chat: dict, messages: list[dict], prefs: dict | None = None) -> dict:
    chat_id = int(chat["id"])
    ensure_schema(db)
    # Preserve existing live-recorded subagents/subtools in case any stored delegate message was truncated
    prev_graph = read_graph(db, chat_id)
    saved_subs = [n for n in prev_graph["nodes"] if n["kind"] == "subagent" or (n.get("data") or {}).get("from_subagent")]
    saved_sub_keys = {n["node_key"] for n in saved_subs}
    saved_sub_edges = [
        e for e in prev_graph["edges"]
        if e["source_key"] in saved_sub_keys or e["target_key"] in saved_sub_keys
    ]
    db.execute(
        f"DELETE FROM {EDGES_TABLE} WHERE chat_id = %s AND relation != 'custom_link'",
        (chat_id,),
    )
    db.execute(
        f"DELETE FROM {NODES_TABLE} WHERE chat_id = %s AND kind != 'note'",
        (chat_id,),
    )
    db.commit()
    rebuilt = backfill_from_history(db, chat, messages, prefs)
    rebuilt_keys = {n["node_key"] for n in rebuilt["nodes"]}
    restored = False
    for sn in saved_subs:
        if sn["node_key"] not in rebuilt_keys:
            upsert_node(
                db, chat_id, sn["node_key"],
                kind=sn["kind"], label=sn["label"], subtitle=sn.get("subtitle") or "",
                status=sn.get("status") or "done", turn_index=int(sn.get("turn_index") or 1),
                parent_key=sn.get("parent_key"), data=sn.get("data") or {}, commit=False,
            )
            rebuilt_keys.add(sn["node_key"])
            restored = True
    for se in saved_sub_edges:
        if se["source_key"] in rebuilt_keys and se["target_key"] in rebuilt_keys:
            upsert_edge(
                db, chat_id, se["source_key"], se["target_key"], se["relation"],
                label=se.get("label") or "", data=se.get("data") or {}, commit=False,
            )
            restored = True
    if restored:
        db.commit()
        return read_graph(db, chat_id)
    return rebuilt


def annotate_node(
    db,
    chat_id: int,
    node_key: str,
    *,
    user_note: str | None = None,
    user_tags: list[str] | None = None,
    pinned_pos: dict | None = None,
    unpin: bool = False,
    collapsed: bool | None = None,
) -> dict | None:
    ensure_schema(db)
    row = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, node_key),
    ).fetchone()
    if not row:
        return None
    item = _node_out(row)
    data = dict(item.get("data") or {})
    if user_note is not None:
        data["user_note"] = str(user_note)[:4000]
    if user_tags is not None:
        data["user_tags"] = [_clip(t, 40) for t in user_tags if str(t).strip()][:16]
    if unpin:
        data.pop("pinned_pos", None)
    elif isinstance(pinned_pos, dict) and "x" in pinned_pos and "y" in pinned_pos:
        try:
            data["pinned_pos"] = {"x": round(float(pinned_pos["x"]), 1), "y": round(float(pinned_pos["y"]), 1)}
        except (TypeError, ValueError):
            pass
    if collapsed is not None:
        data["collapsed"] = bool(collapsed)

    db.execute(
        f"UPDATE {NODES_TABLE} SET data = %s, updated_at = CURRENT_TIMESTAMP "
        "WHERE chat_id = %s AND node_key = %s",
        (as_json(data) or "{}", chat_id, node_key),
    )
    db.commit()
    updated = db.execute(
        f"SELECT * FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, node_key),
    ).fetchone()
    return _node_out(updated)


def add_custom_node(
    db,
    chat_id: int,
    *,
    label: str,
    note: str = "",
    connect_to: str | None = None,
    pos: dict | None = None,
) -> dict:
    ensure_schema(db)
    nkey = f"note:{secrets.token_hex(5)}"
    data: dict[str, Any] = {"user_note": str(note or "")[:4000], "custom": True}
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        try:
            data["pinned_pos"] = {"x": round(float(pos["x"]), 1), "y": round(float(pos["y"]), 1)}
        except (TypeError, ValueError):
            pass
    node = upsert_node(
        db, chat_id, nkey, kind="note",
        label=_clip(label or "User Note", 120),
        subtitle=_clip(note or "User annotation", 100),
        status="ok", turn_index=0, parent_key=connect_to or f"session:{chat_id}",
        data=data, commit=False,
    )
    edges = []
    target = connect_to or f"session:{chat_id}"
    if target:
        edges.append(upsert_edge(
            db, chat_id, target, nkey, "custom_link",
            label="note", data={"custom": True}, commit=False,
        ))
    db.commit()
    return {"node": node, "edges": edges}


def add_custom_edge(
    db,
    chat_id: int,
    *,
    source_key: str,
    target_key: str,
    label: str = "linked",
) -> dict | None:
    ensure_schema(db)
    if not source_key or not target_key or source_key == target_key:
        return None
    src = db.execute(
        f"SELECT 1 FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, source_key),
    ).fetchone()
    dst = db.execute(
        f"SELECT 1 FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s",
        (chat_id, target_key),
    ).fetchone()
    if not src or not dst:
        return None
    ekey = f"custom:{source_key}->{target_key}:{secrets.token_hex(3)}"
    return upsert_edge(
        db, chat_id, source_key, target_key, "custom_link",
        label=_clip(label or "linked", 60),
        data={"custom": True}, edge_key=ekey, commit=True,
    )


def delete_custom_item(db, chat_id: int, *, node_key: str | None = None, edge_key: str | None = None) -> bool:
    ensure_schema(db)
    deleted = False
    if node_key:
        cur = db.execute(
            f"DELETE FROM {NODES_TABLE} WHERE chat_id = %s AND node_key = %s AND kind = 'note'",
            (chat_id, node_key),
        )
        if cur.rowcount:
            db.execute(
                f"DELETE FROM {EDGES_TABLE} WHERE chat_id = %s AND (source_key = %s OR target_key = %s)",
                (chat_id, node_key, node_key),
            )
            deleted = True
    if edge_key:
        cur = db.execute(
            f"DELETE FROM {EDGES_TABLE} WHERE chat_id = %s AND edge_key = %s AND relation = 'custom_link'",
            (chat_id, edge_key),
        )
        if cur.rowcount:
            deleted = True
    db.commit()
    return deleted
