# Phonos reference-database containers

Docker recipes for large reference databases. Phonos builds and runs them from
**Server Settings → Containers → Reference databases**. The build context is this folder.

| Folder | Contents | Size | Notes |
|---|---|---|---|
| `colabfold` | ColabFold / MMseqs2 search databases: UniRef30, ColabFoldDB environmental, PDB100 templates, optional PDB mmCIF mirror | ~200 GB to ~2 TB | Downloads start only when you click **Initialise**. Data goes to the folder or volume mounted at `/data`. Marker files match `setup_databases.sh`, so an existing ColabFold data folder is picked up. |

```bash
cd deploy/databases
docker build -f colabfold/Dockerfile --build-arg DEVICE=cpu -t phonos/db-colabfold .
```

The container API (`/v1/status`, `/v1/init`, `/v1/msa`) has **no authentication**. Phonos binds it to
127.0.0.1 unless you turn on "Expose to LAN".

**Verification status:** the download/index steps are covered by `tests/test_container_manager.py`
with the commands stubbed out. The image has **not been built or run** here.

| Folder | Contents | Size | Notes |
|---|---|---|---|
| `library` | The databases of **Model Library → Database**: UniProt/Swiss-Prot, PDB catalogue, AlphaFold DB proteomes, ChEBI, ChEMBL, Gene Ontology, ClinVar | 30 MB to 29 GB each | One container for all of them. Python standard library and SQLite full-text search. Needs a token; Phonos publishes it on 127.0.0.1 only. `catalog.json` lists sources, sizes and licences. |

`library` is covered by `tests/test_local_databases.py`, which runs its server and indexers on small made-up
files in the format of each source. The real downloads have **not been run** here.
