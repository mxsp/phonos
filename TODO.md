# Phonos TODO

Open items. Everything here needs something the code alone cannot give: a GitHub run, a
Docker/GPU host, a second computer, or a product decision. Items already finished are not listed.

## Release

- [ ] Merge to `main`. The version is already `1.1.0` (`phonos_app/version.py` and
      `pyproject.toml`), so the Release workflow cuts `v1.1.0` on its own.
- [ ] Check that the first CI and Release runs on GitHub pass. The workflows have not run yet.
- [ ] Release assets are Linux only (binary, `SHA256SUMS.txt`, ghcr.io image). Add a Windows
      build job; until then Windows servers cannot self-update their binary.
- [ ] Automatic updates have no health check after the restart. If the new version fails to
      start, nothing switches back automatically (the previous binary stays as `phonos.old`; a
      git checkout can be moved back with `git checkout <old tag>`).

## Model containers (`services/models/`)

- [ ] Build and run **ESMFold, Boltz-2, DiffDock-L and Evo 2** on a Docker host (GPU for
      Evo 2). Only their request/response translation is tested, with the models stubbed.
- [ ] ProteinMPNN: confirm the CI job that builds the image and runs a real prediction.
- [ ] DiffDock: confirm where the code lives inside `rbgcsail/diffdock` and how pose files
      are named (upstream documents neither).
- [ ] Test **Download & deploy** end to end, locally and against a remote `ssh://` Docker host.
- [ ] Add recipes for RFdiffusion, OpenFold3 (gated weights, needs a Hugging Face token),
      AlphaFold2/ColabFold and GenMol.
- [ ] Optional access token for model containers (they have no authentication today).

## Job execution

- [ ] Standalone `phonos production` does not run queued dashboard jobs for built-in models:
      they need Redis, the MRS broker and workers. Add an in-process runner, or start these
      with the server. (Deployed models already run through Custom Models.)
- [ ] Apply endpoint changes to built-in model pages without a server restart.
- [ ] Bridge API: enforce the per-key `rate_limit_per_minute` (`api_bridge.py`,
      `authenticate_bridge_request`). The value is stored and returned but never checked. Workers
      poll often, so pick a limit that does not break them.
- [ ] `RemoteSSH` kernel backend (`helpers/kernel_manager.py`) only logs what it would run;
      the SSH call is not implemented.

## LAN server

- [ ] Open the server from a second physical computer (on WSL2: mirrored networking or
      `netsh` port forwarding).
- [ ] Run `deploy/install-server.sh` on a real systemd machine.
- [ ] Let an automatic update install a real release (tested only against local git repos and
      a faked binary archive). Needs a server running an older version once `v1.1.0` exists.
- [ ] Click through `phonos admin-gui` on a Linux desktop (database logic is tested and the
      window opens; the buttons have not been exercised by hand).

## UI

- [ ] Review Server Settings and Custom Models in German in the browser.
- [ ] QR codes for the LAN addresses on the Network & Access tab.
- [ ] Use the shared top bar on the Copilot page.
- [ ] The Wolfram key test only checks that the service responds, not that the license is valid.
- [ ] Missing features whose placeholder buttons were removed: edit a webhook, team detail
      page, edit a user in the admin list.

## Workers and containers

- [ ] Build the ESMFold and DiffDock worker images (`services/workers/*/Dockerfile`, context
      `services/`) and run one job through each. The old images could not have started (their
      Dockerfiles did not copy `worker_config.py` / `host_resolution.py`); the new ones are
      checked statically and by the import test only.
- [ ] Run a NIM worker from the new image (`services/workers/nim/Dockerfile`) against a real
      Redis and NVIDIA key.
- [ ] Re-install the NIM systemd units on existing servers: the script path changed to
      `/opt/phonos/services/workers/nim/` (`services/orchestration/systemd/`).

## Housekeeping

- [ ] Compress large images (`static/img/register-visual.png` is 5 MB, 2498x1516; lossless
      optimizing saves almost nothing, so it needs a format or size decision).
- [ ] About 1,100 unused imports (`flake8 --select=F401 phonos_app`). Several modules re-export
      with `from .x import *`, so remove them with care. CI already blocks undefined names.
- [ ] `services/orchestration/setup_new_workers.sh` / `deploy_new_workers.py` still run the old
      NVIDIA-API workers without containers; decide whether they stay next to the systemd units.
- [ ] `scripts/tests/` holds manual scripts that need live infrastructure and are not run by
      anything.
