#!/usr/bin/env python3
"""Install and poll the public dotfiles main branch without touching a checkout."""
import argparse
from contextlib import redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from urllib.request import urlopen
from urllib.error import HTTPError
from zipfile import ZipFile, BadZipFile

REPO = "diegorusso/dotfiles"
WINDOWS = os.name == "nt"
HOME = Path.home()
ROOT = (Path(os.environ["LOCALAPPDATA"]) / "dotfiles" if WINDOWS
        else HOME / ".local/state/dotfiles")
STATE = ROOT / "updates"
COMMAND = ROOT / "bin/dotfiles.cmd" if WINDOWS else HOME / ".local/bin/dotfiles"
LABEL = "it.diegor.dotfiles"


def api(path):
    with urlopen(f"https://api.github.com/repos/{REPO}/{path}", timeout=20) as response:
        return json.load(response)


def head():
    sha = api("git/ref/heads/main")["object"]["sha"]
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("Invalid main revision")
    return sha


def validation(sha):
    try:
        runs = api("actions/workflows/validate.yml/runs?branch=main&event=push"
                   f"&head_sha={sha}&per_page=1")["workflow_runs"]
    except HTTPError as error:
        if error.code == 404:
            return "missing"
        raise
    if not runs:
        return "missing"
    run = runs[0]
    if (run["head_sha"] != sha or run["head_branch"] != "main" or run["event"] != "push"
            or run["path"] != ".github/workflows/validate.yml"
            or run["head_repository"]["full_name"] != REPO):
        raise ValueError("Unexpected validation run")
    if run["status"] != "completed":
        return "pending"
    return run["conclusion"]


def download(sha, archive):
    with urlopen(f"https://codeload.github.com/{REPO}/zip/{sha}", timeout=30) as response:
        with archive.open("wb") as stream:
            shutil.copyfileobj(response, stream)


def extract(archive, sha, directory):
    prefix = f"dotfiles-{sha}/"
    with ZipFile(archive) as snapshot:
        if snapshot.comment != sha.encode():
            raise ValueError("Archive revision mismatch")
        for entry in snapshot.infolist():
            name = entry.filename
            if (not name.startswith(prefix) or ".." in name.split("/") or "\\" in name
                    or ":" in name or stat.S_ISLNK(entry.external_attr >> 16)):
                raise ValueError(f"Unsafe snapshot entry {name!r}")
        snapshot.extractall(directory)
    return Path(directory) / prefix


def bootstrap(tree, apply=False, restore=None):
    if WINDOWS:
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(tree / "bootstrap.ps1")]
        if restore:
            command.extend(["-Restore", str(restore)])
        if apply:
            command.append("-Apply")
    else:
        command = ["bash", str(tree / "bootstrap.sh"), "--config-only"]
        if restore:
            command.extend(["--restore", str(restore)])
        if apply:
            command.append("--apply")
    result = subprocess.run(command, cwd=tree, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(result.stdout.strip() or "Bootstrap failed")
    return result.stdout.splitlines()


def plan(tree):
    targets = {}
    for line in bootstrap(tree):
        match = re.fullmatch(r"(UNCHANGED|INSTALL|REPLACE) +(.+)", line)
        if match:
            action, path = match.groups()
            if action == "REPLACE":
                path = path.rsplit(" (backup: ", 1)[0]
            if not Path(path).is_absolute() or path in targets:
                raise ValueError(f"Invalid managed path {path!r}")
            targets[path] = action
    if not targets:
        raise ValueError("Empty bootstrap plan")
    return targets


def fingerprint(root):
    digest = hashlib.sha256()

    def visit(path):
        info = path.lstat()
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"Refusing a linked target {path}")
        digest.update(str(path.relative_to(root)).encode() + b"\0")
        digest.update(str(info.st_mode).encode() + b"\0")
        if stat.S_ISDIR(info.st_mode):
            for item in sorted(path.iterdir()):
                if (item.name == "__pycache__" and not item.is_symlink() and item.is_dir()
                        and all(p.suffix == ".pyc" and not p.is_symlink() and p.is_file()
                                for p in item.iterdir())):
                    continue
                visit(item)
        elif stat.S_ISREG(info.st_mode):
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        else:
            raise ValueError(f"Unexpected managed item {path}")

    if not os.path.lexists(root):
        return None
    visit(root)
    return digest.hexdigest()


