"""Validate cross-repository setup and load private runtime configuration safely."""
import json
import os
from pathlib import Path
from urllib.parse import quote

from github_state import GitHub


def prepare(env, api, target):
    required = ['SOFUBI_DATA_REPOSITORY', 'SOFUBI_DATA_TOKEN',
                'EBAY_CLIENT_ID', 'EBAY_CLIENT_SECRET', 'RAPIDAPI_KEY']
    missing = [name for name in required if not env.get(name, '').strip()]
    if not (env.get('TAVILY_API_KEY') or env.get('BRAVE_SEARCH_API_KEY')):
        missing.append('TAVILY_API_KEY or BRAVE_SEARCH_API_KEY')
    app = ('FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID')
    if any(env.get(name) for name in app):
        missing.extend(name for name in app if not env.get(name, '').strip())
    elif not env.get('FEISHU_WEBHOOK'):
        missing.append('Feishu application credentials or FEISHU_WEBHOOK')
    if missing:
        raise RuntimeError('Missing repository secrets/settings: ' + ', '.join(missing))
    if api.repo == env.get('GITHUB_REPOSITORY'):
        raise RuntimeError('Private data must use a separate repository')
    metadata = api.request('')
    if metadata.get('private') is not True:
        raise RuntimeError('Data repository must remain private; refusing to read or write data')
    if metadata.get('permissions', {}).get('push') is False:
        raise RuntimeError('Data token requires Contents read/write on the private data repository')
    branch = metadata.get('default_branch', 'main')
    head = api.request('/git/ref/heads/' + quote(branch, safe=''))['object']['sha']
    config = json.loads(api.request('/contents/config.json?ref=' + head, raw=True))
    if not isinstance(config, dict) or not isinstance(config.get('brands'), list):
        raise RuntimeError('Private search configuration is invalid')
    target.write_text(json.dumps(config, ensure_ascii=False, indent=2))
    target.chmod(0o600)
    print('Private data destination and source configuration verified; contents are not logged.')


if __name__ == '__main__':
    try:
        prepare(os.environ, GitHub(), Path('config.json'))
    except Exception as exc:
        if type(exc) is RuntimeError:
            raise SystemExit(str(exc)) from None
        raise SystemExit('Runner setup failed (' + type(exc).__name__ + '); check repository access/configuration.') from None
