"""Track reviewed chats and prepare versioned writes to daily Joey entries."""

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ROOT = Path(__file__).resolve().parents[1]
SOURCES = ('chatgpt', 'codex')
MODES = ('selected', 'full')
SLUG = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
KEY = re.compile(r'[a-z0-9][a-z0-9_-]{0,127}')
BEGIN = '<!-- joey:daily-chat -->'
END = '<!-- /joey:daily-chat -->'


def legacy_progress(db, channel, timezone, start, until):
    progress = {}
    for table, mode in (('selected', 'selected'), ('completed', 'full')):
        for day, source in db.execute(
            f'SELECT day, source FROM {table} WHERE channel = ? AND timezone = ? AND day >= ? AND day < ?',
            (channel, timezone, start.isoformat(), until.isoformat()),
        ):
            progress.setdefault(day, {})[source] = mode
    return progress


def legacy_channel(db, args):
    if args.route != 'auto':
        return args.channel
    proposed = args.legacy_channel or args.channel
    db.execute('INSERT OR IGNORE INTO routed_legacy VALUES (?, ?)', (args.timezone, proposed))
    (channel,) = db.execute('SELECT channel FROM routed_legacy WHERE timezone = ?', (args.timezone,)).fetchone()
    if args.legacy_channel and args.legacy_channel != channel:
        raise ValueError('This time zone already has a different legacy diary channel')
    return channel


def empty_day():
    return {'topics': {}, 'items': {}, 'reviews': {mode: {} for mode in MODES}, 'writes': {}}


def status(state, legacy, mode, source):
    levels = MODES if mode == 'selected' else ('full',)
    reviews = state['reviews']
    results = [all(state['items'][key]['status'] != 'pending' for key in reviews[level][source])
               for level in levels if source in reviews[level]]
    if any(results) or legacy.get(source) in levels:
        return 'complete'
    return 'pending' if results else 'unread'


def reviewed_items(state, sources):
    return {key for review in state['reviews'].values() for source in sources for key in review.get(source, ())}


def due_days(db, args, timezone, today):
    until = min(today, args.day + timedelta(days=1)) if args.only_day else today
    channel = legacy_channel(db, args)
    legacy = legacy_progress(db, channel, timezone.key, args.day, until)
    tracked = dict(db.execute('SELECT day, state FROM routed_days WHERE timezone = ? AND day >= ? AND day < ?',
                             (timezone.key, args.day.isoformat(), until.isoformat()))) if args.route else {}
    result = []
    day = args.day
    while day < until:
        following = day + timedelta(days=1)
        key = day.isoformat()
        state = json.loads(tracked[key]) if key in tracked else empty_day()
        sources = [source for source in args.scope if status(state, legacy.get(key, {}), args.mode, source) == 'unread']
        pending = any(state['items'][key]['status'] == 'pending' for key in reviewed_items(state, args.scope))
        if sources or pending:
            entry = {'date': key, 'sources': sources,
                     'from': datetime.combine(day, time.min, timezone).isoformat(),
                     'until': datetime.combine(following, time.min, timezone).isoformat()}
            if args.route:
                entry['pending'] = pending
            result.append(entry)
        day = following
    return result


def history_page(day, timezone, page):
    """Decide which entries and cursor to keep from one newest-first index page."""
    start = datetime.combine(day, time.min, timezone).timestamp()
    end = datetime.combine(day + timedelta(days=1), time.min, timezone).timestamp()
    last_updated = None
    same_day = []
    possible = []
    for thread in page['threads']:
        updated = thread.get('updatedAt')
        created = thread.get('createdAt')
        if type(updated) not in (float, int) or not math.isfinite(updated):
            raise ValueError('Cannot bound the history index without last activity times')
        if last_updated is not None and updated > last_updated:
            raise ValueError('The history index is not ordered newest first')
        last_updated = updated
        if created is not None and (type(created) not in (float, int) or not math.isfinite(created) or created > updated):
            raise ValueError('Invalid chat creation time')
        if updated < start or (created is not None and created >= end):
            continue
        if created is not None and created >= start and updated < end:
            same_day.append(thread['id'])
        else:
            possible.append(thread['id'])

    cursor = page['nextCursor']
    if cursor:
        if last_updated is None or last_updated >= end:
            raise ValueError('This page does not reach the requested day; use a date-bounded index')
        if last_updated < start:
            cursor = None
    return {'sameDay': same_day, 'checkDate': possible, 'nextCursor': cursor}


