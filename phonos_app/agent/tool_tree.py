"""The tool tree: every deferred Pandora tool lives at a node of one tree.

A model that is offered 200 tool schemas on every step pays for them in tokens, latency and worse tool
choice.  Here the tools hang on a tree (``chem.rdkit.sar``, ``docs.pdf``, ``scholar.network`` …):

* the always-offered *spine* is small; everything else is a node that stays unloaded until it is needed;
* **loading a node loads its whole subtree**, so ``chem`` brings all chemistry and ``chem.rdkit.sar``
  only the SAR tools; loaded nodes are stored per chat (``prefs["tools_loaded"]``) and survive restarts;
* a node is loaded by the user's words (``hint`` patterns), by the page they are on, by ``tool_search``
  (browse a node to see its children and tools, or search by words), or simply by calling one of its tools
  by name;
* ``links`` connect nodes across the tree ("after ``docs.pdf`` often ``scholar.search``") and are shown
  when a node is browsed, which makes it a graph rather than a plain tree.

This module holds structure only; which tool sits where is declared by the tool itself
(``ToolSpec.tags = ("pack:<node path>",)``) or, for older tools, by ``tools.PACK_OF_CATEGORY``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable


@dataclass(frozen=True)
class Node:
    path: str
    title: str
    about: str
    hint: str = ""                      # regex over the user's message that loads this node
    links: tuple[str, ...] = field(default_factory=tuple)   # related nodes elsewhere in the tree

    @property
    def parent(self) -> str:
        return self.path.rpartition(".")[0]

    @property
    def depth(self) -> int:
        return self.path.count(".")


def _n(path, title, about, hint="", links=()):
    return Node(path, title, about, hint, tuple(links))


# Nodes of the tree. The older flat packs (research, literature, bio …) are registered in tools.PACKS and are
# top-level nodes as well; ``register_legacy`` adds them when tools.py has built that table.
NODES: dict[str, Node] = {n.path: n for n in [
    # -- documents ---------------------------------------------------------------------------------------
    _n("docs", "Documents, PDFs and figures",
       "Read PDFs page by page, search inside them, extract tables and figures, look closely at images (crop, "
       "zoom, enhance), read text from scans.",
       r"\bpdf\b|\.pdf\b|manuscript|supplement(ary|al)|full.?text|screenshot|figure|\bimage|photo|micrograph|"
       r"western|\bblot\b|\bgel\b|\bscan(ned)?\b|\bocr\b|table (in|from) the",
       links=("scholar.search", "literature")),
    _n("docs.pdf", "PDF documents",
       "pdf_open (pages, outline, metadata, what each page holds), pdf_read (page text with layout), pdf_search "
       "(find passages with page numbers), pdf_tables, pdf_figures, pdf_page_image (see a page), pdf_references.",
       r"\bpdf\b|\.pdf\b|manuscript|supplement(ary|al)|full.?text"),
    _n("docs.vision", "Images and figures",
       "image_info, image_view (crop, zoom, contrast, grid overlay for reading values), image_text (OCR), "
       "image_compare, image_montage, image_measure.",
       r"\bimage|screenshot|\bphoto|micrograph|western|\bblot\b|\bgel\b|\bocr\b|\bplot\b|\bchart\b"),
    # -- scholarly search ----------------------------------------------------------------------------------
    _n("scholar", "Scholarly search and literature mapping",
       "Advanced search over OpenAlex, Crossref, Europe PMC, arXiv and Semantic Scholar with field, year, type, "
       "open-access and citation filters; authors; related work; citation snowballing; a logged search protocol.",
       r"literature review|systematic review|state of the art|related work|prior art|bibliometric|snowball|"
       r"\bauthor\b|h-?index|who (has )?(published|cited)|survey of|review of the literature|scoping",
       links=("literature", "docs.pdf")),
    _n("scholar.search", "Advanced search",
       "scholar_search (multi-source, boolean, filters), scholar_author, scholar_venue, scholar_lookup (resolve a "
       "citation string or title to a paper).",
       r"search (the )?(literature|papers)|find papers|papers (on|about)|who (has )?published"),
    _n("scholar.network", "Citation network and snowballing",
       "scholar_related (similar works), scholar_snowball (multi-hop citation chasing with scoring), "
       "scholar_timeline (how a topic developed by year), scholar_protocol (log queries for a review).",
       r"snowball|related (work|papers)|citation (chain|network)|timeline|systematic|scoping"),
    # -- genes, variants, pathways, drugs ---------------------------------------------------------------------
    _n("omics", "Gene, variant, pathway and drug databases",
       "NCBI Entrez (Gene, GenBank, GEO, SRA), ClinVar, Ensembl VEP, gnomAD, GWAS Catalog, Human Protein Atlas, "
       "GTEx, Reactome, KEGG, GO, InterPro, Open Targets, ClinicalTrials.gov, openFDA, BindingDB, BioGRID, OMIM.",
       links=("research", "crispr", "scholar.search")),
    _n("omics.genes", "Genes, sequences and expression",
       "ncbi_gene, ncbi_search (any Entrez database: GEO, SRA, GenBank, taxonomy …), ncbi_fetch (sequence by "
       "accession), gene_expression (Protein Atlas, GTEx), gene_constraint (gnomAD LOEUF/pLI).",
       r"\bgenes?\b|genbank|refseq|\bgeo\b|\bgse\d+|\bsra\b|\bncbi\b|entrez|\b[nx][mpcrg]_\d+|gtex|protein atlas|"
       r"(gene|rna|tissue|protein) expression|expressed in|loeuf|\bpli\b|haploinsufficien|taxonom"),
    _n("omics.variants", "Variants",
       "clinvar_search, variant_annotate (VEP, SIFT, PolyPhen, CADD, AlphaMissense, gnomAD frequency), "
       "gwas_associations.",
       r"variant|\bsnps?\b|\brs\d{3,}|clinvar|gnomad|pathogenic|polymorphism|\bgwas\b|allele freq|missense|"
       r"nonsense mutation|\bvep\b|[cgp]\.[a-z*]*\d+",
       links=("crispr", "omics.genes")),
    _n("omics.pathways", "Pathways, function and domains",
       "reactome_lookup, kegg_lookup, go_annotations, protein_domains (InterPro, Pfam).",
       r"pathway|reactome|\bkegg\b|gene ontology|\bgo[ -]terms?\b|interpro|\bpfam\b|protein domain|domain architecture",
       links=("omics.interactions", "stats.tests")),
    _n("omics.drugs", "Targets, drugs and trials",
       "opentargets_search (target-disease evidence, drugs), clinical_trials, drug_label (FDA label and reported "
       "adverse events), bindingdb_ligands (measured affinities).",
       r"open ?targets|drug target|druggab|clinical trial|\bnct\d+|\bfda\b|drug label|side effects?|adverse event|"
       r"contraindicat|bindingdb|known (ligands|inhibitors|binders)|approved drugs?|indication",
       links=("chem", "omics.pathways")),
    _n("omics.interactions", "Curated interactions and disorders",
       "biogrid_interactions and omim_search (each needs a key an administrator adds); string_interactions is in "
       "the research node.",
       r"biogrid|\bomim\b|mendelian|interactome|protein.protein interaction|genetic interaction|synthetic lethal"),
    # -- chemistry -------------------------------------------------------------------------------------------
    _n("chem", "Chemistry",
       "RDKit as MCP tools: check and standardise molecules, descriptors, libraries and SAR, reactions, 3D "
       "conformers and alignment.",
       r"smiles|molecul|compound|rdkit|ligand|scaffold|tanimoto|conformer|substructure|lipinski|druglike|"
       r"drug-?like|medchem|\bsar\b|fingerprint|\bqed\b|pains|retrosynth|\bsdf\b|inchi",
       links=("bio", "stats.models")),
    _n("chem.rdkit", "RDKit", "The RDKit toolkit as an MCP server (stateless; molecules go in as text)."),
    _n("chem.rdkit.molecules", "Molecules",
       "rdkit_inspect, rdkit_descriptors (QED, SA score, Lipinski/Veber), rdkit_draw, rdkit_standardize, "
       "rdkit_enumerate (stereoisomers, tautomers), rdkit_convert, rdkit_read_sdf.",
       r"standardi[sz]e|tautomer|stereoisomer|inchi|descriptor|\bqed\b|lipinski|\bdraw (the )?molecul"),
    _n("chem.rdkit.libraries", "Compound libraries",
       "rdkit_similarity, rdkit_cluster, rdkit_diversity_pick, rdkit_scaffolds, rdkit_substructure, rdkit_filter, "
       "rdkit_alerts (PAINS/BRENK).",
       r"similar(ity)?|cluster|diversity|scaffold|substructure|\bpains\b|library|virtual screen|tanimoto"),
    _n("chem.rdkit.sar", "Series and SAR",
       "rdkit_common_core (MCS), rdkit_rgroups, rdkit_matched_pairs, rdkit_fragment (BRICS/RECAP).",
       r"\bsar\b|r-?group|matched pair|series|common core|\bmcs\b|fragment"),
    _n("chem.rdkit.reactions", "Reactions", "rdkit_react: reaction SMARTS over reactant lists (virtual libraries).",
       r"reaction smarts|virtual librar|enumerate (a )?librar|amide coupling|combinatorial"),
    _n("chem.rdkit.3d", "3D and pharmacophores",
       "rdkit_conformers (ETKDG + MMFF), rdkit_align_3d (shape/O3A), rdkit_features (pharmacophore features).",
       r"conformer|3d (shape|align)|pharmacophore|shape (overlap|similarity)|\betkdg\b"),
    # -- simulation --------------------------------------------------------------------------------------------
    _n("simulate", "Simulation engines, trajectories and quantum circuits",
       "OpenMM MD, MDAnalysis, ASE, xTB, ParmEd, Qiskit/Aer/IBM quantum circuits, docking/BYOM: prepare with "
       "deterministic validation, run in the sandbox, analyse trajectories (RMSD/RMSF/contacts/convergence) and "
       "compare simulation scores with provenance manifests.",
       r"simulat|molecular dynamics|\bmd\b|openmm|mdanalysis|\base\b|xtb|gfn|dft\b|force ?field|solvat|"
       r"protonat|equilibrat|trajector|\brmsd\b|\brmsf\b|converg|\bqiskit\b|quantum|qubit|circuit|"
       r"binding free energy|binding energy|docking|byom|parmed|energy minimi[sz]",
       links=("bio", "chem.rdkit.3d", "stats")),
    # -- statistics --------------------------------------------------------------------------------------------
    _n("stats", "Statistics and modelling",
       "Tests that choose themselves and report effect sizes with CIs, regression, dose-response and kinetic "
       "curve fits, survival, meta-analysis, power, multiple-testing correction.",
       r"statistic|p-?value|t-?test|anova|regression|correlat|\bic50\b|\bec50\b|dose.?response|curve fit|"
       r"survival|kaplan|meta-?analy|sample size|power (analysis|calc)|confidence interval|mann.?whitney|"
       r"wilcoxon|fisher|enrichment|\bfdr\b|multiple testing|hill (slope|equation)|michaelis",
       links=("bio", "chem.rdkit.libraries")),
    _n("stats.basics", "Describing data", "stats_describe: summaries, outliers, normality.", r"describe the data|summary statistics"),
    _n("stats.tests", "Hypothesis tests",
       "stats_compare_groups (auto test choice), stats_correlate, stats_adjust_pvalues, stats_power, "
       "stats_enrichment.", r"t-?test|anova|mann.?whitney|wilcoxon|compare (the )?groups|p-?value|fisher|sample size|power"),
    _n("stats.models", "Models and curves",
       "stats_regress, stats_fit_curve (4PL IC50/EC50, Michaelis-Menten, decay, logistic …), stats_survival, "
       "stats_meta_analysis.", r"regression|\bic50\b|\bec50\b|dose.?response|curve fit|survival|kaplan|meta-?analy|michaelis"),
]}

# Old flat packs that exist as top-level nodes (filled in from tools.PACKS).
LEGACY: set[str] = set()


def register_legacy(packs: dict[str, str]) -> None:
    """Make the older flat packs top-level nodes (called once by tools.py)."""
    for name, about in packs.items():
        if name not in NODES:
            LEGACY.add(name)
            NODES[name] = Node(name, name.replace("_", " ").title(), about)


# ---------------------------------------------------------------------------
# queries
# ---------------------------------------------------------------------------
def known(path: str) -> bool:
    return path in NODES


def children(path: str) -> list[Node]:
    return sorted((n for n in NODES.values() if n.parent == path and n.path != path), key=lambda n: n.path)


def roots() -> list[Node]:
    return [n for n in NODES.values() if not n.parent]


def subtree(path: str) -> list[Node]:
    prefix = path + "."
    return [n for n in NODES.values() if n.path == path or n.path.startswith(prefix)]


def covers(loaded: Iterable[str], pack: str) -> bool:
    """Whether a tool at node ``pack`` is offered when ``loaded`` nodes are loaded.

    ``""`` is the spine and always is; otherwise the node or any of its ancestors must be loaded.
    """
    if not pack:
        return True
    for item in loaded:
        if pack == item or pack.startswith(item + "."):
            return True
    return False


def minimal(paths: Iterable[str]) -> list[str]:
    """Drop nodes whose ancestor is already in the list (the ancestor loads them anyway)."""
    ordered = sorted(set(paths))
    out: list[str] = []
    for path in ordered:
        if not any(path.startswith(kept + ".") for kept in out):
            out.append(path)
    return out


def hints() -> dict[str, str]:
    return {n.path: n.hint for n in NODES.values() if n.hint}


def match_hints(text: str) -> set[str]:
    """Nodes whose hint pattern occurs in ``text``; a child is dropped when its parent matched too."""
    text = str(text or "").lower()
    found = {path for path, pattern in hints().items() if re.search(pattern, text)}
    return set(minimal(found))


def describe(node: Node) -> str:
    return f"{node.title} — {node.about}"


def descriptions() -> dict[str, str]:
    return {path: describe(node) for path, node in NODES.items()}


def outline(loaded: Iterable[str], *, only: Iterable[str] | None = None, depth: int = 2) -> list[str]:
    """Lines for the system prompt: each node not loaded yet, indented by depth.

    Children of a node are listed by name only, so the whole tree costs a few hundred tokens.
    """
    loaded = set(loaded)
    lines: list[str] = []
    for node in sorted(roots(), key=lambda n: n.path):
        if only is not None and node.path not in set(only):
            continue
        if covers(loaded, node.path):
            continue
        kids = [c for c in children(node.path) if not covers(loaded, c.path)]
        line = f"- {node.path}: {node.about}"
        if kids and depth > 1:
            line += "  [sub-nodes: " + ", ".join(c.path.rpartition('.')[2] for c in kids) + "]"
        lines.append(line)
    return lines
