# Official add-ons

Add-ons shipped with Phonos. Each folder is one add-on; the folder name must be
the add-on's `id`. The server lists every valid folder on the dashboard's
**+ Add Ons** page (restart the server after adding one).

| Add-on | Permissions | What it does |
|---|---|---|
| [`job-board`](./job-board) | `jobs:read` | Live board of the project's jobs, grouped by status |
| [`project-notes`](./project-notes) | `project:read`, `storage` | Shared, pinnable notes per project |
| [`sequence-launcher`](./sequence-launcher) | `models:read`, `jobs:read`, `jobs:write` | Paste a multi-FASTA and launch one job per sequence |

They are built only with the public add-on SDK, exactly like custom add-ons,
so they are also the reference examples. See
[`packages/addon-sdk/README.md`](../packages/addon-sdk/README.md) for the
manifest format, the permissions, the SDK reference and the security model.

Check a folder before committing it:

```sh
python packages/addon-sdk/phonos_addon.py validate addons/job-board
```