def block_span(markdown):
    if BEGIN not in markdown and END not in markdown:
        return None
    if markdown.count(BEGIN) != 1 or markdown.count(END) != 1 or markdown.index(BEGIN) >= markdown.index(END):
        raise ValueError('Ambiguous daily chat block; preserve the original and inspect it')
    return markdown.index(BEGIN), markdown.index(END) + len(END)


def merge(original, summary):
    if not isinstance(original, str) or not isinstance(summary, str):
        raise ValueError('Pass Markdown strings for original and summary')
    if any(marker in summary for marker in (BEGIN, END)):
        raise ValueError('Summary contains a reserved diary marker')
    span = block_span(original)
    if not summary.strip():
        return original
    block = f'{BEGIN}\n{summary.strip()}\n{END}'
    if span:
        start, end = span
        return original[:start] + block + original[end:]
    return original + ('\n\n' if original else '') + block


def require_filters():
    if not (ROOT / 'filters.md').read_text(encoding='utf-8').strip():
        raise ValueError('Restore filters.md before preparing a write')


def pending_items(state, path, allowed):
    return [key for key, item in state['items'].items()
            if key in allowed and item['status'] == 'pending' and state['topics'][item['topic']]
            and state['topics'][item['topic']]['path'] == path]


def describe_day(state, legacy, channel, scope, channels=None):
    allowed = reviewed_items(state, scope)
    items = {key: item for key, item in state['items'].items() if key in allowed}
    topics = {item['topic']: state['topics'][item['topic']] for item in items.values()}
    pending = {}
    blocked = []
    for key, item in items.items():
        if item['status'] != 'pending':
            continue
        target = state['topics'][item['topic']]
        if target is None or (channels is not None and channels.get(target['channel']) != target['channel_id']):
            blocked.append(key)
        else:
            pending.setdefault(target['path'], {**target, 'items': []})['items'].append(key)
    return {'items': items, 'topics': topics, 'pending': list(pending.values()),
            'blocked': blocked, 'legacy_channel': channel if any(source in legacy for source in scope) else None,
            'sources': {mode: {source: status(state, legacy, mode, source) for source in scope} for mode in MODES}}


def string_keys(keys, available):
    if not isinstance(keys, list) or any(not isinstance(key, str) or key not in available for key in keys):
        raise ValueError('Use a list of known item IDs')
    if len(set(keys)) != len(keys):
        raise ValueError('Use each item ID only once per list')
    return keys


def plan_day(state, args, legacy, legacy_slug, draft):
    require_filters()
    (ROOT / 'preferences.md').read_text(encoding='utf-8')
    channels = {}
    for channel in draft['channels']:
        slug, channel_id = channel['slug'], channel['id']
        if not SLUG.fullmatch(slug) or not isinstance(channel_id, str) or not channel_id.strip():
            raise ValueError('Use channel slugs and IDs from list_my_channels')
        if slug in channels or channel_id in channels.values():
            raise ValueError('Channel slugs and IDs must be unique')
        channels[slug] = channel_id

    new = {}
    for item in draft.get('items', []):
        key, topic, summary = item['id'], item['topic'], item['summary']
        if not KEY.fullmatch(key) or not KEY.fullmatch(topic) or key in state['items'] or key in new:
            raise ValueError('Use distinct new item IDs and stable topic keys')
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError('Provide a nonempty, filtered summary for each new item')
        new[key] = {'topic': topic, 'summary': summary.strip(), 'status': 'pending'}

    reviews = state['reviews'][args.mode]
    referenced = set()
    for source, keys in draft.get('sources', {}).items():
        if source not in args.scope:
            raise ValueError('Reviewed source is outside the requested scope')
        keys = string_keys(keys, {**state['items'], **new})
        previous = reviews.get(source)
        if previous is not None and set(previous) != set(keys):
            if not args.review_again or any(state['items'][key]['status'] == 'pending' for key in previous):
                raise ValueError('Resume the saved review before replacing it')
        reviews[source] = keys
        referenced.update(keys)
    if new.keys() - referenced:
        raise ValueError('Every new item must belong to a reviewed source')

    state['items'].update(new)
    topics = state['topics']
    for item in new.values():
        topics.setdefault(item['topic'], None)
    matches = draft.get('matches', {})
    if any(topic not in topics or slug not in channels for topic, slug in matches.items()):
        raise ValueError('Match known topics to channels from the current account')
    scoped_topics = {state['items'][key]['topic'] for key in reviewed_items(state, args.scope)}
    for topic, target in topics.items():
        if target is not None or topic not in scoped_topics:
            continue
        slug = args.channel if args.route == 'fixed' else legacy_slug if legacy else matches.get(topic, args.channel)
        if slug in channels:
            topics[topic] = {'channel': slug, 'channel_id': channels[slug],
                             'path': f'{args.day.isoformat().replace("-", "/")}/{slug}/content.md'}
    return describe_day(state, legacy, legacy_slug, args.scope, channels)


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def block_digest(markdown):
    span = block_span(markdown)
    return digest(markdown[span[0]:span[1]]) if span else None


