"""Plan the next Codex desktop action for one of the project's daily tasks."""

import argparse
import json
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def note_prompt(timezone, first_day, channel=None, legacy_channel=None):
    routing = (f'固定写入 Joey 的 {channel} 频道。' if channel else
               '先选材去重，再按本人频道用途分流。未匹配专题频道或匹配并列的入选事项发到 joey.yaml 的默认发布频道 notes.channel（初始为 general）。')
    legacy = f'承接旧任务在 {legacy_channel} 频道的日期和来源进度。' if legacy_channel else ''
    return (f'执行本项目的 daily-chat-note。使用 {timezone}，首次可处理日期为 {first_day}。'
            '每次只采集昨天一个自然日，按精选模式整理每日聊天笔记。指定日期补跑也只采集该日。'
            '按本项目的来源指引读取聊天，默认只读取 ChatGPT。按技能中的单日分页规则定位聊天。'
            + routing + legacy + '按当前 preferences.md 选择采集范围和内容，按当前 filters.md 检查每篇全文。'
            '通过发布前检查后，按各频道当前权限发布正文，在 Codex 任务结果中报告写入情况。'
            '补跑沿用已保存的频道和路径，逐频道核实写入结果，报告已精选及待处理的日期和来源。')


def note_schedule(snapshot):
    channel = snapshot.get('channel')
    default_channel = snapshot.get('default_channel', 'general')
    account = snapshot['account']
    channels = account['channels']
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', channel if channel is not None else default_channel):
        raise ValueError('A valid channel slug is required')
    if channel and not any(item['slug'] == channel for item in channels):
        raise ValueError('The authorized Joey account has no such note channel')

    zone = ZoneInfo(account['timezone'])
    first_day = datetime.now(zone).date() - timedelta(days=1)
    return {
        'name': 'Joey 每日聊天笔记', 'rrule': 'FREQ=DAILY;BYHOUR=8;BYMINUTE=0',
        'prompt': note_prompt(zone.key, first_day.isoformat(), channel),
    }


def plan(project_id, snapshot, task='daily-chat-note'):
    if not project_id.strip():
        raise ValueError('A local project ID is required')
    if task == 'friend-updates':
        if snapshot.get('friend_updates_verified') is not True:
            raise ValueError('Verify access to friend updates before enabling the summary')
        tasks = snapshot['friend_tasks']
        schedule = {
            'name': 'Joey 每日好友动态总结', 'rrule': 'FREQ=DAILY;BYHOUR=9;BYMINUTE=0',
            'prompt': ('执行本项目的 friend-updates。每次运行按本机日期计算昨天的 YYYY-MM-DD，'
                       '用该日期读取好友可见动态，按技能要求翻页并逐人总结。'
                       '只在本次 Codex 任务结果中显示摘要。'),
        }
    else:
        tasks = snapshot['note_tasks'] if 'note_tasks' in snapshot else snapshot['diary_tasks']
        schedule = note_schedule(snapshot)
    if not isinstance(tasks, list):
        raise ValueError(f'A complete desktop task lookup is required for {task}')
    matches = [entry for entry in tasks if entry['projectId'] == project_id]
    if len(matches) > 1:
        raise ValueError(f'Multiple {task} tasks are already bound to this project')
    if matches:
        existing = matches[0]
        if not existing['id']:
            raise ValueError('The existing desktop task has no ID')
        if existing['status'] not in ('ACTIVE', 'PAUSED'):
            raise ValueError('Unrecognized desktop task status')
        if existing['status'] == 'PAUSED' and snapshot.get('resume_paused') is True:
            return {'mode': 'update', 'id': existing['id'], 'status': 'ACTIVE'}
        return {'mode': 'view', 'id': existing['id']}

    return {
        'mode': 'create', 'kind': 'cron', 'executionEnvironment': 'local',
        'projectId': project_id, 'status': 'ACTIVE', **schedule,
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('project_id')
    parser.add_argument('--task', choices=('daily-chat-note', 'daily-chat-diary', 'friend-updates'), default='daily-chat-note')
    args = parser.parse_args()
    try:
        root = Path(__file__).resolve().parents[1]
        if not (root / '.codex/config.toml').is_file():
            raise ValueError('Run setup from the installed Joey project')
        state = root / '.joey'
        state.mkdir(mode=0o700, exist_ok=True)
        # Serialize the desktop lookup AND mutation. SQLite releases the lock
        # when the setup process exits, including if its terminal disconnects.
        with closing(sqlite3.connect(state / 'daily-task-lock.sqlite3', timeout=60)) as guard:
            guard.execute('BEGIN IMMEDIATE')
            print('READY', flush=True)
            snapshot = json.loads(input())
            print(json.dumps(plan(args.project_id, snapshot, args.task), ensure_ascii=False), flush=True)
            sys.stdin.readline()  # The caller signals after desktop readback.
    except (OSError, ValueError, KeyError, TypeError, EOFError, sqlite3.Error, ZoneInfoNotFoundError) as error:
        sys.exit(f'Cannot enable {args.task}: {error}')
