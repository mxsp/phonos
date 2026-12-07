# Phonos Add-on SDK

Build your own add-ons for the Phonos dashboard. An add-on is a small web page
(HTML, JavaScript, CSS, images) plus an `addon.json` manifest. It is installed
into a **project**, like files and jobs belong to a project, and it reaches
Phonos's internal API only through this SDK, with the permissions the project
manager granted at install time.

| File | What it is |
|---|---|
| `phonos-addon.js` | The browser SDK (`window.phonos`). Phonos serves it at `/addons/sdk/phonos-addon.js`. |
| `phonos-addon.d.ts` | TypeScript types for editor autocompletion. |
| `phonos_addon.py` | Command-line tool: `new`, `validate`, `pack`. |
| `template/` | The starter add-on `new` copies (also the one the in-app editor starts from). |

Official add-ons shipped with Phonos live in [`addons/`](../../addons) and use
the same SDK, so they double as examples.

## Quick start

```sh
python packages/addon-sdk/phonos_addon.py new protein-notes
# edit protein-notes/index.html and protein-notes/addon.json
python packages/addon-sdk/phonos_addon.py pack protein-notes
```

Then in the dashboard open **+ Add Ons → My Add Ons → Upload .zip**, pick the
zip, and install it into one of your projects. You can also skip the tool and
write the add-on directly in the dashboard with **Create Add-on**.

## How an add-on runs

```
 dashboard (host page)                       your add-on (sandboxed iframe)
 ┌────────────────────────────┐  postMessage ┌─────────────────────────────┐
 │ static/js/addons.js        │◀────────────▶│ phonos-addon.js             │
 │  - holds the ad_ token     │              │  phonos.jobs.list() …       │
 │  - forwards only to        │              └─────────────────────────────┘
 │    /api/addons/v1/…        │
 └─────────────┬──────────────┘
               │ Authorization: Bearer ad_…  (no cookies)
               ▼
       /api/addons/v1  → checks token, project membership, permissions
```

* The page is served from `/addons/run/<official|custom>/<ref>/…` with a
  `sandbox` Content-Security-Policy, so it has an opaque origin: it cannot read
  the dashboard, its cookies or its storage, even if opened directly.
* It cannot call the server itself (`connect-src 'none'`). Every request goes
  through the SDK; the host attaches a token that is bound to one project, one
  user and the granted permissions, expires after two hours and is renewed
  automatically.
* Each request re-checks that the user is still a member of the project and
  that the add-on is still installed. Members who may not edit the project
  (viewers, students) never get the write permissions, whatever was granted.
* Add-on code never runs on the server.

## The manifest (`addon.json`)

```json
{
  "id": "protein-notes",
  "name": "Protein Notes",
  "version": "1.0.0",
  "description": "Shared notes per project.",
  "author": "Your Lab",
  "entry": "index.html",
  "icon": "icon.svg",
  "color": "#22d3ee",
  "permissions": ["project:read", "storage"],
  "sdk": 1
}
```

| Field | Rules |
|---|---|
| `id` | 2–48 characters: lowercase letters, digits, `-`. Unique among your own add-ons. |
| `name` | Required, at most 60 characters. |
| `version` | `MAJOR.MINOR.PATCH`. |
| `description`, `author` | Optional, at most 300 / 80 characters. |
| `entry` | The HTML page to open (default `index.html`). |
| `icon` | Optional `.svg`/`.png`/`.webp`/`.jpg` inside the add-on, shown in the sidebar and gallery. |
| `color` | Optional accent colour, `#rrggbb`. |
| `permissions` | What the add-on needs; the installer sees and can untick each one. |
| `sdk` | `1`. |

### Permissions