def check_local(state, targets):
    previous = state.get("files", {})
    conflicts = []
    for path in targets:
        actual = fingerprint(Path(path))
        if path in previous:
            if actual != previous[path]:
                conflicts.append(path)
        elif actual is not None and targets[path] != "UNCHANGED":
            conflicts.append(path)
    if conflicts:
        raise RuntimeError("Review local changes before updating:\n" + "\n".join(conflicts))


def save(state):
    temporary = STATE / "state.tmp"
    temporary.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temporary.replace(STATE / "state.json")


def deploy(state, sha, archive, tree, accept=False):
    targets = plan(tree)
    if head() != sha:
        raise RuntimeError("main changed during preview. Retry on the next poll.")
    if not accept:
        check_local(state, targets)
    # An interrupted install must not be retried over an unknown partial state.
    save(dict(state, paused=True, pending=sha))
    try:
        output = bootstrap(tree, apply=True)
        backup = next((line.split(": ", 1)[1] for line in output
                       if line.startswith(("Backup: ", "Restore backup: "))), None)
        if plan(tree) != dict.fromkeys(targets, "UNCHANGED"):
            raise RuntimeError(f"Verification failed. Backup: {backup}")
    except Exception as error:
        save(dict(state, paused=True, pending=sha, failure=str(error)))
        raise
    if backup:
        # Keep the exact installer for offline restore, even after a manifest changes.
        archive.replace(STATE / "rollback.zip")
        state["undo"] = {"backup": backup, "installer": sha, "previous": state.get("installed")}
    state["installed"] = sha
    state["files"] = {p: fingerprint(Path(p)) for p in targets}
    save(state)
    print(f"Installed {sha[:12]}" + (f" (backup {backup})" if backup else ""))


def rollback(state):
    if not state.get("undo"):
        raise RuntimeError("No previous managed deployment to restore")
    state["paused"] = True
    save(state)
    undo = state["undo"]
    check_local(state, state["files"])
    with tempfile.TemporaryDirectory() as tmp:
        tree = extract(STATE / "rollback.zip", undo["installer"], tmp)
        bootstrap(tree, apply=True, restore=undo["backup"])
    state.pop("undo")
    state["installed"] = undo["previous"]
    state["files"] = {p: fingerprint(Path(p)) for p in state["files"]}
    save(state)
    print("Restored previous configuration. Polling paused.")


def update(state, accept=False):
    if state.get("paused"):
        print("Polling paused. See dotfiles status before resuming.")
        return
    sha = head()
    if sha == state.get("installed"):
        check_local(state, state["files"])
        print(f"Already current at {sha[:12]}")
        return
    result = validation(sha)
    if result != "success":
        print(f"Keeping current configuration. Validation for {sha[:12]} is {result}.")
        return
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        archive = Path(tmp) / "main.zip"
        download(sha, archive)
        tree = extract(archive, sha, tmp)
        deploy(state, sha, archive, tree, accept)


