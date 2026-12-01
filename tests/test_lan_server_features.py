"""LAN server mode: key vault, NVIDIA key isolation, network rules, bind selection, lockouts, model scan."""
import datetime as dt
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app import launcher  # noqa: E402
from phonos_app.helpers import custom_endpoint_runner, model_deploy, model_providers, runtime_settings  # noqa: E402
from phonos_app.routes import api_lab_accounts  # noqa: E402
from production import nim_endpoints, vault_crypto  # noqa: E402


class SqliteDb:
    """Minimal stand-in for the app's DB wrapper (``%s`` placeholders, mapping rows)."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("%s", "?"), params)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        self.conn.rollback()


@pytest.fixture
def vault_env(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "unit-test-master-key")
    monkeypatch.delenv("PHONOS_DATA_KEYS", raising=False)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)


def test_vault_encrypts_and_round_trips(vault_env):
    sealed = model_providers.seal_secret("nvapi-secret-1234567890")
    assert sealed.startswith("pv1:") and "secret" not in sealed
    assert model_providers.open_secret(sealed) == "nvapi-secret-1234567890"


def test_vault_wrong_master_key_reads_as_missing(vault_env, monkeypatch):
    sealed = vault_crypto.seal_secret("nvapi-secret-1234567890")
    monkeypatch.setenv("ENCRYPTION_KEY", "a-different-key")
    assert vault_crypto.open_secret(sealed) == ""


def test_startup_sync_migrates_plaintext_rows(vault_env, monkeypatch):
    monkeypatch.setattr(model_providers, "_SYNCED_ENV_KEYS", set())
    model_providers._SCHEMA_DONE_CONNS.clear()
    db = SqliteDb()
    model_providers.ensure_provider_schema(db)
    db.execute("INSERT INTO phonos_model_providers (provider_id, api_key_enc) VALUES (%s, %s)",
               ("nvidia-nim", "nvapi-legacy-plaintext-0001"))
    exported = model_providers.sync_vault_to_env(db)
    stored = db.execute("SELECT api_key_enc FROM phonos_model_providers").fetchone()[0]
    assert stored.startswith("pv1:")
    assert exported == {"NVIDIA_API_KEY": "vault"}
    assert os.environ.pop("NVIDIA_API_KEY") == "nvapi-legacy-plaintext-0001"


@pytest.mark.parametrize("url,expected", [
    ("https://health.api.nvidia.com/v1/biology/meta/esmfold", True),
    ("https://api.nvcf.nvidia.com/v2/x", True),
    ("http://health.api.nvidia.com/v1", False),  # never over plain http
    ("http://192.168.1.50:8101/biology/meta/esmfold", False),
    ("https://nvidia.com.attacker.example/v1", False),
    ("https://evilnvidia.com/v1", False),
])
def test_nvidia_key_only_goes_to_nvidia(url, expected):
    assert nim_endpoints.is_nvidia_url(url) is expected
    assert bool(nim_endpoints.auth_headers(url, "nvapi-x")) is expected
    assert nim_endpoints.key_missing(url, "") is expected  # self-hosted needs no key


@pytest.mark.parametrize("url,leaks", [
    ("http://192.168.1.99:9000/predict", False),
    ("https://integrate.api.nvidia.com/v1/predict", True),
])
def test_custom_model_runner_does_not_leak_shared_key(monkeypatch, url, leaks):
    monkeypatch.setattr(custom_endpoint_runner, "resolve_nvidia_api_key", lambda user_id=None: "nvapi-shared")
    _, headers, _ = custom_endpoint_runner.build_upstream_request(
        {"worker_endpoint_url": url, "endpoint_mode": "nvidia_nim", "auth_type": "none", "model_name": "m"},
        {"sequence": "MK"},
    )
    assert ("nvapi-shared" in str(headers)) is leaks


def test_worker_modules_do_not_boot_the_web_app():
    code = ("import sys; sys.path.insert(0, 'production'); "
            "import nim_endpoints, vault_crypto, nvidia_key; "
            "bool(nvidia_key.NVIDIA_API_KEY); "
            "print('phonos_app' in sys.modules, 'flask' in sys.modules)")
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "NVIDIA_API_KEY")}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False False"


def test_allow_list_accepts_ips_and_networks(monkeypatch):
    clean = runtime_settings.normalize_allow_list("100.64.0.0/10, 203.0.113.7, nonsense")
    assert clean == "100.64.0.0/10,203.0.113.7"
    monkeypatch.setenv("PHONOS_LOCALNET_ALLOW", clean)
    assert runtime_settings.localnet_allowed("192.168.1.20")
    assert runtime_settings.localnet_allowed("100.101.102.103")
    assert runtime_settings.localnet_allowed("203.0.113.7")
    assert not runtime_settings.localnet_allowed("8.8.8.8")


@pytest.mark.parametrize("requested,env,saved,expected", [
    ("127.0.0.1", "0.0.0.0", "1", ("127.0.0.1", "command line")),
    (None, "10.0.0.5", "0", ("10.0.0.5", "environment")),
    (None, "", "0", ("127.0.0.1", "setting")),
    (None, "", "1", ("0.0.0.0", "setting")),
    (None, "", "", ("0.0.0.0", "default")),
])
def test_bind_host_precedence(monkeypatch, requested, env, saved, expected):
    monkeypatch.setenv("PHONOS_HOST", env)
    monkeypatch.setattr(launcher, "_stored_expose_lan", lambda: saved)
    assert launcher.resolve_bind_host(requested) == expected


def test_local_and_lan_flags():
    parser = launcher.build_parser()
    assert parser.parse_args(["--local"]).host == "127.0.0.1"
    assert parser.parse_args(["--lan"]).host == "0.0.0.0"
    assert parser.parse_args([]).host is None


def test_restart_command_never_repeats_reset_or_passwords(tmp_path):
    argv = launcher._restart_argv("production", 5041, tmp_path, None)
    assert "--reset" not in argv and not any("password" in a for a in argv) and "--host" not in argv


@pytest.mark.parametrize("delta_min,expected", [(10, True), (-10, False)])
def test_lockout_detected_from_sqlite_strings(delta_min, expected):
    db = SqliteDb()
    db.execute("CREATE TABLE account_lockouts (username TEXT, ip_address TEXT, locked_until TEXT)")
    until = (dt.datetime.utcnow() + dt.timedelta(minutes=delta_min)).strftime("%Y-%m-%d %H:%M:%S.%f")
    db.execute("INSERT INTO account_lockouts VALUES (%s, %s, %s)", ("alice", "10.0.0.2", until))
    assert api_lab_accounts._is_account_locked(db, "alice") is expected


def test_scan_identifies_models_by_reported_name():
    assert model_deploy.identify({"model": "ESMFold"}) == "esmfold"
    assert model_deploy.identify({"model": "DiffDock-L"}) == "diffdock"
    assert model_deploy.identify({"model": "Evo 2"}) == "evo2"
    assert model_deploy.identify({"status": "ready"}) is None


@pytest.mark.parametrize("value", ["ssh://lab@192.168.1.20", "tcp://gpu-box:2375"])
def test_docker_host_accepted(value):
    assert model_deploy._DOCKER_HOST_RE.match(value)


@pytest.mark.parametrize("value", ["ssh://lab@host;rm -rf /", "unix:///var/run/docker.sock", "ssh://host", "-H evil"])
def test_docker_host_rejected(value):
    assert not model_deploy._DOCKER_HOST_RE.match(value)
