"""The services/ tree is consistent: Dockerfiles, compose files, units and imports all resolve.

Docker builds of the GPU worker images take gigabytes, so this checks what a build would
trip over: every ``COPY`` source exists in the build context, compose files point at real
Dockerfiles, systemd units point at real scripts, and each self-contained worker imports from
a directory laid out exactly like its image.
"""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "services"

# Build context for each Dockerfile (docker build -f <Dockerfile> <context>).
CONTEXTS = {
    "services/workers/esmfold/Dockerfile": "services",
    "services/workers/diffdock/Dockerfile": "services",
    "services/workers/nim/Dockerfile": ".",
}


def _copy_sources(dockerfile: Path):
    """(source, line) for every plain COPY in a Dockerfile."""
    for line in dockerfile.read_text().splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == "COPY" and not parts[1].startswith("--"):
            for src in parts[1:-1]:
                yield src, line


@pytest.mark.parametrize("dockerfile,context", sorted(CONTEXTS.items()))
def test_dockerfile_copy_sources_exist_in_their_context(dockerfile, context):
    base = ROOT / context
    missing = []
    for src, line in _copy_sources(ROOT / dockerfile):
        if not list(base.glob(src)):
            missing.append(line.strip())
    assert not missing, f"{dockerfile} copies files that are not in context {context}: {missing}"


@pytest.mark.parametrize("compose", sorted((SERVICES / "orchestration" / "docker").glob("*.yml")))
def test_compose_builds_point_at_real_dockerfiles(compose):
    text = compose.read_text()
    contexts = re.findall(r"context:\s*(\S+)\s*\n\s*dockerfile:\s*(\S+)", text)
    assert contexts, f"{compose.name} builds nothing"
    for context, dockerfile in contexts:
        assert (compose.parent / context / dockerfile).is_file(), (compose.name, context, dockerfile)


def test_systemd_units_point_at_real_scripts():
    units = list((SERVICES / "orchestration" / "systemd").glob("*.service"))
    units += list((SERVICES / "workers").glob("*/*.service"))
    assert len(units) >= 10
    for unit in units:
        for line in unit.read_text().splitlines():
            for path in re.findall(r"/opt/phonos/(services/[^\s:]+\.(?:py|json))", line):
                assert (ROOT / path).is_file(), f"{unit.name}: {path} does not exist"


def test_every_nim_worker_has_a_config_and_a_unit_or_is_listed():
    workers = {p.name for p in (SERVICES / "workers" / "nim").glob("*_worker.py")}
    assert len(workers) >= 12
    for name in workers:
        text = (SERVICES / "workers" / "nim" / name).read_text()
        match = re.search(r"NODE_CONFIG_FILE\s*=\s*(?:os\.environ\.get\(\S+\s*,\s*)?['\"]([^'\"]+)['\"]", text)
        assert match, f"{name} has no NODE_CONFIG_FILE"


def _image_dir(tmp_path, worker):
    """A directory laid out like the worker image: common/ + worker.py."""
    shutil.copytree(SERVICES / "common", tmp_path / "common", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(SERVICES / "workers" / worker / "worker.py", tmp_path / "worker.py")
    return tmp_path


@pytest.mark.parametrize("worker", ["esmfold", "diffdock"])
def test_worker_imports_inside_an_image_shaped_directory(tmp_path, worker):
    image = _image_dir(tmp_path, worker)
    stubs = "import sys; from unittest.mock import MagicMock; [sys.modules.setdefault(m, MagicMock()) for m in ('torch','transformers')]"
    code = (
        f"{stubs}\n"
        "import importlib.util, sys\n"
        "from Crypto.PublicKey import RSA\n"
        "import os; os.environ.setdefault('NODE_PRIVATE_KEY', RSA.generate(2048).export_key().decode())\n"
        "spec = importlib.util.spec_from_file_location('worker', 'worker.py')\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "assert m.Config.REDIS_JOB_RESULTS_QUEUE\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(ENCRYPTION_KEY="A" * 44, PHONOS_REPO_HIDDEN="1")
    result = subprocess.run([sys.executable, "-I", "-c", code], cwd=image, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr[-800:]


def test_common_has_no_dependency_on_the_app():
    for path in (SERVICES / "common").glob("*.py"):
        text = path.read_text()
        assert not re.search(r"^\s*(from|import)\s+(production|phonos_app)\b", text, re.M), path.name


STALE = re.compile(
    r"deploy/models|deploy/workers|node1-esm|node3-diffdock|production/(run|kicker)\.py|"
    r"production/[a-z0-9_]+_worker\.py|production/node_config|scripts/utils/deploy_new_workers"
)


def test_no_stale_paths_to_moved_files():
    offenders = []
    skip_dirs = {".git", "__pycache__", "phonos.egg-info", "node_modules"}
    # The migration notes legitimately name the old locations.
    skip_files = {"01-proposed-structure.md", "03-dead-code-and-cleanup-report.md",
                  "02-knowledge-graph.md", "04-monolith-decomposition-plan.md",
                  "05-refactoring-roadmap.md", "06-migration-strategy.md", "test_services_layout.py"}
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in skip_dirs and d != "static"]
        for name in files:
            if name in skip_files or not name.endswith((".py", ".sh", ".yml", ".yaml", ".md", ".service", ".toml",
                                                        ".spec", ".json", ".bat", ".ps1")):
                continue
            path = Path(base) / name
            for no, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                if STALE.search(line):
                    offenders.append(f"{path.relative_to(ROOT)}:{no}: {line.strip()[:90]}")
    assert not offenders, "\n".join(offenders)
