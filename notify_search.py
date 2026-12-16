"""Notify Feishu after a scheduled search has saved its results."""
import argparse
import datetime as dt
import json
import os
import re
import uuid
from pathlib import Path

import monitor as m

SITE_URL = 'https://sofubi-radar-hakka.lattertulip2.chatgpt.site/'
LOCAL = dt.timezone(dt.timedelta(hours=8))


class FeishuError(RuntimeError):
    """Safe diagnostics that never include a token, secret, or response body."""


def send_app(client, title, rows, env):
    required = ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID')
    missing = [key for key in required if not env.get(key, '').strip()]
    if missing:
        raise FeishuError('Missing Actions secrets: ' + ', '.join(missing))
    app_id = env['FEISHU_APP_ID'].strip()
    receiver = env['FEISHU_RECEIVE_ID'].strip()
    if not re.fullmatch(r'cli_[A-Za-z0-9]+', app_id):
        raise FeishuError('FEISHU_APP_ID must be the application App ID.')
    if not re.fullmatch(r'(?:ou|oc)_[A-Za-z0-9_-]+', receiver):
        raise FeishuError('FEISHU_RECEIVE_ID must be your application-specific ou_ Open ID or an oc_ chat ID.')
    receiver_type = 'open_id' if receiver.startswith('ou_') else 'chat_id'
    headers = {'Content-Type': 'application/json; charset=utf-8'}
    token_body = {'grant_type': 'client_credentials', 'client_id': app_id,
                  'client_secret': env['FEISHU_APP_SECRET'].strip(),
                  'scope': 'im:message:send_as_bot'}
    raw, _ = client.raw('https://accounts.feishu.cn/oauth/v3/token', headers,
                        json.dumps(token_body).encode())
    token_response = json.loads(raw)
    code = token_response.get('code')
    if code != 0 or not token_response.get('access_token'):
        safe_code = code if type(code) is int else 'unknown'
        raise FeishuError(f'Feishu application authentication failed (code {safe_code}).')
    post = {'zh_cn': {'title': title, 'content': rows}}
    serialized_post = json.dumps(post, ensure_ascii=False)
    body = {'receive_id': receiver, 'msg_type': 'post',
            'content': serialized_post,
            'uuid': str(uuid.uuid5(uuid.NAMESPACE_URL,
                                 ':'.join((env['GITHUB_REPOSITORY'], env['GITHUB_RUN_ID'],
                                           app_id, receiver, serialized_post))))}
    headers = dict(headers, Authorization='Bearer ' + token_response['access_token'])
    raw, _ = client.raw('https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=' + receiver_type,
                        headers, json.dumps(body, ensure_ascii=False).encode())
    code = json.loads(raw).get('code')
    if code != 0:
        safe_code = code if type(code) is int else 'unknown'
        raise FeishuError(f'Feishu application message delivery failed (code {safe_code}).')


def send(client, title, rows, env):
    # A partial app configuration is an error; never switch recipients silently.
    if any(env.get(key) for key in ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID')):
        send_app(client, title, rows, env)
    elif env.get('FEISHU_WEBHOOK'):
        m.send_feishu(client, title, rows)
    else:
        raise FeishuError('Configure FEISHU_APP_ID, FEISHU_APP_SECRET and FEISHU_RECEIVE_ID Actions secrets.')


def message(directory, env):
    run_url = (f"https://github.com/{env['GITHUB_REPOSITORY']}/actions/runs/"
               f"{env['GITHUB_RUN_ID']}")
    links = [[{'tag': 'a', 'text': '打开 Sofubi 雷达', 'href': SITE_URL}],
             [{'tag': 'a', 'text': '查看搜索任务', 'href': run_url}]]

    def failure(reason):
        return 'Sofubi 雷达：每日搜索失败', [[{'tag': 'text', 'text': reason}]] + links

    if env.get('SEARCH_OUTCOME') != 'success':
        return failure('搜索未完成，本轮没有发布新结果。请查看任务日志。')
    if env.get('SAVE_OUTCOME') != 'success':
        return failure('搜索结果保存失败，网页数据可能仍是上一轮。请查看任务日志。')
    try:
        report = json.loads((directory / 'latest.json').read_text())
        inventory = json.loads((directory / 'inventory.json').read_text())
        if str(report['run_id']) != env['GITHUB_RUN_ID']:
            raise ValueError('wrong run')
        if inventory['generated_at'] != report['generated_at']:
            raise ValueError('different snapshots')
        items = inventory['items']
        if len(items) != report['published_products']:
            raise ValueError('wrong product count')
        finished = dt.datetime.fromisoformat(report['generated_at']).astimezone(LOCAL)
        started = dt.datetime.fromisoformat(report['started_at']).astimezone(LOCAL)
        minutes = max(1, round((finished - started).total_seconds() / 60))
        budget_count = sum(item.get('budget') == 'within_estimate' for item in items)
        review = report.get('stock_recheck') or {}
        removed = review.get('invalid', 0) + review.get('sold_out', 0)
        lines = [f"{finished:%m月%d日 %H:%M} 搜索完成，结果已保存（用时约 {minutes} 分钟）。",
                 f"确认在售 {len(items)} 件 · 预算内 {budget_count} 件",
                 f"本次变化 {len(report['events'])} 件 · 失效或售罄 {removed} 件"]
        warnings = report.get('warnings') or []
        if warnings:
            # Keep the message short; detailed source coverage remains on the website.
            lines.append(f"本轮有 {len(warnings)} 条来源或复核提示，请在网页查看详情。")
        rows = [[{'tag': 'text', 'text': line}] for line in lines]
        return 'Sofubi 雷达：每日搜索完成', rows + links
    except (OSError, ValueError, KeyError, TypeError):
        return failure('搜索结束，但本轮结果核对失败，请查看任务日志。')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test', action='store_true', help='Send a clearly labelled test without searching.')
    args = parser.parse_args()
    if args.test:
        title = 'Sofubi 雷达：提醒连接测试'
        rows = [[{'tag': 'text', 'text': '这是一条测试消息。连接成功后，每日搜索结果保存完成会在这里提醒你。'}],
                [{'tag': 'a', 'text': '打开 Sofubi 雷达', 'href': SITE_URL}]]
    else:
        title, rows = message(Path('runtime'), os.environ)
    try:
        send(m.HTTP(15), title, rows, os.environ)
    except FeishuError as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        # Never print request URLs, webhook credentials, or signing secrets.
        raise SystemExit(f'Feishu notification failed ({type(exc).__name__}); check bot configuration.') from None
    print('Feishu notification sent.')


if __name__ == '__main__':
    main()