| Permission | Allows |
|---|---|
| `project:read` | The project's details and member list |
| `jobs:read` | Listing jobs, their status and output files |
| `jobs:write` | Submitting and cancelling jobs (uses the caller's credits) |
| `files:read` | Listing and downloading project files |
| `files:write` | Uploading files into the project |
| `models:read` | The list of models this server runs, with their parameters |
| `storage` | Key/value data kept for this add-on in this project (every member can read it; editors can change it) |
| `network` | Loading from and calling `https:` servers outside Phonos |

Ask only for what you use: managers see the list when installing.

### Files

Allowed types: html, js, mjs, css, json, map, svg, png, jpg, gif, webp, ico,
txt, md, woff/woff2/ttf, wasm, csv, pdb, cif, fasta. At most 200 files,
2 MB per file and 5 MB in total. No hidden files or `..` paths.

## SDK reference

Load the SDK first:

```html
<script src="/addons/sdk/phonos-addon.js"></script>
```

### Context

```js
const ctx = await phonos.ready();
// { user: {id, username}, project: {id, name}, role, permissions: [...],
//   addon: {source, ref, id, name, version}, installation_id }
phonos.can('jobs:write');   // true/false for this user in this project
```

`ready()` also applies the dashboard theme as CSS variables on `<html>`:
`--ph-bg`, `--ph-card`, `--ph-elevated`, `--ph-text`, `--ph-text-secondary`,
`--ph-muted`, `--ph-border`, `--ph-accent`, and sets `data-theme="dark|light"`.
`phonos.on('theme', cb)` fires when the user switches theme.

### Project, models

```js
await phonos.project.get();      // {id, name, description, job_count, file_count, member_count, …}
await phonos.project.members();  // [{user_id, username, role, joined_at}]
await phonos.models.list();      // [{id, name, task, input_modes, parameters, …}]
```

### Jobs

```js
const { jobs, pagination } = await phonos.jobs.list({ limit: 20, status: 'completed' });
const job = await phonos.jobs.get(jobId);          // {…, has_output, output_file_name}
await phonos.jobs.status(jobId);                   // {job_status, execution_time}
const queued = await phonos.jobs.submit({ model: 'esmfold', sequence: 'MKT…', name: 'Run 1', params: {} });
await phonos.jobs.cancel(jobId);
const blob = await phonos.jobs.output(jobId);      // the output file
```

### Files

```js
const files = await phonos.files.list();
const blob = await phonos.files.download(fileId);
const saved = await phonos.files.upload(fileInput.files[0], 'my-structure.pdb');
```

### Storage

```js
await phonos.storage.set('settings', { threshold: 0.7 });   // any JSON, up to 256 KB
await phonos.storage.get('settings', {});                     // fallback when missing
await phonos.storage.keys();                                  // [{key, updated_by, updated_at}]
await phonos.storage.remove('settings');
```

Up to 500 keys per add-on and project. All members of the project share it.

### Dashboard

```js
phonos.ui.toast('Saved', 'success');   // info | success | warning | error
phonos.ui.open({ job: jobId });        // or 'jobs', 'files', 'projects'
phonos.ui.resize(800);                 // frame height in px, or 'auto'
```

### Raw API

Everything above is a thin wrapper over `phonos.api`:

```js
await phonos.api.get('/jobs', { limit: 5 });
await phonos.api.post('/jobs', { model, sequence });
await phonos.api.request('GET', '/files/12/download', { responseType: 'blob' });
```

Paths are relative to `/api/addons/v1`. Errors reject with a `PhonosError`
that has `status` (HTTP status) and `code` (for example `missing_permission`,
`rate_limit_exceeded`). The limit is 300 requests per minute.

## Add-on API endpoints

| Method | Path | Permission |
|---|---|---|
| GET | `/context` | – |
| GET | `/project`, `/members` | `project:read` |
| GET | `/models` | `models:read` |
| GET | `/jobs`, `/jobs/<id>`, `/jobs/<id>/status`, `/jobs/<id>/output` | `jobs:read` |
| POST | `/jobs`, `/jobs/<id>/cancel` | `jobs:write` |
| GET | `/files`, `/files/<id>/download` | `files:read` |
| POST | `/files/upload` (multipart `file`, optional `name`) | `files:write` |
| GET | `/storage`, `/storage/<key>` | `storage` |
| PUT / DELETE | `/storage/<key>` (`{"value": …}`) | `storage`, and edit rights in the project |

## Sharing and updating

* Custom add-ons belong to the user who created them (**My Add Ons**). The owner
  can install them into projects they manage; every member of such a project can
  then use them.
* Editing or re-uploading a custom add-on updates it everywhere it is installed.
  Permissions a new version no longer asks for are withdrawn from existing installs;
  new ones need a reinstall (Install again → tick them).
* **Export** downloads the add-on as a zip; deleting it removes it from all projects.
* To ship an add-on with Phonos for everyone, add its folder under `addons/` (the
  folder name must equal its `id`) and restart the server.
