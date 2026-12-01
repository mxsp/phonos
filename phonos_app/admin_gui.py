"""Phonos Server Admin — small desktop GUI for the machine that runs the server.

Run on the server itself (Linux desktop, WSLg, or over ``ssh -X``)::

    phonos admin-gui                 # Production instance (default)
    phonos admin-gui --mode playground

It talks to the local database directly (no login needed — whoever can run this
on the server already has full access to the data directory) and lets you:

* create an admin account or reset an admin password (also unlocks/enables it)
* set, test and remove the NVIDIA NIM, Wolfram and IBM Quantum API keys
* see the addresses other computers use to reach the server

Changes to API keys are picked up by a running server on its next restart
(Server Settings → Updates & Instance → Restart server), or immediately when
saved from the web UI instead.
"""
from __future__ import annotations

import argparse
import secrets
import string
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PROVIDERS = [
    ("nvidia-nim", "NVIDIA NIM / BioNeMo", "nvapi-…", None),
    ("wolfram", "Wolfram Engine / Cloud", "Wolfram license or API key", None),
    ("ibm-cloud", "IBM Cloud / IBM Quantum", "IBM Cloud API key", "instance_crn"),
]


class AdminBackend:
    """Database operations used by the GUI (kept free of tkinter so they can be tested)."""

    def __init__(self, mode: str = "production", data_dir: str = "") -> None:
        from . import launcher

        base_dir = Path(data_dir).expanduser().resolve() if data_dir else launcher._default_base_dir()
        self.mode = mode
        self.data_dir = launcher._mode_data_dir(base_dir, mode)
        launcher._configure_env_before_import(mode, self.data_dir)
        launcher._ensure_sys_path()
        from production.main import app, ensure_database

        ensure_database()
        self.app = app
        self.port = launcher.PLAYGROUND_PORT if mode == "playground" else launcher.PRODUCTION_PORT

    # ------------------------------------------------------------------ helpers
    def _db(self):
        from .helpers.database import get_db
        from .helpers.lab_accounts import ensure_lab_accounts_schema

        db = get_db()
        ensure_lab_accounts_schema(db)
        return db

    @staticmethod
    def _row(r: Any) -> Dict[str, Any]:
        return dict(r) if isinstance(r, dict) else {k: r[k] for k in r.keys()}

    # ------------------------------------------------------------------ accounts
    def list_admins(self) -> List[Dict[str, Any]]:
        with self.app.app_context():
            rows = self._db().execute(
                "SELECT id, username, is_active FROM users WHERE is_admin = 1 OR system_role = 'admin' ORDER BY username"
            ).fetchall()
            return [self._row(r) for r in rows]

    def set_admin(self, username: str, password: str) -> str:
        """Create ``username`` as admin, or make it admin and reset its password. Returns a status message."""
        import bcrypt

        from .helpers.lab_accounts import (
            ROLE_ADMIN,
            check_password_strength,
            create_local_account,
            ensure_default_lab_team,
            normalize_username,
            record_account_audit,
        )
        from .helpers.persistent_auth import revoke_all_remember_tokens, revoke_all_trust_devices

        uname = normalize_username(username)
        with self.app.app_context():
            db = self._db()
            row = db.execute("SELECT id FROM users WHERE LOWER(username) = %s", (uname,)).fetchone()
            if not row:
                acct = create_local_account(
                    db, username=uname, password=password, system_role=ROLE_ADMIN,
                    legal_name=uname, actor="admin-gui",
                )
                ensure_default_lab_team(db, acct["id"])
                db.commit()
                return f"Admin account '{uname}' created."
            uid = int(self._row(row)["id"])
            check_password_strength(password, username=uname)
            hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt())
            db.execute("UPDATE user_credentials SET password = %s, email_verified = 1 WHERE user_id = %s", (hashed, uid))
            db.execute("UPDATE users SET system_role = %s, is_admin = 1, is_active = 1 WHERE id = %s", (ROLE_ADMIN, uid))
            db.execute("DELETE FROM account_lockouts WHERE LOWER(username) = %s", (uname,))
            revoke_all_remember_tokens(db, uid)
            revoke_all_trust_devices(db, uid)
            record_account_audit(db, "admin-gui", "account_password_reset", uid, {"username": uname, "admin": True})
            db.commit()
            return f"Password for '{uname}' updated. The account is an active admin and was signed out everywhere."

    # ------------------------------------------------------------------ keys
    def provider_status(self) -> Dict[str, Dict[str, Any]]:
        from .helpers.model_providers import list_providers_public

        with self.app.app_context():
            return {p["id"]: p for p in list_providers_public(self._db())}

    def save_key(self, provider_id: str, api_key: str = "", extra: Optional[str] = None, clear: bool = False) -> str:
        from .helpers.model_providers import save_instance_provider

        with self.app.app_context():
            save_instance_provider(
                self._db(), provider_id,
                api_key=(api_key or None), clear_key=clear,
                extra_config={"instance_crn": extra} if extra is not None else None,
            )
        return "Key removed." if clear else "Key saved (encrypted)."

    def test_key(self, provider_id: str, api_key: str = "") -> Dict[str, Any]:
        from .helpers.model_providers import record_test_result, test_provider_connection

        with self.app.app_context():
            db = self._db()
            res = test_provider_connection(provider_id, db=db, raw_key=api_key or None)
            if not api_key:
                record_test_result(db, provider_id, res)
            return res

    # ------------------------------------------------------------------ network
    def urls(self) -> List[str]:
        from .helpers.lab_accounts import local_lan_ips
        from .helpers.tls import https_enabled

        scheme = "https" if https_enabled() else "http"
        return [f"{scheme}://127.0.0.1:{self.port}"] + [f"{scheme}://{ip}:{self.port}" for ip in local_lan_ips()]