def register():
    if WINDOWS:
        subprocess.run(["pwsh", "-NoProfile", "-NonInteractive", "-File",
                        str(Path(__file__).parent / "windows/register-updates.ps1"),
                        sys.executable, str(STATE / "update.py")], check=True)
    elif sys.platform == "darwin":
        plist = HOME / "Library/LaunchAgents" / f"{LABEL}.plist"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(plistlib.dumps({
            "Label": LABEL, "RunAtLoad": True, "StartInterval": 1800,
            "ProgramArguments": [shutil.which("python3") or sys.executable, "-I", str(COMMAND), "poll"],
        }))
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    elif sys.platform == "linux":
        units = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "systemd/user"
        units.mkdir(parents=True, exist_ok=True)
        (units / "dotfiles-update.service").write_text(
            "[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -I %h/.local/bin/dotfiles poll\n")
        (units / "dotfiles-update.timer").write_text(
            "[Timer]\nOnStartupSec=1min\nOnUnitActiveSec=30min\n"
            "[Install]\nWantedBy=timers.target\n")
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", "dotfiles-update.timer"], check=True)
    else:
        raise RuntimeError("Unsupported scheduler")


def install():
    COMMAND.parent.mkdir(parents=True, exist_ok=True)
    script = Path(__file__).read_bytes()
    if WINDOWS:
        (STATE / "update.py").write_bytes(script)
        script = f'@echo off\r\n"{sys.executable}" -I "{STATE / "update.py"}" %*\r\n'.encode()
    with tempfile.NamedTemporaryFile(dir=COMMAND.parent, delete=False) as staged:
        staged.write(script)
    Path(staged.name).chmod(0o755)
    Path(staged.name).replace(COMMAND)
    (STATE / "command").write_text(str(COMMAND), encoding="utf-8")
    register()
    (STATE / "registered").touch()
    print(f"Installed {COMMAND}. Polling main every 30 minutes.")


def run(action, accept=False):
    record = STATE / "state.json"
    state = json.loads(record.read_text(encoding="utf-8")) if record.exists() else {}
    if action == "status":
        print("Installed:", state.get("installed") or "no recorded revision")
        scheduled = (STATE / "registered").exists()
        print("Polling:", "paused" if state.get("paused") else "registered" if scheduled else "not installed")
        if state.get("pending"):
            print("Incomplete apply:", state["pending"])
            print(state.get("failure", "Check the latest bootstrap backup."))
        if state.get("undo"):
            print("Rollback backup:", state["undo"]["backup"])
        if (STATE / "last-poll.log").exists():
            print("Last poll:", (STATE / "last-poll.log").read_text(encoding="utf-8").strip())
        sha = head()
        print("Available:", sha)
        if sha != state.get("installed"):
            print("Validation:", validation(sha))
        check_local(state, state.get("files", {}))
    elif action == "pause":
        state["paused"] = True
        save(state)
        print("Polling paused.")
    elif action == "rollback":
        rollback(state)
    else:
        if action == "install" and os.path.lexists(COMMAND) and not (STATE / "command").exists():
            raise RuntimeError(f"Refusing to overwrite an existing command: {COMMAND}")
        if action == "resume":
            check_local(state, state.get("files", {}))
            state["paused"] = False
            state.pop("pending", None)
            state.pop("failure", None)
            save(state)
        if accept and state:
            raise RuntimeError("--apply is for first installation only")
        update(state, accept)
        if action == "install":
            if not state.get("installed"):
                raise RuntimeError("Wait for a successful main validation before installing.")
            install()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "status", "update", "pause", "resume", "rollback", "poll"])
    parser.add_argument("--apply", action="store_true", help="replace existing configuration on first install")
    args = parser.parse_args()
    if args.apply and args.action != "install":
        parser.error("--apply is only valid for install")
    if not WINDOWS:
        os.umask(0o077)
    for path in (STATE, ROOT, COMMAND.parent):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise RuntimeError(f"Refusing a linked directory: {path}")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "update.lock").open("a+b") as lock:
        if WINDOWS:
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "poll":
            with (STATE / "last-poll.log").open("w", encoding="utf-8") as log:
                with redirect_stdout(log):
                    print(datetime.now(timezone.utc).isoformat())
                    try:
                        run(args.action)
                    except Exception as error:
                        print(error)
                        raise
        else:
            run(args.action, args.apply)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, BadZipFile,
            subprocess.CalledProcessError) as error:
        sys.exit(f"dotfiles: {error}")
