"""Dynamic Scientific Playbooks for long-horizon Phonos Pandora campaigns.

Instead of bloating ``DEFAULT_HARNESS`` (which stays lean for prompt caching and
Harness² caps), deep multi-stage domain protocols live here and are loaded on
demand via ``load_playbook`` (or hinted into the turn when a campaign starts).

Each playbook specifies:
- recommended Team Lead roster (``literature_lead``, ``modeling_lead``,
  ``analysis_lead``, ``genomics_lead``, ``red_team_lead``),
- funnel stages (cheap fast filters -> medium triage -> expensive all-atom
  validation),
- mandatory positive & negative calibration controls,
- quantitative stage gates & epistemic tier standards (L1..L5),
- common scientific failure modes & wet-lab handoff checklist.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .tools import ToolContext, ToolError, ToolSpec


@dataclass(frozen=True)
class Playbook:
    id: str
    title: str
    domain: str
    summary: str
    hint: str
    team_roster: tuple[str, ...]
    stages: tuple[str, ...]
    mandatory_controls: tuple[str, ...]
    pass_gates: tuple[str, ...]
    pitfalls: tuple[str, ...]
    wet_lab_handoff: tuple[str, ...]

    def as_dict(self, *, full: bool = True) -> dict:
        out = {
            "id": self.id,
            "title": self.title,
            "domain": self.domain,
            "summary": self.summary,
            "team_roster": list(self.team_roster),
        }
        if full:
            out.update({
                "stages": list(self.stages),
                "mandatory_controls": list(self.mandatory_controls),
                "pass_gates": list(self.pass_gates),
                "pitfalls": list(self.pitfalls),
                "wet_lab_handoff": list(self.wet_lab_handoff),
            })
        return out

    def render_markdown(self) -> str:
        lines = [
            f"# Scientific Playbook: {self.title} (`{self.id}`)",
            f"**Domain:** {self.domain}  |  **Recommended Team Leads:** {', '.join(self.team_roster)}",
            "",
            self.summary,
            "",
            "## Funnel Stages (Cheap -> Medium -> Expensive)",
        ]
        lines += [f"{i}. {s}" for i, s in enumerate(self.stages, 1)]
        lines += ["", "## Mandatory Calibration Controls (Log as `control_pos` / `control_neg` in Ledger)"]
        lines += [f"- {c}" for c in self.mandatory_controls]
        lines += ["", "## Quantitative Stage Gates"]
        lines += [f"- {g}" for g in self.pass_gates]
        lines += ["", "## Common Scientific Pitfalls (Red-Team Checklist)"]
        lines += [f"- {p}" for p in self.pitfalls]
        lines += ["", "## Wet-Lab Validation Handoff"]
        lines += [f"- {w}" for w in self.wet_lab_handoff]
        return "\n".join(lines)


PLAYBOOKS: dict[str, Playbook] = {
    pb.id: pb
    for pb in (
        Playbook(
            id="protein_binder_design",
            title="De Novo Protein Binder Design (DMTA Campaign)",
            domain="Protein Engineering & Structural Biology",
            summary=(
                "End-to-end multi-stage protein binder design combining backbone generation, inverse folding, "
                "fast pLDDT triage, stability/fitness screening, orthogonal co-folding consensus, off-target "
                "structural homology auditing, and conformational stability checks."
            ),
            hint=r"\b(de novo )?(protein )?binder|minibinder|rfdiffusion|hotspot|nanobody|antibody design|scaffold",
            team_roster=("literature_lead", "modeling_lead", "analysis_lead", "red_team_lead"),
            stages=(
                "Target & Epitope Grounding (literature_lead): fetch experimental PDB/UniProt, identify "
                "hydrophobic hotspots, glycosylation sites, PTMs, disulfide bonds, and native binding partners; "
                "post epitope constraints to the Blackboard and create Hypothesis Tree nodes (H1..Hk).",
                "Calibration Controls (modeling_lead): co-fold a known native complex or published binder "
                "(control_pos) and a scrambled/non-binder sequence (control_neg) with Boltz-2 / OpenFold3 to "
                "establish empirical ipTM/pAE ceilings and floors before designing.",
                "Backbone & Sequence Generation (modeling_lead): run RFdiffusion (type-12) conditioned on "
                "validated hotspot residues -> ProteinMPNN / LigandMPNN (if cofactor/metal present) -> generate "
                "diverse candidate sequences; log every batch in `ledger_record`.",
                "Fast Triage Funnel (modeling_lead + analysis_lead): screen monomer foldability with "
                "ESMFold / OmegaFold (self-consistency scRMSD < 2.0 A, pLDDT >= 80) + ThermoMPNN / AMPLIFY "
                "stability & perplexity; drop failures cleanly with explicit `rejection_reason`.",
                "Orthogonal Co-Folding Consensus (modeling_lead): co-fold top Pareto survivors in BOTH "
                "Boltz-2 (`type-9`) AND OpenFold3 / Chai-1; require structural pose agreement (`structure_compare` "
                "interface RMSD <= 2.5 A) and rank via `pareto_rank`.",
                "Adversarial Red-Team & Dynamic Audit (red_team_lead): Foldseek structural off-target scan, "
                "BioEmu-2 conformational flexibility check, buried unsatisfied H-bond / hydrophobic patch "
                "aggregation audit, and verification of claims via `verify_claims`.",
            ),
            mandatory_controls=(
                "Positive control (`control_pos`): known experimental binder or native partner folded with "
                "the exact same target crop and model parameters.",
                "Negative control (`control_neg`): scrambled or off-target binder scored through the same "
                "co-folding pipeline to verify ipTM/interface-pAE separation.",
            ),
            pass_gates=(
                "Stage 4 -> 5: monomer pLDDT >= 80, scRMSD <= 2.0 A, zero steric clashes or exposed poly-hydrophobic patches.",
                "Stage 5 -> 6: Boltz-2 ipTM >= 0.75 (above control_neg by >= 0.25), orthogonal OpenFold3/Chai-1 "
                "pose agreement RMSD <= 2.5 A, interface pAE <= 10 A.",
                "Promotion to L3 consensus: passes Red-Team audit with zero unresolved critical flags.",
            ),
            pitfalls=(
                "Forgetting N-linked glycosylation sequons (N-X-S/T) or bound cofactors/metals at the target epitope.",
                "Single-model hallucinated high ipTM where an orthogonal co-folder places the binder elsewhere.",
                "C-terminal/N-terminal overhang artifacts or cropping away flexible loops that sterically block the site.",
                "Claiming 'confirmed binder' from ipTM alone (co-folding is L3/L4 computational prediction, never wet-lab affinity).",
            ),
            wet_lab_handoff=(
                "Yeast surface display or mammalian secretion screen with expression tag + non-binding point-mutant control.",
                "BLI / SPR dose-response (Kd, kon, koff) against biotinylated target and BSA/unrelated-protein negative control.",
                "SEC-MALS / nanoDSF monodispersity & Tm check for top 3-5 sequences.",
            ),
        ),
        Playbook(
            id="hit_to_lead_small_molecule",
            title="Structure-Based Small-Molecule Hit-to-Lead Campaign",
            domain="Medicinal Chemistry & Drug Discovery",
            summary=(
                "Multi-stage ligand discovery funnel uniting binding-pocket identification, generative chemistry, "
                "RDKit + ADMET-AI PK/toxicity triage, co-crystal redocking calibration, orthogonal docking + "
                "co-folding affinity scoring, and medicinal chemistry Red-Teaming."
            ),
            hint=r"hit.?to.?lead|small.?molecule|ligand design|docking campaign|virtual screen|reinvent|genmol|molmim|admet|inhibitor design|medchem|\bsar\b",
            team_roster=("literature_lead", "modeling_lead", "analysis_lead", "red_team_lead"),
            stages=(
                "Target, Pocket & Prior-Art Grounding (literature_lead): retrieve PDB crystal structures, "
                "ChEMBL/BindingDB active ligands (IC50/Ki), known resistance mutations, and clinical competition; "
                "post pocket residue numbering and cofactor requirements to the Blackboard.",
                "Pocket & Redocking Calibration (modeling_lead): run P2Rank to verify pocket coordinates; "
                "redock the co-crystal ligand (control_pos, require heavy-atom RMSD <= 2.0 A) and 2-3 property-matched "
                "decoy/inactive molecules (control_neg) in GNINA / DiffDock / Boltz-2 (`predict_affinity=true`).",
                "Generative Enumeration / Library Expansion (modeling_lead): generate analogs with REINVENT 4 / "
                "GenMol / MolMIM or RDKit R-group/BRICS enumeration; log batch in `ledger_record`.",
                "Cheap Chem & ADMET-AI Triage (analysis_lead + modeling_lead): standardize SMILES, remove "
                "PAINS/BRENK/reactive alerts (`rdkit_alerts`), filter QED/SA-score/Lipinski/Veber, run `admet-ai` "
                "(hERG, Ames, DILI, BBB, CYP, solubility, clearance) BEFORE expensive docking/co-folding.",
                "Orthogonal Pose & Affinity Consensus (modeling_lead): dock Pareto ADMET survivors with GNINA "
                "(3D ETKDG conformers via `rdkit_conformers`) AND co-fold top candidates with Boltz-2 "
                "(`predict_affinity=true`); compute `pareto_rank` across potency proxy, ADMET safety, and SA score.",
                "Medicinal Chemistry Red-Team (red_team_lead): verify SMILES validity, stereochemistry, "
                "tautomer/protonation state at pH 7.4, synthetic accessibility, IP/novelty Tanimoto distance "
                "against known ChEMBL actives, and selectivity against close paralogs.",
            ),
            mandatory_controls=(
                "Positive control (`control_pos`): co-crystal ligand redocking (pose RMSD <= 2.0 A) + known "
                "potent reference inhibitor scored on the exact same docking/Boltz-2 pipeline.",
                "Negative control (`control_neg`): known inactive analog or property-matched decoy to check "
                "enrichment and guard against molecular-weight score inflation.",
            ),
            pass_gates=(
                "Stage 4 -> 5: valid canonical SMILES, zero PAINS/BRENK severe alerts, SA score <= 4.5, "
                "ADMET-AI hERG/DILI/Ames risk below project threshold.",
                "Stage 5 -> 6: ligand efficiency (score/heavy atom) beats control_neg; key H-bond/salt-bridge "
                "interactions confirmed by `analyze_protein_ligand_interactions` in BOTH GNINA and Boltz-2.",
            ),
            pitfalls=(
                "Docking raw SMILES without proper pH 7.4 protonation/tautomer enumeration or missing catalytic metals/waters.",
                "Molecular-weight bias where huge greasy molecules get better raw docking scores despite terrible ADMET.",
                "Ignoring stereocenters (unspecified chiral centers in SMILES) or impossible strained rings.",
                "Over-interpreting docking scores as wet-lab IC50 without redocking calibration.",
            ),
            wet_lab_handoff=(
                "Primary biochemical enzyme/binding assay (8-10 point dose-response, n>=2) with reference inhibitor control.",
                "Counter-screen for assay interference / aggregation (Triton X-100 sensitivity, orthogonal SPR/ITC).",
                "Tier-1 ADME panel: kinetic solubility, microsomal stability (human/mouse), hERG patch-clamp.",
            ),
        ),
        Playbook(
            id="regulatory_genomics_vus",
            title="Non-Coding & Regulatory Variant Interpretation (AlphaGenome 2 + Evo 2 + CellGemma)",
            domain="Regulatory Genomics & Functional Genetics",
            summary=(
                "End-to-end variant-to-function workflow combining population genetics, AlphaGenome 2 multi-modal "
                "regulatory tracks/gradients/ISM, Evo 2 evolutionary likelihood scoring, CellGemma perturbation "
                "response prediction, and CRISPR validation guide design."
            ),
            hint=r"alphagenome|evo ?2|regulatory|non-?coding|enhancer|splicing|\bvus\b|variant (scoring|interpretation)|chromatin|eqtl|gwas locus|cellgemma",
            team_roster=("literature_lead", "genomics_lead", "analysis_lead", "red_team_lead"),
            stages=(
                "Genetic & Clinical Grounding (literature_lead): verify GRCh38 coordinates, ref/alt alleles, "
                "transcript isoform (`ensembl_lookup`, `variant_annotate`), ClinVar, gnomAD AF, GWAS/eQTL links, "
                "and disease-relevant cell types (`gene_expression`); post exact genomic coordinates & strand to Blackboard.",
                "Benchmark Control Selection (genomics_lead): pick 1-2 known pathogenic regulatory/splice variants "
                "(`control_pos`) and 1-2 common benign ClinVar variants (`control_neg`) in the same locus/gene.",
                "Multi-Modal Regulatory Modeling (genomics_lead): run AlphaGenome 2 v2 Ref vs Alt across "
                "disease-relevant biosamples (RNA-seq, 5-channel splicing, ATAC/DNase, ChIP-histone, methylation, "
                "3D contact maps) + `ism` motif logo + signed E2G `gradients` -> log quantitative logFC/delta scores in ledger.",
                "Evolutionary & Downstream Functional Triangulation (genomics_lead + analysis_lead): score Ref vs "
                "Alt log-likelihood delta in Evo 2; predict downstream transcriptional perturbation of candidate "
                "target gene(s) via `cellgemma_predict`; rank candidate causal mechanisms via `pareto_rank`.",
                "Experimental Validation Design (genomics_lead): run `crispr_safety_check` first, then design "
                "CRISPRi/ABE/PE validation guides + off-target plan to test the predicted enhancer/splice mechanism.",
                "Adversarial Audit (red_team_lead): verify hg38 vs hg19 coordinate consistency, strand orientation, "
                "LD proxies (is a linked SNP actually stronger?), tissue match, and `verify_claims`.",
            ),
            mandatory_controls=(
                "Positive control (`control_pos`): known pathogenic regulatory/splice variant in the same gene/pathway.",
                "Negative control (`control_neg`): common benign ClinVar variant (gnomAD AF > 1%) matched in the locus.",
            ),
            pass_gates=(
                "Exact GRCh38 chromosome, 1-based position, and reference base verified against Ensembl before scoring.",
                "Predicted variant effect clearly separates from benign control_neg in disease-relevant cell types.",
                "Convergent support from >= 2 independent modalities (e.g., AlphaGenome splicing/E2G + Evo 2 + eQTL/GWAS).",
            ),
            pitfalls=(
                "hg19 vs GRCh38 coordinate mismatch or reverse-strand allele flip.",
                "Evaluating the wrong tissue/cell type (e.g. K562 when the phenotype is neuronal or cardiac).",
                "Treating an LD tag SNP as causal without checking fine-mapped credible-set neighbors.",
                "Presenting in-silico AlphaGenome/Evo 2 predictions as clinical ACMG pathogenicity proof.",
            ),
            wet_lab_handoff=(
                "MPRA / luciferase reporter (Ref vs Alt) or minigene splicing assay in the disease-relevant cell line.",
                "CRISPRi enhancer silencing or prime-editing isogenic knock-in followed by RT-qPCR / RNA-seq.",
            ),
        ),
        Playbook(
            id="enzyme_stability_engineering",
            title="Rational Enzyme Thermostability & Activity Engineering",
            domain="Protein & Enzyme Engineering",
            summary=(
                "Structure- and sequence-guided mutagenesis campaign uniting active-site protection, "
                "ThermoMPNN structure-based ddG SSM scans, AMPLIFY zero-shot evolutionary fitness quadrants, "
                "LigandMPNN pocket redesign, and orthogonal folding/ensemble validation."
            ),
            hint=r"enzyme|thermostab|mutagenesis|point mutation|\bddg\b|thermompnn|ssm scan|catalytic|active site|amplify|fitness landscape",
            team_roster=("literature_lead", "modeling_lead", "analysis_lead", "red_team_lead"),
            stages=(
                "Catalytic & Structural Grounding (literature_lead): fetch UniProt + holo PDB (with substrate/cofactor/metal), "
                "map catalytic triad/active-site/allosteric residues that MUST remain conserved (or explicitly targeted).",
                "Zero-Shot Dual-Axis Scan (modeling_lead + analysis_lead): run ThermoMPNN full SSM (structural ddG) "
                "AND AMPLIFY zero-shot LLR (evolutionary fitness) on the WT structure/sequence; log known literature "
                "stabilizing (`control_pos`) and destabilizing (`control_neg`) mutants to calibrate sign conventions.",
                "Pareto Quadrant Selection (analysis_lead): use Python sandbox + `pareto_rank` to pick mutations "
                "improving BOTH stability (ThermoMPNN ddG < -0.5 kcal/mol) AND evolutionary tolerance (AMPLIFY LLR >= 0) "
                "outside the protected catalytic mask (or use LigandMPNN when redesigning the substrate pocket).",
                "Combinatorial Multi-Mutant Validation (modeling_lead): validate top single and combined variants in "
                "Boltz-2 (with substrate/cofactor) + OpenFold3/Chai-1; verify catalytic geometry retention (< 0.5 A "
                "active-site RMSD) and conformational dynamics with BioEmu-2.",
                "Red-Team Audit (red_team_lead): verify wild-type residue numbering against UniProt/PDB, check "
                "epistatic steric clashes between combined mutations, and audit all numeric claims.",
            ),
            mandatory_controls=(
                "Wild-type baseline + at least 1 known stabilizing (`control_pos`) or destabilizing (`control_neg`) "
                "mutant from literature/ProTherm/FireProtDB when available to verify ddG sign convention.",
            ),
            pass_gates=(
                "100% wild-type residue indices verified programmatically against target sequence.",
                "Dual-axis consensus (ThermoMPNN stabilizing AND AMPLIFY non-deleterious) for stability picks.",
                "Catalytic geometry preserved within 0.5-1.0 A in holo co-fold.",
            ),
            pitfalls=(
                "Sign inversion error on ddG (verify explicitly whether negative ddG = stabilizing in the model output!).",
                "Numbering offset between UniProt canonical sequence and truncated PDB chain numbering.",
                "Mutating conserved catalytic or cofactor-coordinating residues because they look 'frustrated' structurally.",
            ),
            wet_lab_handoff=(
                "Site-directed mutagenesis of top 8-12 singles + 3-5 combinations alongside WT control.",
                "nanoDSF / DSF Tm shift + Michaelis-Menten kcat/Km activity assay at target temperature/pH.",
            ),
        ),
        Playbook(
            id="systematic_literature_synthesis",
            title="High-Rigor Systematic Literature Review & Evidence Synthesis",
            domain="Scientific Literature & Meta-Analysis",
            summary=(
                "Reproducible multi-database literature synthesis with logged search protocols, parallel "
                "citation snowballing, full-text verification in the Paper Library, L1..L5 evidence grading, "
                "quantitative meta-analysis, and adversarial contradiction auditing."
            ),
            hint=r"systematic review|meta.?analy|literature review|scoping review|state of the art|evidence synthesis|prisma|citation snowball",
            team_roster=("literature_lead", "analysis_lead", "red_team_lead"),
            stages=(
                "Protocol Registration (literature_lead): log explicit inclusion/exclusion criteria, date range, "
                "databases (OpenAlex, Europe PMC, PubMed, arXiv, bioRxiv/medRxiv), and query strings via "
                "`scholar_protocol` and Hypothesis Tree.",
                "Parallel Broad Search & Snowballing (literature_lead -> researcher leaves): fan out parallel "
                "database searches + citation snowballing (`scholar_snowball`), deduplicate by DOI/PMID.",
                "Full-Text Verification & Library Ingestion (literature_lead): ingest top primary studies via "
                "`library_add` and read Methods/Results passages via `library_read` — never extract numbers from "
                "abstracts alone when full text is accessible; record every extracted claim with `evidence_add`.",
                "Quantitative Synthesis (analysis_lead): extract study sample sizes, effect sizes, CIs, and "
                "heterogeneity into structured CSV/workspace + run `stats_meta_analysis` / Python sandbox forest plots.",
                "Adversarial Contradiction & Bias Audit (red_team_lead): actively search for negative trials, "
                "retracted papers, conflicting replication studies, publication bias, and run `verify_claims` on "
                "every PMID/DOI/[P#:n] citation before compiling the final report + BibTeX artifact.",
            ),
            mandatory_controls=(
                "Explicit negative-result / contradicting-study search query logged in `scholar_protocol`.",
                "Full-text verification ratio reported honestly (how many cited studies were full-text vs abstract-only).",
            ),
            pass_gates=(
                "100% of cited PMIDs/DOIs/[P#:n] pass deterministic `verify_claims` provenance check.",
                "Every claim graded L1 (wet-lab/RCT) vs L2 (curated DB) vs L3/L4 (computational) vs L5 (review/hypothesis).",
            ),
            pitfalls=(
                "Selection bias from citing only confirmatory papers while ignoring failed replications or negative trials.",
                "Quoting secondary review numbers instead of verifying the primary empirical paper.",
                "Mixing incompatible experimental endpoints or units in quantitative pooling.",
            ),
            wet_lab_handoff=(
                "Deliver structured Evidence Table (CSV artifact), BibTeX bibliography (`library_cite`), "
                "PRISMA-style search accounting, and prioritized experimental gap list.",
            ),
        ),
    )
}


def list_playbooks() -> list[dict]:
    return [pb.as_dict(full=False) for pb in PLAYBOOKS.values()]


def match_playbooks(text: str, *, limit: int = 2) -> list[Playbook]:
    """Return playbooks whose domain trigger matches ``text``."""
    low = str(text or "").lower()
    if not low:
        return []
    hits = [pb for pb in PLAYBOOKS.values() if re.search(pb.hint, low)]
    return hits[: max(1, int(limit))]


def get_playbook(name: str) -> Playbook | None:
    key = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in PLAYBOOKS:
        return PLAYBOOKS[key]
    for pb in PLAYBOOKS.values():
        if key and (key in pb.id or key in pb.title.lower()):
            return pb
    return None


def tool_list_playbooks(ctx: ToolContext, args: dict) -> dict:
    items = list_playbooks()
    return {
        "ok": True,
        "playbooks": items,
        "summary": f"{len(items)} scientific campaign playbooks available: " + ", ".join(p["id"] for p in items),
    }


def tool_load_playbook(ctx: ToolContext, args: dict) -> dict:
    name = str(args.get("playbook") or args.get("name") or "").strip()
    if not name:
        return tool_list_playbooks(ctx, args)
    pb = get_playbook(name)
    if pb is None:
        raise ToolError(
            f"Unknown playbook '{name}'. Available: {', '.join(PLAYBOOKS)}.",
            kind="not_found",
        )
    return {
        "ok": True,
        "playbook": pb.as_dict(full=True),
        "markdown": pb.render_markdown(),
        "summary": f"Loaded scientific playbook '{pb.title}' ({len(pb.stages)} stages; leads: {', '.join(pb.team_roster)}).",
    }


PLAYBOOK_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="load_playbook",
        description=(
            "Load a structured multi-stage Scientific Campaign Playbook (funnel stages, recommended Team Leads, "
            "mandatory positive/negative controls, quantitative stage gates, pitfalls, wet-lab handoff). "
            "Pass no name to list available playbooks: protein_binder_design, hit_to_lead_small_molecule, "
            "regulatory_genomics_vus, enzyme_stability_engineering, systematic_literature_synthesis."
        ),
        parameters={
            "type": "object",
            "properties": {
                "playbook": {
                    "type": "string",
                    "description": "Playbook id (e.g. protein_binder_design, hit_to_lead_small_molecule, "
                                   "regulatory_genomics_vus, enzyme_stability_engineering, systematic_literature_synthesis). "
                                   "Omit to list all playbooks.",
                },
            },
        },
        handler=tool_load_playbook,
        category="Journal",
        tags=("pack:journal",),
    ),
]
