"""Discovery validation gate and tool collection for Phonos Pandora.

Important discovery questions (oncology, chronic disease, biological decay/aging,
target safety, translational go/no-go) fail in predictable ways: one disease is
scored in isolation, normal-tissue expression is never checked, a target is
essential in every tissue, a failed trial is re-proposed, the structure claim
has no confidence metrics, or a dossier cites an ID that never appeared in a
tool result.

This module gives the orchestrator one deterministic tool, ``discovery_validation``,
with two jobs:

* **tool collection** (``action="collect"``): turn a task into the six-lane
  evidence plan used by modern biomedical agent stacks (cross-entity retrieval,
  dual-lens disease/aging prioritisation, structure/affinity, safety/off-tumor/
  ADMET, literature/trial precedent, adversarial verification). Each lane names
  the exact Phonos tools that already exist, the external sources worth querying,
  the evidence that must be shown, and example calls.
* **validation gate** (``action="validate"``): audit a dossier or Team Lead
  deliverable against that plan. It combines the zero-LLM verifier
  (``verifier.audit_answer``) with lane coverage, license provenance and a
  red-team checklist, and returns ``PASS`` / ``CONDITIONAL`` / ``VETO`` plus
  exact next calls.

It is intentionally read-only and cheap: it never calls the network itself. The
orchestrator, Team Leads and ``validator`` subagents call it before spending
GPU time and again before delivering a discovery recommendation.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Capability lanes
# ---------------------------------------------------------------------------
# Tools are registry names (checked for availability at call time). Sources are
# external resources the prompt's architecture calls out; ``fetch_url``,
# ``web_search``, ``paper_search`` and the omics tools are the access paths.
LANES: tuple[dict[str, Any], ...] = (
    {
        "key": "cross_entity",
        "title": "Cross-Entity Retrieval & Graph Traversal",
        "question": (
            "Can we walk target → variant/pathway → tissue expression → known drugs/trials → "
            "adverse events in explicit, grounded hops?"
        ),
        "tools": (
            "opentargets_search", "ncbi_gene", "gwas_associations", "variant_annotate",
            "clinvar_search", "reactome_lookup", "kegg_lookup", "gene_expression",
            "gene_constraint", "protein_domains", "biogrid_interactions", "omim_search",
            "graph_query", "graph_upsert", "database_search",
        ),
        "dedicated": (
            "opentargets_search", "ncbi_gene", "gwas_associations", "variant_annotate",
            "clinvar_search", "reactome_lookup", "kegg_lookup", "biogrid_interactions",
            "omim_search", "graph_query", "database_search",
        ),
        "sources": (
            "Open Targets Platform", "cBioPortal", "NCBI Gene / ClinVar", "GWAS Catalog",
            "Reactome", "KEGG (academic)", "BioGRID", "OMIM", "Phonos Knowledge Graph",
        ),
        "keywords": (
            "open targets", "opentargets", "cbioportal", "gwas", "clinvar", "pathway",
            "reactome", "kegg", "biogrid", "omim", "target–disease", "target-disease",
            "associated disease", "tractability", "depmap", "essential",
        ),
        "evidence": (
            "target–disease association score and direction, causal variant/PMID, pathway "
            "membership, tissue expression, existing drugs/trials, adverse events"
        ),
        "lead": "discovery_lead",
        "calls": (
            {"tool": "opentargets_search", "arguments": {"gene": "{target}"}},
            {"tool": "opentargets_search", "arguments": {"disease": "{disease}"}},
            {"tool": "gene_expression", "arguments": {"gene": "{target}"}},
            {"tool": "gwas_associations", "arguments": {"gene": "{target}"}},
            {"tool": "variant_annotate", "arguments": {"variant": "<rsID or GRCh38 chr-pos-ref-alt>"}},
        ),
    },
    {
        "key": "dual_lens",
        "title": "Dual-Lens Target Prioritisation (Disease Efficacy + Aging Trade-Off)",
        "question": (
            "Does inhibiting/activating this target suppress disease pathology while preserving "
            "normal aging, senescence control and tissue regeneration?"
        ),
        "tools": (
            "pubmed_search", "paper_search", "scholar_search", "gene_expression",
            "opentargets_search", "web_search", "fetch_url", "library_add", "library_search",
        ),
        # Aging/senescence evidence requires both a grounded lookup and an explicit
        # aging/senescence signal (keyword) in the trace; Open Targets alone cannot
        # establish the dual-lens trade-off.
        "dedicated": (),
        "signal_required": True,
        "sources": (
            "Human Ageing Genomic Resources (GenAge, CellAge, DrugAge, LongevityMap)",
            "Open Genes", "Aging Atlas", "SenMayo / MSigDB SASP gene set",
            "pyaging aging clocks (local, when available)", "PubMed / Europe PMC",
        ),
        "keywords": (
            "senescence", "senescent", "sasp", "senmayo", "genage", "cellage", "longevitymap",
            "open genes", "open-genes", "aging atlas", "aging clock", "epigenetic clock",
            "healthspan", "lifespan", "pro-longevity", "anti-longevity", "p16", "p21",
            "senolytic", "senomorphic", "regeneration", "stem cell exhaustion",
        ),
        "evidence": (
            "pro-/anti-longevity polarity, senescence/SASP burden, tissue-regeneration role, "
            "aging-clock or cross-species evidence, and an explicit trade-off statement"
        ),
        "lead": "discovery_lead",
        "calls": (
            {"tool": "pubmed_search", "arguments": {
                "query": "({target}) AND (senescence OR SASP OR SenMayo OR aging OR longevity OR GenAge OR CellAge)"}},
            {"tool": "web_search", "arguments": {
                "query": "site:genomics.senescence.info {target} GenAge CellAge LongevityMap"}},
            {"tool": "web_search", "arguments": {"query": "site:open-genes.org {target} aging"}},
            {"tool": "gene_expression", "arguments": {"gene": "{target}"}},
            {"tool": "library_add", "arguments": {"doi": "<key HAGR/Open Genes/SenMayo paper>"}},
        ),
    },
    {
        "key": "structure_affinity",
        "title": "Structure, Complex & Binding-Affinity Reasoning",
        "question": (
            "Is the target structurally tractable, and are the complex geometry, pocket confidence "
            "and relative affinity strong enough to justify chemistry or design work?"
        ),
        "tools": (
            "pdb_search", "pdb_entry", "alphafold_entry", "uniprot_entry", "structure_summary",
            "structure_contacts", "structure_ligands", "structure_compare", "p2rank",
            "recommend_model", "model_guide", "run_model", "run_models", "job_scores",
            "compare_jobs", "foldseek", "bioemu2", "bindingdb_ligands",
        ),
        "dedicated": (
            "pdb_search", "pdb_entry", "alphafold_entry", "p2rank", "run_model", "run_models",
            "job_scores", "compare_jobs", "structure_summary", "structure_compare",
            "foldseek", "bioemu2", "bindingdb_ligands",
        ),
        "sources": (
            "PDB", "AlphaFold DB", "Boltz-2", "OpenFold3", "Chai-1", "RF3 / Foundry",
            "P2Rank", "GNINA", "DiffDock", "BindingDB",
        ),
        "keywords": (
            "plddt", "pae", "iptm", "ptm", "pocket", "binding affinity", "kd", "ki", "ic50",
            "co-fold", "cofold", "complex", "crystal", "cryo-em", "druggable", "tractability",
            "boltz", "openfold", "chai", "alphafold", "p2rank", "gnina", "diffdock",
        ),
        "evidence": (
            "structure or model with pLDDT/PAE/ipTM, pocket confidence, orthogonal model or "
            "docking consensus, and affinity estimate with units"
        ),
        "lead": "modeling_lead",
        "calls": (
            {"tool": "pdb_search", "arguments": {"query": "{target}"}},
            {"tool": "recommend_model", "arguments": {
                "task": "complex structure and binding affinity for {target}"}},
            {"tool": "model_guide", "arguments": {"model_id": "type-9"}},
            {"tool": "p2rank", "arguments": {"pdb_id": "<PDB or job output>"}},
            {"tool": "bindingdb_ligands", "arguments": {"protein": "{target}", "cutoff_nM": 100}},
        ),
    },
    {
        "key": "safety_admet",
        "title": "Safety, Off-Tumor Toxicity & CNS/ADMET Screening",
        "question": (
            "Would modulating this target or molecule harm normal tissue, cross the blood–brain "
            "barrier when it should not, or carry known post-market toxicity?"
        ),
        "tools": (
            "gene_expression", "gene_constraint", "drug_label", "clinical_trials",
            "admet_lipinski_profile", "rdkit_alerts", "rdkit_descriptors", "recommend_model",
            "model_guide", "run_model", "run_models", "job_scores",
        ),
        "dedicated": ("drug_label", "admet_lipinski_profile", "rdkit_alerts", "rdkit_descriptors"),
        "signal_required": True,
        "sources": (
            "GTEx", "Human Protein Atlas", "gnomAD constraint", "openFDA labels",
            "ADMET-AI (41 endpoints)", "RDKit PAINS/BRENK", "ClinicalTrials.gov",
        ),
        "keywords": (
            "off-tumor", "off tumor", "normal tissue", "gtex", "protein atlas", "herg", "ames",
            "dili", "bbb", "blood–brain", "blood-brain", "cns", "solubility", "clearance",
            "cyp", "toxicity", "adverse event", "boxed warning", "pains", "brenk", "admet",
        ),
        "evidence": (
            "normal-tissue expression and essentiality, known adverse events/label warnings, "
            "ADMET/BBB/tox flags for the chemotype, and an explicit on-target off-tumor risk"
        ),
        "lead": "discovery_lead",
        "calls": (
            {"tool": "gene_expression", "arguments": {"gene": "{target}"}},
            {"tool": "gene_constraint", "arguments": {"gene": "{target}"}},
            {"tool": "drug_label", "arguments": {"drug": "<approved drug or candidate>", "adverse_events": True}},
            {"tool": "admet_lipinski_profile", "arguments": {"smiles": "<SMILES>"}},
            {"tool": "recommend_model", "arguments": {
                "task": "ADMET hERG AMES DILI BBB solubility for <chemotype>"}},
        ),
    },
    {
        "key": "literature_trials",
        "title": "Literature, Trial & Clinical Precedent Grounding",
        "question": (
            "Is this hypothesis novel, already tested, or already failed — and what exactly did the "
            "prior trials and primary papers show?"
        ),
        "tools": (
            "pubmed_search", "pubmed_abstract", "paper_search", "paper_details", "citation_graph",
            "scholar_search", "scholar_snowball", "scholar_timeline", "library_search",
            "library_read", "clinical_trials", "deep_research",
        ),
        "dedicated": (
            "pubmed_search", "pubmed_abstract", "paper_search", "paper_details", "citation_graph",
            "scholar_search", "scholar_snowball", "scholar_timeline", "clinical_trials",
            "deep_research",
        ),
        "sources": (
            "PubMed / NCBI E-utilities", "Europe PMC", "OpenAlex", "Semantic Scholar",
            "ClinicalTrials.gov v2", "bioRxiv/medRxiv", "project paper library",
        ),
        "keywords": (
            "pubmed", "pmid", "doi", "clinicaltrials", "nct", "terminated", "withdrawn",
            "suspended", "failed trial", "phase 3", "phase iii", "prior art", "precedent",
            "systematic review", "meta-analysis", "contradict", "conflict",
        ),
        "evidence": (
            "primary papers with PMID/DOI, trial NCT IDs and status/why-stopped, and a clear "
            "statement of what is novel versus already failed or saturated"
        ),
        "lead": "literature_lead",
        "calls": (
            {"tool": "pubmed_search", "arguments": {"query": "({target}) AND ({disease})"}},
            {"tool": "clinical_trials", "arguments": {
                "condition": "{disease}", "status": ["TERMINATED", "WITHDRAWN", "SUSPENDED"]}},
            {"tool": "clinical_trials", "arguments": {"condition": "{disease}", "phase": 3}},
            {"tool": "paper_search", "arguments": {"query": "{target} {disease} mechanism resistance"}},
            {"tool": "citation_graph", "arguments": {"doi": "<key DOI>"}},
        ),
    },
    {
        "key": "adversarial_validation",
        "title": "Adversarial Verification (Red-Team / Critic Mode)",
        "question": (
            "What is the strongest evidence that this hypothesis is wrong, and does every cited ID, "
            "number and license actually survive an independent audit?"
        ),
        "tools": (
            "discovery_validation", "verify_claims", "clinical_trials", "pubmed_search",
            "gene_expression", "gene_constraint", "opentargets_search", "delegate_task",
            "spawn_team_lead", "blackboard_post", "evidence_add",
        ),
        "dedicated": ("discovery_validation", "verify_claims"),
        "sources": (
            "independent model family (red_team_lead)", "ClinicalTrials.gov terminated/withdrawn",
            "contradicting primary literature", "DepMap common-essentiality",
            "GTEx/HPA normal tissue", "HAGR/Open Genes trade-offs", "license provenance",
        ),
        "keywords": (
            "red team", "red-team", "critic", "skeptic", "falsif", "refute", "contradict",
            "veto", "pass", "conditional", "verdict", "provenance", "ungrounded", "license",
            "common essential", "lethal", "trade-off", "tradeoff",
        ),
        "evidence": (
            "explicit VERDICT, ranked refutations, failed-trial reasons, essentiality/normal-tissue "
            "checks, aging trade-offs, and a clean identifier/license audit"
        ),
        "lead": "red_team_lead",
        "calls": (
            {"tool": "verify_claims", "arguments": {"text": "<dossier>", "evidence_corpus": "<tool outputs>"}},
            {"tool": "discovery_validation", "arguments": {
                "action": "validate", "task": "<task>", "dossier": "<dossier>",
                "evidence_corpus": "<tool outputs>", "tools_used": ["<tools>"]}},
            {"tool": "clinical_trials", "arguments": {
                "condition": "{disease}", "status": ["TERMINATED", "WITHDRAWN", "SUSPENDED"]}},
            {"tool": "delegate_task", "arguments": {
                "role": "validator", "task": "Try to refute this dossier using conflicting papers, "
                "failed trials, lethal dependencies and missing provenance."}},
            {"tool": "spawn_team_lead", "arguments": {
                "role": "red_team_lead", "task": "Independent adversarial review of <dossier>.",
                "exit_criteria": "Return VERDICT: PASS | CONDITIONAL | VETO with ranked remediations."}},
        ),
    },
)

LANE_BY_KEY: dict[str, dict[str, Any]] = {lane["key"]: lane for lane in LANES}

# Hard-required lanes: missing one blocks a discovery recommendation.
_HARD_LANES = {"cross_entity", "literature_trials", "adversarial_validation"}

# ---------------------------------------------------------------------------
# Task detection
# ---------------------------------------------------------------------------
_DISCOVERY_TERMS: dict[str, tuple[str, ...]] = {
    "oncology": (
        "cancer", "tumor", "tumour", "oncology", "oncogene", "carcinoma", "glioma",
        "glioblastoma", "leukemia", "lymphoma", "melanoma", "metastasis", "sarcoma",
        "myeloma", "adenocarcinoma",
    ),
    "target": (
        "target", "druggable", "drug discovery", "hit-to-lead", "lead optimization",
        "inhibitor", "agonist", "antagonist", "degrader", "antibody", "binder",
        "crispr", "sgrna", "gene editing", "variant", "mutation",
    ),
    "aging": (
        "aging", "ageing", "senescence", "senescent", "sasp", "longevity", "healthspan",
        "lifespan", "biological decay", "cellular decay", "regeneration", "regenerative",
        "neurodegeneration", "alzheimer", "parkinson", "fibrosis", "sarcopenia",
    ),
    "disease": (
        "disease", "indication", "patient", "clinical", "trial", "therapy", "treatment",
        "pathology", "chronic", "inflammation", "autoimmune", "metabolic",
    ),
    "discovery": (
        "discovery", "screen", "prioritize", "prioritise", "validate", "validation",
        "go/no-go", "go no go", "portfolio", "thesis", "hypothesis", "mechanism",
        "biomarker", "target identification", "target id",
    ),
}

_IMPORTANT_TERMS: tuple[str, ...] = (
    "important", "critical", "go/no-go", "go no go", "decision", "program", "campaign",
    "portfolio", "thesis", "investment", "clinical candidate", "lead candidate",
    "board", "milestone", "regulatory", "first-in-class", "best-in-class",
)

_STRUCTURE_TERMS: tuple[str, ...] = (
    "structure", "structural", "pdb", "crystal", "cryo-em", "complex", "pocket",
    "docking", "druggable", "tractability", "binding affinity", "kd", "ki", "ic50",
    "boltz", "openfold", "chai", "alphafold", "rfdiffusion", "protein design",
)

_SAFETY_TERMS: tuple[str, ...] = (
    "safety", "toxicity", "toxic", "off-tumor", "off tumor", "admet", "herg", "ames",
    "dili", "bbb", "blood–brain", "blood-brain", "cns", "normal tissue", "adverse",
    "side effect", "boxed warning", "solubility", "clearance", "pharmacokinetic",
)

_AGING_TERMS: tuple[str, ...] = (
    "aging", "ageing", "senescence", "senescent", "sasp", "longevity", "healthspan",
    "lifespan", "biological decay", "cellular decay", "regeneration", "regenerative",
    "genage", "cellage", "senmayo", "open genes", "aging clock", "epigenetic clock",
)

_QUANT_TERMS: tuple[str, ...] = (
    "quantify", "quantitative", "statistics", "statistical", "dataset", "cohort",
    "survival", "regression", "screen", "omics", "transcriptomic", "proteomic",
)


def _contains_any(text: str, terms: Iterable[str]) -> list[str]:
    low = f" {text.lower()} "
    hits: list[str] = []
    for term in terms:
        needle = term.lower()
        if needle and (needle in low or (needle.endswith("s") and needle[:-1] in low)):
            hits.append(term)
    return hits


def _has_aging_context(text: str) -> bool:
    hits = _contains_any(text, _AGING_TERMS)
    return bool(hits)


def _has_cancer_context(text: str) -> bool:
    return bool(_contains_any(text, _DISCOVERY_TERMS["oncology"]))


def assess_discovery_task(
    task: str,
    *,
    target: str = "",
    disease: str = "",
    modality: str = "",
    work_mode: str = "",
) -> dict:
    """Classify a task as discovery/important and return the signals behind it.

    This is deliberately conservative: a single keyword such as "cancer" is not
    enough to force the full gate. Two independent signal families, an explicit
    target/disease pair, or an important/campaign request are.
    """
    text = " ".join(str(x or "") for x in (task, target, disease, modality)).strip()
    low = text.lower()
    families: dict[str, list[str]] = {}
    for family, terms in _DISCOVERY_TERMS.items():
        hits = _contains_any(low, terms)
        if hits:
            families[family] = hits
    important_hits = _contains_any(low, _IMPORTANT_TERMS)
    aging_hits = _contains_any(low, _AGING_TERMS)
    structure_hits = _contains_any(low, _STRUCTURE_TERMS)
    safety_hits = _contains_any(low, _SAFETY_TERMS)
    quant_hits = _contains_any(low, _QUANT_TERMS)
    baller = str(work_mode or "").strip().lower() == "baller"

    signal_count = len(families)
    explicit_pair = bool(str(target or "").strip() and str(disease or "").strip())
    is_discovery = bool(signal_count >= 2 or explicit_pair or baller and signal_count >= 1)
    important = bool(
        baller
        or important_hits
        or explicit_pair
        or (is_discovery and signal_count >= 3)
        or (is_discovery and bool(aging_hits))
    )
    aging_relevant = bool(aging_hits or (is_discovery and _has_cancer_context(low) and "disease" in families))
    structural_relevant = bool(structure_hits or str(modality or "").lower() in {
        "small_molecule", "small-molecule", "antibody", "protein", "peptide", "binder",
    })
    safety_relevant = bool(
        safety_hits
        or explicit_pair
        or str(modality or "").strip()
        or (is_discovery and bool(target))
    )

    return {
        "is_discovery": is_discovery,
        "important": important,
        "baller": baller,
        "signals": families,
        "signal_count": signal_count,
        "explicit_pair": explicit_pair,
        "important_hits": important_hits,
        "aging_relevant": aging_relevant,
        "structural_relevant": structural_relevant,
        "safety_relevant": safety_relevant,
        "quantitative": bool(quant_hits),
        "summary": (
            ("Important discovery task" if important else "Discovery task" if is_discovery else "General task")
            + f" (signals: {', '.join(sorted(families)) or 'none'}"
            + (f"; aging context: {', '.join(aging_hits[:4])}" if aging_hits else "")
            + ")."
        ),
    }


# ---------------------------------------------------------------------------
# Coverage and tool collection
# ---------------------------------------------------------------------------
def _registry_tool_names() -> set[str]:
    try:
        from . import tools as tool_registry
        return set(tool_registry.TOOLS)
    except Exception:  # noqa: BLE001 - the gate must work even during partial imports
        return set()


def _observed_tools(tools_used: Iterable[str] | None, evidence_corpus: str) -> set[str]:
    observed = {str(x).strip() for x in (tools_used or ()) if str(x).strip()}
    corpus = str(evidence_corpus or "")
    known = _registry_tool_names()
    if corpus and known:
        for name in known:
            # Prefer unambiguous tool names; skip short plain words like "calculate"
            # unless the corpus shows a call-shaped mention.
            if "_" not in name and len(name) < 8:
                continue
            if re.search(rf'(?<![\w]){re.escape(name)}(?![\w])', corpus):
                observed.add(name)
    return observed


def _required_lanes(assessment: dict) -> set[str]:
    required = set()
    if assessment.get("is_discovery"):
        required.update(_HARD_LANES)
    if assessment.get("important") and assessment.get("is_discovery"):
        required.add("adversarial_validation")
    if assessment.get("aging_relevant"):
        required.add("dual_lens")
    if assessment.get("structural_relevant") and assessment.get("important"):
        required.add("structure_affinity")
    if assessment.get("safety_relevant") and assessment.get("is_discovery"):
        required.add("safety_admet")
    return required


def requires_gate(task: str, *, work_mode: str = "", target: str = "", disease: str = "",
                  modality: str = "") -> bool:
    """Whether a turn should run the discovery tool-collection/validation gate."""
    a = assess_discovery_task(task, target=target, disease=disease, modality=modality, work_mode=work_mode)
    return bool(a.get("is_discovery") and a.get("important"))


def _fill(template: Any, target: str, disease: str) -> Any:
    if isinstance(template, str):
        out = template
        out = out.replace("{target}", target or "<TARGET>")
        out = out.replace("{disease}", disease or "<DISEASE>")
        return out
    if isinstance(template, dict):
        return {k: _fill(v, target, disease) for k, v in template.items()}
    if isinstance(template, (list, tuple)):
        return [_fill(v, target, disease) for v in template]
    return template


def _lane_status(lane: dict, observed: set[str], corpus_low: str) -> dict:
    tool_hits = [t for t in lane["tools"] if t in observed]
    dedicated = [t for t in lane.get("dedicated", ()) if t in observed]
    keyword_hits = [k for k in lane["keywords"] if k.lower() in corpus_low]
    if lane.get("signal_required"):
        # Shared tools (e.g. Open Targets) are not enough on their own: the lane
        # needs either a dedicated tool or a lane-specific signal in the trace.
        if dedicated or (tool_hits and keyword_hits):
            status = "covered"
        elif tool_hits or keyword_hits:
            status = "weak"
        else:
            status = "missing"
    else:
        if dedicated or tool_hits:
            status = "covered"
        elif keyword_hits:
            status = "weak"
        else:
            status = "missing"
    return {
        "status": status,
        "tools_used": tool_hits,
        "keyword_hits": keyword_hits[:8],
    }


def build_tool_collection(
    task: str,
    *,
    target: str = "",
    disease: str = "",
    modality: str = "",
    work_mode: str = "",
    tools_used: Iterable[str] | None = None,
    evidence_corpus: str = "",
    strict: bool = True,
) -> dict:
    """Return the six-lane evidence plan, mapped tools/sources, and current coverage."""
    assessment = assess_discovery_task(task, target=target, disease=disease, modality=modality, work_mode=work_mode)
    observed = _observed_tools(tools_used, evidence_corpus)
    corpus_low = str(evidence_corpus or "").lower()
    required = _required_lanes(assessment) if strict else set()
    lanes: list[dict] = []
    for lane in LANES:
        status = _lane_status(lane, observed, corpus_low)
        calls = _fill(lane["calls"], target, disease)
        lanes.append({
            "key": lane["key"],
            "title": lane["title"],
            "question": lane["question"],
            "required": lane["key"] in required,
            "status": status["status"],
            "tools_used": status["tools_used"],
            "keyword_hits": status["keyword_hits"],
            "phonos_tools": list(lane["tools"]),
            "external_sources": list(lane["sources"]),
            "evidence_required": lane["evidence"],
            "lead": lane["lead"],
            "example_calls": calls,
        })
    missing = [lane["key"] for lane in lanes if lane["required"] and lane["status"] == "missing"]
    weak = [lane["key"] for lane in lanes if lane["required"] and lane["status"] == "weak"]
    covered = [lane["key"] for lane in lanes if lane["status"] == "covered"]
    return {
        "ok": True,
        "assessment": assessment,
        "applicable": bool(assessment.get("is_discovery")),
        "strict": bool(strict),
        "required_lanes": sorted(required),
        "missing_lanes": missing,
        "weak_lanes": weak,
        "covered_lanes": covered,
        "lanes": lanes,
        "observed_tools": sorted(observed),
        "summary": (
            ("Discovery gate applicable. " if assessment.get("is_discovery") else "Not classified as a discovery task. ")
            + f"{len(covered)}/{len(LANES)} lane(s) covered"
            + (f"; missing required: {', '.join(missing)}" if missing else "")
            + (f"; weak: {', '.join(weak)}" if weak else "")
            + "."
        ),
    }


# ---------------------------------------------------------------------------
# License provenance
# ---------------------------------------------------------------------------
_LICENSE_NOTES: tuple[tuple[str, str, str], ...] = (
    ("cosmic", "COSMIC", "COSMIC is free for non-profit academic use; commercial R&D, products or redistribution require a paid license."),
    ("kegg", "KEGG", "KEGG's API is free for academic use only; commercial use needs a separate license."),
    ("alphafold 3", "AlphaFold 3", "AlphaFold 3 weights and the AlphaFold Server restrict commercial use; use Boltz-2, Chai-1, OpenFold3 or RF3 for commercial work."),
    ("alphafold3", "AlphaFold 3", "AlphaFold 3 weights and the AlphaFold Server restrict commercial use; use Boltz-2, Chai-1, OpenFold3 or RF3 for commercial work."),
    ("biomni", "Biomni", "Biomni's core is Apache 2.0, but bundled databases and the auto-downloaded data lake carry individual terms; verify each source before commercial use."),
    ("oncokb", "OncoKB", "OncoKB biological annotations are open; tumor-type therapeutic levels require a license token."),
    ("cbioportal", "cBioPortal", "Public cBioPortal studies are generally open, but check each hosted study's terms before redistribution."),
    ("hagr", "HAGR", "HAGR (GenAge/CellAge/DrugAge/LongevityMap) has its own academic-use terms; cite the database and verify commercial use."),
    ("genage", "GenAge", "GenAge is part of HAGR; cite it and verify its terms for commercial use."),
    ("cellage", "CellAge", "CellAge is part of HAGR; cite it and verify its terms for commercial use."),
    ("longevitymap", "LongevityMap", "LongevityMap is part of HAGR; cite it and verify its terms for commercial use."),
    ("open genes", "Open Genes", "Open Genes has its own citation and reuse terms; verify them before redistribution."),
    ("depmap", "DepMap", "DepMap-generated data is generally CC BY 4.0; verify any third-party hosted files individually."),
    ("drugbank", "DrugBank", "DrugBank-derived percentiles (e.g. via ADMET-AI) carry DrugBank's terms; do not redistribute without checking."),
    ("semantic scholar", "Semantic Scholar", "Semantic Scholar has API rate limits and terms; cite the source."),
)


def license_provenance(evidence_corpus: str) -> dict:
    """Flag academic-only or restricted sources that appear in the evidence trace."""
    low = str(evidence_corpus or "").lower()
    touched: list[dict] = []
    seen: set[str] = set()
    for needle, label, note in _LICENSE_NOTES:
        if needle in low and label not in seen:
            seen.add(label)
            touched.append({"source": label, "note": note})
    return {
        "touched": touched,
        "clean": not touched,
        "summary": (
            "No restricted/academic-only source detected in the supplied trace."
            if not touched else
            f"{len(touched)} source(s) carry license caveats: {', '.join(t['source'] for t in touched)}."
        ),
    }


# ---------------------------------------------------------------------------
# Red-team checklist and charters
# ---------------------------------------------------------------------------
RED_TEAM_CHECKLIST: tuple[str, ...] = (
    "Does every cited PMID, DOI, NCT, PDB, UniProt, ChEMBL, CID, job_id and artifact appear verbatim in this run's tool outputs?",
    "Is there a terminated, withdrawn or suspended trial for this target/indication, and what was the stated why_stopped reason?",
    "Is the target a common-essential gene (DepMap) or lethal in normal tissue, which would make on-target toxicity unavoidable?",
    "Does GTEx/HPA show expression in vital normal tissues (CNS, heart, liver, kidney, gut, hematopoietic) that creates an off-tumor risk?",
    "Does modulating the target accelerate senescence/SASP, exhaust stem cells or impair regeneration (GenAge/CellAge/SenMayo/Open Genes)?",
    "Is the target pro-longevity, anti-longevity, or necessary for fitness — and does the proposed direction conflict with that polarity?",
    "Are structural claims supported by pLDDT/PAE/ipTM and at least one orthogonal model or docking method?",
    "Are ADMET, hERG, AMES, DILI, BBB and solubility flags disclosed for the actual chemotype?",
    "Is any academic-only source (COSMIC, KEGG, HAGR, AlphaFold 3 weights, OncoKB therapeutic levels) mixed into the trace without license provenance?",
    "Would the proposed next experiment distinguish the hypothesis from its strongest alternative explanation?",
)


def charter_specs(assessment: dict, *, task: str, target: str = "", disease: str = "", modality: str = "") -> list[dict]:
    """Suggested Tier-1 Team Lead charters for an important discovery task."""
    if not assessment.get("is_discovery"):
        return []
    focus = f"{target} in {disease}" if target and disease else (target or disease or "the stated hypothesis")
    specs: list[dict] = [
        {
            "role": "discovery_lead",
            "task": (
                f"Own the cross-entity and dual-lens evidence base for: {task}. Build the target → variant/pathway → "
                f"tissue expression → drug/trial → adverse-event chain for {focus}; explicitly score disease efficacy "
                "against aging/senescence and normal-tissue maintenance; record every evidence gap."
            ),
            "exit_criteria": (
                "Open Targets/GWAS/expression/drug-trial hops grounded with IDs; an explicit dual-lens trade-off "
                "statement; safety/off-tumor flags; a lane-coverage table with missing evidence named."
            ),
            "context": f"Target: {target or 'unspecified'}; disease: {disease or 'unspecified'}; modality: {modality or 'unspecified'}.",
            "max_jobs": 0,
            "tier": "helios",
        },
        {
            "role": "literature_lead",
            "task": (
                f"Ground the literature and clinical precedent for: {task}. Find primary papers (PMID/DOI) and every "
                f"terminated/withdrawn/suspended trial for {focus}; separate novel hypotheses from already-failed or "
                "saturated programs and extract why_stopped reasons."
            ),
            "exit_criteria": (
                "At least 5 primary papers with PMID/DOI; a trial table with NCT ID, phase, status and why_stopped; "
                "an explicit novelty/failed-program statement."
            ),
            "context": f"Target: {target or 'unspecified'}; disease: {disease or 'unspecified'}.",
            "max_jobs": 0,
            "tier": "helios",
        },
        {
            "role": "red_team_lead",
            "task": (
                f"Independently try to refute the emerging discovery thesis for: {task}. Hunt for conflicting papers, "
                "failed trials, common-essential/lethal dependencies, normal-tissue expression, aging/senescence "
                "trade-offs, structural overclaims and missing provenance. Run discovery_validation(action='validate') "
                "and verify_claims on the dossier."
            ),
            "exit_criteria": (
                "VERDICT: PASS | CONDITIONAL | VETO; ranked refutations with exact IDs; every critical issue either "
                "fixed or explicitly accepted with a remediation owner."
            ),
            "context": f"Target: {target or 'unspecified'}; disease: {disease or 'unspecified'}.",
            "max_jobs": 0,
            "tier": "helios",
        },
    ]
    if assessment.get("structural_relevant") or str(modality or "").strip():
        specs.append({
            "role": "modeling_lead",
            "task": (
                f"Test structural and affinity tractability for {focus}: pockets, complex geometry, pLDDT/PAE/ipTM, "
                "orthogonal co-folding or docking, and relative affinity. Use positive and negative calibration "
                "controls and log every candidate/rejection in the ledger."
            ),
            "exit_criteria": (
                "Structure/model with confidence metrics, pocket evidence, orthogonal consensus, affinity with units, "
                "and explicit negative controls."
            ),
            "context": f"Target: {target or 'unspecified'}; modality: {modality or 'unspecified'}.",
            "max_jobs": 6,
            "tier": "helios",
        })
    if assessment.get("quantitative"):
        specs.append({
            "role": "analysis_lead",
            "task": (
                f"Quantify the discovery evidence for: {task}. Compute effect sizes/confidence intervals, test the "
                "disease-versus-aging trade-off explicitly, and generate a reproducible figure/table."
            ),
            "exit_criteria": (
                "Executed, assert-checked analysis; exact statistics/effect sizes/CIs; a figure or table with provenance."
            ),
            "context": f"Target: {target or 'unspecified'}; disease: {disease or 'unspecified'}.",
            "max_jobs": 0,
            "tier": "helios",
        })
    return specs


# ---------------------------------------------------------------------------
# Validation gate
# ---------------------------------------------------------------------------
def validate_discovery(
    task: str,
    *,
    dossier: str = "",
    evidence_corpus: str = "",
    tools_used: Iterable[str] | None = None,
    target: str = "",
    disease: str = "",
    modality: str = "",
    work_mode: str = "",
    strict: bool = True,
    db=None,
    scope_key: str = "",
) -> dict:
    """Audit a discovery dossier against the six-lane plan and the deterministic verifier."""
    # The validation gate itself is an adversarial-check step; count it so a clean
    # dossier is not vetoed merely because the caller did not also list this call.
    effective_tools = list(tools_used or [])
    if "discovery_validation" not in effective_tools:
        effective_tools.append("discovery_validation")
    collection = build_tool_collection(
        task, target=target, disease=disease, modality=modality, work_mode=work_mode,
        tools_used=effective_tools, evidence_corpus=evidence_corpus, strict=strict,
    )
    assessment = collection["assessment"]
    critical: list[str] = []
    warnings: list[str] = []
    next_actions: list[dict] = []

    if not str(dossier or "").strip():
        critical.append("No dossier text supplied: pass the draft synthesis/report in `dossier` to validate it.")
    if not collection["observed_tools"] and not str(evidence_corpus or "").strip():
        critical.append("No evidence trace supplied: pass tool names in `tools_used` and/or tool outputs in `evidence_corpus`.")

    audit_dict: dict | None = None
    if str(dossier or "").strip():
        try:
            from . import verifier
            report = verifier.audit_answer(
                dossier,
                corpus="\n".join(x for x in (task, evidence_corpus) if x),
                db=db,
                scope_key=scope_key,
            )
            audit_dict = report.as_dict()
            critical.extend(report.critical_issues)
            warnings.extend(report.warnings)
        except Exception as exc:  # noqa: BLE001 - the gate must never crash a turn
            warnings.append(f"Deterministic verifier could not run: {exc}")

    # Lane coverage. A missing hard lane is critical for important discovery tasks;
    # a missing supporting lane is a warning.
    for lane in collection["lanes"]:
        if not lane["required"]:
            continue
        if lane["status"] == "covered":
            continue
        key = lane["key"]
        message = (
            f"Required discovery lane `{key}` ({lane['title']}) is "
            + ("only weakly supported (keywords but no tool call)" if lane["status"] == "weak" else "missing")
            + ". " + lane["evidence_required"]
        )
        if key in _HARD_LANES or key in {"dual_lens", "safety_admet"}:
            critical.append(message)
        else:
            warnings.append(message)
        next_actions.extend(lane["example_calls"][:2])

    # Important discovery work should pass both the deterministic gate and an
    # independent red-team/verify_claims check. The gate itself counts as the
    # adversarial lane; a separate red-team pass is strongly advised.
    if assessment.get("important") and assessment.get("is_discovery"):
        independent = any(
            t in collection["observed_tools"]
            for t in ("verify_claims", "red_team_lead")
        ) or any(
            "red_team_lead" in str(x) for x in (effective_tools or ())
        )
        if not independent:
            warnings.append(
                "No independent red-team pass found: run `verify_claims` or charter a `red_team_lead` / `validator` "
                "subagent on the dossier in addition to this gate."
            )
            next_actions.append({
                "tool": "spawn_team_lead",
                "arguments": {
                    "role": "red_team_lead",
                    "task": f"Independently try to refute this discovery dossier: {task}",
                    "exit_criteria": "VERDICT: PASS | CONDITIONAL | VETO with ranked remediations.",
                },
            })

    if not collection["applicable"]:
        warnings.append("Task was not classified as a discovery task; lane requirements are advisory only.")

    license_info = license_provenance("\n".join(x for x in (dossier, evidence_corpus) if x))
    if license_info["touched"]:
        warnings.append("License provenance: " + "; ".join(t["note"] for t in license_info["touched"]))

    # Deduplicate while preserving order.
    def _uniq(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            if item and item not in seen:
                seen.add(item)
                out.append(item)
        return out

    critical = _uniq(critical)
    warnings = _uniq(warnings)

    if critical:
        verdict = "VETO"
    elif warnings or collection["missing_lanes"] or collection["weak_lanes"]:
        verdict = "CONDITIONAL"
    else:
        verdict = "PASS"

    score = max(0, min(100, 100 - 18 * len(critical) - 4 * len(warnings)
                        - 8 * len(collection["missing_lanes"])))
    summary = (
        f"Discovery validation: {verdict} (score {score}/100; "
        f"{len(collection['covered_lanes'])}/{len(LANES)} lanes covered; "
        f"{len(critical)} critical, {len(warnings)} warning(s))."
    )
    return {
        "ok": verdict != "VETO",
        "verdict": verdict,
        "score": score,
        "summary": summary,
        "assessment": assessment,
        "collection": collection,
        "coverage": {
            "covered": collection["covered_lanes"],
            "weak": collection["weak_lanes"],
            "missing": collection["missing_lanes"],
            "required": collection["required_lanes"],
        },
        "critical_issues": critical,
        "warnings": warnings,
        "verification": audit_dict,
        "next_actions": next_actions[:20],
        "charter": charter_specs(assessment, task=task, target=target, disease=disease, modality=modality),
        "red_team_checklist": list(RED_TEAM_CHECKLIST),
        "license_provenance": license_info,
        "hint": (
            "Treat VETO as blocking: fill the missing hard lanes, re-run the deterministic audit, and repeat until "
            "the gate returns PASS or the residual risk is explicitly accepted by the user. CONDITIONAL is allowed "
            "only when every remaining gap is named in the deliverable."
        ),
    }


# ---------------------------------------------------------------------------
# Tool handler and spec
# ---------------------------------------------------------------------------
def tool_discovery_validation(ctx, args: dict) -> dict:
    """Read-only discovery tool-collection and validation gate."""
    from .tools import ToolError

    action = str(args.get("action") or "collect").strip().lower()
    aliases = {
        "plan": "collect", "tools": "collect", "tool_collection": "collect", "toolcollection": "collect",
        "audit": "validate", "gate": "validate", "check": "validate",
        "team": "charter", "leads": "charter", "all": "full",
    }
    action = aliases.get(action, action)
    if action not in ("collect", "validate", "charter", "full"):
        raise ToolError("action must be one of: collect, validate, charter, full.", kind="invalid_args")

    task = str(args.get("task") or args.get("question") or "").strip()
    target = str(args.get("target") or "").strip()
    disease = str(args.get("disease") or "").strip()
    modality = str(args.get("modality") or "").strip()
    work_mode = str(args.get("work_mode") or "").strip()
    evidence = str(args.get("evidence_corpus") or args.get("context") or "")
    dossier = str(args.get("dossier") or args.get("text") or "").strip()
    strict = bool(args.get("strict", True))
    raw_tools = args.get("tools_used") or args.get("tools") or []
    if isinstance(raw_tools, str):
        raw_tools = [x.strip() for x in re.split(r"[,;\s]+", raw_tools) if x.strip()]
    tools_used = [str(x).strip() for x in raw_tools if str(x).strip()] if isinstance(raw_tools, list) else []

    if action == "validate":
        if not task:
            raise ToolError("action='validate' needs `task` (the discovery question) so the gate can pick the "
                            "required lanes.", kind="invalid_args")
        if not dossier:
            raise ToolError("action='validate' needs the draft in `dossier` (and ideally `evidence_corpus`).",
                            kind="invalid_args")
    elif not task:
        raise ToolError("Pass `task` (the discovery question) or, for action='validate', `dossier`.",
                        kind="invalid_args")

    scope = (getattr(ctx, "extras", None) or {}).get("scope")
    pid = getattr(scope, "project_id", None) if scope is not None else None
    scope_key = f"project:{int(pid)}" if pid is not None else f"user:{int(getattr(ctx, 'user_id', 0) or 0)}"

    if action in ("collect", "charter"):
        collection = build_tool_collection(
            task, target=target, disease=disease, modality=modality, work_mode=work_mode,
            tools_used=tools_used, evidence_corpus=evidence, strict=strict,
        )
        if action == "collect":
            return collection
        return {
            "ok": True,
            "assessment": collection["assessment"],
            "charter": charter_specs(collection["assessment"], task=task, target=target,
                                     disease=disease, modality=modality),
            "collection": collection,
            "summary": (
                f"{len(charter_specs(collection['assessment'], task=task, target=target, disease=disease, modality=modality))} "
                "Team Lead charter(s) suggested for this discovery task."
            ),
        }

    result = validate_discovery(
        task, dossier=dossier, evidence_corpus=evidence, tools_used=tools_used,
        target=target, disease=disease, modality=modality, work_mode=work_mode,
        strict=strict, db=getattr(ctx, "db", None), scope_key=scope_key,
    )
    if action == "full":
        result["charter"] = charter_specs(
            result["assessment"], task=task, target=target, disease=disease, modality=modality
        )
        result["collection"] = build_tool_collection(
            task, target=target, disease=disease, modality=modality, work_mode=work_mode,
            tools_used=tools_used, evidence_corpus=evidence, strict=strict,
        )
    return result


def build_specs() -> list:
    """Build the ``discovery_validation`` ToolSpec (lazy import avoids a circular import)."""
    from .tools import ToolSpec, _schema

    return [
        ToolSpec(
            name="discovery_validation",
            description=(
                "Discovery tool-collection & validation gate for important discovery tasks (oncology, chronic "
                "disease, aging/biological decay, target safety, translational go/no-go). action='collect' returns "
                "the six-lane evidence plan — cross-entity retrieval, dual-lens disease-vs-aging trade-off, "
                "structure/affinity, safety/off-tumor/ADMET, literature/trial precedent, adversarial verification — "
                "with the exact Phonos tools, external sources, required evidence and example calls for each lane. "
                "action='validate' audits a dossier against that plan plus the deterministic verifier and returns "
                "VERDICT: PASS | CONDITIONAL | VETO, missing lanes, license provenance and exact next calls. "
                "action='charter' suggests Team Lead charters. Use it before expensive GPU/model work and again "
                "before delivering a discovery recommendation."
            ),
            parameters=_schema(
                {
                    "action": {
                        "type": "string",
                        "enum": ["collect", "validate", "charter", "full"],
                        "description": "collect = tool collection + evidence plan; validate = audit a dossier; charter = suggested Team Lead specs; full = all three.",
                    },
                    "task": {"type": "string", "description": "The discovery question or campaign goal."},
                    "dossier": {"type": "string", "description": "Draft synthesis/report/Team Lead deliverable to validate (required for action='validate')."},
                    "evidence_corpus": {"type": "string", "description": "Concatenated tool outputs, verified notes and citations the dossier should rest on."},
                    "tools_used": {"type": "array", "items": {"type": "string"}, "description": "Tool names already called this run (from subagent/Team Lead results)."},
                    "target": {"type": "string", "description": "Gene/protein target, e.g. TERT, PTEN, KRAS."},
                    "disease": {"type": "string", "description": "Disease/indication, e.g. glioblastoma, Alzheimer's disease, aging."},
                    "modality": {"type": "string", "description": "small_molecule, antibody, protein, gene_editing, oligo, cell_therapy, other."},
                    "work_mode": {"type": "string", "description": "Current collaboration mode (semi, interactive, baller)."},
                    "strict": {"type": "boolean", "description": "Enforce required lanes (default true)."},
                },
                ["action"],
            ),
            handler=tool_discovery_validation,
            category="Discovery",
            parallel=True,
        )
    ]
