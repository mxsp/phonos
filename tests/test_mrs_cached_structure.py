"""A repeated AlphaFold2 / Boltz-2 job must come back with its structure.

The worker sends the metadata JSON as the main output and the structure next to
it (``structure_content`` / ``structure_filename`` / ``structure_format``). The
MRS result cache used to keep only the JSON, so every repeated identical job
ended up with a ``*.pdb.json`` and nothing the 3D viewer could open.
"""
from unittest.mock import patch

from production.mrs_service import processors


def _cached_alphafold2_result():
    return {
        "output_path": "/tmp/job.pdb.json",
        "output_filename": "job.pdb.json",
        "output_file_content": '{"plddt": 91.2}',
        "structure_content": "ATOM      1  N   MET A   1      11.104  13.207   2.100  1.00 90.00           N\nEND\n",
        "structure_filename": "job.pdb",
        "structure_format": "pdb",
        "artifacts": [],
        "execution_time": 12,
        "metrics": {"plddt": 91.2},
    }


def test_a_cache_hit_forwards_the_structure_next_to_the_json():
    published = {}

    def _publish(job_id, status, message, data=None):
        published.update(job_id=job_id, status=status, data=data)

    job_data = {"model": "alphafold2", "params": {"sequence": "MKTAYIAKQR"}}
    with patch.object(processors, "publish_job_status", _publish), \
            patch.object(processors, "record_job_metrics"):
        processors._resolve_cached_result("job-cache-1", job_data, _cached_alphafold2_result())

    assert published["status"] == "completed"
    data = published["data"]
    assert data["cached"] is True
    assert data["output_filename"] == "job.pdb.json"
    assert data["structure_filename"] == "job.pdb"
    assert data["structure_format"] == "pdb"
    assert data["structure_content"].startswith("ATOM")


def test_a_cache_hit_without_a_structure_stays_valid():
    """Models that send no structure (most of them) must not break."""
    cached = {"output_path": "/tmp/out.json", "output_file_content": "{}", "execution_time": 1}
    published = {}

    def _publish(job_id, status, message, data=None):
        published.update(data=data)

    with patch.object(processors, "publish_job_status", _publish), \
            patch.object(processors, "record_job_metrics"):
        processors._resolve_cached_result("job-cache-2", {"model": "type-0", "params": {}}, cached)

    assert published["data"]["output_filename"] == "out.json"
    assert published["data"]["structure_content"] is None
