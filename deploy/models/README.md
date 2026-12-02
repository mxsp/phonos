# Phonos self-hosted model containers

Docker recipes for open-source models. Phonos builds and runs them from
**Server Settings → Model Library**, on this machine or on any other Docker host on your
network. The build context is this folder (`deploy/models`); each model has its own
`Dockerfile` and `server.py`, and all share `common/phonos_server.py`.

```bash
cd deploy/models
docker build -f esmfold/Dockerfile --build-arg DEVICE=cpu -t phonos/model-esmfold .
docker run -d -p 8101:8000 -v phonos-model-esmfold-cache:/cache --label phonos.model=esmfold phonos/model-esmfold
curl http://localhost:8101/v1/health/ready
```

* `DEVICE=cpu` or `DEVICE=cuda` (needs an NVIDIA GPU and nvidia-container-toolkit; run with `--gpus all`).
* Every container listens on port 8000 and serves the same request/response shape as the
  NVIDIA cloud endpoint Phonos already uses, at the same path.
* `GET /v1/health/ready` returns 200 once the weights are downloaded and loaded (503 before).
* Weights are cached in the `/cache` volume, so they download only once.
* The containers have **no authentication**. Expose them only on a trusted network.

| Folder | Model | License | GPU | Notes |
|---|---|---|---|---|
| `esmfold` | ESMFold | MIT | recommended | CPU works for short sequences |
| `proteinmpnn` | ProteinMPNN | MIT | optional | Weights ship with the repository |
| `boltz2` | Boltz-2 | MIT | recommended | MSA server off by default (`PHONOS_BOLTZ_MSA_SERVER=1` sends sequences to a public server). No constraints/templates |
| `diffdock` | DiffDock-L | MIT | recommended | Built on the official `rbgcsail/diffdock` image |
| `evo2` | Evo 2 7B | check the upstream model card | required | Light install; no sampled probabilities |
| `esm2` | ESM-2 embeddings | MIT | optional | 8M to 3B models; one mean vector per sequence |
| `prott5` | ProtT5-XL embeddings | MIT (check model card) | recommended | Half-precision encoder; slow on CPU |
| `chemberta` | ChemBERTa-2 embeddings | MIT | optional | SMILES in, one vector per molecule |
| `dnabert2` | DNABERT-2 embeddings | Apache-2.0 | optional | Triton removed so it runs on CPU |
| `nucleotide-transformer` | Nucleotide Transformer v2 | CC-BY-NC-SA-4.0 (non-commercial) | optional | 50M to 500M models |
| `omegafold` | OmegaFold | Apache-2.0 | recommended | Single-sequence structure, no MSA; weights download on first start |
| `chai1` | Chai-1 | Apache-2.0 | required | Protein (+ ligand) complex; no MSA/templates |
| `openfold3` | OpenFold3 | Apache-2.0 (gated weights) | required (40+ GB) | Needs a Hugging Face token whose account accepted the terms; no MSA server |
| `alphafold2` | AlphaFold2 (ColabFold) | MIT code, CC-BY-4.0 parameters | required for speed | MSAs from the Containers ColabFold database, the public ColabFold server (opt-in) or none; ~3.5 GB parameters on first start |
| `rfdiffusion` | RFdiffusion | BSD-3-Clause | required | Backbone design from a contig map; base checkpoint only |
| `gnina` | GNINA | Apache-2.0 / GPL-2.0 | recommended | Needs a 3D SDF ligand; blind docking unless a centre is given |
| `p2rank` | P2Rank | MIT | none | Java; pockets from a PDB in seconds |
| `foldseek` | Foldseek | GPL-3.0 | none | Searches the PDB; the ~1 GB database downloads on first start |

## Models that need a database

| Model | Needs | How to configure |
|---|---|---|
| `alphafold2` | MSAs (without them accuracy drops sharply: crambin scored mean pLDDT 42 with none) | Containers → "ColabFold / MMseqs2 databases" (about 1 TB), tick "Expose to LAN", then set the model's *ColabFold database URL* to `http://host.docker.internal:8120` (same machine) or `http://<host>:8120`. Or opt in to the public ColabFold server (sends sequences out). |
| `alphafold3` | Weights from Google DeepMind plus genetic databases | Containers → AlphaFold 3 (you mount both folders) |
| `boltz2` | Optional MSAs | "Use the public ColabFold MSA server" deploy option (sends sequences out) |
| `foldseek` | PDB structure database | Downloads itself on first start (about 1 GB) |

Inside a container `127.0.0.1` is the container itself, so use `host.docker.internal` for services on the same machine.

**Verification status (2026-12):** the request/response translation of every `server.py` is covered by
`tests/test_model_containers.py` with the models stubbed out, and each model's output is checked against the
file type Phonos saves (`tests/test_model_library_more.py`). Beyond that:

| Built and run on CPU with real requests | Never run (GPU or very large downloads needed here) |
|---|---|
| ChemBERTa-2, P2Rank, OmegaFold, AlphaFold2 (ColabFold, no-MSA mode only), Foldseek, DNABERT-2, GNINA, ESMFold, Boltz-2 | Chai-1, RFdiffusion, OpenFold3, Evo 2, DiffDock, ProteinMPNN, ProtT5, Nucleotide Transformer, ESM-2 (same code path as ProtT5/DNABERT-2, small risk) |

The images that need a GPU (Chai-1, RFdiffusion, OpenFold3, Evo 2) were written from the upstream install
instructions and may need version tweaks on the first real build. If a model fails to start, check its logs in
Model Library → Logs.
