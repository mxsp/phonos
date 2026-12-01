# Phonos self-hosted model containers

Docker recipes for open-source models. Phonos builds and runs them from
**Server Settings → Model Library**, on this machine or on any other Docker host on your
network. The build context is this folder (`services/models`); each model has its own
`Dockerfile` and `server.py`, and all share `common/phonos_server.py`.

```bash
cd services/models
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

**Verification status:** the request/response translation of each `server.py` is covered by
`tests/test_model_containers.py` with the models stubbed out. The images themselves have
**not been built or run** (the development machine had no Docker or NVIDIA GPU). If a model
fails to start, check its logs in Model Library → Logs.
