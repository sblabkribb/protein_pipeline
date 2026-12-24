"""A search still runs when no gpuserver answers.

The gpuserver holds the 66GB target DB on a card other people also use, so it
is meant to be taken down when they need the room, and it does not survive a
reboot. Without a fallback every search would then wait out
--gpu-server-wait-timeout and fail, the MSA retry would spend three of those on
the same cause, and the run would silently continue on the query sequence
alone. These tests pin the fallback and its limits.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "deploy" / "gpu")
)

import mmseqs_http_worker as worker  # noqa: E402


QUERY_FASTA = ">target\nMKIAYLLSGG\n"

GPUSERVER_FAILURE = RuntimeError(
    "Command failed exit=1: mmseqs easy-search ...\n"
    "stdout:\nWaiting for `gpuserver`\n.....\nstderr:\n"
)


class _RunRecorder:
    """Stands in for _run, recording commands and failing the ones asked for."""

    def __init__(self, *, fail_with=None, fail_on_gpu_server=True):
        self.commands: list[list[str]] = []
        self.fail_with = fail_with
        self.fail_on_gpu_server = fail_on_gpu_server

    def __call__(self, cmd, **_kwargs):
        self.commands.append(list(cmd))
        if self.fail_with is not None:
            uses_server = "--gpu-server" in cmd
            if uses_server or not self.fail_on_gpu_server:
                raise self.fail_with
        # easy-search writes its hits to the file named after the result path.
        Path(cmd[4]).parent.mkdir(parents=True, exist_ok=True)
        Path(cmd[4]).write_text(
            "target\thit1\t1\t10\tMKIAYLLSGG\tMKIAYLLSGG\t1e-30\t100\t1.0\t10\n",
            encoding="utf-8",
        )
        return ""


class MmseqsGpuServerFallbackTest(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["MMSEQS_USE_GPU"] = "1"
        os.environ["MMSEQS_USE_GPU_SERVER"] = "1"
        os.environ["MMSEQS_GPU_SERVER_WAIT_S"] = "30"
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(worker, "_tmp_root", lambda: tmp))
        self.enterContext(patch.object(worker, "_mmseqs_bin", lambda: "/bin/mmseqs"))
        self.enterContext(
            patch.object(worker, "_ensure_db", lambda *a, **k: Path("/db/uniref90_gpu"))
        )
        # Most tests describe a host where a gpuserver is up; the ones about a
        # dead one say so themselves.
        self.enterContext(patch.object(worker, "_gpuserver_running", lambda: True))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def _search(self, recorder):
        with patch.object(worker, "_run", recorder):
            return worker._handle_search({"query_fasta": QUERY_FASTA}, "job1")

    def test_a_healthy_gpuserver_is_used_and_nothing_runs_twice(self):
        rec = _RunRecorder()
        out = self._search(rec)
        self.assertEqual(len(rec.commands), 1)
        self.assertIn("--gpu-server", rec.commands[0])
        self.assertIn("30", rec.commands[0])
        self.assertEqual(out["hit_count"], 1)

    def test_a_missing_gpuserver_falls_back_instead_of_losing_the_search(self):
        rec = _RunRecorder(fail_with=GPUSERVER_FAILURE)
        out = self._search(rec)
        self.assertEqual(len(rec.commands), 2)
        self.assertIn("--gpu-server", rec.commands[0])
        # The second run is the plain GPU search: still on the card, no server.
        self.assertNotIn("--gpu-server", rec.commands[1])
        self.assertIn("--gpu", rec.commands[1])
        self.assertEqual(out["hit_count"], 1)

    def test_any_other_failure_is_raised_rather_than_retried(self):
        # Retrying a real failure a slower way would hide what went wrong.
        cuda = RuntimeError(
            "Command failed exit=1: CUDA error: an illegal memory access was "
            "encountered : /work/lib/libmarv/src/dbbatching.cuh, line 69"
        )
        rec = _RunRecorder(fail_with=cuda)
        with self.assertRaises(RuntimeError):
            self._search(rec)
        self.assertEqual(len(rec.commands), 1)

    def test_the_fallback_also_fails_when_the_plain_search_fails(self):
        rec = _RunRecorder(fail_with=GPUSERVER_FAILURE, fail_on_gpu_server=False)
        with self.assertRaises(RuntimeError):
            self._search(rec)
        self.assertEqual(len(rec.commands), 2)

    def test_the_setting_off_means_no_server_argument_at_all(self):
        os.environ["MMSEQS_USE_GPU_SERVER"] = "0"
        rec = _RunRecorder()
        self._search(rec)
        self.assertEqual(len(rec.commands), 1)
        self.assertNotIn("--gpu-server", rec.commands[0])

    def test_no_gpuserver_process_means_the_search_never_asks_for_one(self):
        # A gpuserver killed without cleaning up leaves its /dev/shm segment
        # behind, and mmseqs waits on that segment forever rather than timing
        # out. Seeing no process is what keeps the search off that path: one
        # plain GPU run, no server argument, nothing to hang on.
        with patch.object(worker, "_gpuserver_running", lambda: False):
            rec = _RunRecorder()
            out = self._search(rec)
        self.assertEqual(len(rec.commands), 1)
        self.assertNotIn("--gpu-server", rec.commands[0])
        self.assertIn("--gpu", rec.commands[0])
        self.assertEqual(out["hit_count"], 1)

    def test_a_wedged_pgrep_still_lets_the_search_run(self):
        # If we cannot ask the process table, the search should go ahead on the
        # server path: the timeout and the fallback are still behind it.
        def boom(*_a, **_k):
            raise OSError("pgrep missing")

        with patch.object(worker.subprocess, "run", boom):
            self.assertTrue(worker._gpuserver_running())

    def test_missing_gpuserver_is_told_apart_from_other_failures(self):
        self.assertTrue(worker._is_missing_gpuserver(GPUSERVER_FAILURE))
        self.assertTrue(
            worker._is_missing_gpuserver(TimeoutError("Waiting for `gpuserver`"))
        )
        self.assertFalse(worker._is_missing_gpuserver(RuntimeError("CUDA error")))


if __name__ == "__main__":
    unittest.main()