def generate_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    alphabet = "".join(c for c in alphabet if c not in "Il1O0o")
    raw = "".join(secrets.choice(alphabet) for _ in range(length))
    return f"{raw[:6]}-{raw[6:11]}-{raw[11:]}"


def run_gui(backend: AdminBackend) -> int:  # pragma: no cover - interactive
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title(f"Phonos Server Admin — {backend.mode}")
    root.geometry("640x520")
    root.minsize(560, 460)
    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")
    style.configure("Head.TLabel", font=("TkDefaultFont", 13, "bold"))
    style.configure("Muted.TLabel", foreground="#666")
    style.configure("Ok.TLabel", foreground="#0a7f4f")
    style.configure("Err.TLabel", foreground="#b42318")

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=10, pady=10)

    # ---------------- Admin tab ----------------
    tab_admin = ttk.Frame(nb, padding=16)
    nb.add(tab_admin, text="Admin account")
    ttk.Label(tab_admin, text="Admin account", style="Head.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
    ttk.Label(
        tab_admin, style="Muted.TLabel", wraplength=560, justify="left",
        text="Create a new admin, or enter an existing username to reset its password. "
             "The account is unlocked, enabled and given the admin role.",
    ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 14))

    admins = backend.list_admins()
    ttk.Label(tab_admin, text="Username").grid(row=2, column=0, sticky="w", pady=4)
    v_user = tk.StringVar(value=(admins[0]["username"] if admins else "admin"))
    cb_user = ttk.Combobox(tab_admin, textvariable=v_user, values=[a["username"] for a in admins], width=32)
    cb_user.grid(row=2, column=1, sticky="we", pady=4)

    ttk.Label(tab_admin, text="New password").grid(row=3, column=0, sticky="w", pady=4)
    v_pw1 = tk.StringVar()
    e_pw1 = ttk.Entry(tab_admin, textvariable=v_pw1, show="•", width=34)
    e_pw1.grid(row=3, column=1, sticky="we", pady=4)
    ttk.Label(tab_admin, text="Repeat").grid(row=4, column=0, sticky="w", pady=4)
    v_pw2 = tk.StringVar()
    e_pw2 = ttk.Entry(tab_admin, textvariable=v_pw2, show="•", width=34)
    e_pw2.grid(row=4, column=1, sticky="we", pady=4)

    v_show = tk.BooleanVar(value=False)

    def toggle_show() -> None:
        ch = "" if v_show.get() else "•"
        e_pw1.configure(show=ch)
        e_pw2.configure(show=ch)

    def gen() -> None:
        pw = generate_password()
        v_pw1.set(pw)
        v_pw2.set(pw)
        v_show.set(True)
        toggle_show()
        root.clipboard_clear()
        root.clipboard_append(pw)
        lbl_admin.configure(text="Generated password copied to clipboard.", style="Muted.TLabel")

    ttk.Button(tab_admin, text="Generate", command=gen).grid(row=3, column=2, padx=(8, 0))
    ttk.Checkbutton(tab_admin, text="Show password", variable=v_show, command=toggle_show).grid(row=5, column=1, sticky="w", pady=4)

    lbl_admin = ttk.Label(tab_admin, text="", wraplength=560, justify="left")
    lbl_admin.grid(row=7, column=0, columnspan=3, sticky="w", pady=(10, 0))

    def save_admin() -> None:
        if v_pw1.get() != v_pw2.get():
            lbl_admin.configure(text="The two passwords do not match.", style="Err.TLabel")
            return
        try:
            msg = backend.set_admin(v_user.get().strip(), v_pw1.get())
        except Exception as exc:  # noqa: BLE001 - show validation errors to the user
            lbl_admin.configure(text=str(exc), style="Err.TLabel")
            return
        lbl_admin.configure(text=msg, style="Ok.TLabel")
        v_pw1.set("")
        v_pw2.set("")
        cb_user.configure(values=[a["username"] for a in backend.list_admins()])

    ttk.Button(tab_admin, text="Save admin", command=save_admin).grid(row=6, column=1, sticky="w", pady=(10, 0))
    tab_admin.columnconfigure(1, weight=1)

    # ---------------- Keys tab ----------------
    tab_keys = ttk.Frame(nb, padding=16)
    nb.add(tab_keys, text="API keys")
    ttk.Label(tab_keys, text="Server API keys", style="Head.TLabel").grid(row=0, column=0, columnspan=4, sticky="w")
    ttk.Label(
        tab_keys, style="Muted.TLabel", wraplength=580, justify="left",
        text="Stored encrypted and used by every user of this server. Restart the server after changing keys here.",
    ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 10))

    status = backend.provider_status()
    rows: Dict[str, Dict[str, Any]] = {}
    r = 2
    for pid, label, placeholder, extra_field in PROVIDERS:
        box = ttk.LabelFrame(tab_keys, text=label, padding=10)
        box.grid(row=r, column=0, columnspan=4, sticky="we", pady=6)
        st = status.get(pid, {})
        state_txt = ("From environment " + st.get("env_var", "")) if st.get("key_source") == "environment" else (
            f"Stored {st.get('key_hint', '')}" if st.get("has_key") else "Not set")
        lbl_state = ttk.Label(box, text=state_txt, style="Muted.TLabel")
        lbl_state.grid(row=0, column=0, columnspan=4, sticky="w")
        v_key = tk.StringVar()
        ent = ttk.Entry(box, textvariable=v_key, show="•", width=44)
        ent.grid(row=1, column=0, sticky="we", pady=4)
        v_extra = None
        if extra_field:
            ttk.Label(box, text="Instance CRN (optional)").grid(row=2, column=0, sticky="w")
            v_extra = tk.StringVar(value=(st.get("extra") or {}).get(extra_field, ""))
            ttk.Entry(box, textvariable=v_extra, width=44).grid(row=3, column=0, sticky="we", pady=(0, 4))
        lbl_res = ttk.Label(box, text="", wraplength=540, justify="left")
        lbl_res.grid(row=4, column=0, columnspan=4, sticky="w")

        def make_handlers(pid=pid, v_key=v_key, v_extra=v_extra, lbl_res=lbl_res, lbl_state=lbl_state):
            def refresh_state() -> None:
                s = backend.provider_status().get(pid, {})
                lbl_state.configure(text=("From environment " + s.get("env_var", "")) if s.get("key_source") == "environment"
                                    else (f"Stored {s.get('key_hint', '')}" if s.get("has_key") else "Not set"))

            def save() -> None:
                try:
                    msg = backend.save_key(pid, v_key.get().strip(), v_extra.get().strip() if v_extra else None)
                except Exception as exc:  # noqa: BLE001
                    lbl_res.configure(text=str(exc), style="Err.TLabel")
                    return
                v_key.set("")
                refresh_state()
                lbl_res.configure(text=msg, style="Ok.TLabel")

            def test() -> None:
                lbl_res.configure(text="Testing…", style="Muted.TLabel")
                root.update_idletasks()
                res = backend.test_key(pid, v_key.get().strip())
                ok = bool(res.get("ok"))
                txt = ("✓ " + str(res.get("detail") or "Connected")) if ok else ("✗ " + str(res.get("error") or "Failed"))
                if res.get("latency_ms") is not None:
                    txt += f" · {res['latency_ms']} ms"
                lbl_res.configure(text=txt, style="Ok.TLabel" if ok else "Err.TLabel")

            def clear() -> None:
                if not messagebox.askyesno("Remove key", f"Remove the stored key for {pid}?"):
                    return
                lbl_res.configure(text=backend.save_key(pid, clear=True), style="Ok.TLabel")
                refresh_state()

            return save, test, clear

        h_save, h_test, h_clear = make_handlers()
        ttk.Button(box, text="Save", command=h_save).grid(row=1, column=1, padx=(8, 0))
        ttk.Button(box, text="Test", command=h_test).grid(row=1, column=2, padx=(4, 0))
        ttk.Button(box, text="Remove", command=h_clear).grid(row=1, column=3, padx=(4, 0))
        box.columnconfigure(0, weight=1)
        rows[pid] = {"key": v_key}
        r += 1
    tab_keys.columnconfigure(0, weight=1)

    # ---------------- Server tab ----------------
    tab_srv = ttk.Frame(nb, padding=16)
    nb.add(tab_srv, text="Server")
    ttk.Label(tab_srv, text="Server addresses", style="Head.TLabel").pack(anchor="w")
    ttk.Label(tab_srv, style="Muted.TLabel", text="Other computers in your network open one of these in their browser:").pack(anchor="w", pady=(2, 8))
    for url in backend.urls():
        fr = ttk.Frame(tab_srv)
        fr.pack(fill="x", pady=2)
        ent = ttk.Entry(fr, width=40)
        ent.insert(0, url)
        ent.configure(state="readonly")
        ent.pack(side="left", fill="x", expand=True)

        def cp(u=url) -> None:
            root.clipboard_clear()
            root.clipboard_append(u)

        ttk.Button(fr, text="Copy", command=cp).pack(side="left", padx=(6, 0))
    ttk.Label(tab_srv, text=f"Data folder: {backend.data_dir}", style="Muted.TLabel", wraplength=580).pack(anchor="w", pady=(16, 2))
    ttk.Label(tab_srv, style="Muted.TLabel", wraplength=580, justify="left",
              text="Start the server:  phonos production   (add --https for encrypted connections)\n"
                   "Everything else (users, endpoints, network rules, health) is in the web UI under Server Settings.").pack(anchor="w")

    ttk.Button(root, text="Close", command=root.destroy).pack(anchor="e", padx=10, pady=(0, 10))
    root.mainloop()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="phonos admin-gui", description="Phonos Server Admin GUI")
    p.add_argument("--mode", choices=("production", "playground"), default="production")
    p.add_argument("--data-dir", default="")
    args = p.parse_args(argv)
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter is not installed. On Debian/Ubuntu run:  sudo apt install python3-tk", file=sys.stderr)
        return 1
    backend = AdminBackend(args.mode, args.data_dir)
    try:
        return run_gui(backend)
    except Exception as exc:  # noqa: BLE001
        if "display" in str(exc).lower():
            print("No graphical display found. Run this on the server's desktop, with WSLg, or via `ssh -X`.\n"
                  "Without a display use the CLI:  phonos accounts passwd <user>", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    sys.exit(main())
