#!/usr/bin/env python3
"""memo_push.py — Linux side of the voice-memo route. No Slack token anywhere: an agent with the
Slack connector lists #voice-memos and downloads each file (Claude Code saves binary tool results to
disk); this script hands the file to WIN and runs the ingest there.

    memo_push.py seen F0A.. F0B..        -> NEW F0A..  (the Slack file ids not yet ingested)
    memo_push.py push --bin <path> --file-id F0.. --ts <message ts> [--created <unix s>] [--title T] [--name N]
                      [--hint "<start time the person typed, e.g. 12-04 15:30>"]
                                         -> RESULT {...,"reply": "<text for the Slack thread>"}
    memo_push.py fetch --file-id F0.. --name N
                                         -> BIN <path>   files over the connector's 10 MB: downloaded by the
                                            automation browser (signed in to Slack once), no token
    memo_push.py retime F0.. "<start time>" -> RESULT {...,"reply": ...}   correct a memo placed by estimate
"""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

_DEFAULT_CFG = os.path.expanduser('~/.config/reeng/slack_fallback.json')
_LEGACY_CFG = os.path.expanduser('~/.config/recall/slack_fallback.json')
CFG_PATH = (
    os.environ.get('REENG_SLACK_CONFIG')
    or os.environ.get('RECALL_SLACK_CONFIG')
    or (_LEGACY_CFG if not os.path.exists(_DEFAULT_CFG) and os.path.exists(_LEGACY_CFG) else _DEFAULT_CFG)
)
try:
    with open(CFG_PATH, encoding='utf-8') as _f:
        _CFG = json.load(_f)
except (OSError, ValueError):
    _CFG = {}

WIN = os.environ.get('REENG_SSH_HOST') or os.environ.get('RECALL_SSH_HOST') or _CFG.get('ssh_host', '')
WIN_HOSTNAME = os.environ.get('REENG_SSH_HOSTNAME') or os.environ.get('RECALL_SSH_HOSTNAME') or _CFG.get('ssh_hostname', '')
SSH_OPTS = ['-T', '-oStrictHostKeyChecking=yes', '-oBatchMode=yes', '-oConnectTimeout=10', '-oLogLevel=ERROR']
if WIN_HOSTNAME:
    SSH_OPTS[1:1] = ['-oProxyCommand=none', '-oHostName=' + WIN_HOSTNAME]
ROOT = (
    os.environ.get('REENG_DATA_REMOTE')
    or os.environ.get('RECALL_DATA_REMOTE')
    or _CFG.get('remote_data_dir', '')
)  # a test root for dry runs
PY = f'REENG_DATA={ROOT} {ROOT}/.venv/Scripts/python.exe'
INGEST = f'{ROOT}/bin/reeng_ingest.py'
INBOX = f'{ROOT}/inbox'
CHANNEL = os.environ.get('REENG_SLACK_CHANNEL') or os.environ.get('RECALL_SLACK_CHANNEL') or _CFG.get('slack_channel', '')
TEAM = os.environ.get('REENG_SLACK_TEAM') or os.environ.get('RECALL_SLACK_TEAM') or _CFG.get('slack_team', '')
HERE = os.path.dirname(os.path.abspath(__file__))
CDP = os.environ.get('REENG_CDP_URL') or os.environ.get('RECALL_CDP_URL') or _CFG.get('cdp_url', 'http://127.0.0.1:19825/json/version')
MA_NODE_BIN = os.environ.get('MA_NODE_BIN') or _CFG.get('ma_node_bin', '')  # ma-browser lives here


def _require_win():
    if not WIN:
        sys.exit(
            f'missing ssh_host: set REENG_SSH_HOST or configure {CFG_PATH} '
            '(see config/slack_fallback.example.json)'
        )
    if not ROOT:
        sys.exit(
            f'missing remote_data_dir: set REENG_DATA_REMOTE or configure {CFG_PATH} '
            '(see config/slack_fallback.example.json)'
        )


