# Phonos TODO

Open items. Everything here needs something the code alone cannot give: a GitHub run, a
Docker/GPU host, a second computer, or a product decision. Items already finished are not listed.

## Release

- [ ] Merge to `main`. The version is already `1.1.0` (`phonos_app/version.py` and
      `pyproject.toml`), so the Release workflow cuts `v1.1.0` on its own.
- [ ] Check that the first CI and Release runs on GitHub pass. The workflows have not run yet.
- [ ] Windows release assets (`phonos-windows-x64.zip`, `Phonos-Setup-x64.exe`) are built and
      smoke-tested in CI. Still to try by hand on a real Windows PC: install with the Setup exe,
      update in place from Server Settings → Updates & Instance (the folder swap after exit), and
      code-sign the installer and `Phonos.exe` so SmartScreen stops warning.
- [ ] Automatic updates have no health check after the restart. If the new version fails to
      start, nothing switches back automatically (the previous binary stays as `phonos.old`; a
      git checkout can be moved back with `git checkout <old tag>`).

## Model containers (`deploy/models/`)

- [ ] Build and run **ESMFold, Boltz-2, DiffDock-L and Evo 2** on a Docker host (GPU for
      Evo 2). Only their request/response translation is tested, with the models stubbed.
- [ ] ProteinMPNN: confirm the CI job that builds the image and runs a real prediction.
- [ ] DiffDock: confirm where the code lives inside `rbgcsail/diffdock` and how pose files
      are named (upstream documents neither).
- [ ] Test **Download & deploy** end to end, locally and against a remote `ssh://` Docker host.
- [ ] Add recipes for RFdiffusion, OpenFold3 (gated weights, needs a Hugging Face token),
      AlphaFold2/ColabFold and GenMol.
- [ ] Optional access token for model containers (they have no authentication today).

- [ ] CellGemma: build `deploy/models/cellgemma` and run one prediction on a GPU host (20 GB+ VRAM; ~16 GB download).
      Prompt, gene parsing and decoder math are unit-tested; still to confirm on real weights: the shape of
      `controls_sample.json` / `mean_delta_global.json`, the decoder's `rank` feature convention, and the cytokine
      prompt line (the card shows drug and knockdown examples only).

## Job execution

- [ ] Built-in jobs now run on the server itself when no worker sends heartbeats for the model
      (`helpers/inprocess_runner.py`; `PHONOS_INPROCESS_JOBS=0` turns it off). Tested with a stub
      Boltz-2 endpoint; run each built-in model once against its real container.
- [ ] Two diverged copies of `_handle_job_submission` (`routes/api.py`, used by the dashboard's
      `/submit_job`, and `routes/api_jobs.py`, used by the project API and pipelines). Merge them.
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
- [ ] Copilot terminal tools (`run_command`, `run_python`, `phonos_cli`): run once against a real
      Docker host. The approval flow and result cards were tested with the shell call stubbed, and
      the tar sync / stream demux with unit tests; the real `docker exec` path has not run yet.
- [ ] Copilot: try a real model endpoint (Gemini / Ollama) end to end; the UI flow was verified with
      a scripted OpenAI-compatible endpoint.
- [ ] The Wolfram key test only checks that the service responds, not that the license is valid.
- [ ] Missing features whose placeholder buttons were removed: edit a webhook, team detail
      page, edit a user in the admin list.

## Housekeeping

- [ ] Compress large images (`static/img/register-visual.png` is 5 MB, 2498x1516; lossless
      optimizing saves almost nothing, so it needs a format or size decision).
- [ ] About 1,100 unused imports (`flake8 --select=F401 phonos_app`). Several modules re-export
      with `from .x import *`, so remove them with care. CI already blocks undefined names.
- [ ] `setup_new_workers.sh` and `phonos-new-workers.service` (root) still deploy the old
      NVIDIA-API workers; decide whether they stay.
- [ ] `scripts/tests/` holds manual scripts that need live infrastructure and are not run by
      anything.
- [ ] `test_node1_esm` skips itself without PyTorch, so CI does not run it.
