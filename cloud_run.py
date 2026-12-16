"""One on-demand search, without requiring Feishu or a permanently running PC."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import monitor as m


def execute(config, client, conn, mode='search', only=None, *, include_xianyu=True):
    # Unlike CLI --dry-run, cloud search deliberately uses its restored database.
    # It publishes a web report, but does not send Feishu unless explicitly selected.
    result = m.run(config, client, conn, dry_run=mode == 'search', baseline=mode == 'baseline',
                   only=only, web_report=mode == 'search', include_xianyu=include_xianyu)
    result['mode'] = mode
    result['generated_at'] = dt.datetime.now(m.UTC).isoformat()
    result['budget_cny'] = config['budget_cny']
    result['fee_reserve_cny'] = config['fee_reserve_cny']
    if mode == 'search':
        conn.executemany('DELETE FROM pending WHERE url=?', [(item['url'],) for item in result['events']])
        conn.commit()
    return result


def active_inventory(conn, config, *, started_at, include_xianyu):
    """Publish only positively checked listings; retain history for subsequent runs."""
    for row in conn.execute('SELECT data,seen_at FROM inventory ORDER BY seen_at DESC'):
        item = json.loads(row['data'])
        if item.get('stock') != 'in_stock' or item.get('link_invalid'):
            continue
        checked_at = item.get('checked_at') or ''
        if m.is_xianyu_url(item['url']):
            if not include_xianyu or item.get('stock_evidence') != 'Xianyu itemDO status via RapidAPI':
                continue
        if checked_at < started_at:
            continue
        if (config['web_search'].get('shopping_only')
                and item['source'].startswith(('Tavily /', 'Brave /'))
                and not m.shopping_link(item['url'])):
            continue
        product = m.Item(**{key: item[key] for key in m.Item.__dataclass_fields__ if key in item})
        if m.relevant(product, config):
            yield dict(item, last_checked=row['seen_at'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', default='runtime')
    args = parser.parse_args()
    mode = os.environ.get('SEARCH_MODE', 'search')
    if mode not in ('search', 'notify', 'baseline'):
        parser.error('Unsupported search mode')
    budget = os.environ.get('BUDGET_CNY', '2500')
    if not budget.isascii() or not budget.isdigit() or not 200 <= int(budget) <= 50000:
        parser.error('Budget must be an integer from 200 to 50000')
    if mode == 'notify' and not os.environ.get('FEISHU_WEBHOOK'):
        parser.error('Configure FEISHU_WEBHOOK before choosing notify')
    config = json.loads(Path('config.json').read_text())
    config['budget_cny'] = int(budget)
    only = os.environ.get('SEARCH_SOURCE', 'all')
    if only == 'all':
        only = None
    elif only not in [s['name'] for s in config['sources'] if s.get('enabled', True)]:
        parser.error('Unsupported search source')
    directory = Path(args.directory)
    directory.mkdir(parents=True, exist_ok=True)
    conn = m.db_open(directory / 'state.sqlite3')
    client = m.HTTP(config.get('timeout_seconds', 12),
                    browser=os.environ.get('SOFUBI_BROWSER_RENDER', 'false').lower() == 'true')
    try:
        include_xianyu = os.environ.get('INCLUDE_XIANYU', 'true').lower() == 'true'
        result = execute(config, client,
                         conn, mode, only, include_xianyu=include_xianyu)
        if os.environ.get('GITHUB_RUN_ID', '').isdigit():
            result['run_id'] = int(os.environ['GITHUB_RUN_ID'])
        result['search_scope'] = {'source': only or 'all', 'include_xianyu': include_xianyu}
        if os.environ.get('DAILY_SEARCH_DATE'):
            result['daily_search_date'] = os.environ['DAILY_SEARCH_DATE']
        inventory = list(active_inventory(conn, config, started_at=result['started_at'],
                                          include_xianyu=include_xianyu))
        result['published_products'] = len(inventory)
        published_urls = {item['url'] for item in inventory}
        result['events'] = [event for event in result['events'] if event['url'] in published_urls]
        (directory / 'latest.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
        (directory / 'inventory.json').write_text(json.dumps({
            'generated_at': result['generated_at'], 'items': inventory}, ensure_ascii=False, indent=2))
    finally:
        conn.close()
        client.close()
    summary = ('## Sofubi search completed\n\n'
               f"- Checked products: {result['checked_products']}\n"
               f"- Matching products: {result['matching_products']}\n"
               f"- New/restock/price events: {len(result['events'])}\n"
               f"- Source warnings: {len(result['warnings'])}\n\n"
               'Results are saved to the `sofubi-data` branch: `latest.json` and `inventory.json`.\n\n'
               'A successful workflow does not mean every shop was reachable. Check coverage and warnings in latest.json.\n'
               'Without a search API key, enabled public native searches and configured shops remain available.\n'
               f"Web discovery: {result.get('web_search', {}).get('provider') or 'not connected'}; "
               f"successful queries: {result.get('web_search', {}).get('queries_succeeded', 0)}\n")
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as target:
            target.write(summary)
    # Public Actions logs contain aggregate metrics, never the private inventory,
    # watch list, source response bodies or notification recipients.
    print(json.dumps({
        **{key: result.get(key) for key in ('mode', 'checked_products', 'matching_products',
                                           'published_products', 'performance')},
        'source_warnings': len(result.get('warnings', [])),
        'changes': len(result['events']),
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()
