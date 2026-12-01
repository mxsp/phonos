# Phonos TODO

Open items after the LAN server, Server Settings, Model Library and release pipeline work.

## Release

- [ ] Cut the first release with these changes: set `APP_VERSION` in `phonos_app/version.py`
      and `version` in `pyproject.toml` to `1.1.0`, then push to `main`. Until then the
      latest release is v1.0.1, so servers see no update.
- [ ] Check that the first CI and Release runs on GitHub pass. The workflows have not run yet.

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

## Job execution

- [ ] Standalone `phonos production` does not run queued dashboard jobs for built-in models:
      they need Redis, the MRS broker and workers. Add an in-process runner, or start these
      with the server. (Deployed models already run through Custom Models.)
- [ ] Apply endpoint changes to built-in model pages without a server restart.

## LAN server

- [ ] Open the server from a second physical computer (on WSL2: mirrored networking or
      `netsh` port forwarding).
- [ ] Run `deploy/install-server.sh` on a real systemd machine.
- [ ] Let an automatic update install a real release (tested only against local git repos).
- [ ] Click through `phonos admin-gui` on a Linux desktop (database logic is tested and the
      window opens; the buttons have not been exercised by hand).

## UI

- [ ] Review Server Settings and Custom Models in German in the browser.
- [ ] QR codes for the LAN addresses on the Network & Access tab.
- [ ] Use the shared top bar on the Copilot page.
- [ ] The Wolfram key test only checks that the service responds, not that the license is valid.

## Tests

- [ ] About 100 tests already failed on v1.0.1 (`test_education`, `test_education_grading`,
      `test_main`, `test_trusted_tester`, `test_agent_lab`, `test_bunches`,
      `test_notebook_sdk`, `test_sql_dialect`). Fix them and add the files to
      `scripts/ci-tests.sh`.
- [ ] `test_notebook_workspace` passes in a full run but fails when run on its own. Not yet
      checked whether v1.0.1 behaves the same. Left out of CI for now.
- [ ] `test_file_integration` fails to import; `test_node1_esm`, `test_node5_esm2` and
      `test_notebook_lang` have collection errors in some environments.

## Housekeeping

- [ ] Compress large images (`static/img/register-visual.png` is 5 MB).
- [ ] Review the older notes in `docs/` and the legacy worker setup scripts in the root.
