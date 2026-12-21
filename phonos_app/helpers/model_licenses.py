"""License facts for every Model Library entry, plus the "accept the terms first" gate.

Phonos is a launcher for other people's models (think "Ollama for biotech"): it ships no weights, it downloads
them from upstream when an operator asks. So every entry records where the model really comes from and under
which terms. Code and weights are licensed separately upstream (AlphaFold 3: Apache-2.0 code, restricted weights;
ProtT5: MIT code, AFL-3.0 weights; Nucleotide Transformer: non-commercial; ...), so each entry carries both.

Fields written onto every catalog entry by :func:`apply`:

``license``            one-line human summary (what the Model Library card shows)
``license_code``       SPDX-style id (or short text) of the code
``license_weights``    same for the weights / parameters; ``"none"`` when there are no weights
``commercial_use``     ``yes`` | ``conditional`` | ``no`` | ``unknown`` (for the model, not for Phonos itself,
                       which is non-commercial anyway)
``links``              dict of upstream URLs (empty string when none exists):
                       ``code`` repository, ``code_license`` license file, ``weights`` weights / model card,
                       ``weights_license`` weights license text or model-card license, ``terms`` terms of use /
                       acceptable-use policy, ``paper`` publication
``citation``           short citation the authors ask for
``notes``              usage restrictions, attribution, gating, dual-use / ethical-use remarks
``terms_url``          the most binding link: ``links.terms`` else ``weights_license`` else ``code_license``
``license_source``     ``links.code``
``requires_acceptance`` an admin must accept the terms before Phonos deploys or sets it up
``license_verify``     True when upstream is ambiguous or could not be confirmed: read the card yourself
``license_copyleft``   True for GPL/AGPL/LGPL-family components in the model's own stack
``terms_via``          ``"huggingface"`` when the Hugging Face gate (hf_access.py) is the acceptance step

Nothing here is legal advice. Where upstream is unclear the conservative reading is used: commercial use
``unknown``, ``license_verify`` set, and (when the weights have no stated terms) ``requires_acceptance``.
Checked against the upstream pages in December 2026.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

# Bump when the wording of a gated model's terms changes: older acceptances then stop counting.
TERMS_VERSION = "2026-12.2"

COMMERCIAL_VALUES = ("yes", "conditional", "no", "unknown")
LINK_KEYS = ("code", "code_license", "weights", "weights_license", "terms", "paper")

_GH = "https://github.com/"
_HF = "https://huggingface.co/"
DUAL_USE = "Dual-use: do not use it for pathogens, toxins or other hazardous agents (DISCLAIMER.md section 3)."
HF_NOTE = "Weights are downloaded from Hugging Face, whose Terms of Service also apply."


def _i(code: str, weights: str, commercial: str, links: Dict[str, str], citation: str, notes: str, *,
       accept: bool = False, verify: bool = False, copyleft: bool = False, via: str = "") -> Dict[str, Any]:
    full = {k: links.get(k, "") for k in LINK_KEYS}
    return {"license_code": code, "license_weights": weights, "commercial_use": commercial, "links": full,
            "citation": citation, "notes": notes, "requires_acceptance": accept, "license_verify": verify,
            "license_copyleft": copyleft, "terms_via": via,
            "terms_url": full["terms"] or full["weights_license"] or full["code_license"],
            "license_source": full["code"]}


INFO: Dict[str, Dict[str, Any]] = {
    "esmfold": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "facebookresearch/esm", "code_license": _GH + "facebookresearch/esm/blob/main/LICENSE",
         "weights": _HF + "facebook/esmfold_v1", "weights_license": _HF + "facebook/esmfold_v1",
         "paper": "https://doi.org/10.1126/science.ade2574"},
        "Lin Z. et al. Evolutionary-scale prediction of atomic-level protein structure with a language model. Science 379, 1123 (2023).",
        "Hugging Face card declares MIT. The upstream repository is archived. Container uses Hugging Face transformers (Apache-2.0). "
        "ESM3 / ESM C are different models with other terms and are not offered. " + HF_NOTE),
    "esm2": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "facebookresearch/esm", "code_license": _GH + "facebookresearch/esm/blob/main/LICENSE",
         "weights": _HF + "facebook/esm2_t33_650M_UR50D", "weights_license": _HF + "facebook/esm2_t33_650M_UR50D",
         "paper": "https://doi.org/10.1126/science.ade2574"},
        "Lin Z. et al. Science 379, 1123 (2023).",
        "Hugging Face card declares MIT. ESM3 / ESM C are different models with other terms. " + HF_NOTE),
    "amplify": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "chandar-lab/AMPLIFY", "code_license": _GH + "chandar-lab/AMPLIFY/blob/main/LICENSE",
         "weights": _HF + "chandar-lab/AMPLIFY_120M", "weights_license": _HF + "chandar-lab/AMPLIFY_120M",
         "paper": "https://doi.org/10.1101/2024.09.23.614603"},
        "Fournier Q. et al. Protein Language Models: Is Scaling Necessary? bioRxiv (2024).",
        "GitHub repository and Hugging Face model cards (AMPLIFY_120M, AMPLIFY_350M) declare MIT license, free for academic and commercial use. "
        + HF_NOTE),
    "proteinmpnn": _i(
        "MIT", "MIT (weights ship inside the MIT repository)", "yes",
        {"code": _GH + "dauparas/ProteinMPNN", "code_license": _GH + "dauparas/ProteinMPNN/blob/main/LICENSE",
         "weights": _GH + "dauparas/ProteinMPNN/tree/main/vanilla_model_weights",
         "weights_license": _GH + "dauparas/ProteinMPNN/blob/main/LICENSE",
         "paper": "https://doi.org/10.1126/science.add2187"},
        "Dauparas J. et al. Robust deep learning-based protein sequence design using ProteinMPNN. Science 378, 49-56 (2022).",
        "Upstream states no separate weights license; the weights live in the MIT-licensed repository. " + DUAL_USE),
    "boltz2": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "jwohlwend/boltz", "code_license": _GH + "jwohlwend/boltz/blob/main/LICENSE",
         "weights": _GH + "jwohlwend/boltz", "weights_license": _GH + "jwohlwend/boltz#license",
         "paper": "https://doi.org/10.1101/2025.06.14.659707"},
        "Passaro S. et al. Boltz-2: Towards Accurate and Efficient Binding Affinity Prediction. bioRxiv (2025); Wohlwend J. et al. Boltz-1 (2024).",
        "Upstream: 'all the code and weights are provided under MIT license', academic and commercial use. The optional MSA-server "
        "setting sends sequences to api.colabfold.com (see the ColabFold server terms in this table)."),
    "bioemu2": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "microsoft/bioemu2", "code_license": _GH + "microsoft/bioemu2/blob/main/LICENSE",
         "weights": _HF + "microsoft/bioemu2", "weights_license": _HF + "microsoft/bioemu2",
         "paper": "https://arxiv.org/abs/2611.27924"},
        "Gastegger M., Foster A.E., Noé F. et al. BioEmu2: Scalable Emulation of Biomolecular Dynamics. arXiv:2611.27924 (2026).",
        "Code (Microsoft Research) and preview weights on Hugging Face (microsoft/bioemu2, ungated) are MIT licensed, "
        "free for academic and commercial use. Runs single-sequence locally by default; the optional public MSA-server "
        "setting sends sequences to api.colabfold.com (see the ColabFold server terms in this table). " + DUAL_USE + " " + HF_NOTE),
    "diffdock": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "gcorso/DiffDock", "code_license": _GH + "gcorso/DiffDock/blob/main/LICENSE",
         "weights": _GH + "gcorso/DiffDock#readme", "weights_license": _GH + "gcorso/DiffDock#license",
         "paper": "https://arxiv.org/abs/2402.18396"},
        "Corso G. et al. Deep Confident Steps to New Pockets: Strategies for Docking Generalization. ICLR 2024 (DiffDock-L); "
        "Corso G. et al. DiffDock. ICLR 2023.",
        "Upstream README: 'The code and model weights are released under MIT license.' Training data sets (PDBBind, BindingMOAD, DockGen, "
        "PoseBusters) have their own terms; they matter only if you retrain. The container also uses ESM-2 (MIT). "
        "The confidence score is not a binding affinity."),
    "evo2": _i(
        "Apache-2.0", "Apache-2.0", "yes",
        {"code": _GH + "ArcInstitute/evo2", "code_license": _GH + "ArcInstitute/evo2/blob/main/LICENSE",
         "weights": _HF + "arcinstitute/evo2_7b", "weights_license": _HF + "arcinstitute/evo2_7b",
         "paper": "https://doi.org/10.1101/2025.02.18.638918"},
        "Brixi G. et al. Genome modeling and design across all domains of life with Evo 2. bioRxiv (2025).",
        "Hugging Face model cards (evo2_1b_base, evo2_7b, evo2_40b) declare Apache-2.0. Arc excluded eukaryotic viral genomes from training as a safety measure. "
        + DUAL_USE + " " + HF_NOTE),
    "rfdiffusion": _i(
        "BSD-3-Clause", "BSD-3-Clause (per upstream; checkpoints have no separate license text)", "yes",
        {"code": _GH + "RosettaCommons/RFdiffusion", "code_license": _GH + "RosettaCommons/RFdiffusion/blob/main/LICENSE",
         "weights": _GH + "RosettaCommons/RFdiffusion#get-started",
         "weights_license": _GH + "RosettaCommons/RFdiffusion/blob/main/LICENSE",
         "paper": "https://doi.org/10.1038/s41586-023-06415-8"},
        "Watson J.L. et al. De novo design of protein structure and function with RFdiffusion. Nature 620, 1089-1100 (2023).",
        "README: free for non-profit and for-profit use; the BSD license forbids using the University of Washington's name to endorse "
        "derived products. The bundled NVIDIA SE(3)-Transformer and RoseTTAFold-derived parameters are not itemised upstream, hence verify. "
        + DUAL_USE, verify=True),
    "openfold3": _i(
        "Apache-2.0", "Apache-2.0 (Hugging Face repo gated)", "yes",
        {"code": _GH + "aqlaboratory/openfold-3", "code_license": _GH + "aqlaboratory/openfold-3/blob/main/LICENSE",
         "weights": _HF + "OpenFold/OpenFold3", "weights_license": _HF + "OpenFold/OpenFold3",
         "terms": _HF + "OpenFold/OpenFold3", "paper": "https://doi.org/10.1038/s41586-024-07487-w"},
        "Cite OpenFold and AlphaFold 3: Abramson J. et al. Nature 630, 493-500 (2024); Ahdritz G. et al. OpenFold. Nature Methods 21 (2024).",
        "Model card: 'released under Apache 2.0', free for academic and commercial use; access needs a Hugging Face login and accepting the "
        "repo conditions (Phonos checks this). Upstream asks that work citing OpenFold also cites AlphaFold 3.", via="huggingface"),
    "alphafold3": _i(
        "Apache-2.0", "AlphaFold 3 Model Parameters Terms of Use (non-commercial, request required)", "no",
        {"code": _GH + "google-deepmind/alphafold3", "code_license": _GH + "google-deepmind/alphafold3/blob/main/LICENSE",
         "weights": _GH + "google-deepmind/alphafold3#obtaining-model-parameters",
         "weights_license": _GH + "google-deepmind/alphafold3/blob/main/WEIGHTS_TERMS_OF_USE.md",
         "terms": _GH + "google-deepmind/alphafold3/blob/main/OUTPUT_TERMS_OF_USE.md",
         "paper": "https://doi.org/10.1038/s41586-024-07487-w"},
        "Abramson J. et al. Accurate structure prediction of biomolecular interactions with AlphaFold 3. Nature 630, 493-500 (2024).",
        "Weights: non-commercial organizations only, requested individually from Google DeepMind (https://forms.gle/svvpY4u2jsHEwWYS6), never redistributed. "
        "Output Terms: non-commercial, may not be shared with commercial organizations except via publications / open source / journalism, may not "
        "train or distil similar structure-prediction models, must be attributed with the Nature paper and a notice, not for clinical use. "
        "Weights are never baked into the container image: after accepting terms, deploy via Model Library (authorized GCS / custom URL / private HF repo) "
        "or mount your local folder read-only in Containers. Web server: https://alphafoldserver.com.", accept=True),
    "alphafold2": _i(
        "MIT AND Apache-2.0", "CC-BY-4.0 (AlphaFold2 parameters)", "yes",
        {"code": _GH + "sokrypton/ColabFold", "code_license": _GH + "sokrypton/ColabFold/blob/main/LICENSE",
         "weights": _GH + "google-deepmind/alphafold#model-parameters",
         "weights_license": "https://creativecommons.org/licenses/by/4.0/legalcode",
         "terms": _GH + "google-deepmind/alphafold#model-parameters-license",
         "paper": "https://doi.org/10.1038/s41586-021-03819-2"},
        "Jumper J. et al. Nature 596, 583-589 (2021); Mirdita M. et al. ColabFold. Nature Methods 19, 679-682 (2022); Evans R. et al. AlphaFold-Multimer, bioRxiv (2021).",
        "Run through ColabFold (MIT); DeepMind's code is Apache-2.0 and the parameters CC-BY-4.0 (credit DeepMind). The public MSA server has "
        "usage limits (see ColabFold server terms in THIRD_PARTY_LICENSES.md)."),
    "chai1": _i(
        "Apache-2.0", "Apache-2.0", "yes",
        {"code": _GH + "chaidiscovery/chai-lab", "code_license": _GH + "chaidiscovery/chai-lab/blob/main/LICENSE",
         "weights": _GH + "chaidiscovery/chai-lab#running-chai-1", "weights_license": _GH + "chaidiscovery/chai-lab#license",
         "paper": "https://doi.org/10.1101/2024.10.10.615955"},
        "Chai Discovery. Chai-1: Decoding the molecular interactions of life. bioRxiv (2024).",
        "Upstream: 'Chai-1 is released under an Apache 2.0 License (both code and model weights)', academic and commercial use."),
    "protenix": _i(
        "Apache-2.0", "Apache-2.0 for protenix v0.5 / v1; protenix-v2 weights are proprietary", "conditional",
        {"code": _GH + "bytedance/Protenix", "code_license": _GH + "bytedance/Protenix/blob/main/LICENSE",
         "weights": _GH + "bytedance/Protenix#readme", "weights_license": _GH + "bytedance/Protenix#license",
         "paper": "https://doi.org/10.1101/2025.01.08.631967"},
        "ByteDance AML AI4Science. Protenix, bioRxiv (2025), plus the v1 / v2 reports listed in the README.",
        "README: code and parameters Apache-2.0, free for academic and commercial use, EXCEPT protenix-v2 whose weights are proprietary, not "
        "open source and may not be reproduced, distributed or transferred without the rights holder's written consent. Use v1 or v0.5 unless you "
        "have that consent. Catalog entry only; Phonos ships no container."),
    "omegafold": _i(
        "Apache-2.0", "not stated by upstream (downloaded from helixon.s3.amazonaws.com)", "unknown",
        {"code": _GH + "HeliXonProtein/OmegaFold", "code_license": _GH + "HeliXonProtein/OmegaFold/blob/main/LICENSE",
         "weights": _GH + "HeliXonProtein/OmegaFold#readme",
         "weights_license": _GH + "HeliXonProtein/OmegaFold/blob/main/LICENSE",  # closest upstream statement: repo license, silent on the checkpoint
         "paper": "https://doi.org/10.1101/2022.07.21.500999"},
        "Wu R. et al. High-resolution de novo structure prediction from primary sequence. bioRxiv (2022).",
        "The repository is Apache-2.0 (no non-commercial wording) but neither the README nor any other page states terms for the checkpoint. "
        "Treated as unclear: accept only if you have confirmed the checkpoint terms with the authors.", accept=True, verify=True),
    "vina": _i(
        "Apache-2.0", "none", "yes",
        {"code": _GH + "ccsb-scripps/AutoDock-Vina", "code_license": _GH + "ccsb-scripps/AutoDock-Vina/blob/develop/LICENSE",
         "paper": "https://doi.org/10.1021/acs.jcim.1c00203"},
        "Eberhardt J. et al. AutoDock Vina 1.2.0. J. Chem. Inf. Model. 61, 3891 (2021); Trott O., Olson A.J. J. Comput. Chem. 31, 455 (2010).",
        "Scoring function only, no weights. Catalog entry only."),
    "gnina": _i(
        "Apache-2.0 OR GPL-2.0-only", "not stated by upstream (gnina/models repository is Apache-2.0)", "unknown",
        # Upstream ships two licence files: LICENSE.APACHE and LICENSE.GNU (the GPL-2.0 half, linked in the notes).
        {"code": _GH + "gnina/gnina", "code_license": _GH + "gnina/gnina/blob/master/LICENSE.APACHE",
         "weights": _GH + "gnina/models", "weights_license": _GH + "gnina/models/blob/master/LICENSE",
         "paper": "https://doi.org/10.1186/s13321-021-00522-2"},
        "McNutt A.T. et al. GNINA 1.0. J. Cheminformatics 13, 43 (2021); newer: GNINA 1.3, J. Cheminformatics (2025).",
        "Dual-licensed (LICENSE.APACHE and LICENSE.GNU, " + _GH + "gnina/gnina/blob/master/LICENSE.GNU): GPL is needed because of OpenBabel, which the official gnina/gnina image bundles, so treat the image as GPL-2.0. "
        "Phonos only talks to it over HTTP. The CNN weights have no stated license of their own and were trained on CrossDocked2020 / PDBbind "
        "(their terms are not stated either).", accept=True, verify=True, copyleft=True),
    "unimol-docking": _i(
        "MIT", "not stated by upstream", "unknown",
        {"code": _GH + "deepmodeling/Uni-Mol", "code_license": _GH + "deepmodeling/Uni-Mol/blob/main/LICENSE",
         "weights": _GH + "deepmodeling/Uni-Mol/tree/main/unimol_docking_v2",
         "weights_license": _GH + "deepmodeling/Uni-Mol/blob/main/LICENSE",  # repo license, silent on the checkpoints
         "paper": "https://arxiv.org/abs/2405.11769"},
        "Alcaide E. et al. Uni-Mol Docking V2. arXiv:2405.11769 (2024); Zhou G. et al. Uni-Mol. ICLR 2023.",
        "Code is MIT; upstream gives no separate terms for the released checkpoints. Catalog entry only.", accept=True, verify=True),
    "p2rank": _i(
        "MIT", "MIT (bundled models; not itemised)", "yes",
        {"code": _GH + "rdk/p2rank", "code_license": _GH + "rdk/p2rank/blob/develop/LICENSE.txt",
         "weights": _GH + "rdk/p2rank/tree/develop/distro/models", "weights_license": _GH + "rdk/p2rank/blob/develop/LICENSE.txt",
         "paper": "https://doi.org/10.1186/s13321-018-0285-8"},
        "Krivak R., Hoksza D. P2Rank. J. Cheminformatics 10, 39 (2018).",
        "Bundles FastRandomForest, KDTree, BioJava and CDK libraries under their own licenses (see the P2Rank README)."),
    "foldseek": _i(
        "GPL-3.0-only", "none", "yes",
        {"code": _GH + "steineggerlab/foldseek", "code_license": _GH + "steineggerlab/foldseek/blob/master/LICENSE.md",
         "paper": "https://doi.org/10.1038/s41587-023-01773-0"},
        "van Kempen M. et al. Fast and accurate protein structure search with Foldseek. Nat. Biotechnol. 42, 243-246 (2024).",
        "Copyleft. Phonos runs the unmodified binary in its own container and talks to it over HTTP; no GPL code is linked into Phonos. "
        "Search databases keep their own terms (PDB: CC0; AlphaFold DB: CC-BY-4.0; ESM Atlas: CC-BY-4.0).", copyleft=True),
    "prott5": _i(
        "MIT", "AFL-3.0", "yes",
        {"code": _GH + "agemagician/ProtTrans", "code_license": _GH + "agemagician/ProtTrans/blob/master/LICENSE",
         "weights": _HF + "Rostlab/prot_t5_xl_uniref50", "weights_license": _GH + "agemagician/ProtTrans#license",
         "terms": "https://opensource.org/license/afl-3-0-php/",
         "paper": "https://doi.org/10.1109/TPAMI.2021.3095381"},
        "Elnaggar A. et al. ProtTrans. IEEE TPAMI 44, 7112-7127 (2022).",
        "Code: MIT. The ProtTrans README releases the pretrained models under the Academic Free License v3.0 (permissive; keep copyright and "
        "license notices, patent-termination clause). The Hugging Face model cards themselves declare no license. " + HF_NOTE),
    "chemberta": _i(
        "MIT", "not declared (Hugging Face page has no card or license)", "unknown",
        {"code": _GH + "seyonechithrananda/bert-loves-chemistry",
         "code_license": _GH + "seyonechithrananda/bert-loves-chemistry/blob/master/LICENSE",
         "weights": _HF + "DeepChem/ChemBERTa-77M-MTR",
         "weights_license": _HF + "DeepChem/ChemBERTa-77M-MTR",  # page declares no license
         "paper": "https://arxiv.org/abs/2209.01712"},
        "Ahmad W. et al. ChemBERTa-2: Towards Chemical Foundation Models. arXiv:2209.01712 (2022).",
        "Code (ChemBERTa repository and DeepChem) is MIT; the DeepChem checkpoint page declares no license, so the weights are treated as unclear. "
        + HF_NOTE, accept=True, verify=True),
    "admet-ai": _i(
        "MIT", "MIT (Chemprop v2 ensembles and DrugBank reference bundled in package)", "yes",
        {"code": _GH + "swansonk14/admet_ai",
         "code_license": _GH + "swansonk14/admet_ai/blob/main/LICENSE.txt",
         "weights": _GH + "swansonk14/admet_ai/tree/main/admet_ai/resources/models",
         "weights_license": _GH + "swansonk14/admet_ai/blob/main/LICENSE.txt",
         "paper": "https://doi.org/10.1093/bioinformatics/btae416"},
        "Swanson K. et al. ADMET-AI: A machine learning ADMET platform for evaluation of large-scale chemical libraries. Bioinformatics 40, btae416 (2024).",
        "Code and bundled Chemprop v2 ADMET ensembles (trained on Therapeutics Data Commons datasets) are MIT licensed (Copyright Kyle Swanson). "
        "Predictions are probabilistic estimates for research triage, not clinical or regulatory safety determinations."),
    "reinvent4": _i(
        "Apache-2.0", "Apache-2.0 (Zenodo record 15641296 public priors)", "yes",
        {"code": _GH + "MolecularAI/REINVENT4",
         "code_license": _GH + "MolecularAI/REINVENT4/blob/main/LICENSE",
         "weights": "https://doi.org/10.5281/zenodo.15641296",
         "weights_license": "https://zenodo.org/records/15641296",
         "paper": "https://doi.org/10.1186/s13321-024-00812-5"},
        "Loeffler H.H. et al. Reinvent 4: Modern AI-driven generative molecule design. J. Cheminformatics 16, 20 (2024).",
        "Both REINVENT 4 code (AstraZeneca) and the public Zenodo prior checkpoints (DOI 10.5281/zenodo.15641296) are Apache-2.0 licensed, "
        "free for academic and commercial use. " + DUAL_USE),
    "dnabert2": _i(
        "Apache-2.0", "not declared on the Hugging Face page", "unknown",
        {"code": _GH + "MAGICS-LAB/DNABERT_2", "code_license": _GH + "MAGICS-LAB/DNABERT_2/blob/main/LICENSE",
         "weights": _HF + "zhihan1996/DNABERT-2-117M",
         "weights_license": _HF + "zhihan1996/DNABERT-2-117M",  # page declares no license
         "paper": "https://arxiv.org/abs/2306.15006"},
        "Zhou Z. et al. DNABERT-2: Efficient Foundation Model and Benchmark For Multi-Species Genome. ICLR 2024.",
        "Code is Apache-2.0 (LICENSE confirmed); the Hugging Face page shows no license field for the weights, so they are treated as unclear. "
        + HF_NOTE, accept=True, verify=True),
    "nucleotide-transformer": _i(
        "CC-BY-NC-SA-4.0", "CC-BY-NC-SA-4.0", "no",
        {"code": _GH + "instadeepai/nucleotide-transformer",
         "code_license": _GH + "instadeepai/nucleotide-transformer/blob/main/LICENSE.md",
         "weights": _HF + "InstaDeepAI/nucleotide-transformer-v2-100m-multi-species",
         "weights_license": _HF + "InstaDeepAI/nucleotide-transformer-v2-100m-multi-species",
         "terms": _GH + "instadeepai/nucleotide-transformer/blob/main/MODEL-LICENSE.md",
         "paper": "https://doi.org/10.1038/s41592-024-02523-z"},
        "Dalla-Torre H. et al. Nucleotide Transformer. Nature Methods 22, 287-297 (2025).",
        "Non-commercial and share-alike: derivative work (fine-tuned weights) must carry the same license, with attribution. "
        "The repository also carries the InstaDeep Open Model Licence v1.0 (April 2025, MODEL-LICENSE.md) for its newer models: "
        "non-commercial only, and it states that providing outputs as a service is NOT a non-commercial purpose — so do not "
        "offer this model's outputs to third parties from a shared Phonos server without a separate licence from InstaDeep "
        "(legal@instadeep.com). " + HF_NOTE,
        accept=True),
    "segmentnt": _i(
        "CC-BY-NC-SA-4.0", "CC-BY-NC-SA-4.0", "no",
        {"code": _GH + "instadeepai/nucleotide-transformer",
         "code_license": _GH + "instadeepai/nucleotide-transformer/blob/main/LICENSE.md",
         "weights": _HF + "InstaDeepAI/segment_nt",
         "weights_license": _HF + "InstaDeepAI/segment_nt",
         "terms": _GH + "instadeepai/nucleotide-transformer/blob/main/MODEL-LICENSE.md",
         "paper": _HF + "InstaDeepAI/segment_nt"},  # the model card carries the current reference; no DOI was confirmed
        "de Almeida B.P. et al. (InstaDeep), SegmentNT; use the reference given on the model card.",
        "Same terms as the Nucleotide Transformer it is built on: non-commercial and share-alike, attribution required. "
        "InstaDeep's Open Model Licence states that providing outputs as a service is NOT a non-commercial purpose, so do "
        "not offer this model's outputs to third parties from a shared Phonos server without a licence from InstaDeep "
        "(legal@instadeep.com). The Hugging Face page of this checkpoint was not re-read when this entry was written: "
        "confirm the licence there. " + HF_NOTE,
        accept=True, verify=True),
    "genmol": _i(
        "Apache-2.0", "NVIDIA Open Model License", "conditional",
        {"code": _GH + "NVIDIA-Digital-Bio/genmol", "code_license": _GH + "NVIDIA-Digital-Bio/genmol/blob/main/LICENSE",
         "weights": "https://build.nvidia.com/nvidia/genmol-generate/modelcard",
         "weights_license": "https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/",
         "terms": "https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/",
         "paper": "https://arxiv.org/abs/2501.06158"},
        "Lee S. et al. GenMol: A Drug Discovery Generalist with Discrete Diffusion. ICML 2025 (citation requested).",
        "Weights are not open source: NVIDIA's license allows commercial use under its conditions (read them: attribution, guardrail and "
        "termination clauses). Phonos does not deploy this model; it is used through NVIDIA's API.", accept=True),
    "molmim": _i(
        "proprietary", "NVIDIA AI Foundation Models Community License (research and development only)", "no",
        {"code": "https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim",  # proprietary: the NGC page is the origin
         "code_license": "https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim",
         "weights": "https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim",
         "weights_license": "https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim",
         "terms": "https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim", "paper": "https://arxiv.org/abs/2208.09016"},
        "Reidenbach D. et al. Improving Small Molecule Generation using Mutual Information Machine. arXiv:2208.09016.",
        "NGC page: 'for research and development only', downloads require an NVIDIA sign-in and its Terms of Service. Not downloadable by Phonos; "
        "reached through NVIDIA's API.", accept=True),
    "ligandmpnn": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "dauparas/LigandMPNN", "code_license": _GH + "dauparas/LigandMPNN/blob/main/LICENSE",
         "weights": _GH + "dauparas/LigandMPNN#readme", "weights_license": _GH + "dauparas/LigandMPNN#readme",
         "paper": "https://doi.org/10.1038/s41592-025-02626-1"},
        "Dauparas J. et al. Atomic context-conditioned protein sequence design using LigandMPNN. Nature Methods 22, 717-723 (2025); "
        "Dauparas J. et al. ProteinMPNN. Science 378, 49-56 (2022).",
        "README: 'The code and model parameters are available under the MIT license.' The checkpoints are downloaded from "
        "files.ipd.uw.edu on first start. " + DUAL_USE),
    "thermompnn": _i(
        "MIT", "MIT (weights ship inside the MIT repository)", "yes",
        {"code": _GH + "Kuhlman-Lab/ThermoMPNN", "code_license": _GH + "Kuhlman-Lab/ThermoMPNN/blob/main/LICENSE",
         "weights": _GH + "Kuhlman-Lab/ThermoMPNN/tree/main/models",
         "weights_license": _GH + "Kuhlman-Lab/ThermoMPNN/blob/main/LICENSE",
         "paper": "https://doi.org/10.1073/pnas.2314853121"},
        "Dieckhaus H., Brocidiacono M., Randolph N.Z., Kuhlman B. Transfer learning to leverage larger datasets for "
        "improved prediction of protein stability changes. PNAS 121(6), e2314853121 (2024).",
        "Code and bundled ThermoMPNN / ProteinMPNN weights ship in the MIT-licensed repository (Copyright Kuhlman-Lab). "
        "Negative ddG (kcal/mol) indicates predicted stabilization. " + DUAL_USE),
    "prostt5": _i(
        "MIT", "MIT", "yes",
        {"code": _GH + "mheinzinger/ProstT5", "code_license": _GH + "mheinzinger/ProstT5/blob/main/LICENSE",
         "weights": _HF + "Rostlab/ProstT5", "weights_license": _HF + "Rostlab/ProstT5",
         "paper": "https://doi.org/10.1093/nargab/lqae150"},
        "Heinzinger M. et al. Bilingual language model for protein sequence and structure. NAR Genomics and Bioinformatics 6, lqae150 (2024).",
        "Code (GitHub LICENSE) and weights (Hugging Face card) are both MIT. The 3Di alphabet it predicts is Foldseek's (GPL-3.0 code, "
        "van Kempen et al. 2024), which Phonos only talks to over HTTP. " + DUAL_USE + " " + HF_NOTE),
    "protgpt2": _i(
        "MIT", "Apache-2.0 per the Hugging Face card; the repository's LICENSE file says MIT", "yes",
        {"code": _HF + "nferruz/ProtGPT2", "code_license": _HF + "nferruz/ProtGPT2/blob/main/LICENSE",
         "weights": _HF + "nferruz/ProtGPT2", "weights_license": _HF + "nferruz/ProtGPT2/blob/main/LICENSE",
         "paper": "https://doi.org/10.1038/s41467-022-32007-7"},
        "Ferruz N., Schmidt S., Hocker B. ProtGPT2 is a deep unsupervised language model for protein design. Nature Communications 13, 4348 (2022).",
        "Upstream contradicts itself: the model card metadata declares apache-2.0 while the LICENSE file in the same repository is the MIT "
        "license (Copyright 2022 Noelia Ferruz / ProtGPT2). Both are permissive and allow commercial use, but confirm which one applies "
        "before you redistribute. Unconditional generator: it proposes sequences, it does not predict that they fold or work. "
        + DUAL_USE + " " + HF_NOTE, verify=True),
    "cellgemma": _i(
        "Apache-2.0", "Apache-2.0", "yes",
        {"code": _HF + "spaces/google/cellgemma", "code_license": _HF + "spaces/google/cellgemma/blob/main/README.md",
         "weights": _HF + "google/cellgemma-e4b", "weights_license": "https://ai.google.dev/gemma/apache_2",
         "terms": "https://ai.google.dev/gemma/apache_2", "paper": _HF + "google/cellgemma-e4b"},
        "Google DeepMind. CellGemma (google/cellgemma-e4b), a Gemma 4 E4B model for single-cell perturbation response "
        "prediction. Hugging Face model card (2026).",
        "Model card and Space declare Apache-2.0 (license link: ai.google.dev/gemma/apache_2); not gated. Built on "
        "google/gemma-4-E4B-it. Two stages: the language model ranks differentially expressed genes, a small per-dataset "
        "decoder from the same repository maps them to expression and log-fold changes. Predictions are for research "
        "hypotheses, not a substitute for experiments. " + HF_NOTE),
    "alphagenome": _i(
        "Apache-2.0", "AlphaGenome Model Terms of Use (non-commercial, HF gated)", "no",
        {"code": _GH + "google-deepmind/alphagenome_research",
         "code_license": _GH + "google-deepmind/alphagenome_research/blob/main/LICENSE",
         "weights": _HF + "google/alphagenome-all-folds",
         "weights_license": "https://deepmind.google.com/science/alphagenome/model-terms",
         "terms": "https://deepmind.google.com/science/alphagenome/model-terms",
         "paper": "https://doi.org/10.1038/s41586-025-10014-0"},
        "Avsec Z. et al. Advancing regulatory variant effect prediction with AlphaGenome. Nature (2026), https://doi.org/10.1038/s41586-025-10014-0.",
        "Code (alphagenome_research & alphagenome Python client: https://github.com/google-deepmind/alphagenome) is Apache-2.0. "
        "Model weights and hosted API (https://deepmind.google.com/science/alphagenome, docs: https://www.alphagenomedocs.com/) are governed by "
        "Google DeepMind's AlphaGenome Model Terms of Use: non-commercial research use only, not for clinical use or patient care, and outputs may not "
        "be used to train competing models. Self-hosted container downloads gated weights from Hugging Face (google/alphagenome-all-folds). "
        + HF_NOTE, accept=True, via="huggingface"),
}

# Services a model option can send data to; surfaced next to the option and on the Licenses page.
EXTERNAL_SERVICES: Dict[str, Dict[str, str]] = {
    "colabfold-msa": {
        "name": "ColabFold public MSA server (api.colabfold.com)",
        "url": "https://github.com/sokrypton/ColabFold#faq",
        "terms": "Free, rate-limited service for light use: queries must be serial from a single IP, do not query from several computers, "
                 "do not run large-scale predictions on it (use a local MMseqs2 database). It has no formal terms page and no numeric limit. "
                 "Your sequences are sent to a third party, which your data rules may not allow. Cite Mirdita et al. 2022.",
    },
    "alphagenome-api": {
        "name": "Google DeepMind AlphaGenome API (gdmscience.googleapis.com)",
        "url": "https://deepmind.google.com/science/alphagenome",
        "terms": "Hosted non-commercial research API requiring your own ALPHAGENOME_API_KEY (configured in Server Settings -> API Keys). "
                 "Inputs leave this server unless AlphaGenome is routed to a self-hosted Model Library container. "
                 "Governed by Google DeepMind's AlphaGenome Model Terms of Use (https://deepmind.google.com/science/alphagenome/model-terms).",
    },
}

_SPDX_OK = re.compile(r"^[A-Za-z0-9.+\-]+( (OR|AND|WITH) [A-Za-z0-9.+\-]+)*$")


def _summary(info: Dict[str, Any]) -> str:
    code, weights = info["license_code"], info["license_weights"]
    if weights == "none":
        text = f"{code} (no weights)"
    elif weights.split(" ")[0] == code and "(" not in weights:
        text = f"{code} (code and weights)"
    else:
        text = f"{code} code; {weights} weights"
    if info["commercial_use"] == "no":
        text += " — non-commercial"
    elif info["commercial_use"] == "unknown":
        text += " — commercial use unclear"
    if info["license_verify"]:
        text += " — verify upstream"
    return text


def apply(catalog: List[Dict[str, Any]]) -> None:
    """Write the license fields onto every catalog entry (called from model_catalog_more.extend)."""
    for m in catalog:
        info = INFO.get(m["id"])
        if info is None:  # a new catalog entry without license facts: be conservative
            info = _i("unknown", "unknown", "unknown", {}, "", "No license information recorded for this model.", accept=True, verify=True)
        m.update(info)
        m["license"] = _summary(info)
        m["license_terms_version"] = TERMS_VERSION
        if info["commercial_use"] == "no":
            m["open"] = False  # non-commercial weights are not "open source"


# --------------------------------------------------------------------------- acceptance records
class LicenseNotAccepted(ValueError):
    """Raised by :func:`require_acceptance`; ``payload`` is JSON-ready for the API response."""

    def __init__(self, message: str, payload: Dict[str, Any]):
        super().__init__(message)
        self.payload = payload


def ensure_table(db) -> None:
    try:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS phonos_model_license_acceptances (
                model_id TEXT PRIMARY KEY,
                terms_version TEXT NOT NULL DEFAULT '',
                license_text TEXT NOT NULL DEFAULT '',
                accepted_by INTEGER,
                accepted_by_name TEXT NOT NULL DEFAULT '',
                accepted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        db.commit()
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def acceptances(db) -> Dict[str, Dict[str, Any]]:
    """``{model_id: {version, by, at, current}}`` of recorded acceptances."""
    ensure_table(db)
    out: Dict[str, Dict[str, Any]] = {}
    try:
        for r in db.execute("SELECT model_id, terms_version, accepted_by, accepted_by_name, accepted_at "
                            "FROM phonos_model_license_acceptances").fetchall():
            d = dict(r) if hasattr(r, "keys") else dict(zip(("model_id", "terms_version", "accepted_by", "accepted_by_name", "accepted_at"), r))
            out[d["model_id"]] = {"version": d["terms_version"], "by": d["accepted_by_name"] or d["accepted_by"],
                                  "at": str(d["accepted_at"] or ""), "current": d["terms_version"] == TERMS_VERSION}
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return out


def _public(model: Dict[str, Any]) -> Dict[str, Any]:
    return {k: model.get(k) for k in ("id", "name", "license", "license_code", "license_weights", "commercial_use",
                                      "terms_url", "links", "citation", "notes", "license_verify", "license_copyleft")} | {
        "terms_version": TERMS_VERSION}


def require_acceptance(db, model: Dict[str, Any], accept: bool, user_id: Optional[int] = None,
                       username: str = "") -> Optional[Dict[str, Any]]:
    """Gate for deploying / setting up ``model``.

    Permissive models (and models whose terms are accepted on Hugging Face) pass untouched. Otherwise the admin
    must send ``accept_license: true`` at least once per terms version; who accepted and when is stored and
    written to the audit log. Returns the acceptance record when one was just written, else None.
    """
    if not model.get("requires_acceptance"):
        return None
    prior = acceptances(db).get(model["id"])
    if not accept:
        if prior and prior["current"]:
            return None
        raise LicenseNotAccepted(
            f"{model['name']} is released under terms you must accept first ({model['license']}). "
            f"Read {model.get('terms_url') or 'the upstream license'} and confirm.",
            dict(_public(model), license_required=True))
    ensure_table(db)
    try:
        db.execute(
            "INSERT INTO phonos_model_license_acceptances (model_id, terms_version, license_text, accepted_by, accepted_by_name, accepted_at) "
            "VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP) "
            "ON CONFLICT (model_id) DO UPDATE SET terms_version = excluded.terms_version, license_text = excluded.license_text, "
            "accepted_by = excluded.accepted_by, accepted_by_name = excluded.accepted_by_name, accepted_at = CURRENT_TIMESTAMP",
            (model["id"], TERMS_VERSION, model["license"], user_id, username or ""))
        db.commit()
    except Exception as exc:  # noqa: BLE001 - never deploy on an acceptance that was not recorded
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise ValueError("Could not record the license acceptance; nothing was deployed.") from exc
    try:
        from .audit_log import AuditEventType, log_audit_event

        log_audit_event(AuditEventType.MODEL_LICENSE_ACCEPTED, "accept model license", resource_type="model",
                        resource_id=model["id"], user_id=user_id, username=username or None,
                        details={"license": model["license"], "terms_url": model.get("terms_url"),
                                 "terms_version": TERMS_VERSION, "commercial_use": model.get("commercial_use")})
    except Exception:  # noqa: BLE001 - the DB row above is the primary record
        pass
    return {"version": TERMS_VERSION, "by": username or user_id}
