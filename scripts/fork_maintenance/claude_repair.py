#!/usr/bin/env python3
"""Claude Code CLI repair adapter for the GitHub Actions fork maintainer.

Protocol: one JSON object on stdin, one JSON object on stdout
({status: resolved|blocked, reason, edits:[{path, content}]}).

Merge conflicts: the conflicted files (with diff3 markers) are written into a private
temporary directory and Claude Code resolves them in place with only its Read and Edit
tools, so a file of any size is fixed by small edits instead of being re-typed whole.
Don't-ask mode denies every other tool and any read or edit outside that directory.
Other repairs (no conflicts) use the original no-tools text protocol.

The CLI runs with no MCP, no settings, no session persistence, with a fresh HOME and an
environment that contains only the Claude subscription OAuth token and a few harmless
variables.  No GitHub credential is
ever present in this process tree: the token is read from a private file whose
path is given on argv, never from the inherited environment.  There is no API-key
fallback; --bare is deliberately not used because it forbids subscription OAuth.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from repair_protocol import MAX_INPUT, MAX_OUTPUT, SYSTEM, SYSTEM_EDIT, parse_response  # noqa: E402
from maintainer import run_cmd  # noqa: E402

DEADLINE_SECONDS = 420
EDIT_DEADLINE_SECONDS = 1500
EDIT_TOOLS = 'Read,Edit'
VERSIONS_DIR = '_merge_versions'
MARKERS = ('<<<<<<<', '>>>>>>>', '|||||||', '=======')
MAX_TOKEN_FILE = 4096
OAUTH_PREFIX = 'sk-ant-oat'


def command(claude_bin: str) -> list[str]:
    return [claude_bin, '-p', '--safe-mode',
            '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
            '--setting-sources', '', '--no-session-persistence',
            '--disable-slash-commands', '--no-chrome', '--permission-mode', 'dontAsk',
            '--output-format', 'json', '--model', 'sonnet', '--system-prompt', SYSTEM]


def edit_command(claude_bin: str) -> list[str]:
    """File-editing mode: Read and Edit only, and only inside the working directory."""
    return [claude_bin, '-p', '--safe-mode',
            '--tools', EDIT_TOOLS, '--allowedTools', 'Read(./**)', 'Edit(./**)',
            '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
            '--setting-sources', '', '--no-session-persistence',
            '--disable-slash-commands', '--no-chrome', '--permission-mode', 'dontAsk',
            '--output-format', 'json', '--model', 'sonnet', '--system-prompt', SYSTEM_EDIT]


def safe_rel(path: str) -> str:
    parts = path.split('/')
    if not path or path.startswith('/') or any(p in ('', '.', '..') for p in parts) or '\\' in path \
            or parts[0] == VERSIONS_DIR:
        raise ValueError('Unsafe conflict path: ' + path[:200])
    return path


def has_markers(text: str) -> bool:
    return any(line.startswith(MARKERS[:3]) or line == MARKERS[3] for line in text.splitlines())


def edit_prompt(payload: dict, paths: list[str]) -> str:
    return json.dumps({
        'task': 'Edit the files listed below in place with the Edit tool: resolve every conflict marker, and '
                'fix any test or runtime failure reported in diagnostics. Edit only these files.',
        'files_to_fix': paths,
        'reference_copies': 'For each file, ' + VERSIONS_DIR + '/<path>.base, .ours (Nick\'s fork) and .theirs (upstream) '
                            'hold the three full versions. Read them only if the markers do not give enough context.',
        'patch_intents': payload.get('patch_intents', {}),
        'files_without_intent': 'A conflicted file with no patch intent holds an older fork change that upstream '
                                'has probably adopted or replaced: keep upstream unless the fork side clearly adds '
                                'behaviour upstream lacks.',
        'context': payload.get('context', {}),
        'diagnostics': payload.get('diagnostics', []),
    }, ensure_ascii=False, indent=1)


def parse_edit_result(raw: str) -> dict:
    doc = json.loads(raw)
    if not isinstance(doc, dict) or doc.get('is_error') is not False or not isinstance(doc.get('result'), str):
        raise ValueError('Claude Code did not complete the repair')
    s = doc['result'].strip()
    start, end = s.find('{'), s.rfind('}')
    if start < 0 or end < start:
        raise ValueError('Claude Code returned no status object')
    result = json.loads(s[start:end + 1])
    if not isinstance(result, dict) or result.get('status') not in ('resolved', 'blocked') \
            or not isinstance(result.get('reason'), str):
        raise ValueError('Invalid repair status')
    return result


def cli_failure(result, token: str) -> str:
    detail = ''
    try:
        doc = json.loads(result.out)
        if isinstance(doc, dict) and isinstance(doc.get('result'), str):
            detail = ': ' + redact(doc['result'], token)
    except ValueError:
        pass
    return 'Claude Code repair failed (exit ' + str(result.rc) + ')' + detail


def run_claude(argv: list[str], tmp: str, cwd: str, token: str, stdin_text: str, deadline: int):
    original = dict(os.environ)
    try:
        # run_cmd merges os.environ into the child: empty it for the call.
        os.environ.clear()
        os.environ.update(child_env(tmp, token))
        return run_cmd(argv, cwd=cwd, timeout=deadline, stdin_text=stdin_text, capture_bytes=MAX_OUTPUT + 20000)
    finally:
        os.environ.clear()
        os.environ.update(original)


def repair_in_place(payload: dict, claude_bin: str, token: str, scratch_root: str | None = None) -> dict:
    conflicts = payload['conflicts']
    with tempfile.TemporaryDirectory(prefix='fork-claude-', dir=scratch_root) as tmp:
        work = os.path.join(tmp, 'work')
        paths = []
        for c in conflicts:
            path = safe_rel(c['path'])
            merged = c.get('merged') or ''
            if '[truncated ' in merged[-200:]:
                return {'status': 'blocked', 'edits': [],
                        'reason': path + ' is too large for the repair input; raise max_input_bytes'}
            target = Path(work, path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(merged, encoding='utf-8')
            for side in ('base', 'ours', 'theirs'):
                if not c.get(side) or c.get(side) == merged:
                    continue
                ref = Path(work, VERSIONS_DIR, path + '.' + side)
                ref.parent.mkdir(parents=True, exist_ok=True)
                ref.write_text(c.get(side) or '', encoding='utf-8')
            paths.append(path)
        result = run_claude(edit_command(claude_bin), tmp, work, token, edit_prompt(payload, paths),
                            EDIT_DEADLINE_SECONDS)
        if result.timed_out:
            raise RuntimeError('Claude Code repair deadline exceeded')
        if result.rc:
            raise RuntimeError(cli_failure(result, token))
        verdict = parse_edit_result(result.out)
        if verdict['status'] == 'blocked':
            return {'status': 'blocked', 'reason': verdict['reason'], 'edits': []}
        edits = []
        for c, path in zip(conflicts, paths):
            content = Path(work, path).read_text(encoding='utf-8')
            if has_markers(content):
                return {'status': 'blocked', 'edits': [],
                        'reason': 'Conflict markers remain in ' + path + ' after repair'}
            if content != (c.get('merged') or ''):
                edits.append({'path': path, 'content': content})
    return {'status': 'resolved', 'reason': verdict['reason'], 'edits': edits}


def child_env(tmp: str, token: str) -> dict[str, str]:
    """The complete environment of the Claude process; nothing is inherited."""
    return {'HOME': tmp, 'PATH': '/usr/bin:/bin', 'TMPDIR': tmp, 'CLAUDE_CONFIG_DIR': tmp,
            'LANG': 'C.UTF-8', 'CLAUDE_CODE_OAUTH_TOKEN': token,
            'DISABLE_TELEMETRY': '1', 'DISABLE_ERROR_REPORTING': '1',
            'DISABLE_AUTOUPDATER': '1',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
            'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS': '1'}


def read_token(path: str) -> str:
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ValueError('OAuth token file is missing')
    raw = p.read_bytes()
    if len(raw) > MAX_TOKEN_FILE:
        raise ValueError('OAuth token file is oversized')
    token = raw.decode('utf-8', 'strict').strip()
    if not token.startswith(OAUTH_PREFIX) or any(c.isspace() for c in token):
        raise ValueError('Claude Code requires the subscription OAuth credential; no API billing fallback')
    return token


def parse_cli_response(raw: str) -> dict:
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get('is_error') is not False:
        raise ValueError('Claude Code did not complete the repair')
    if not isinstance(result.get('result'), str):
        raise ValueError('Claude Code returned no text result')
    return parse_response(result['result'])


def redact(text: str, token: str) -> str:
    return text.replace(token, '[redacted]')[:300] if token else text[:300]


def repair(payload: dict, claude_bin: str, token: str, scratch_root: str | None = None) -> dict:
    if not os.path.isabs(claude_bin) or not os.access(claude_bin, os.X_OK):
        raise ValueError('Claude Code binary is not an executable absolute path')
    if payload.get('conflicts'):
        return repair_in_place(payload, claude_bin, token, scratch_root)
    with tempfile.TemporaryDirectory(prefix='fork-claude-', dir=scratch_root) as tmp:
        original = dict(os.environ)
        try:
            # run_cmd merges os.environ into the child: empty it for the call.
            os.environ.clear()
            os.environ.update(child_env(tmp, token))
            result = run_cmd(command(claude_bin), cwd=tmp, timeout=DEADLINE_SECONDS,
                             stdin_text=json.dumps(payload, ensure_ascii=False),
                             capture_bytes=MAX_OUTPUT + 20000)
        finally:
            os.environ.clear()
            os.environ.update(original)
    if result.timed_out:
        raise RuntimeError('Claude Code repair deadline exceeded')
    if result.rc:
        detail = ''
        try:
            doc = json.loads(result.out)
            if isinstance(doc, dict) and isinstance(doc.get('result'), str):
                detail = ': ' + redact(doc['result'], token)
        except ValueError:
            pass
        raise RuntimeError('Claude Code repair failed (exit ' + str(result.rc) + ')' + detail)
    return parse_cli_response(result.out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--claude-bin', required=True)
    ap.add_argument('--token-file', required=True)
    args = ap.parse_args(argv)
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError('Repair input exceeds limit')
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError('Repair input must be an object')
    response = repair(payload, args.claude_bin, read_token(args.token_file))
    print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({'status': 'blocked', 'reason': 'Claude Code repair failed: ' + str(exc)[:400], 'edits': []}))
        raise SystemExit(1)
