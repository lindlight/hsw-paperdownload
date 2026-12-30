"""Restricted SSH command for the literature assistant's deployment key."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SERVICE = "hsw-paperdownload"
PYTHON = ROOT / ".runtime/bin/python"
FILES = ("app.py", "library.py", "providers.py", "settings.py", "requirements.txt",
         "web", "chemcrow_tools")


def health_check():
    unit = subprocess.check_output(
        ["systemctl", "--user", "show", SERVICE, "-p", "ExecStart", "--value"], text=True
    )
    host = re.search(r"--public-host\s+([^\s;]+)", unit).group(1)
    request = urllib.request.Request("http://127.0.0.1:18765/state", headers={"Host": host})
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(20):
        try:
            with client.open(request, timeout=2) as response:
                if "busy" in json.load(response):
                    return
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError("Service health check failed")


def restart():
    subprocess.run(["systemctl", "--user", "restart", SERVICE], check=True)
    health_check()


def deploy(stage):
    with zipfile.ZipFile(stage / "app.zip") as archive:
        if any(Path(name).parts[0] not in (*FILES, "batch_export.py") or ".." in Path(name).parts
               for name in archive.namelist()):
            raise ValueError("Unexpected deployment path")
        archive.extractall(stage)
    for name in FILES:
        if not (stage / name).exists():
            raise ValueError(f"Missing {name}")
    (stage / "config").mkdir()
    shutil.copyfile(ROOT / "config/config.json", stage / "config/config.json")
    subprocess.run([PYTHON, "-c", "import app, settings; settings.config()"],
                   cwd=stage, check=True)
    files = list(FILES)
    if (stage / "batch_export.py").exists():
        files.append("batch_export.py")
    backup = stage / "backup"
    backup.mkdir()
    with (ROOT / "data/job.lock").open("a+b") as lock:
        acquired = subprocess.run(["flock", "-w", "900", "-E", "75", str(lock.fileno())],
                                  pass_fds=[lock.fileno()])
        if acquired.returncode == 75:
            print("DEPLOY_BUSY: data/job.lock", file=sys.stderr)
            sys.exit(75)
        acquired.check_returncode()
        moved = []
        try:
            for name in files:
                if (ROOT / name).exists():
                    (ROOT / name).rename(backup / name)
                moved.append(name)
                (stage / name).rename(ROOT / name)
            restart()
        except BaseException:
            for name in reversed(moved):
                if (ROOT / name).exists():
                    (ROOT / name).rename(stage / name)
                if (backup / name).exists():
                    (backup / name).rename(ROOT / name)
            restart()
            raise


if __name__ == "__main__":
    if not re.fullmatch(r"deploy [0-9a-f]{40}", os.getenv("SSH_ORIGINAL_COMMAND", "")):
        sys.exit("Expected a deployment revision")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=ROOT) as temp:
        stage = Path(temp)
        with (stage / "app.zip").open("wb") as output:
            shutil.copyfileobj(sys.stdin.buffer, output)
        deploy(stage)
    print("Deployed", os.environ["SSH_ORIGINAL_COMMAND"].split()[1])