def check_original(original, path):
    if (original['path'] != path or type(original['version']) is not int or original['version'] < 0
            or not isinstance(original['markdown'], str)):
        raise ValueError('Pass the current original and version for the stored path')


def resolve_items(state, keys, resolution):
    for key in keys:
        item = state['items'][key]
        if item['status'] == 'pending':
            item['status'] = resolution
            if resolution == 'omitted':
                item['summary'] = ''
    for receipt, attempt in list(state['writes'].items()):
        if all(state['items'][key]['status'] != 'pending' for key in attempt['items']):
            del state['writes'][receipt]


def handle_write(state, args, draft):
    path = args.path
    original = draft['original'] if args.command == 'stage' else draft
    check_original(original, path)
    attempts = state['writes']
    allowed = reviewed_items(state, args.scope)
    if args.command == 'ack':
        attempt = attempts.get(args.receipt)
        if attempt is None:
            return 'closed'
        if not set(attempt['items']) <= allowed:
            raise ValueError('Receipt includes items outside the requested scope')
        published_block = block_digest(original['markdown'])
        if (attempt['path'] != path or original['version'] <= attempt['version'] or not published_block
                or (published_block != attempt['block'] and original.get('redactions_verified') is not True)):
            raise ValueError('A successful write response for this receipt is required')
        resolve_items(state, attempt['items'], 'confirmed')
        return 'confirmed'

    current_block = block_digest(original['markdown'])
    recovered = {key for attempt in attempts.values()
                 if attempt['path'] == path and original['version'] > attempt['version'] and current_block == attempt['block']
                 for key in attempt['items'] if key in allowed}
    if recovered:
        resolve_items(state, recovered, 'confirmed')
    remaining = pending_items(state, path, allowed)
    if args.command == 'recover' or recovered:
        return {'confirmed': sorted(recovered), 'pending': remaining}

    require_filters()
    (ROOT / 'preferences.md').read_text(encoding='utf-8')
    if not remaining or set(string_keys(draft['items'], state['items'])) != set(remaining):
        raise ValueError('Reload the pending items for this path before staging')
    target = state['topics'][state['items'][remaining[0]]['topic']]
    if draft['channel_id'] != target['channel_id']:
        raise ValueError('The current channel ID does not match the saved target')
    candidate = merge(original['markdown'], draft['summary'])
    if candidate == original['markdown']:
        if draft.get('already_present') is not True or not current_block:
            raise ValueError('Confirm that every pending item is already present in the daily chat block')
        resolve_items(state, remaining, 'confirmed')
        return {'confirmed': remaining, 'pending': []}
    limit = draft.get('limit')
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ValueError('Use the current positive max_entry_chars limit')
    if limit is not None and len(candidate) > limit:
        return {'too_long': {'actual': len(candidate), 'limit': limit}}
    request = {'path': path, 'expected_version': original['version'], 'markdown': candidate}
    receipt = digest(json.dumps([request, sorted(remaining)], sort_keys=True))
    if receipt in attempts and 'too_long' in attempts[receipt]:
        previous = attempts[receipt]['too_long']
        if limit is None or limit <= previous['limit']:
            return {'too_long': previous}
    attempts[receipt] = {'path': path, 'version': original['version'],
                         'block': block_digest(candidate), 'items': remaining}
    return {'receipt': receipt, 'request': request}


