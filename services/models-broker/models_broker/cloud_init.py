"""cloud-init for a GPU VM: install Docker, start the model container, run the agent.

Nebius GPU images (``ubuntu24.04-cuda13.0``) ship the NVIDIA driver and Container
Toolkit but no Docker Engine, so it is installed from Ubuntu's archive. The model port
is bound to 127.0.0.1 only; the VM exposes nothing. No SSH users are created.

The agent runs as a systemd unit so the SIGTERM Nebius sends before preemption reaches
it. Never power the VM off from inside: Nebius treats that as a failure and reboots it;
the relay deletes the VM through the API instead.
"""
from __future__ import annotations

import json
import os
import shlex
from typing import Dict

_PKG = os.path.dirname(os.path.abspath(__file__))


def _indent(text: str, n: int = 6) -> str:
    pad = " " * n
    return "\n".join(pad + line for line in text.splitlines())


def render(image: str, agent_env: Dict[str, str]) -> str:
    with open(os.path.join(_PKG, "agent.py"), encoding="utf-8") as f:
        agent_src = f.read()
    with open(os.path.join(_PKG, "crypto.py"), encoding="utf-8") as f:
        crypto_src = f.read()
    env_file = "\n".join(f"{k}={v}" for k, v in agent_env.items())
    unit = "\n".join([
        "[Unit]", "Description=Phonos job agent", "After=docker.service phonos-model.service",
        "[Service]", "Type=simple", "EnvironmentFile=/opt/phonos/agent.env",
        "ExecStart=/usr/bin/python3 /opt/phonos/agent.py", "KillSignal=SIGTERM", "TimeoutStopSec=50",
        "Restart=no", "[Install]", "WantedBy=multi-user.target",
    ])
    img = shlex.quote(image)
    return "\n".join([
        "#cloud-config",
        "package_update: true",
        "packages: [docker.io, python3-cryptography]",
        "write_files:",
        "  - path: /opt/phonos/agent.py",
        "    permissions: '0644'",
        "    content: |",
        _indent(agent_src),
        "  - path: /opt/phonos/crypto.py",
        "    permissions: '0644'",
        "    content: |",
        _indent(crypto_src),
        "  - path: /opt/phonos/agent.env",
        "    permissions: '0600'",
        "    content: |",
        _indent(env_file),
        "  - path: /etc/systemd/system/phonos-agent.service",
        "    permissions: '0644'",
        "    content: |",
        _indent(unit),
        "runcmd:",
        "  - [sh, -c, 'nvidia-ctk runtime configure --runtime=docker && systemctl restart docker']",
        f"  - [sh, -c, {json.dumps('docker pull ' + img)}]",
        f"  - [sh, -c, {json.dumps('docker run -d --name phonos-model --restart unless-stopped --gpus all -p 127.0.0.1:8000:8000 -v /var/cache/phonos:/cache ' + img)}]",
        "  - [systemctl, daemon-reload]",
        "  - [systemctl, start, phonos-agent.service]",
        "",
    ])
