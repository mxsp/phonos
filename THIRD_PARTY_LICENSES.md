# Third-Party Licenses & Model Attributions

Phonos is copyright (c) 2026 FyreFlySystems GbR (https://fyreflysystems.de) and is distributed under the **Phonos Non-Commercial Source License v1.0** ([LICENSE](./LICENSE)). It builds on open-source libraries, vendored front-end assets and external bio-AI models, each under its own terms. This file lists them. Section 3 of the core license requires the full license and copyright notice, identification of changes, this file and [DISCLAIMER.md](./DISCLAIMER.md). Keep [NOTICE](./NOTICE) and the applicable upstream texts with redistributed assets.

Last reviewed: December 2026. This is an engineering inventory, not legal advice. Entries marked **verify** could not be confirmed against a primary upstream source or upstream is ambiguous: read the upstream license before relying on them. The authoritative per-model data lives in `phonos_app/helpers/model_licenses.py` (also shown on the in-app Licenses page); a test keeps this file and the catalog in sync.

Check Python package distributions for license texts and retain the notices when bundling. A Python package inventory alone omits native libraries, embedded assets, model files and separate containers.

---

## 1. Python runtime dependencies (`requirements.txt`, `pyproject.toml`)

| Package | License | Notes |
|---|---|---|
| Flask, Werkzeug (with Jinja2, Click, ItsDangerous, MarkupSafe) | BSD-3-Clause | |
| Flask-SocketIO, python-socketio, python-engineio | MIT | |
| Flask-Compress | MIT | |
| Flask-Mail | BSD-3-Clause | |
| gunicorn | MIT | Linux/macOS |
| waitress | ZPL-2.1 | Windows |
| eventlet (with greenlet, dnspython) | MIT (greenlet MIT, dnspython ISC) | |
| psycopg2-binary | **LGPL-3.0-or-later** with OpenSSL exception | Copyleft, see section 6 |
| psycogreen | BSD-3-Clause | |
| redis (redis-py) | MIT | |
| bcrypt | Apache-2.0 | |
| cryptography | Apache-2.0 OR BSD-3-Clause | Wheels bundle OpenSSL (Apache-2.0) |
| pycryptodome | BSD-2-Clause (some parts public domain) | |
| PyJWT | MIT | |
| Authlib | BSD-3-Clause | |
| APScheduler | MIT | |
| bleach | Apache-2.0 | |
| Pillow | MIT-CMU (HPND) | Wheels bundle libjpeg, libtiff, freetype, etc. under permissive licenses |
| python-dotenv | BSD-3-Clause | |
| requests | Apache-2.0 | |
| pyzmq | BSD-3-Clause; wheels bundle libzmq (**LGPL-3.0-or-later with static-linking exception**, verify current upstream relicensing) | Copyleft, see section 6 |
| stripe (optional billing) | MIT | |
| Biopython | BSD-3-Clause (alternatively the "Biopython License Agreement") | |
| RDKit | BSD-3-Clause | |
| NumPy, pandas, SciPy | BSD-3-Clause | |
| alphagenome (Google DeepMind AlphaGenome Python API client) | Apache-2.0 | Hosted API usage governed by AlphaGenome Model Terms of Use (non-commercial) |
| pytest, flake8 (dev only) | MIT | not shipped |
| torch (`[models]` extra, dev) | BSD-3-Clause | CPU wheel in dev; model containers install their own |

### Optional extras (not installed or bundled by default)

| Component | License | Notes |
|---|---|---|
| Qiskit, Qiskit Aer, Qiskit IBM Runtime (`[quantum]`) | Apache-2.0 | |
| docker SDK (`[docker]`) | Apache-2.0 | |
| geoip2 (`[geoip]`) | Apache-2.0 | `GeoLite2-Country.mmdb` is **not included**: it needs the operator's own MaxMind account and license |
| OpenBabel (`openbabel-wheel`) | **GPL-2.0-only** | Imported lazily in `phonos_app/helpers/databases.py` only if the operator installs it, never bundled. See section 6 |
| PyWebView (optional desktop window) | BSD-3-Clause | |
| Wolfram Engine (`services/wolfram-service`) | Proprietary (Wolfram Engine Software License Agreement) | Separate optional microservice; operator needs their own license/key |

### Companion packages in this repository

| Package | License |
|---|---|
| `packages/sdk` (phonos-sdk) | MIT (`packages/sdk/LICENSE`). **Differs from the core platform license on purpose, as noted in LICENSE.** |
| `packages/cli` (phonos-cli) | MIT (`packages/cli/LICENSE`, same text as the SDK) |

## 2. Front-end libraries

Phonos pages load most of these from public CDNs (jsDelivr, cdnjs, unpkg, cdn.socket.io). Only Chart.js is vendored in the repository. For offline or strictly private deployments, mirror them locally (see section 6).

| Library | Version loaded | License | Where |
|---|---|---|---|
| Chart.js | 4.4.0 (vendored `static/vendor/chart.min.js`), 4.4.0 / 4.4.3 via CDN | MIT | [MIT text](static/vendor/Chart.js-LICENSE.txt) and header in the vendored file |
| @kurkle/color | 0.3.2 bundled inside Chart.js | MIT | [MIT text](static/vendor/kurkle-color-LICENSE.txt) |
| Mol* (`pdbe-molstar`) | 3.11.0 | MIT | CDN |
| Socket.IO client | 4.7.2 | MIT | CDN |
| CodeMirror | 5.65.16 | MIT | CDN |
| xterm.js, xterm-addon-fit | 5.3.0 / 0.8.0 (also `@xterm/*` 5.5.0 / 0.10.0) | MIT | CDN |
| Marked | 9.1.2 | MIT | CDN |
| DOMPurify | 3.0.6 | Apache-2.0 OR MPL-2.0 (Phonos uses it under Apache-2.0) | CDN |
| BlueprintJS core and icons | 5.x | Apache-2.0 | CDN (unpkg) |
| MediaPipe Hands, camera_utils, drawing_utils (experimental gestures) | latest | Apache-2.0 | CDN |
| Font Awesome Free | 6.4.0 | Icons CC-BY-4.0, fonts SIL OFL 1.1, CSS MIT. Attribution required (license comment in the CSS satisfies this when served unmodified) | CDN |

No 3Dmol.js or NGL Viewer is bundled. A search of `static/` found no other copied third-party JavaScript or CSS (everything else is Phonos code).

## 3. Fonts (vendored in `static/fonts/`)

| Font | License | Notice file |
|---|---|---|
| IBM Plex Mono (400, 500, latin subset) | SIL OFL 1.1, (c) 2017 IBM Corp., Reserved Font Name "Plex" | `static/fonts/IBMPlex-OFL.txt` |
| Inter (300 to 800) | SIL OFL 1.1, (c) 2016 The Inter Project Authors | `static/fonts/Inter-OFL.txt` (copyright line confirmed by the rights holder) |

The OFL allows bundling with software but forbids selling the fonts by themselves. The Reserved Font Name "Plex" means modified copies must not be called Plex.

## 4. Other bundled assets

| Asset | Status |
|---|---|
| Wolfram Getting Started PDF | **Removed.** Its redistribution rights were not documented; the notebook help now links to Wolfram's own page: https://reference.wolfram.com/language/workflowguide/GettingStartedWithWolframNotebooks.html |
| Notification sound | **Removed** (origin and license were not documented). Notifications are silent; no audio file is shipped or requested. |
| `static/img/login-visual.png`, `register-visual.png`, logos | Treated as Phonos artwork of FyreFlySystems GbR. **Verify** that none were generated by third-party tools or taken from stock sources whose terms forbid this use. |

## 5. Bio-AI models (Model Library and NVIDIA NIM)

**How Phonos relates to these models.** Phonos is a launcher for other people's models ("Ollama for biotech"). It does **not** distribute weights: at an operator's request the server downloads code and weights from the original source (or the operator mounts them). The operator is responsible for complying with each model's license, citation and attribution duties. The Phonos license covers only Phonos. Models whose weights are restricted, non-commercial, or have no stated terms are refused until an administrator accepts them (**Gate**: user, time and terms version are recorded and written to the audit log).

Each catalog entry exposes these fields in `GET /api/admin/models` and in `phonos_app/helpers/model_licenses.py`: `license_code`, `license_weights`, `commercial_use`, `requires_acceptance`, `license_verify`, `license_copyleft`, `terms_via`, `terms_url`, `citation`, `notes` and `links{code, code_license, weights, weights_license, terms, paper}`.

Code and weights often differ. `Commercial` refers to the model's own terms; Phonos itself is non-commercial regardless. Checked against upstream pages in December 2026; "unclear" means upstream is silent on the weights.

| Model | Code license | Weights license | Commercial | Gate | Sources |
|---|---|---|---|---|---|
| ESMFold | MIT | MIT (HF card) | yes | no | [code](https://github.com/facebookresearch/esm) · [license](https://github.com/facebookresearch/esm/blob/main/LICENSE) · [weights](https://huggingface.co/facebook/esmfold_v1) · [paper](https://doi.org/10.1126/science.ade2574) |
| ESM-2 | MIT | MIT (HF card) | yes | no | [weights](https://huggingface.co/facebook/esm2_t33_650M_UR50D) · same code and paper as ESMFold. ESM3 / ESM C are different models |
| AMPLIFY | MIT | MIT (HF card) | yes | no | [code](https://github.com/chandar-lab/AMPLIFY) · [weights](https://huggingface.co/chandar-lab/AMPLIFY_120M) · [paper](https://doi.org/10.1101/2024.09.23.614603) |
| ProteinMPNN | MIT | MIT (weights in the repo, no separate license) | yes | no | [code](https://github.com/dauparas/ProteinMPNN) · [paper](https://doi.org/10.1126/science.add2187) |
| Boltz-2 | MIT | MIT | yes | no | [code](https://github.com/jwohlwend/boltz) · [paper](https://doi.org/10.1101/2025.06.14.659707) |
| BioEmu-2 | MIT | MIT (HF card, ungated) | yes | no | [code](https://github.com/microsoft/bioemu2) · [license](https://github.com/microsoft/bioemu2/blob/main/LICENSE) · [weights](https://huggingface.co/microsoft/bioemu2) · [paper](https://arxiv.org/abs/2611.27924) |
| DiffDock-L | MIT | MIT ("code and model weights" per README) | yes | no | [code](https://github.com/gcorso/DiffDock) · [paper](https://arxiv.org/abs/2402.18396) |
| Evo 2 | Apache-2.0 | Apache-2.0 (HF card) | yes | no | [code](https://github.com/ArcInstitute/evo2) · [weights](https://huggingface.co/arcinstitute/evo2_7b) · [paper](https://doi.org/10.1101/2025.02.18.638918) |
| RFdiffusion | BSD-3-Clause | BSD-3-Clause per upstream, **verify** (SE(3)-Transformer / RoseTTAFold-derived parts not itemised) | yes (README) | no | [code](https://github.com/RosettaCommons/RFdiffusion) · [license](https://github.com/RosettaCommons/RFdiffusion/blob/main/LICENSE) · [paper](https://doi.org/10.1038/s41586-023-06415-8) |
| OpenFold3 | Apache-2.0 | Apache-2.0, HF repo gated | yes | via Hugging Face | [code](https://github.com/aqlaboratory/openfold-3) · [weights](https://huggingface.co/OpenFold/OpenFold3) |
| **AlphaFold 3** | Apache-2.0 | **AF3 Model Parameters Terms**: non-commercial organizations, request required, no redistribution | **no** | **yes** | [code](https://github.com/google-deepmind/alphafold3) · [request weights](https://forms.gle/svvpY4u2jsHEwWYS6) · [weights terms](https://github.com/google-deepmind/alphafold3/blob/main/WEIGHTS_TERMS_OF_USE.md) · [output terms](https://github.com/google-deepmind/alphafold3/blob/main/OUTPUT_TERMS_OF_USE.md) · [AlphaFold Server](https://alphafoldserver.com) · [paper](https://doi.org/10.1038/s41586-024-07487-w) |
| AlphaFold2 (via ColabFold) | Apache-2.0 (ColabFold MIT) | CC-BY-4.0 | yes | no | [AF2](https://github.com/google-deepmind/alphafold#model-parameters-license) · [ColabFold](https://github.com/sokrypton/ColabFold) · [paper](https://doi.org/10.1038/s41586-021-03819-2) |
| Chai-1 | Apache-2.0 | Apache-2.0 | yes | no | [code](https://github.com/chaidiscovery/chai-lab) · [paper](https://doi.org/10.1101/2024.10.10.615955) |
| Protenix (catalog only) | Apache-2.0 | Apache-2.0 for v0.5 / v1; **protenix-v2 weights proprietary** | conditional | no | [code](https://github.com/bytedance/Protenix) · [paper](https://doi.org/10.1101/2025.01.08.631967) |
| OmegaFold | Apache-2.0 | **not stated** (repo Apache-2.0, checkpoint terms silent), **verify** | unclear | **yes** | [code](https://github.com/HeliXonProtein/OmegaFold) · [license](https://github.com/HeliXonProtein/OmegaFold/blob/main/LICENSE) |
| AutoDock Vina (catalog only) | Apache-2.0 | none | yes | no | [code](https://github.com/ccsb-scripps/AutoDock-Vina) |
| GNINA | Apache-2.0 OR **GPL-2.0** (OpenBabel) | **not stated** (gnina/models repo Apache-2.0; training data terms unstated), **verify** | unclear | **yes** | [code](https://github.com/gnina/gnina) · [models](https://github.com/gnina/models) · [paper](https://doi.org/10.1186/s13321-021-00522-2) |
| Uni-Mol Docking V2 (catalog only) | MIT | **not stated**, **verify** | unclear | yes | [code](https://github.com/deepmodeling/Uni-Mol) · [paper](https://arxiv.org/abs/2405.11769) |
| P2Rank | MIT | MIT (bundled models) | yes | no | [code](https://github.com/rdk/p2rank) · [paper](https://doi.org/10.1186/s13321-018-0285-8) |
| Foldseek | **GPL-3.0** | none | yes | no | [code](https://github.com/steineggerlab/foldseek) · [paper](https://doi.org/10.1038/s41587-023-01773-0) |
| ProtT5-XL | MIT | **AFL-3.0** (ProtTrans README); HF cards declare none | yes | no | [code](https://github.com/agemagician/ProtTrans) · [weights](https://huggingface.co/Rostlab/prot_t5_xl_uniref50) · [paper](https://doi.org/10.1109/TPAMI.2021.3095381) |
| ChemBERTa-2 | MIT | **not declared** (HF page has no card), **verify** | unclear | **yes** | [code](https://github.com/seyonechithrananda/bert-loves-chemistry) · [weights](https://huggingface.co/DeepChem/ChemBERTa-77M-MTR) · [paper](https://arxiv.org/abs/2209.01712) |
| ADMET-AI | MIT | MIT (Chemprop v2 ensembles & DrugBank reference bundled in package) | yes | no | [code](https://github.com/swansonk14/admet_ai) · [license](https://github.com/swansonk14/admet_ai/blob/main/LICENSE.txt) · [paper](https://doi.org/10.1093/bioinformatics/btae416) |
| REINVENT 4 | Apache-2.0 | Apache-2.0 (Zenodo record 15641296 public priors) | yes | no | [code](https://github.com/MolecularAI/REINVENT4) · [license](https://github.com/MolecularAI/REINVENT4/blob/main/LICENSE) · [priors](https://doi.org/10.5281/zenodo.15641296) · [paper](https://doi.org/10.1186/s13321-024-00812-5) |
| LigandMPNN | MIT | MIT (README: "code and model parameters are available under the MIT license") | yes | no | [code](https://github.com/dauparas/LigandMPNN) · [paper](https://doi.org/10.1038/s41592-025-02626-1) |
| ThermoMPNN | MIT | MIT (weights ship inside the MIT repository) | yes | no | [code](https://github.com/Kuhlman-Lab/ThermoMPNN) · [license](https://github.com/Kuhlman-Lab/ThermoMPNN/blob/main/LICENSE) · [paper](https://doi.org/10.1073/pnas.2314853121) |
| ProstT5 | MIT | MIT (Hugging Face card) | yes | no | [code](https://github.com/mheinzinger/ProstT5) · [weights](https://huggingface.co/Rostlab/ProstT5) · [paper](https://doi.org/10.1093/nargab/lqae150) |
| ProtGPT2 | MIT (repository LICENSE) | **Apache-2.0 per the HF card, MIT per the repository LICENSE file**, **verify** | yes | no | [code](https://huggingface.co/nferruz/ProtGPT2) · [weights](https://huggingface.co/nferruz/ProtGPT2) · [paper](https://doi.org/10.1038/s41467-022-32007-7) |
| CellGemma | Apache-2.0 (Space code) | Apache-2.0 (model card; built on Gemma 4 E4B, not gated) | yes | no | [code](https://huggingface.co/spaces/google/cellgemma) · [weights](https://huggingface.co/google/cellgemma-e4b) · [license](https://ai.google.dev/gemma/apache_2) |
| **AlphaGenome** | Apache-2.0 | **AlphaGenome Model Terms of Use** (non-commercial research only, HF gated, no clinical use) | **no** | **yes** (terms + HF gate) | [research code](https://github.com/google-deepmind/alphagenome_research) · [API client](https://github.com/google-deepmind/alphagenome) · [weights](https://huggingface.co/google/alphagenome-all-folds) · [API portal](https://deepmind.google.com/science/alphagenome) · [docs](https://www.alphagenomedocs.com/) · [model terms](https://deepmind.google.com/science/alphagenome/model-terms) · [paper](https://doi.org/10.1038/s41586-025-10014-0) |
| DNABERT-2 | Apache-2.0 | **not declared on HF**, **verify** | unclear | **yes** | [code](https://github.com/MAGICS-LAB/DNABERT_2) · [weights](https://huggingface.co/zhihan1996/DNABERT-2-117M) · [paper](https://arxiv.org/abs/2306.15006) |
| **Nucleotide Transformer v2** | CC-BY-NC-SA-4.0 | **CC-BY-NC-SA-4.0** (share-alike) | **no** | **yes** | [code](https://github.com/instadeepai/nucleotide-transformer) · [weights](https://huggingface.co/InstaDeepAI/nucleotide-transformer-v2-100m-multi-species) · [paper](https://doi.org/10.1038/s41592-024-02523-z) |
| **SegmentNT** | CC-BY-NC-SA-4.0 | **CC-BY-NC-SA-4.0** (share-alike; confirm on the model card) | **no** | **yes** | [code](https://github.com/instadeepai/nucleotide-transformer) · [weights](https://huggingface.co/InstaDeepAI/segment_nt) · [terms](https://github.com/instadeepai/nucleotide-transformer/blob/main/MODEL-LICENSE.md) |
| GenMol (NVIDIA NIM) | Apache-2.0 | **NVIDIA Open Model License** | conditional | yes | [code](https://github.com/NVIDIA-Digital-Bio/genmol) · [license](https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/) · [paper](https://arxiv.org/abs/2501.06158) |
| **MolMIM** (NVIDIA NIM) | proprietary | **NVIDIA AI Foundation Models Community License**, "research and development only" | **no** | yes | [NGC page](https://catalog.ngc.nvidia.com/orgs/nvidia/clara/models/molmim) · [paper](https://arxiv.org/abs/2208.09016) |

### Container license review

All 29 model Dockerfiles were checked against the catalog. Of their linked source license files, 27 were reachable through GitHub. CellGemma and ProtGPT2 rely on Hugging Face pages that were unavailable during this review. Their entries retain the previously recorded information. Verify those pages and the terms of any separately distributed weights before use. This review covers the upstream code labels, not every dependency or historical image.

- The current [AlphaFold 3 source license](https://github.com/google-deepmind/alphafold3/blob/main/LICENSE) is Apache-2.0. Its [parameter terms](https://github.com/google-deepmind/alphafold3/blob/main/WEIGHTS_TERMS_OF_USE.md) and [output terms](https://github.com/google-deepmind/alphafold3/blob/main/OUTPUT_TERMS_OF_USE.md) still restrict use. Check the license at the selected revision for older builds.
- The AlphaFold2 image combines [ColabFold under MIT](https://github.com/sokrypton/ColabFold/blob/main/LICENSE) and [AlphaFold under Apache-2.0](https://github.com/google-deepmind/alphafold/blob/main/LICENSE). Its parameters require attribution.
- OmegaFold, GNINA, Uni-Mol, ChemBERTa-2 and DNABERT-2 require acceptance because the weight terms are unclear. Protenix-v2 weights are proprietary.

The optional Ollama catalog lists [Qwen3 14B](https://ollama.com/library/qwen3:14b) and [Qwen3 Coder 30B](https://ollama.com/library/qwen3-coder:30b) under Apache-2.0. The registry was unavailable for this review. Confirm the selected tag and license when downloading. Phonos distributes neither set of weights.

Databases and services used by the models:

| Resource | Terms |
|---|---|
| ColabFold databases (UniRef30, ColabFoldDB, PDB100) | colabfold.mmseqs.com: "All files are available under a Creative Commons Attribution 4.0 International (CC BY 4.0) License" (https://colabfold.mmseqs.com). The underlying UniRef / BFD / PDB sources keep their own terms. Cite Mirdita et al., Nature Methods 2022 |
| ColabFold public MSA server `api.colabfold.com` | No formal terms page. Project guidance (https://github.com/sokrypton/ColabFold#faq): free, rate-limited; queries must be serial from a single IP, do not use several computers, large-scale predictions should not use it (run a local MMseqs2 database). Your sequences leave your server. Phonos shows this next to the "use the public MSA server" option |
| AlphaFold DB, UniProt | CC-BY-4.0 (credit EMBL-EBI / DeepMind / UniProt) |
| RCSB PDB | CC0-1.0 |
| PubChem | NCBI public data; some records carry depositor terms |
| NVIDIA hosted services (`health.api.nvidia.com`, `api.nvcf.nvidia.com`) | Submitted content and related files may leave the installation. Review the account’s trial or enterprise agreement and [model card](https://build.nvidia.com/) separately. Verify authorization for third-party access and production use. |
| Google Identity Services (`accounts.google.com`, `openidconnect.googleapis.com`) | Optional browser script and sign-in. Connection metadata, identity, email and profile scopes. [Google API terms](https://developers.google.com/terms) and [privacy policy](https://policies.google.com/privacy). |
| Google Gemini (`generativelanguage.googleapis.com`) | Prompts, history and selected context. Check [Gemini API additional terms](https://ai.google.dev/gemini-api/terms) for billing tier, region, data use and eligibility. |
| Optional assistant providers | [OpenAI](https://openai.com/policies/services-agreement/), [Anthropic](https://www.anthropic.com/legal/commercial-terms), [OpenRouter](https://openrouter.ai/terms), DeepSeek, Groq, Mistral, xAI and custom endpoints can process submitted context. Review the actual account agreement, downstream model provider, logging and reuse rules. See `phonos_app/agent/settings.py`. |
| Redis server (`docker-compose.yml`) | The floating `redis:7-alpine` tag does not establish a license. Check the resolved image and preserve its notices. [7.2](https://github.com/redis/redis/blob/7.2/COPYING) uses BSD-3-Clause. [7.4](https://github.com/redis/redis/blob/7.4/LICENSE.txt) offers RSALv2 or SSPLv1. The Python client is separate. |
| Google DeepMind AlphaGenome API (`gdmscience.googleapis.com`) | [AlphaGenome Model Terms of Use](https://deepmind.google.com/science/alphagenome/model-terms) (non-commercial research only); operator brings their own `ALPHAGENOME_API_KEY` from https://deepmind.google.com/science/alphagenome |
| Hugging Face Hub | https://huggingface.co/terms-of-service plus per-repo terms for gated models |

### Ollama engine and open language models (`deploy/ollama`, Model Library → Ollama)

Built only when an administrator installs it. The image unpacks the unmodified official Ollama release (MIT, https://github.com/ollama/ollama) after checking its published SHA-256. **No model is included.** Each language model is downloaded on request from the Ollama library or Hugging Face under its own licence, which the card shows; models with special terms (Llama, Gemma, MedGemma) must be accepted first, and the acceptance is recorded.

### Downloadable databases (`deploy/databases/library`, Model Library → Database)

No data is part of Phonos or of the image. Each database is downloaded on request from its original source and keeps its own licence. Cite the sources when you publish results.

| Database | License | Source |
|---|---|---|
| UniProtKB/Swiss-Prot | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | https://www.uniprot.org/ |
| PDB catalogue and sequences | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) | https://www.wwpdb.org/ |
| AlphaFold DB: E. coli, AlphaFold DB: yeast, AlphaFold DB: human, AlphaFold DB: all of Swiss-Prot | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | https://alphafold.ebi.ac.uk/download |
| ChEBI | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | https://www.ebi.ac.uk/chebi/ |
| ChEMBL 37 structures | [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) | https://www.ebi.ac.uk/chembl/ |
| Gene Ontology | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) | https://geneontology.org/ |
| ClinVar variants | [Public domain (NCBI)](https://www.ncbi.nlm.nih.gov/home/about/policies/) | https://www.ncbi.nlm.nih.gov/clinvar/ |

### Copilot voice models (`deploy/voice`, built only when an admin presses Prepare voice)

Downloaded at image build time from the original sources and checked against SHA-256 (`deploy/voice/fetch_models.py`); not in the repository.

| Component | License | Sources |
|---|---|---|
| Kokoro-82M v1.0 (int8 ONNX export, `voices-v1.0.bin`) | Apache-2.0 (code and weights); ONNX export and runtime `kokoro-onnx` MIT | [weights](https://huggingface.co/hexgrad/Kokoro-82M) · [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx) |
| Piper voices `de_DE-thorsten-high`, `de_DE-thorsten-medium` | MIT (voice repo); Thorsten-Voice dataset CC0 | [voices](https://huggingface.co/rhasspy/piper-voices) · [dataset](https://github.com/thorstenMueller/Thorsten-Voice) |
| Piper voice `en_US-ljspeech-medium` | MIT (voice repo); LJ Speech dataset public domain | [voices](https://huggingface.co/rhasspy/piper-voices) · [dataset](https://keithito.com/LJ-Speech-Dataset/) |
| onnxruntime | MIT | [code](https://github.com/microsoft/onnxruntime) |

## 6. Copyleft components and distribution review

| Component | License | Where | How it is handled | Action for redistributors |
|---|---|---|---|---|
| psycopg2-binary | LGPL-3.0+ (OpenSSL exception) | core dependency | Unmodified, installed by pip, imported dynamically. Assess the combined distribution for the selected build. | If you ship a bundled build (PyInstaller / installer), keep the **onedir** layout (Windows default) so users can replace the library. Do not use `--onefile` without providing a way to swap it or offering the source. Keep this notice. |
| libzmq inside pyzmq wheels | LGPL-3.0+ with static-linking exception | core dependency | Same as above | Same as above |
| OpenBabel | GPL-2.0-only | optional, lazy import, **never bundled or pinned** | Operator opt-in only; RDKit is the default engine. | Do not ship OpenBabel inside Phonos builds or images. If you do, the combined distribution must comply with GPL-2.0. |
| GNINA image (`gnina/gnina`) | Apache-2.0 OR GPL-2.0 (OpenBabel) | `deploy/models/gnina` | Separate container; Phonos talks to it over HTTP only. Treated as GPL-2.0. | Phonos does not distribute the image (built locally by the operator). If you publish a built image, offer its corresponding source and keep the labels. |
| Foldseek | GPL-3.0 | `deploy/models/foldseek` | Unmodified upstream binary downloaded at build time into its own container; no linking. | Same as above. |
| MMseqs2 | GPL-3.0 | `deploy/databases/colabfold` | Unmodified static binary downloaded at build time, separate process. | Same as above. |
| piper-tts, phonemizer, espeak-ng | GPL-3.0(-or-later) | `deploy/voice` (Copilot voice sidecar); piper-tts also in the opt-in `[voice]` extra | Unmodified PyPI packages installed at build time into their own container; Phonos sends text and receives WAV over HTTP, no linking. | Same as for GNINA. If you install the `[voice]` extra into a Phonos build you distribute, that build must comply with GPL-3.0. |
| CC-BY-NC-SA / non-commercial assets | CC-BY-NC-SA-4.0 and others | AlphaFold 3 weights, AlphaGenome weights/API, Nucleotide Transformer | Not included in the repository. Gated in the product (acceptance required). | Never redistribute AF3 or AlphaGenome weights; keep share-alike for derivatives of NT. |

This source inventory does not rule out AGPL or other obligations in transitive dependencies, optional images or particular binary builds. The Phonos license is itself not OSI open source (source-available, non-commercial). Its non-commercial restriction applies to Phonos code only and does not change third-party licenses above.

CDN loading note: pages fetch some libraries from third-party CDNs, which means visitors' browsers contact those hosts. If you advertise "no external requests" for your deployment, mirror the assets under `static/vendor/` together with their license headers.

## 7. Container image labels

Every Dockerfile in `deploy/models/*` and `deploy/databases/colabfold` carries OCI labels: `org.opencontainers.image.licenses` (upstream code license AND `LicenseRef-Phonos-NC-1.0`), `.source`, `.title`, `.documentation`, plus `io.phonos.license.code`, `io.phonos.license.weights`, `io.phonos.license.commercial-use`, `io.phonos.license.terms-url`. `LicenseRef-Phonos-NC-1.0` denotes the license in [LICENSE](./LICENSE).
