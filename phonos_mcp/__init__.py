"""Phonos MCP servers: scientific Python libraries as Model Context Protocol tools.

Each module is a complete MCP server over stdio::

    python -m phonos_mcp.rdkit_server     # chemistry (RDKit)
    python -m phonos_mcp.stats_server     # statistics, curve fitting, meta-analysis (SciPy)

Phonos Copilot starts them itself (see ``phonos_app/agent/mcp_hub.py``); any other MCP client can
use them too.  The package does not import Phonos, so a server starts in a fraction of a second and
never sees the application's configuration, database or keys.

Every server is **stateless**: a tool receives all its data as arguments (structures and tables as
text, never as a path) and keeps nothing between calls.  One process can therefore serve several
projects without mixing their data.
"""

from __future__ import annotations

import importlib

#: id -> (module, label, what it is for)
BUNDLED = {
    "rdkit": ("phonos_mcp.rdkit_server", "RDKit", "Cheminformatics: molecules, libraries, SAR, reactions, 3D conformers"),
    "stats": ("phonos_mcp.stats_server", "SciPy statistics", "Tests, regression, dose-response fits, survival, "
                                                              "meta-analysis, power"),
}


def load(server_id: str):
    """The ``Server`` object of a bundled server (imports the module, not yet its scientific library)."""
    return importlib.import_module(BUNDLED[server_id][0]).server
