"""The MSA search is asked for again when the worker fails on it.

The GPU prefilter behind the MMseqs worker fails on roughly a quarter of calls,
and it fails within seconds. Without a retry a single failure costs the run its
whole alignment: the pipeline falls back to the query sequence alone, every
conservation tier below it is then built on nothing, and the run still reports
as completed. These tests pin the retry and what it records.
"""

import base64
import gzip
import json
import unittest
import uuid
from contextlib import contextmanager
from pathlib import Path

from pipeline_mcp import pipeline as pipeline_module
from pipeline_mcp.models import PipelineRequest
from pipeline_mcp.pipeline import PipelineRunner


QUERY_FASTA = ">target\nMKIAYLLSGG\n"


def _a3m_b64(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii")


class FakeMMseqs:
    """A worker that fails a set number of times before answering."""

    def __init__(self, *, failures: int = 0, error: Exception | None = None):
        self.remaining_failures = int(failures)
        self.error = error or RuntimeError(
            "Command failed exit=1: CUDA error: an illegal memory access "
            "was encountered : /work/lib/libmarv/src/dbbatching.cuh, line 69"
        )
        self.calls = 0

    def search(self, **kwargs):
        self.calls += 1
        if self.remaining_failures > 0:
            self.remaining_failures -= 1
            raise self.error
        return {
            "tsv": "target\thit1\t1\t10\tMKIAYLLSGG\tMKIAYLLSGG\t1e-30\t100\t1.0\t10\n",
            "a3m_gz_b64": _a3m_b64(">target\nMKIAYLLSGG\n>hit1\nMKIAYLLSGA\n"),
            "hit_count": 1,
        }


@contextmanager
def _tmpdir():
    base = Path(__file__).resolve().parent / "_tmp"
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"msa_retry_{uuid.uuid4().hex}"
    path.mkdir(parents=True, exist_ok=True)
    yield path


class TestMsaSearchRetry(unittest.TestCase):
    def setUp(self):
        # The delay is there for a real worker; the tests must not wait on it.
        self._delay = pipeline_module.MSA_SEARCH_RETRY_DELAY_S
        pipeline_module.MSA_SEARCH_RETRY_DELAY_S = 0.0

    def tearDown(self):
        pipeline_module.MSA_SEARCH_RETRY_DELAY_S = self._delay

    def _run_get_msa(self, tmp, mmseqs):
        runner = PipelineRunner(
            output_root=str(tmp / "outputs"),
            mmseqs=mmseqs,
            proteinmpnn=None,
            soluprot=None,
            af2=None,
        )
        msa_dir = tmp / "msa"
        msa_dir.mkdir(parents=True, exist_ok=True)
        request = PipelineRequest(target_fasta=QUERY_FASTA, target_pdb="")
        return runner._get_msa(QUERY_FASTA, msa_dir, request), msa_dir

    def test_a_transient_failure_does_not_lose_the_alignment(self):
        with _tmpdir() as tmp:
            mmseqs = FakeMMseqs(failures=1)
            (tsv, a3m), msa_dir = self._run_get_msa(tmp, mmseqs)
            self.assertEqual(mmseqs.calls, 2)
            self.assertIn("hit1", tsv)
            self.assertIn("hit1", a3m)
            self.assertTrue((msa_dir / "result.a3m").exists())

    def test_the_retry_is_recorded_so_a_flaky_worker_is_visible(self):
        with _tmpdir() as tmp:
            (_result, msa_dir) = self._run_get_msa(tmp, FakeMMseqs(failures=2))
            meta = json.loads((msa_dir / "request_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["search_attempts"], 3)
            self.assertEqual(len(meta["search_failures"]), 2)
            self.assertIn("attempt 1:", meta["search_failures"][0])
            self.assertIn("dbbatching", meta["search_failures"][0])

    def test_a_clean_search_records_no_attempt_history(self):
        with _tmpdir() as tmp:
            mmseqs = FakeMMseqs(failures=0)
            (_result, msa_dir) = self._run_get_msa(tmp, mmseqs)
            self.assertEqual(mmseqs.calls, 1)
            meta = json.loads((msa_dir / "request_meta.json").read_text(encoding="utf-8"))
            self.assertNotIn("search_attempts", meta)
            self.assertNotIn("search_failures", meta)

    def test_a_worker_that_never_recovers_still_raises(self):
        with _tmpdir() as tmp:
            mmseqs = FakeMMseqs(failures=99)
            with self.assertRaises(RuntimeError):
                self._run_get_msa(tmp, mmseqs)
            self.assertEqual(mmseqs.calls, pipeline_module.MSA_SEARCH_ATTEMPTS)

    def test_a_refused_request_is_not_repeated(self):
        # ValueError means the client itself refused the arguments, so asking
        # again would only repeat the same refusal and delay the real error.
        with _tmpdir() as tmp:
            mmseqs = FakeMMseqs(failures=99, error=ValueError("max_seqs must be positive"))
            with self.assertRaises(ValueError):
                self._run_get_msa(tmp, mmseqs)
            self.assertEqual(mmseqs.calls, 1)


if __name__ == "__main__":
    unittest.main()
