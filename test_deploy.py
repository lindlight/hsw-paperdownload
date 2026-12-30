import io
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import send


class Deployment(unittest.TestCase):
    def simulate(self, branches, replies):
        uploads = []

        def ssh(command, *, stdin, stderr):
            self.assertEqual(command[-1], "deploy current")
            uploads.append(stdin.read())
            status, message = replies[len(uploads) - 1]
            return subprocess.CompletedProcess(command, status, stderr=message)

        with TemporaryDirectory() as folder, patch.dict(os.environ, RUNNER_TEMP=folder,
                GITHUB_REPOSITORY="org/app", GITHUB_SHA="current", DEPLOY_HOST="example.invalid",
                DEPLOY_PORT="22"), patch.object(subprocess, "check_output", side_effect=branches), \
                patch.object(subprocess, "run", ssh), patch.object(send.time, "sleep") as sleep, \
                patch("sys.stdout", new_callable=io.StringIO) as log, \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            Path(folder, "app.zip").write_bytes(b"release")
            code = send.send()
        self.assertEqual(uploads, [b"release"] * len(replies))
        self.assertEqual(sleep.call_count, len(branches) - 1)
        return code, log.getvalue(), errors.getvalue()

    def test_installed_receiver_lock_timeout_then_success(self):
        failure = (1, b"Traceback ...\nsubprocess.CalledProcessError: Command "
                      b"'['flock', '-w', '900', '3']' returned non-zero exit status 1.\n")
        code, log, _ = self.simulate(["current", "current"], [failure, (0, b"")])
        self.assertEqual(code, 0)
        self.assertIn("::warning::", log)

    def test_new_commit_supersedes_retry(self):
        code, log, _ = self.simulate(["current", "new"], [(75, b"DEPLOY_BUSY: data/job.lock\n")])
        self.assertEqual(code, 0)
        self.assertIn("Skipping", log)

    def test_lock_timeout_is_bounded(self):
        code, log, _ = self.simulate(["current"] * 3, [(75, b"DEPLOY_BUSY: data/job.lock\n")] * 3)
        self.assertEqual(code, 1)
        self.assertIn("::error::", log)

    def test_unknown_failures_are_never_retried(self):
        for status, message in [(1, b"Service health check failed"), (255, b"SSH error"),
                                (75, b"Other failure"), (1, b"Unexpected flock error")]:
            with self.subTest(status=status, message=message):
                code, _, error = self.simulate(["current"], [(status, message)])
                self.assertEqual(code, status)
                self.assertEqual(error, message.decode())
