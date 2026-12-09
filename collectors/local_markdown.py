"""Collect dated local Markdown and prepare retryable requests for the Joey MCP."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from tempfile import NamedTemporaryFile


ROOT = Path(__file__).resolve().parents[1]
PENDING = ROOT / '.joey' / 'pending'
DIARY_PATH = re.compile(r'(\d{4})/(\d{2})/(\d{2})/([a-z0-9][a-z0-9_-]{0,63})/content\.md')
MARKER = re.compile(r'^<!-- joey-collector:([0-9a-f]{64}) -->$', re.MULTILINE)


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def fingerprint(value):
    return hashlib.sha256(dump(value).encode('utf-8')).hexdigest()


def diary_target(path):
    match = DIARY_PATH.fullmatch(path)
    if not match:
        raise ValueError('Use the fixed diary path returned by Joey')
    day = date.fromisoformat('-'.join(match.groups()[:3])).isoformat()
    return day, match[4]


def scan(source, path, original):
    day, _ = diary_target(path)
    source = (ROOT / Path(source).expanduser()).resolve(strict=True)
    recorded = set(MARKER.findall(original))
    items = []
    for file in sorted(source.iterdir()):
        if file.suffix != '.md' or (file.stem != day and not file.stem.startswith(day + '-')):
            continue
        if file.is_symlink() or not file.is_file():
            continue
        markdown = file.read_text(encoding='utf-8')
        item_id = fingerprint([str(source), file.name, markdown])
        if markdown.strip() and item_id not in recorded:
            items.append({'id': item_id, 'file': file.name, 'markdown': markdown})
    return items


def save_pending(file, path, channel_id, original, items):
    version = original['expected_version']
    markdown = original['markdown']
    if type(version) is not int or version < 0 or not isinstance(markdown, str):
        raise ValueError('Pass the version and complete Markdown read from Joey')
    recorded = set(MARKER.findall(markdown))
    additions = []
    remaining = []
    for item in items:
        item_id = item['id']
        summary = item['summary'].strip()
        if not re.fullmatch(r'[0-9a-f]{64}', item_id) or not summary or 'joey-collector:' in summary:
            raise ValueError('Use a scanned ID and a nonempty summary without collector markers')
        if item_id in recorded:
            continue
        recorded.add(item_id)
        remaining.append({'id': item_id, 'summary': summary})
        additions.append(f'{summary}\n\n<!-- joey-collector:{item_id} -->')
    if not additions:
        file.unlink(missing_ok=True)
        return None
    merged = '\n\n'.join(([markdown] if markdown else []) + additions)
    request = {'path': path, 'expected_version': version, 'markdown': merged}
    pending = {'channel_id': channel_id, 'request': request, 'items': remaining,
               'receipt': fingerprint([channel_id, request])}
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=PENDING, delete=False) as tmp:
        staging = Path(tmp.name)
        try:
            json.dump(pending, tmp, ensure_ascii=False)
            tmp.close()
            staging.replace(file)
        finally:
            staging.unlink(missing_ok=True)
    return public_request(pending)


def public_request(pending):
    return {key: pending[key] for key in ('channel_id', 'receipt', 'request')}


def pending_command(args):
    if args.path is None:
        return [f'{day.replace("-", "/")}/{slug}/content.md'
                for file in sorted(PENDING.glob('*.json'))
                for day, slug in [file.stem.split('.', 1)]]
    day, slug = diary_target(args.path)
    file = PENDING / f'{day}.{slug}.json'
    if args.command == 'pending':
        try:
            return public_request(json.loads(file.read_text(encoding='utf-8')))
        except FileNotFoundError:
            return None

    if (ROOT / '.codex' / 'config.toml.tmpl').is_file():
        raise ValueError('Run the collector from an installed Joey project')
    PENDING.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (PENDING / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.command == 'stage':
            if file.exists():
                raise ValueError('A request is already pending for this diary path')
            batch = json.load(sys.stdin)
            return save_pending(file, args.path, args.channel_id, batch, batch['items'])
        pending = json.loads(file.read_text(encoding='utf-8'))
        if args.receipt != pending['receipt']:
            raise ValueError('Pending request changed; read it again')
        if args.command in ('ack', 'discard'):
            file.unlink()
            return None
        original = json.load(sys.stdin)
        items = pending['items']
        summaries = original.get('summaries', {})
        if not isinstance(summaries, dict) or summaries.keys() - {item['id'] for item in items}:
            raise ValueError('Use the IDs of pending summaries to shorten')
        revised = [{'id': item['id'], 'summary': summaries.get(item['id'], item['summary'])} for item in items]
        return save_pending(file, args.path, pending['channel_id'], original, revised)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    collector = commands.add_parser('scan')
    collector.add_argument('source')
    collector.add_argument('path')
    commands.add_parser('pending').add_argument('path', nargs='?')
    for name, argument in [('stage', 'channel_id'), ('ack', 'receipt'), ('discard', 'receipt'), ('rebase', 'receipt')]:
        command = commands.add_parser(name)
        command.add_argument('path')
        command.add_argument(argument)
    args = parser.parse_args()
    try:
        if args.command == 'scan':
            value = scan(args.source, args.path, sys.stdin.read())
        else:
            value = pending_command(args)
        print(dump(value))
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    main()
