"""Tool of AutoEvolve episodes (see ``evolve.py``): record a result as a proposal for a person to review."""

from __future__ import annotations

from . import evolve
from .tools import ToolSpec, _schema

_ITEM = {
    "kind": {"type": "string", "enum": list(evolve.PROPOSAL_KINDS),
             "description": "finding (a fact with sources), hypothesis (testable, say how), question (an open gap), "
                            "paper (a paper worth adding), link (a relationship between two graph entities)."},
    "title": {"type": "string", "description": "One sentence, specific (entity, effect, context)."},
    "body": {"type": "string", "description": "Short explanation: what the sources say and why it matters here."},
    "about": {"type": "array", "items": {"type": "string"},
              "description": "Graph keys this concerns, e.g. protein:P00533, compound:CID2244, job:ab12."},
    "refs": {"type": "array", "items": {"type": "string"},
             "description": "Sources your tools returned: PMID:…, DOI:…, NCT…, job:…, UniProt:…"},
}

EVOLVE_SPECS = [
    ToolSpec(
        "evolve_propose",
        "AutoEvolve only: record what this background episode found as proposals (max 5 per call). Each becomes an "
        "inbox item and a proposed node in the project graph, linked to the `about` entities; a person accepts or "
        "rejects it. Cite only sources that appeared in tool results.",
        _schema({**_ITEM, "items": {"type": "array", "items": {"type": "object", "properties": _ITEM},
                                    "description": "Several proposals at once (instead of the single fields)."}}, []),
        evolve.tool_evolve_propose, "Evolve", mutates=True),
]
