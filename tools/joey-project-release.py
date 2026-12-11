"""Stage filesystem changes for a Joey project. Codex supplies and verifies semantic merges."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from unicodedata import normalize
from urllib.parse import urlsplit


STATE = '.joey/release'
SITE_CONFIG = '.codex/config.toml'
PERSONAL = {'.gitignore', 'preferences.md', 'filters.md'}
RENAMED = {
    '.agents/skills/publish-note/SKILL.md': '.agents/skills/publish-diary/SKILL.md',
    '.agents/skills/publish-note/references/before-write.md': '.agents/skills/publish-diary/references/before-write.md',
    '.agents/skills/daily-chat-note/SKILL.md': '.agents/skills/daily-chat-diary/SKILL.md',
    '.agents/skills/daily-chat-note/references/editorial-sop.md': '.agents/skills/daily-chat-diary/references/editorial-sop.md',
    'collectors/chat_note.py': 'collectors/chat_diary.py',
}
VERSION = r'\d+\.\d+\.\d+'
BLOCK = re.compile(r'^@@JOEY_([^\n]+)\n([\s\S]*?)\n@@JOEY_END$', re.M)


def digest(text):
    return None if text is None else hashlib.sha256(text.encode('utf-8')).hexdigest()


def read(path):
    try:
        return path.read_bytes().decode('utf-8')
    except FileNotFoundError:
        return None


def read_json(path):
    text = read(path)
    return None if text is None else json.loads(text)


def relative(name):
    parts = name.split('/')
    if (re.search(r'[\x00-\x1f\x7f\\]', name) or any(part in ('', '.', '..') for part in parts)
            or parts[0].casefold() in {'.git', '.joey'}):
        raise ValueError(f'invalid project file: {name}')
    return name


def checked(path, directory=False):
    for item in (*reversed(path.parents), path):
        try:
            mode = item.lstat().st_mode
        except FileNotFoundError:
            continue
        expected = stat.S_ISDIR if item != path or directory else stat.S_ISREG
        if not expected(mode):
            raise ValueError(f'symbolic link or unexpected path type: {item}')
    return path


def project_root(value):
    path = Path(os.path.abspath(Path(value).expanduser()))
    home = Path.home()
    protected = [home / '.codex', home / '.agents']
    if os.environ.get('CODEX_HOME'):
        protected.append(Path(os.path.abspath(Path(os.environ['CODEX_HOME']).expanduser())))
    if path in (home, Path(path.anchor)) or any(p == path or p in path.parents for p in protected):
        raise ValueError(f'choose a dedicated project directory: {path}')
    checked(path, directory=True)
    if any((p / 'web/joey-project-asset.js').is_file() and (p / 'joey-project/AGENTS.md.tmpl').is_file()
           for p in (path, *path.parents)):
        raise ValueError('choose a directory outside the Joey source repository')
    return path


def site_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username is not None
            or parsed.path != '/api/mcp' or parsed.query or parsed.fragment):
        raise ValueError('expected the selected site’s HTTP(S) /api/mcp URL')
    return url


def load_bundle(path):
    bundle = read(path)
    body, marker, expected = (bundle or '').rpartition('@@JOEY_DIGEST ')
    if not marker or not expected.endswith('\n') or digest(body) != expected[:-1]:
        raise ValueError('release download is incomplete or has an incorrect digest')
    bundle = body
    version = re.findall(rf'^@@JOEY_RELEASE ({VERSION})$', bundle, re.M)
    if len(version) != 1:
        raise ValueError('missing or duplicate release version')
    blocks = {}
    # The release header is a single line, outside the framed file blocks.
    for key, content in BLOCK.findall(re.sub(r'^@@JOEY_RELEASE [^\n]+\n', '', bundle, flags=re.M)):
        if key in blocks:
            raise ValueError(f'duplicate release block: {key}')
        blocks[key] = content
    files = {relative(key.removeprefix('FILE ')): text for key, text in blocks.items() if key.startswith('FILE ')}
    changelog = blocks['CHANGELOG']
    legacy = json.loads(blocks['LEGACY'])
    if not re.search(rf'^  version: "{re.escape(version[0])}"$', files['joey.yaml'], re.M):
        raise ValueError('release version differs from joey.yaml')
    if files[SITE_CONFIG].count('__JOEY_MCP_URL__') != 1:
        raise ValueError('MCP template must contain exactly one __JOEY_MCP_URL__ placeholder')
    fingerprint = digest(json.dumps([files, changelog], ensure_ascii=False, sort_keys=True))
    return version[0], fingerprint, legacy, files


def state_file(root, name):
    return checked(root / STATE / name)


def atomic_write(path, text, before=None, private=False):
    checked(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700 if private else 0o755)
    mode = path.stat().st_mode & 0o777 if before is not None and not private else 0o600
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(text.encode('utf-8'))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if digest(read(checked(path))) != before:
                raise ValueError(f'file changed during upgrade: {path}')
            if before is None:
                # A concurrent new file wins, even after our final preflight.
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def save_json(path, value):
    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    before = read(path)
    if text != before:
        atomic_write(path, text, digest(before), private=True)


@contextmanager
def release_lock(root):
    checked(root / STATE, directory=True).mkdir(parents=True, exist_ok=True, mode=0o700)
    path = state_file(root, 'lock')
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def setup_plan(root, bundle, url, decisions):
    pending = read_json(state_file(root, 'pending.json'))
    if pending:
        raise ValueError(f"release {pending['release']['version']} is in progress; use resume and finish")
    installed = read_json(state_file(root, 'installed.json'))
    version, fingerprint, legacy, files = load_bundle(bundle)
    if installed:
        if installed['url'] != url:
            raise ValueError(f"site conflict: installed site is {installed['url']}")
        if tuple(map(int, installed['version'].split('.'))) > tuple(map(int, version.split('.'))):
            raise ValueError('the site is serving an older project release')
        if installed['version'] == version and installed['fingerprint'] != fingerprint:
            raise ValueError('the official contents changed without a release version change')

    previous = installed['files'] if installed else {}
    layout = decisions.get('layout', {})
    edits = decisions.get('files', {})
    if (layout.keys() | edits.keys()) - files.keys():
        raise ValueError('decisions must refer to files in the target release')
    locations = {name: relative(layout.get(name, previous.get(name, {}).get('path', name))) for name in files}
    if len({normalize('NFC', path).casefold() for path in locations.values()}) != len(locations):
        raise ValueError('multiple official files map to the same local path')
    for name in ('AGENTS.md', SITE_CONFIG):
        if locations[name] != name:
            raise ValueError(f'Codex expects {name} at its standard path')

    plan = {}
    changes = {}
    evidence = {}
    release = {'version': version, 'fingerprint': fingerprint, 'url': url, 'files': {}}
    for name, official in files.items():
        path = locations[name]
        current = read(checked(root / path))
        expected = digest(current)
        old_entry = previous.get(name)
        if old_entry is None:
            old_entry = next((entry for entry in previous.values() if entry['path'] == path), None)
        old = old_entry['official'] if old_entry else legacy['previous'].get(name)
        target = official.replace('__JOEY_MCP_URL__', json.dumps(url)) if name == SITE_CONFIG else official
        target_hash = digest(target)
        known = expected is not None and (expected == digest(old) or expected in legacy['hashes'].get(name, []))
        if current is None:
            status = 'create'
        elif expected == target_hash:
            status = 'current'
        elif name in PERSONAL:
            status = 'keep'
        elif known:
            status = 'replace'
        elif old_entry and old_entry['official'] == official:
            status = 'keep'
        else:
            status = 'review'
        source = None
        if name in RENAMED and name not in previous:
            legacy_name = RENAMED[name]
            entry = previous.get(legacy_name)
            source_path = relative(entry['path'] if entry else legacy_name)
            if source_path != path:
                source_hash = digest(read(checked(root / source_path)))
                if source_hash is not None:
                    source_official = entry['official'] if entry else legacy['previous'].get(legacy_name)
                    source_known = (source_hash == digest(source_official)
                                    or source_hash in legacy['hashes'].get(legacy_name, []))
                    source = {'path': source_path, 'sha256': source_hash, 'known_official': source_known}
                    if not source_known:
                        status = 'review'
        plan[name] = {
            'path': path, 'status': status, 'sha256': expected, 'known_official': known,
            'previous_path': old_entry['path'] if old_entry else None,
        }
        if source:
            plan[name]['renamed_from'] = source


        result = target if status in {'create', 'replace'} else current
        if name in edits:
            edit = edits[name]
            if 'sha256' not in edit or edit['sha256'] != expected:
                raise ValueError(f'file changed since review: {path}')
            if source and not source['known_official'] and edit.get('source_sha256') != source['sha256']:
                raise ValueError(f"old file changed since review: {source['path']}")
            result = edit['content']
            if result is None:
                if current is None:
                    raise ValueError(f'cannot keep a missing file: {path}')
                result = current
            if not isinstance(result, str):
                raise ValueError(f'expected UTF-8 text for {path}')
        if result != current and current is not None and not known and name != SITE_CONFIG:
            evidence[path] = current
        changes[path] = {'before': expected, 'after': digest(result)}
        if result != current:
            changes[path]['content'] = result
        release['files'][name] = {'path': path, 'official': official}

    view = {'from': installed['version'] if installed else None, 'to': version, 'files': plan,
            'removed': {name: entry['path'] for name, entry in previous.items() if name not in files}}
    return view, {'id': uuid.uuid4().hex, 'release': release, 'changes': changes, 'evidence': evidence}


def apply_pending(root, pending, verify_only=False):
    # Preflight all paths before the first write, including planned paths already applied on retry.
    writes = []
    official_paths = pending['release']['files']
    # Load rules and dependencies before any entry point can call them.
    order = sorted(official_paths, key=lambda name: (
        name == 'AGENTS.md', name.endswith('/SKILL.md'),
    ))
    for name in order:
        path = official_paths[name]['path']
        change = pending['changes'][path]
        file = checked(root / relative(path))
        current = digest(read(file))
        if current == change['after']:
            continue
        if verify_only or current != change['before'] or 'content' not in change:
            raise ValueError(f'file differs from staged release: {path}')
        writes.append((file, change))
    for file, change in writes:
        atomic_write(file, change['content'], change['before'])


def save_evidence(root, pending):
    if pending['evidence']:
        identifier = pending['id']
        if not re.fullmatch(r'[0-9a-f]{32}', identifier):
            raise ValueError('invalid release journal identifier')
        save_json(state_file(root, f'evidence/{identifier}.json'), pending['evidence'])


def run(args):
    root = project_root(args.project)
    if args.action in {'prepare', 'apply'}:
        decisions = read_json(Path(args.decisions)) if args.decisions else {}
        url = site_url(args.mcp_url)
        if args.action == 'prepare':
            view, _ = setup_plan(root, Path(args.bundle), url, decisions)
            return view
        def checked_plan():
            view, pending = setup_plan(root, Path(args.bundle), url, decisions)
            unresolved = [item['path'] for name, item in view['files'].items()
                          if item['status'] == 'review' and name not in decisions.get('files', {})]
            if unresolved:
                raise ValueError('review required: ' + ', '.join(unresolved))
            return view, pending

        checked_plan()
        with release_lock(root):
            view, pending = checked_plan()
            save_json(state_file(root, 'pending.json'), pending)
            apply_pending(root, pending)
            return {'staged': view['to'], 'changed': [path for path, change in pending['changes'].items()
                                                     if 'content' in change]}

    with release_lock(root):
        journal = state_file(root, 'pending.json')
        pending = read_json(journal)
        if not pending:
            installed = read_json(state_file(root, 'installed.json'))
            if args.action == 'finish' and installed:
                return {'installed': installed['version']}
            raise ValueError('no pending release')
        release = pending['release']
        if args.action == 'replan':
            save_evidence(root, pending)
            journal.unlink()
            return {'replan': release['version']}
        apply_pending(root, pending, verify_only=args.action == 'finish')
        if args.action == 'resume':
            return {'staged': release['version']}
        save_evidence(root, pending)
        save_json(state_file(root, 'installed.json'), release)
        journal.unlink()
        return {'installed': release['version']}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('prepare', 'apply', 'resume', 'replan', 'finish'):
        command = commands.add_parser(action)
        command.add_argument('project')
        if action in {'prepare', 'apply'}:
            command.add_argument('bundle')
            command.add_argument('mcp_url')
            command.add_argument('--decisions')
    try:
        print(json.dumps(run(parser.parse_args()), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        sys.exit(f'Joey project release: {error}')
