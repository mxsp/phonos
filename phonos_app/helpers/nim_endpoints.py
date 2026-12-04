"""Re-export of the standalone resolver (``production/nim_endpoints.py``).

The logic lives under ``production/`` so worker processes can use it without
importing ``phonos_app`` (which boots the whole Flask application).
"""
from production.nim_endpoints import (  # noqa: F401
    CLOUD_BASE,
    auth_headers,
    is_nvidia_url,
    key_missing,
    nim_url,
    post_read_timeout,
    reset_cache,
    upstream_key,
)
