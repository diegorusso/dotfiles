"""Native Windows Zellij helpers. Pane/session ownership always comes from Zellij."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import msvcrt
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time

SCRIPT = Path(__file__).resolve()
SHARED = Path(os.environ.get('DOTFILES_SHARED_WORKSPACE', str(Path.home() / '.tmux/layouts/workspace.py')))
spec = importlib.util.spec_from_file_location('shared_workspace', SHARED)
shared = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shared)
STATE = Path(os.environ.get('XDG_STATE_HOME', str(Path.home() / '.local/state'))) / 'dotfiles-zellij'
CONFIG = Path(os.environ.get('ZELLIJ_CONFIG_DIR', str(Path(os.environ['APPDATA']) / 'Zellij/config')))
WRAPPER = SCRIPT.with_suffix('.ps1')
SHELL = os.environ.get('DOTFILES_ZELLIJ_SHELL') or shutil.which('pwsh')


def canonical(path):
    return os.path.normcase(str(Path(path).resolve()))


def session_state(session):
    token = hashlib.sha256((os.environ.get('ZELLIJ_SOCKET_DIR', '') + '\0' + session).encode()).hexdigest()[:24]
    return STATE / token


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as stream:
        if not stream.tell():
            stream.write(b'\0')
            stream.flush()
        while True:
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(.05)
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def action(session, *args):
    result = shared.run(['zellij', '--session', session, 'action', *args])
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or 'Zellij action failed')
    return result.stdout.strip()


def panes(session):
    rows = json.loads(action(session, 'list-panes', '--json'))
    if not isinstance(rows, list) or any(not isinstance(p, dict) or
            any(type(p.get(key)) is not bool for key in ('is_plugin', 'is_floating', 'is_focused')) or
            type(p.get('tab_id')) is not int or
            (p.get('pane_cwd') is not None and not isinstance(p['pane_cwd'], str)) for p in rows):
        raise RuntimeError('Could not inspect open repository tabs')
    return rows


def open_checkout(session, directory, label):
    with locked(session_state(session) / 'tabs.lock'):
        rows = panes(session)
        for pane in rows:
            if pane['is_plugin'] or pane['is_floating'] or not pane.get('pane_cwd'):
                continue
            if canonical(shared.checkout(pane['pane_cwd'])) == canonical(directory):
                action(session, 'go-to-tab-by-id', str(pane['tab_id']))
                return
        # A pane that is starting might still report its directory. An exited
        # pane can stay visible in Zellij indefinitely without one.
        if any(not p['is_plugin'] and not p['is_floating'] and not p.get('exited')
               and not p.get('pane_cwd') for p in rows):
            raise RuntimeError('Repository pane directories are not available yet; retry the picker')
        action(session, 'new-tab', '--layout', str(CONFIG / 'layouts/repo.kdl'), '--cwd', directory, '--name', label)


def picker(session):
    root = Path(os.path.expandvars(os.environ.get('DOTFILES_REPO_ROOT', str(Path.home() / 'repos')))).expanduser()
    if not root.is_dir():
        raise RuntimeError('Set DOTFILES_REPO_ROOT to your repository parent directory')
    rows = {path: ''.join(c for c in label if c.isprintable()) for path, label in shared.list_checkouts(root)}
    if not rows:
        return
    offered = [path + '\t' + label for path, label in rows.items()]
    selected = subprocess.run(['fzf', '--delimiter=\t', '--with-nth=2..', '--reverse', '--prompt=Repo / worktree> '],
                              input='\n'.join(offered), text=True, encoding='utf-8', stdout=subprocess.PIPE)
    if selected.returncode in (1, 130):
        return
    selection = selected.stdout.rstrip('\r\n')
    if selected.returncode or selection not in offered:
        raise RuntimeError('Repository picker failed or selected an unknown checkout')
    directory = selection.split('\t', 1)[0]
    if not Path(directory).is_dir():
        raise RuntimeError('The selected checkout is no longer available')
    open_checkout(session, directory, rows[directory])


def monitor(session):
    with locked(session_state(session) / 'tabs.lock'):
        names = action(session, 'query-tab-names').splitlines()
        if 'monitor' in names:
            action(session, 'go-to-tab-name', 'monitor')
        else:
            action(session, 'new-tab', '--layout', str(CONFIG / 'layouts/monitor.kdl'), '--cwd', str(Path.home()))


def prepare_resurrection(session):
    """Wrap saved foreground programs only in an explicitly EXITED 0.45.1 session.

    Keep the native snapshot, geometry and cwd. No live cache is edited. Upstream
    Windows discovers child processes instead of retaining the -NoExit wrapper.
    """
    if Path(session).name != session or session in ('.', '..'):
        raise RuntimeError('Invalid session name')
    listing = shared.run(['zellij', 'list-sessions', '--no-formatting'])
    if not any(re.match(re.escape(session) + r'\s+.*\bEXITED\b', line) for line in listing.stdout.splitlines()):
        return
    path = Path(os.environ['LOCALAPPDATA']) / 'Zellij/cache/contract_version_1/session_info' / session / 'session-layout.kdl'
    if not path.is_file():
        return
    with locked(session_state(session) / 'restore.lock'):
        original = path.read_text(encoding='utf-8')
        # The pinned release serializes one pane declaration and args per line.
        # Match JSON-compatible quoted KDL strings; never interpret shell text.
        string = r'"(?:[^"\\]|\\.)*"'
        pane = re.compile(r'(?m)^(?P<head>\s*pane\b[^\n]*?\bcommand=)(?P<command>' + string + r')(?P<tail>[^\n]*\{)\n(?P<body>(?:' + string + r'|[^{}"])*?)^(?P<end>\s*})')

        def wrap(match):
            command = json.loads(match['command'])
            body = match['body']
            arguments = re.search(r'(?m)^\s*args\b([^\n]*)\n', body)
            args = [json.loads(token) for token in re.findall(string, arguments[1])] if arguments else []
            if '-NoExit' in args:
                return match[0]  # already has a usable profiled shell; avoid nesting
            if Path(command).name.lower() in ('starship', 'starship.exe'):
                command, args = SHELL, ['-NoLogo']  # transient prompt, not an application
            encoded = base64.b64encode(json.dumps([command, *args], ensure_ascii=False).encode()).decode()
            saved_args = ['-NoLogo', '-NoExit', '-File', str(WRAPPER), 'run-saved', encoded]
            if arguments:
                body = body[:arguments.start()] + body[arguments.end():]
            body = '                args ' + ' '.join(json.dumps(a, ensure_ascii=False) for a in saved_args) + '\n' + body
            return match['head'] + json.dumps(SHELL) + match['tail'] + '\n' + body + match['end']

        updated = pane.sub(wrap, original)
        if updated != original:
            backup = path.with_name('dotfiles-before-restore.kdl')
            if not backup.exists():
                shutil.copyfile(path, backup)
            temporary = path.with_suffix('.dotfiles-tmp')
            temporary.write_text(updated, encoding='utf-8')
            os.replace(temporary, path)


def events():
    last = 0
    try:
        while True:
            query = "Get-WinEvent -LogName System -MaxEvents 40 -ErrorAction Stop | Sort-Object RecordId | Where-Object RecordId -gt " + str(last)
            result = shared.run(['pwsh', '-NoLogo', '-NoProfile', '-Command', query + ' | Select-Object RecordId,TimeCreated,LevelDisplayName,ProviderName,Message | ConvertTo-Json -Compress'])
            if result.returncode:
                raise RuntimeError(result.stderr.strip() or 'Cannot read the Windows System event log')
            records = json.loads(result.stdout or '[]')
            for record in records if isinstance(records, list) else [records]:
                print(f"{record['TimeCreated']} {record['LevelDisplayName']} {record['ProviderName']}: {record['Message']}", flush=True)
                last = max(last, record['RecordId'])
            time.sleep(2)
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('pick', 'monitor', 'processes', 'events', 'prepare-resurrection'))
    parser.add_argument('session', nargs='?', default=os.environ.get('ZELLIJ_SESSION_NAME'))
    args = parser.parse_args()
    if args.action == 'processes':
        shared.monitor_loop()
    elif args.action == 'events':
        events()
    else:
        if not args.session:
            raise RuntimeError('Run this helper inside Zellij')
        {'pick': picker, 'monitor': monitor, 'prepare-resurrection': prepare_resurrection}[args.action](args.session)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
