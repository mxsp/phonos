"""A FASTA file chosen as the input of ColabFold (AlphaFold2) or Boltz-2 must reach the worker as residues only.

Tester feedback 2026-12-19: with an uploaded FASTA file the record name (header line) was read as part of the
sequence; typing the same FASTA by hand worked. These tests submit the same file through every server path.
"""
import itertools
import json
import os
import unittest
from unittest.mock import Mock, patch

from tests.test_main import CollaborationTestCase  # noqa: E402  (also sets up the app and the test database)

SEQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
_COUNTER = itertools.count(1)
HEADER = ">sp|P0CG48|UBC_HUMAN Polyubiquitin-C OS=Homo sapiens OX=9606 GN=UBC PE=1 SV=3"


def wrapped(seq, width=60):
    return "\n".join(seq[i:i + width] for i in range(0, len(seq), width))


FILES = {
    "plain.fasta": f"{HEADER}\n{wrapped(SEQ)}\n",
    "crlf.fasta": f"{HEADER}\r\n{wrapped(SEQ)}\r\n".replace("\n", "\r\n").replace("\r\r\n", "\r\n"),
    "bom.fasta": "﻿" + f"{HEADER}\n{wrapped(SEQ)}\n",
    "short_header.fasta": f">query\n{SEQ}\n",
    "no_trailing_newline.fasta": f">query\n{SEQ}",
    "utf16.fasta": f"{HEADER}\n{wrapped(SEQ)}\n",  # stored as UTF-16 below (PowerShell, Notepad "Unicode")
    "cr_only.fasta": f"{HEADER}\n{wrapped(SEQ)}\n".replace("\n", "\r"),
    "comment.fasta": f"; hand made\n{HEADER}\n{wrapped(SEQ)}\n",
    "blank_lines.fasta": f"\n\n{HEADER}\n\n{wrapped(SEQ, 30)}\n\n",
    "indented.fasta": f"  {HEADER}\n  " + wrapped(SEQ).replace("\n", "\n  "),
    "wrapped_10.fasta": f"{HEADER}\n{wrapped(SEQ, 10)}",
    "no_header.fasta": wrapped(SEQ),
}


class FastaUploadModelsTestCase(CollaborationTestCase):

    def _post_job(self, body, name_hint):
        n = next(_COUNTER)
        user_id = self._create_direct_user_session(f"fastauser{n}")
        project_id = self._create_project_with_access_record(user_id, f"FASTA {name_hint} {n}")
        return user_id, project_id, body

    def _submit(self, user_id, project_id, body):
        with patch("phonos_app.routes.api_jobs.get_redis_connection") as get_redis, \
                patch("phonos_app.routes.api_jobs.determine_job_target_queue", return_value=None), \
                patch("phonos_app.routes.api_jobs.get_model_state", return_value=(True, True)), \
                patch.dict(os.environ, {"PHONOS_INPROCESS_JOBS": "0"}):
            redis = Mock()
            get_redis.return_value = redis
            response = self.app.post(f"/api/projects/{project_id}/jobs", json=body)
            return response, redis

    def _queued_sequence(self, response, redis, label):
        self.assertEqual(response.status_code, 202, (label, response.get_json()))
        return json.loads(redis.lpush.call_args[0][1])["params"]["sequence"]

    def test_uploaded_fasta_file_reaches_colabfold_as_residues_only(self):
        """ColabFold (AlphaFold2) reads the project file on the server."""
        for name, content in FILES.items():
            with self.subTest(name):
                user_id, project_id, _ = self._post_job(None, name)
                raw = content.encode("utf-16") if name == "utf16.fasta" else None
                file_id, path = self._create_project_file(
                    project_id, name, "" if raw else content, creator_id=user_id)
                if raw:
                    with open(path, "wb") as handle:
                        handle.write(raw)
                response, redis = self._submit(user_id, project_id,
                                               {"model": "alphafold2-re", "input_type": "file", "file_id": file_id})
                self.assertEqual(self._queued_sequence(response, redis, name), SEQ)

    def test_fasta_file_reaches_sequence_only_models_as_residues_only(self):
        """Boltz-2, OpenFold3, ESMFold and Chai-1 list only 'sequence' as input; a FASTA project file (Pandora's
        file_id) used to be refused for them with "does not support file-based inputs"."""
        for model in ("type-9", "openfold3", "esmfold", "chai1"):
            for name, content in FILES.items():
                with self.subTest(f"{model} {name}"):
                    user_id, project_id, _ = self._post_job(None, f"{model}{name}")
                    raw = content.encode("utf-16") if name == "utf16.fasta" else None
                    file_id, path = self._create_project_file(
                        project_id, name, "" if raw else content, creator_id=user_id)
                    if raw:
                        with open(path, "wb") as handle:
                            handle.write(raw)
                    response, redis = self._submit(user_id, project_id,
                                                   {"model": model, "input_type": "file", "file_id": file_id})
                    self.assertEqual(self._queued_sequence(response, redis, (model, name)), SEQ)

    def test_structure_file_is_refused_for_sequence_only_models(self):
        user_id, project_id, _ = self._post_job(None, "pdbfile")
        pdb = "ATOM      1  N   MET A   1      11.104  13.207   9.447  1.00 20.00           N\nEND\n"
        file_id, _path = self._create_project_file(project_id, "x.pdb", pdb, creator_id=user_id)
        response, _redis = self._submit(user_id, project_id, {"model": "type-9", "input_type": "file", "file_id": file_id})
        self.assertEqual(response.status_code, 400)
        self.assertIn("not a structure", response.get_json()["message"])

    def test_fasta_text_reaches_every_sequence_model_as_residues_only(self):
        """Boltz-2 takes the text of the file from the browser; typed and uploaded text must give the same sequence."""
        for model in ("alphafold2-re", "type-9", "openfold3", "esmfold", "chai1"):
            for name, content in FILES.items():
                if name == "utf16.fasta":
                    continue
                with self.subTest(f"{model} {name}"):
                    user_id, project_id, _ = self._post_job(None, f"{model}{name}")
                    response, redis = self._submit(user_id, project_id, {"model": model, "sequence": content})
                    self.assertEqual(self._queued_sequence(response, redis, (model, name)), SEQ)


if __name__ == "__main__":
    unittest.main()
