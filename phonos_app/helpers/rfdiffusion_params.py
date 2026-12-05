"""Turn an RFdiffusion (type-12) submission into the params the worker reads.

Both job submission routes (the dashboard's ``/submit_job`` in ``routes/api.py`` and
the project API in ``routes/api_jobs.py``) use this, so the two cannot drift apart again.
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

# Keys this builder owns: raw custom params must not overwrite them afterwards.
HANDLED_KEYS = frozenset({
    'input_pdb', 'input_pdb_content', 'pdb_id', 'input_source', 'contigs', 'hotspot_res',
    'diffusion_steps', 'num_designs', 'noise_scale', 'partial_T',
})

# Custom params a card sends besides its declared fields; the field whitelist keeps them.
EXTRA_CUSTOM_PARAMS = ('input_pdb_content',)

MAX_DESIGNS = 8


def looks_like_pdb(content: Any) -> bool:
    if not isinstance(content, str) or not content.strip():
        return False
    head = content[:2000].upper()
    return any(tag in head for tag in ('ATOM  ', 'HETATM', 'HEADER', 'REMARK', 'CRYST1', 'MODEL '))


def has_atom_records(content: str) -> bool:
    return any(line.startswith(('ATOM', 'HETATM')) for line in content.splitlines())


def parse_hotspots(raw: Any) -> list:
    """``"A50, A51"`` or ``["A50", "A51"]`` -> ``["A50", "A51"]``."""
    if isinstance(raw, str):
        parts = raw.replace(';', ',').replace(' ', ',').split(',')
    elif isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = []
    return [p.strip().upper() for p in parts if p and p.strip()]


def pdb_from_inputs(custom_params: Dict[str, Any], sequence_value: Any) -> Tuple[str, str]:
    """The input structure and where it came from (RCSB fetch, uploaded file, or raw text)."""
    content = custom_params.get('input_pdb_content')
    if isinstance(content, str) and content.strip():
        return content.strip(), 'custom_params.input_pdb_content'
    if looks_like_pdb(sequence_value):
        return sequence_value.strip(), 'sequence_value'
    raw = custom_params.get('input_pdb')
    if looks_like_pdb(raw):
        return raw.strip(), 'custom_params.input_pdb'
    return '', 'none'


def build_params(custom_params: Dict[str, Any], sequence_value: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """``(params, None)`` on success, ``(None, error message)`` when the input is unusable."""
    custom_params = custom_params or {}
    input_pdb, _source = pdb_from_inputs(custom_params, sequence_value)
    if not input_pdb:
        return None, 'RFDiffusion requires a valid PDB file or fetched PDB structure.'
    if not has_atom_records(input_pdb):
        return None, 'RFDiffusion input PDB must contain ATOM or HETATM records.'

    contigs = str(custom_params.get('contigs') or '').strip()
    if not contigs:
        return None, 'RFDiffusion requires a contig specification.'

    try:
        diffusion_steps = int(custom_params.get('diffusion_steps') or 50)
        num_designs = int(custom_params.get('num_designs') or 1)
        noise_scale = float(custom_params.get('noise_scale') if custom_params.get('noise_scale') not in (None, '') else 1.0)
    except (TypeError, ValueError):
        return None, 'RFDiffusion parameters diffusion_steps/num_designs/noise_scale are invalid.'
    if not 1 <= diffusion_steps <= 200:
        return None, 'RFDiffusion diffusion_steps must be between 1 and 200.'
    if not 1 <= num_designs <= MAX_DESIGNS:
        return None, f'RFDiffusion num_designs must be between 1 and {MAX_DESIGNS}.'
    if not 0.0 <= noise_scale <= 2.0:
        return None, 'RFDiffusion noise_scale must be between 0 and 2.'

    params: Dict[str, Any] = {
        'input_pdb': input_pdb,
        'contigs': contigs,
        'hotspot_res': parse_hotspots(custom_params.get('hotspot_res')),
        'diffusion_steps': diffusion_steps,
        'num_designs': num_designs,
        'noise_scale': noise_scale,
    }
    partial_t = custom_params.get('partial_T')
    if partial_t not in (None, ''):
        try:
            params['partial_T'] = int(partial_t)
        except (TypeError, ValueError):
            return None, 'RFDiffusion parameter partial_T must be an integer.'
        if not 1 <= params['partial_T'] <= diffusion_steps:
            return None, 'RFDiffusion partial_T must be between 1 and diffusion_steps.'
    return params, None