def ssh(cmd, timeout):
    _require_win()
    r = subprocess.run(['ssh', *SSH_OPTS, '--', WIN, cmd], capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        sys.exit(f'WIN: {r.stderr.strip()[-400:] or r.stdout.strip()[-400:]}')
    return r.stdout


def seen(ids):
    for i in ids:
        if not i.startswith('F') or not i.isalnum():
            sys.exit(f'not a Slack file id: {i}')
    out = ssh(f"{PY} {INGEST} seen " + ' '.join('slack:' + i for i in ids), 120)
    line = next(s for s in out.splitlines() if s.startswith('SEEN '))
    done = {r.split(':', 1)[1] for r in json.loads(line[5:])}
    print('NEW ' + ' '.join(i for i in ids if i not in done))


def push(a):
    _require_win()
    if not a.file_id.isalnum():
        sys.exit('bad file id')
    ext = os.path.splitext(a.name or '')[1].lstrip('.').lower()
    if not re.fullmatch(r'[a-z0-9]{1,10}', ext):           # the name comes from Slack; it reaches a remote shell
        ext = 'm4a'
    remote = f'{INBOX}/slack_{a.file_id}.{ext}'
    side = {'ref': 'slack:' + a.file_id, 'adapter': 'slack_voice_memo', 'device': 'iphone',
            'upload-ms': str(int(float(a.created or a.ts) * 1000)), 'title': a.title or a.name or '',
            'hint': a.hint or '',
            'meta': {'slack_channel': CHANNEL, 'slack_ts': a.ts, 'slack_file': a.file_id, 'name': a.name}}
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False, encoding='utf-8') as f:
        json.dump(side, f, ensure_ascii=False)
        side_path = f.name
    try:
        for src, dst in ((a.bin, remote), (side_path, remote + '.json')):
            r = subprocess.run(['scp', '-q', *[o for o in SSH_OPTS if o != '-T'], src, f'{WIN}:{dst}'],
                               capture_output=True, text=True, timeout=600)
            if r.returncode:
                sys.exit(f'scp: {r.stderr.strip()[-300:]}')
    finally:
        os.remove(side_path)
    out = ssh(f'{PY} {INGEST} file {shlex.quote(remote)}', 3600)
    line = next((s for s in out.splitlines() if s.startswith('RESULT ')), None)
    if not line:
        sys.exit('WIN: no result\n' + out[-800:])
    res = json.loads(line[7:])
    if a.delete_bin and ('media_id' in res or 'skipped' in res):
        os.remove(a.bin)                      # the original now lives on WIN (and in Slack)
        d = os.path.dirname(a.bin)
        if os.path.basename(d).startswith('voice-memo-') and not os.listdir(d):
            os.rmdir(d)
    print('RESULT ' + json.dumps(res, ensure_ascii=False))


def fetch(a):
    """Download a Slack file with the automation browser's own Slack sign-in (any size)."""
    import urllib.parse
    import urllib.request
    if not a.file_id.isalnum():
        sys.exit('bad file id')
    if not TEAM:
        sys.exit(
            f'missing slack_team: set REENG_SLACK_TEAM or configure {CFG_PATH} '
            '(see config/slack_fallback.example.json)'
        )
    try:
        urllib.request.urlopen(CDP, timeout=3).read()
    except OSError:
        env = dict(os.environ, NOTIFY='0')
        if MA_NODE_BIN:
            env['PATH'] = MA_NODE_BIN + os.pathsep + os.environ.get('PATH', '')
        subprocess.run(['ma-browser', 'daemon', 'start'], env=env, capture_output=True, timeout=90)
    out = tempfile.mkdtemp(prefix='voice-memo-')
    url = f'https://files.slack.com/files-pri/{TEAM}-{a.file_id}/download/{urllib.parse.quote(a.name or "memo.m4a")}'
    port = urllib.parse.urlsplit(CDP).port or 19825
    r = subprocess.run(['node', os.path.join(HERE, 'cdp_download.mjs'), url, out], capture_output=True, text=True,
                       timeout=1800, env={**os.environ, 'CDP_PORT': str(port)})
    line = next((s for s in r.stdout.splitlines() if s.startswith('DOWNLOADED ')), None)
    if r.returncode or not line:
        shutil.rmtree(out, ignore_errors=True)
        sys.exit('browser download: ' + (r.stderr.strip() or r.stdout.strip())[-300:])
    print('BIN ' + line.split(' ')[1])


def retime(a):
    if not a.file_id.isalnum():
        sys.exit('bad file id')
    out = ssh(f"{PY} {INGEST} retime slack:{a.file_id} {shlex.quote(a.hint)}", 120)
    line = next((s for s in out.splitlines() if s.startswith('RESULT ')), None)
    if not line:
        sys.exit('WIN: no result\n' + out[-800:])
    print(line)


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('seen')
    s.add_argument('ids', nargs='+')
    q = sub.add_parser('push')
    q.add_argument('--bin', required=True)
    q.add_argument('--file-id', required=True)
    q.add_argument('--ts', required=True)
    q.add_argument('--created', help='upload time, unix seconds (default: the message ts)')
    q.add_argument('--title')
    q.add_argument('--name')
    q.add_argument('--hint')
    q.add_argument('--keep-bin', dest='delete_bin', action='store_false')
    f = sub.add_parser('fetch')
    f.add_argument('--file-id', required=True)
    f.add_argument('--name')
    t = sub.add_parser('retime')
    t.add_argument('file_id')
    t.add_argument('hint')
    a = p.parse_args()
    {'seen': lambda: seen(a.ids), 'push': lambda: push(a),
     'fetch': lambda: fetch(a), 'retime': lambda: retime(a)}[a.cmd]()


if __name__ == '__main__':
    main()
