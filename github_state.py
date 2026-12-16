"""Atomic private-repository storage for the manually triggered cloud runner."""
from __future__ import annotations
import argparse
import base64
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

BRANCH = 'sofubi-data'
MARKER = '.state-head.json'


class GitHubStorageError(RuntimeError):
    def __init__(self, message, *, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class GitHub:
    def __init__(self, *, for_workflow=False):
        # Public compute and private storage have separate repository/token scopes.
        self.repo = ('' if for_workflow else os.environ.get('SOFUBI_DATA_REPOSITORY', '')) or os.environ.get('GITHUB_REPOSITORY', '')
        self.token = ('' if for_workflow else os.environ.get('SOFUBI_DATA_TOKEN', '')) or os.environ.get('GITHUB_TOKEN', '')
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', self.repo) or not self.token:
            raise RuntimeError('GitHub runner credentials are missing')
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, path, method='GET', data=None, raw=False, allow_missing=False):
        request = urllib.request.Request(
            'https://api.github.com/repos/' + self.repo + path,
            data=json.dumps(data).encode() if data is not None else None,
            method=method,
            headers={'Authorization': 'Bearer ' + self.token,
                     'Accept': 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json',
                     'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'SofubiWatch-State',
                     'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=30) as response:
                payload = response.read()
                status = response.status
            return payload if raw else None if status == 204 else json.loads(payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_missing:
                return None
            raise GitHubStorageError('GitHub storage HTTP ' + str(exc.code),
                                     retryable=exc.code in (500, 502, 503, 504)) from None
        except (urllib.error.URLError, TimeoutError):
            raise GitHubStorageError('GitHub storage request timed out; history was not reset',
                                     retryable=True) from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_db(path):
    with sqlite3.connect('file:' + str(path.resolve()) + '?mode=ro', uri=True) as connection:
        if connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('History database is invalid')
        for table in ('inventory', 'pending'):
            connection.execute('SELECT * FROM ' + table + ' LIMIT 0')


def restore(api, directory):
    directory.mkdir(parents=True, exist_ok=True)
    ref = api.request('/git/ref/heads/' + BRANCH, allow_missing=True)
    head = ref['object']['sha'] if ref else None
    if head:
        payload = api.request('/contents/state.sqlite3?ref=' + urllib.parse.quote(head), raw=True)
        temporary = directory / 'state.download'
        temporary.write_bytes(payload)
        try:
            validate_db(temporary)
            temporary.replace(directory / 'state.sqlite3')
        finally:
            temporary.unlink(missing_ok=True)
        print('Previous search history restored.')
    else:
        if (directory / 'state.sqlite3').exists():
            raise RuntimeError('Unexpected local history during first initialization')
        print('First search: no history branch exists yet.')
    (directory / MARKER).write_text(json.dumps({'head': head}))


def save(api, directory):
    expected = json.loads((directory / MARKER).read_text())['head']
    ref = api.request('/git/ref/heads/' + BRANCH, allow_missing=True)
    current = ref['object']['sha'] if ref else None
    if current != expected:
        raise RuntimeError('Search history changed during this run; refusing to overwrite it')
    parent = current or (api.request('/git/ref/heads/main')['object']['sha']
                         if os.environ.get('SOFUBI_DATA_REPOSITORY') else os.environ['GITHUB_SHA'])
    if not re.fullmatch('[0-9a-f]{40}', parent):
        raise RuntimeError('Invalid source commit')
    validate_db(directory / 'state.sqlite3')
    source = api.request('/git/commits/' + parent)
    entries = []
    for name in ('state.sqlite3', 'latest.json', 'inventory.json'):
        payload = (directory / name).read_bytes()
        blob = api.request('/git/blobs', 'POST', {
            'content': base64.b64encode(payload).decode(), 'encoding': 'base64'})
        entries.append({'path': name, 'mode': '100644', 'type': 'blob', 'sha': blob['sha']})
    tree = api.request('/git/trees', 'POST', {'base_tree': source['tree']['sha'], 'tree': entries})
    commit = api.request('/git/commits', 'POST', {
        'message': 'Save Sofubi search results', 'tree': tree['sha'], 'parents': [parent]})
    sha = commit['sha']
    print(f'Prepared result commit {sha} (previous head: {expected or "none"}).', flush=True)
    publish(api, expected, sha)
    print('Results and history saved together to branch ' + BRANCH + '.')


def publish(api, expected, sha):
    for attempt in range(4):
        try:
            ref = api.request('/git/ref/heads/' + BRANCH, allow_missing=True)
            current = ref['object']['sha'] if ref else None
            if current == sha:
                return  # The previous write may have succeeded before a transport failure.
            if current != expected:
                raise RuntimeError('Search history changed before publish; refusing to overwrite it')
            if current:
                api.request('/git/refs/heads/' + BRANCH, 'PATCH', {'sha': sha, 'force': False})
            else:
                api.request('/git/refs', 'POST', {'ref': 'refs/heads/' + BRANCH, 'sha': sha})
            return
        except GitHubStorageError as exc:
            if not exc.retryable or attempt == 3:
                raise
            time.sleep(2 ** attempt)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['restore', 'save'])
    parser.add_argument('--directory', default='runtime')
    args = parser.parse_args()
    globals()[args.action](GitHub(), Path(args.directory))


if __name__ == '__main__':
    main()
