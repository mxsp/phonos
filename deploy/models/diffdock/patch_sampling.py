"""Patch DiffDock's sampling loop so a too-aggressive crop never removes every receptor node.

Upstream ``crop_beyond`` keeps receptor residues near the current ligand position. At low step
counts (or for large multi-chain proteins) the randomized ligand can still be far away on a late
step, cropping *all* residues; the score network then raises ``ValueError: No edges and no nodes``
and the whole request returns no poses. Keep the previous graph for that step instead of feeding
an empty receptor graph.
"""
from pathlib import Path

ROOT = Path("/home/appuser/DiffDock")


def _replace(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    if new in text:
        return
    if old not in text:
        raise RuntimeError(f"DiffDock patch target not found in {path}")
    path.write_text(text.replace(old, new, 1))


sampling = ROOT / "utils" / "sampling.py"
_replace(
    sampling,
    """                    for batch in mod_complex_graph_batch:
                        crop_beyond(batch, tr_sigma * 3 + model_args.crop_beyond, model_args.all_atoms)
""",
    """                    for idx_batch, batch in enumerate(mod_complex_graph_batch):
                        before = copy.deepcopy(batch)
                        crop_beyond(batch, tr_sigma * 3 + model_args.crop_beyond, model_args.all_atoms)
                        if batch['receptor'].num_nodes == 0 and before['receptor'].num_nodes > 0:
                            mod_complex_graph_batch[idx_batch] = before
""",
)
_replace(
    sampling,
    """                        for batch in confidence_complex_graph_batch:
                            crop_beyond(batch, confidence_model_args.crop_beyond, confidence_model_args.all_atoms)
""",
    """                        for idx_batch, batch in enumerate(confidence_complex_graph_batch):
                            before = copy.deepcopy(batch)
                            crop_beyond(batch, confidence_model_args.crop_beyond, confidence_model_args.all_atoms)
                            if batch['receptor'].num_nodes == 0 and before['receptor'].num_nodes > 0:
                                confidence_complex_graph_batch[idx_batch] = before
""",
)

inference = ROOT / "inference.py"
_replace(
    inference,
    'logger.warning("Failed on", orig_complex_graph["name"], e)',
    'logger.warning("Failed on %s: %s", orig_complex_graph["name"], e)',
)
print("DiffDock sampling crop guard installed")