def run(db, args, timezone, today):
    if args.command == 'due':
        return due_days(db, args, timezone, today)
    if args.day >= today:
        raise ValueError('Only process a finished local calendar day')
    day = args.day.isoformat()
    if args.command == 'complete':
        table = 'selected' if args.mode == 'selected' else 'completed'
        db.executemany(f'INSERT OR IGNORE INTO {table} VALUES (?, ?, ?, ?)',
                       [(args.channel, args.timezone, day, source) for source in args.sources])
        return None
    row = db.execute('SELECT state FROM routed_days WHERE timezone = ? AND day = ?', (args.timezone, day)).fetchone()
    state = json.loads(row[0]) if row else empty_day()
    if args.command in ('inspect', 'plan'):
        channel = legacy_channel(db, args)
        legacy = legacy_progress(db, channel, args.timezone, args.day, args.day + timedelta(days=1)).get(day, {})
        if args.command == 'inspect':
            return describe_day(state, legacy, channel, args.scope)
        result = plan_day(state, args, legacy, channel, json.load(sys.stdin))
    elif args.command == 'omit':
        require_filters()
        resolve_items(state, string_keys(json.load(sys.stdin), reviewed_items(state, args.scope)), 'omitted')
        result = None
    elif args.command == 'reject':
        attempt = state['writes'][args.receipt]
        if not set(attempt['items']) <= reviewed_items(state, args.scope):
            raise ValueError('Receipt includes items outside the requested scope')
        usage = json.load(sys.stdin)
        if (attempt['path'] != args.path or type(usage['actual']) is not int or type(usage['limit']) is not int
                or not usage['actual'] > usage['limit'] > 0):
            raise ValueError('Pass actual and limit from diary_too_long for this path')
        attempt['too_long'] = {'actual': usage['actual'], 'limit': usage['limit']}
        result = None
    else:
        result = handle_write(state, args, json.load(sys.stdin))
    if state != empty_day():
        db.execute('INSERT OR REPLACE INTO routed_days VALUES (?, ?, ?)',
                   (args.timezone, day, json.dumps(state, ensure_ascii=False)))
    return result


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('due', 'complete', 'inspect', 'plan', 'stage', 'recover', 'ack', 'omit', 'reject'):
        command = commands.add_parser(name)
        if name != 'complete':
            command.add_argument('--source', choices=(*SOURCES, 'both'), default='chatgpt',
                                 help='sources allowed for this run, including saved summaries (default: chatgpt)')
        if name in ('due', 'complete', 'inspect', 'plan'):
            command.add_argument('channel', help='default or fixed Joey channel slug')
            command.add_argument('--mode', choices=MODES, default='full' if name == 'complete' else 'selected')
        if name in ('due', 'inspect', 'plan'):
            command.add_argument('--route', choices=('auto', 'fixed'), default=None if name == 'due' else 'auto')
            command.add_argument('--legacy-channel', help='previously scheduled slug for automatic progress lookup')
        if name == 'due':
            command.add_argument('--only-day', action='store_true', help='check only the specified diary date')
        if name == 'plan':
            command.add_argument('--review-again', action='store_true')
        command.add_argument('timezone')
        command.add_argument('day', type=date.fromisoformat)
        if name == 'complete':
            command.add_argument('sources', nargs='+', choices=SOURCES)
        if name in ('stage', 'recover', 'ack', 'reject'):
            command.add_argument('path')
        if name in ('ack', 'reject'):
            command.add_argument('receipt')
    page = commands.add_parser('history-page', help='filter a desktop history index page before following its cursor')
    page.add_argument('timezone')
    page.add_argument('day', type=date.fromisoformat)
    commands.add_parser('merge')
    args = parser.parse_args()
    if hasattr(args, 'source'):
        args.scope = SOURCES if args.source == 'both' else (args.source,)
    return args


def main():
    args = parse_args()
    if (ROOT / '.codex/config.toml.tmpl').exists():
        raise ValueError('Run this command from an installed Joey project')
    if args.command == 'merge':
        require_filters()
        draft = json.load(sys.stdin)
        return merge(draft['original'], draft['summary'])
    for slug in (getattr(args, 'channel', None), getattr(args, 'legacy_channel', None)):
        if slug is not None and not SLUG.fullmatch(slug):
            raise ValueError('Use a valid Joey channel slug')
    timezone = ZoneInfo(args.timezone)
    if args.command == 'history-page':
        return history_page(args.day, timezone, json.load(sys.stdin))
    today = datetime.now(timezone).date()
    state = ROOT / '.joey'
    state.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(state / 'chat-days.sqlite3')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        # Keep positional calls and the original full/selected tables usable on upgrade.
        for table in ('completed', 'selected'):
            db.execute(f'CREATE TABLE IF NOT EXISTS {table} (channel TEXT, timezone TEXT, day TEXT, '
                       'source TEXT, PRIMARY KEY (channel, timezone, day, source))')
        db.execute('CREATE TABLE IF NOT EXISTS routed_legacy (timezone TEXT PRIMARY KEY, channel TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS routed_days (timezone TEXT, day TEXT, state TEXT NOT NULL, '
                   'PRIMARY KEY (timezone, day))')
        return run(db, args, timezone, today)


if __name__ == '__main__':
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, ZoneInfoNotFoundError) as error:
        sys.exit(str(error))
