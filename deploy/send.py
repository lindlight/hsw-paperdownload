"""Send a release from GitHub Actions. Only retry lock contention before file replacement."""
import os
from pathlib import Path
import re
import subprocess
import sys
import time


ATTEMPTS = 3
# Installed receivers predate the explicit busy response and are not in the app archive.
LEGACY_BUSY = re.compile(
    rb"subprocess\.CalledProcessError: Command '\['flock', '-w', '900', '[0-9]+'\]' "
    rb"returned non-zero exit status 1\."
)


def send():
    temp = Path(os.environ["RUNNER_TEMP"])
    sha = os.environ["GITHUB_SHA"]
    branch = f"repos/{os.environ['GITHUB_REPOSITORY']}/commits/main"
    command = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes", "-o", f"UserKnownHostsFile={temp / 'known_hosts'}",
        "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
        "-i", str(temp / "deploy_key"), "-p", os.environ["DEPLOY_PORT"],
        f"hsw@{os.environ['DEPLOY_HOST']}", f"deploy {sha}",
    ]
    for attempt in range(1, ATTEMPTS + 1):
        latest = subprocess.check_output(["gh", "api", branch, "--jq", ".sha"], text=True).strip()
        if latest != sha:
            print("A newer main commit is available. Skipping this revision.")
            return 0
        print(f"Deploy attempt {attempt}/{ATTEMPTS}. The server waits up to 15 minutes for data/job.lock.")
        with (temp / "app.zip").open("rb") as archive:
            result = subprocess.run(command, stdin=archive, stderr=subprocess.PIPE)
        last = result.stderr.rstrip().split(b"\n")[-1]
        busy = (result.returncode == 75 and last == b"DEPLOY_BUSY: data/job.lock") or (
            result.returncode == 1 and LEGACY_BUSY.fullmatch(last)
        )
        if not busy:
            sys.stderr.write(result.stderr.decode("utf-8", errors="replace"))
            return result.returncode
        if attempt == ATTEMPTS:
            print("::error::Timed out waiting for data/job.lock. Check the active task before retrying. No files replaced.")
            return 1
        print("::warning::Server task still holds data/job.lock. Retrying in 30 seconds.")
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(send())
