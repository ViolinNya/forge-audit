#!/usr/bin/env python3
"""Compare a public GitHub repository with its migrated Forgejo repository."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen


class AuditError(Exception):
    pass


@dataclass(frozen=True)
class Repository:
    url: str
    api: str
    github: bool

    @classmethod
    def parse(cls, url, *, github):
        parts = urlsplit(url)
        segments = parts.path.strip('/').removesuffix('.git').split('/')
        if (
            parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or len(segments) < 2
            or not all(re.fullmatch(r'[A-Za-z0-9_.~-]+', part) and part not in {'.', '..'}
                       for part in segments)
        ):
            raise AuditError('Use an HTTPS repository URL ending in /owner/repo.')
        if github and (parts.netloc.lower() != 'github.com' or len(segments) != 2):
            raise AuditError('The source must be a github.com repository.')
        owner, name = segments[-2:]
        root = f'https://{parts.netloc}'
        subpath = '/'.join(segments[:-2])
        if subpath:
            root = f'{root}/{subpath}'
        api_root = 'https://api.github.com' if github else f'{root}/api/v1'
        return cls(f'{root}/{owner}/{name}', f'{api_root}/repos/{owner}/{name}', github)


def get_json(url, *, token=None):
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': 'forge-audit/0.1'})
    if token and urlsplit(url).netloc == 'api.github.com':
        request.add_unredirected_header('Authorization', f'Bearer {token}')
    try:
        with urlopen(request, timeout=30) as response:
            return json.load(response), response.headers
    except HTTPError as error:
        if urlsplit(url).netloc == 'api.github.com' and (
            error.code == 429 or error.headers.get('X-RateLimit-Remaining') == '0'
        ):
            raise AuditError('GitHub API rate limit reached. Retry later or use --github-token-env.') from error
        raise AuditError(f'HTTP {error.code} reading {url}') from error
    except (URLError, OSError, ValueError) as error:
        raise AuditError(f'Could not read JSON from {url}: {error}') from error


def list_objects(url, repo, *, token=None, **filters):
    page_size = {'per_page': 100} if repo.github else {'limit': 50}
    path = f'{url}?{urlencode({**filters, **page_size})}'
    next_url = f'{path}&page=1'
    visited = set()
    objects = []
    while next_url:
        parts = urlsplit(next_url)
        if next_url in visited or parts.scheme != 'https' or parts.netloc != urlsplit(url).netloc:
            raise AuditError(f'Invalid pagination link for {url}')
        visited.add(next_url)
        batch, headers = get_json(next_url, token=token)
        if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
            raise AuditError(f'Expected a JSON array of objects from {next_url}')
        objects.extend(batch)
        link = re.search(r'<([^>]+)>\s*;\s*rel="next"', headers.get('Link', ''))
        if link:
            next_url = urljoin(next_url, link[1])
        else:
            next_url = None
            count = headers.get('X-Total-Count', '')
            if count.isdecimal() and len(objects) < int(count):
                raise AuditError(f'Pagination ended early for {url} ({len(objects)} of {count})')
    return objects


def git_refs(url):
    try:
        result = subprocess.run(
            ['git', '-c', 'credential.helper=', 'ls-remote', '--heads', '--tags', '--', f'{url}.git'],
            capture_output=True, encoding='utf-8', check=False, timeout=45,
            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        raise AuditError(f'Could not read Git refs from {url}: {error}') from error
    if result.returncode:
        raise AuditError(f'Could not read Git refs from {url}: {result.stderr.strip()}')
    refs = {}
    for line in result.stdout.splitlines():
        oid, _, ref = line.partition('\t')
        if not ref.startswith(('refs/heads/', 'refs/tags/')) or not re.fullmatch(r'[0-9a-f]{40,64}', oid):
            raise AuditError(f'Unexpected Git ref from {url}')
        if not ref.endswith('^{}'):
            refs[ref] = oid
    return refs


@dataclass
class Snapshot:
    url: str
    refs: dict
    issues: set
    comments: dict
    releases: dict


def snapshot(url, refs, issues, comments, releases):
    """Normalize the Git refs and the public API payloads used by both providers."""
    issue_numbers = {issue['number'] for issue in issues if issue.get('pull_request') is None}
    issue_comments = defaultdict(dict)
    for comment in comments:
        if comment.get('pull_request_url'):
            continue
        issue_url = comment.get('issue_url') or comment['html_url']
        number = re.search(r'/issues/(\d+)/?$', urlsplit(issue_url).path)
        if not number:
            if re.search(r'/pulls?/(\d+)/?$', urlsplit(issue_url).path):
                continue
            raise AuditError(f'Could not associate comment {comment["id"]} with an issue in {url}')
        issue_number = int(number[1])
        if issue_number in issue_numbers:
            timestamp = datetime.fromisoformat(comment['created_at'].replace('Z', '+00:00'))
            if timestamp.tzinfo is None:
                raise AuditError(f'Comment {comment["id"]} in {url} has no time zone')
            timestamp = timestamp.astimezone(timezone.utc).isoformat()
            body = comment['body'].replace('\r\n', '\n')
            issue_comments[issue_number][comment['id']] = (timestamp, body)

    assets_by_release = {}
    for release in releases:
        if release['draft']:
            continue
        tag = release['tag_name']
        if tag in assets_by_release:
            raise AuditError(f'Multiple published releases for tag {tag!r} in {url}')
        assets = {}
        for asset in release['assets']:
            name, size = asset['name'], asset['size']
            if name in assets or type(size) is not int or size < 0:
                raise AuditError(f'Invalid asset metadata in release {tag!r} in {url}')
            assets[name] = size
        assets_by_release[tag] = assets
    return Snapshot(url, refs, issue_numbers, issue_comments, assets_by_release)


def fetch(repo, *, token=None):
    metadata, _ = get_json(repo.api, token=token)
    if not isinstance(metadata, dict) or metadata.get('private') is not False:
        raise AuditError(f'Could not confirm that {repo.url} is public')
    issues = list_objects(f'{repo.api}/issues', repo, token=token, state='all')
    comments = list_objects(f'{repo.api}/issues/comments', repo, token=token) if issues else []
    releases = list_objects(f'{repo.api}/releases', repo, token=token)
    for release in releases:
        if not release['draft']:
            release_id = release['id']
            if type(release_id) is not int or release_id <= 0:
                raise AuditError(f'Invalid release ID from {repo.url}')
            release['assets'] = list_objects(f'{repo.api}/releases/{release_id}/assets', repo, token=token)
    return snapshot(repo.url, git_refs(repo.url), issues, comments, releases)


def compare(source, target):
    findings = []
    for ref, oid in sorted(source.refs.items()):
        if ref not in target.refs:
            findings.append({'kind': 'missing_ref', 'ref': ref})
        elif oid != target.refs[ref]:
            findings.append({'kind': 'changed_ref', 'ref': ref, 'source': oid, 'target': target.refs[ref]})
    for number in sorted(source.issues):
        if number not in target.issues:
            findings.append({'kind': 'missing_issue', 'number': number})
            continue
        old_comments = source.comments.get(number, {})
        unmatched = Counter(target.comments.get(number, {}).values())
        for comment_id, content in sorted(old_comments.items()):
            if unmatched[content]:
                unmatched[content] -= 1
            else:
                findings.append({'kind': 'missing_comment', 'number': number, 'source_id': comment_id})
    for tag, assets in sorted(source.releases.items()):
        if tag not in target.releases:
            findings.append({'kind': 'missing_release', 'tag': tag})
            continue
        target_assets = target.releases[tag]
        for asset, size in sorted(assets.items()):
            if asset not in target_assets:
                findings.append({'kind': 'missing_asset', 'tag': tag, 'asset': asset, 'source_size': size})
            elif size != target_assets[asset]:
                findings.append({'kind': 'changed_asset_size', 'tag': tag, 'asset': asset,
                                 'source_size': size, 'target_size': target_assets[asset]})
    return findings


MESSAGES = {
    'missing_ref': 'Missing Git ref {ref!r}',
    'changed_ref': 'Changed Git ref {ref!r} ({source} -> {target})',
    'missing_issue': 'Missing issue #{number}',
    'missing_comment': 'No matching comment on issue #{number} (GitHub comment ID {source_id})',
    'missing_release': 'Missing release {tag!r}',
    'missing_asset': 'Missing release asset {asset!r} in {tag!r} ({source_size} bytes on GitHub)',
    'changed_asset_size': 'Changed release asset size for {asset!r} in {tag!r} ({source_size} -> {target_size} bytes)',
}


def demo_snapshots():
    examples = Path(__file__).resolve().parent / 'examples'
    for platform in ('github', 'forgejo'):
        with (examples / f'{platform}.json').open(encoding='utf-8') as file:
            yield snapshot(**json.load(file))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    pair = commands.add_parser('compare', help='Compare two public HTTPS repository URLs')
    pair.add_argument('github', metavar='GITHUB_URL')
    pair.add_argument('forgejo', metavar='FORGEJO_URL')
    pair.add_argument('--github-token-env', metavar='VARIABLE', help='read an optional GitHub API token from VARIABLE')
    demo = commands.add_parser('demo', help='Run the offline example with a missing release asset')
    for command in (pair, demo):
        command.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)

    try:
        if args.command == 'demo':
            source, target = demo_snapshots()
        else:
            source_repo = Repository.parse(args.github, github=True)
            target_repo = Repository.parse(args.forgejo, github=False)
            token = None
            if args.github_token_env:
                token = os.environ.get(args.github_token_env)
                if not token:
                    raise AuditError(f'Environment variable {args.github_token_env} is empty or unset')
            source, target = fetch(source_repo, token=token), fetch(target_repo)
        findings = compare(source, target)
    except (AuditError, OSError, KeyError, TypeError, ValueError) as error:
        if args.format == 'json':
            print(json.dumps({'status': 'incomplete', 'error': str(error)}))
        else:
            print(f'Comparison incomplete: {error}', file=sys.stderr)
        return 2

    if args.format == 'json':
        report = {'status': 'differences' if findings else 'match', 'source': source.url,
                  'target': target.url, 'findings': findings}
        print(json.dumps(report, indent=2))
    else:
        print(f'GitHub  {source.url}\nForgejo {target.url}')
        for finding in findings:
            print(f'- {MESSAGES[finding["kind"]].format(**finding)}')
        print(f'Differences: {len(findings)}' if findings else 'No differences in the checked data.')
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
