#!/usr/bin/env python3
"""Compare a public GitHub repository with its migrated Forgejo repository."""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen


class AuditError(Exception):
    pass


GIT_OBJECT_ID = re.compile(r'(?:[0-9a-f]{40}|[0-9a-f]{64})')
SNAPSHOT_VERSION = 2
PULL_REQUEST_STATES = {'open', 'closed', 'merged'}
VERSION = '0.4.0'


@dataclass(frozen=True)
class Repository:
    url: str
    api: str
    github: bool

    @classmethod
    def parse(cls, url, *, github):
        if not isinstance(url, str):
            raise AuditError('Use an HTTPS repository URL ending in /owner/repo.')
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
        if not github and parts.hostname == 'github.com':
            raise AuditError('The target must be a Forgejo repository.')
        owner, name = segments[-2:]
        root = f'https://{parts.netloc}'
        subpath = '/'.join(segments[:-2])
        if subpath:
            root = f'{root}/{subpath}'
        api_root = 'https://api.github.com' if github else f'{root}/api/v1'
        return cls(f'{root}/{owner}/{name}', f'{api_root}/repos/{owner}/{name}', github)


def get_json(url, *, token=None):
    request = Request(url, headers={'Accept': 'application/json', 'User-Agent': f'forge-audit/{VERSION}'})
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
        if not ref.startswith(('refs/heads/', 'refs/tags/')) or not GIT_OBJECT_ID.fullmatch(oid):
            raise AuditError(f'Unexpected Git ref from {url}')
        if not ref.endswith('^{}'):
            refs[ref] = oid
    return refs


@dataclass
class Snapshot:
    url: str
    refs: dict[str, str]
    issues: set[int]
    comments: dict[int, dict[int, tuple[str, str]]]
    releases: dict[str, dict[str, int]]
    captured_at: str | None = None
    pull_requests: dict[int, str] | None = None


def utc_timestamp(value):
    if not isinstance(value, str):
        raise ValueError('Expected an ISO 8601 timestamp')
    timestamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if timestamp.tzinfo is None:
        raise ValueError('Timestamp must include a time zone')
    return timestamp.astimezone(timezone.utc).isoformat()


def pull_request_state(pull_request):
    state = pull_request['state']
    if state == 'open':
        return state
    if state == 'closed':
        merged = pull_request.get('merged')
        if type(merged) is bool:
            return 'merged' if merged else 'closed'
        if 'merged_at' in pull_request:
            return 'merged' if pull_request['merged_at'] else 'closed'
    raise AuditError(f'Could not determine whether pull request #{pull_request["number"]} was merged')


def snapshot(url, refs, issues, comments, releases, pull_requests=None):
    """Normalize the Git refs and the public API payloads used by both providers."""
    issue_numbers = {issue['number'] for issue in issues if issue.get('pull_request') is None}
    pull_states = None
    if pull_requests is not None:
        pull_states = {}
        for pull_request in pull_requests:
            number = pull_request['number']
            if type(number) is not int or number <= 0 or number in issue_numbers or number in pull_states:
                raise AuditError(f'Invalid pull request number {number!r} in {url}')
            pull_states[number] = pull_request_state(pull_request)
    discussion_numbers = issue_numbers.union(pull_states or {})
    discussion_comments = defaultdict(dict)
    for comment in comments:
        thread_url = comment.get('pull_request_url') or comment.get('issue_url') or comment['html_url']
        thread = re.search(r'/(?:issues|pulls?)/(\d+)/?$', urlsplit(thread_url).path)
        if not thread:
            raise AuditError(f'Could not associate comment {comment["id"]} with an issue or pull request in {url}')
        number = int(thread[1])
        if number in discussion_numbers:
            try:
                timestamp = utc_timestamp(comment['created_at'])
            except ValueError as error:
                raise AuditError(f'Invalid timestamp for comment {comment["id"]} in {url}: {error}') from error
            body = comment['body'].replace('\r\n', '\n')
            discussion_comments[number][comment['id']] = (timestamp, sha256(body.encode('utf-8')).hexdigest())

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
    return Snapshot(url, refs, issue_numbers, discussion_comments, assets_by_release, pull_requests=pull_states)


def fetch(repo, *, token=None, include_pulls=True):
    metadata, _ = get_json(repo.api, token=token)
    if not isinstance(metadata, dict) or metadata.get('private') is not False:
        raise AuditError(f'Could not confirm that {repo.url} is public')
    issues = list_objects(f'{repo.api}/issues', repo, token=token, state='all')
    pulls = list_objects(f'{repo.api}/pulls', repo, token=token, state='all') if include_pulls else None
    comments = list_objects(f'{repo.api}/issues/comments', repo, token=token) if issues or pulls else []
    releases = list_objects(f'{repo.api}/releases', repo, token=token)
    for release in releases:
        if not release['draft']:
            release_id = release['id']
            if type(release_id) is not int or release_id <= 0:
                raise AuditError(f'Invalid release ID from {repo.url}')
            release['assets'] = list_objects(f'{repo.api}/releases/{release_id}/assets', repo, token=token)
    return snapshot(repo.url, git_refs(repo.url), issues, comments, releases, pull_requests=pulls)


def write_snapshot(path, data):
    version = SNAPSHOT_VERSION if data.pull_requests is not None else 1
    comment_number_key = 'number' if version == SNAPSHOT_VERSION else 'issue'
    payload = {
        'version': version,
        'repository': data.url,
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'refs': data.refs,
        'issues': sorted(data.issues),
        'comments': [
            {comment_number_key: number, 'id': comment_id, 'created_at': timestamp, 'sha256': digest}
            for number, comments in sorted(data.comments.items())
            for comment_id, (timestamp, digest) in sorted(comments.items())
        ],
        'releases': data.releases,
    }
    if data.pull_requests is not None:
        payload['pull_requests'] = [
            {'number': number, 'state': state} for number, state in sorted(data.pull_requests.items())
        ]
    encoded = json.dumps(payload, indent=2, sort_keys=True) + '\n'
    file = path.open('x', encoding='utf-8', newline='\n')
    try:
        with file:
            file.write(encoded)
    except BaseException:
        # A failed or interrupted write must not leave a partial baseline behind.
        path.unlink(missing_ok=True)
        raise


def read_snapshot(path, *, github):
    try:
        with path.open(encoding='utf-8-sig') as file:
            data = json.load(file)
        version = data['version']
        if type(version) is not int or version not in (1, SNAPSHOT_VERSION):
            raise AuditError(f'Unsupported snapshot version {version!r}')
        repo = Repository.parse(data['repository'], github=github)
        captured_at = utc_timestamp(data['captured_at'])
        refs, issues, releases = data['refs'], data['issues'], data['releases']
        if not isinstance(refs, dict) or not all(
            ref.startswith(('refs/heads/', 'refs/tags/')) and not ref.endswith('^{}')
            and isinstance(oid, str) and GIT_OBJECT_ID.fullmatch(oid)
            for ref, oid in refs.items()
        ):
            raise AuditError('Invalid Git refs')
        if not isinstance(issues, list) or not all(type(number) is int and number > 0 for number in issues):
            raise AuditError('Invalid issue numbers')
        issue_numbers = set(issues)
        if len(issues) != len(issue_numbers):
            raise AuditError('Duplicate issue numbers')
        pulls = None
        if version == SNAPSHOT_VERSION:
            if not isinstance(data['pull_requests'], list):
                raise AuditError('Invalid pull request list')
            pulls = {}
            for pull in data['pull_requests']:
                number, state = pull['number'], pull['state']
                if (type(number) is not int or number <= 0 or number in issue_numbers or number in pulls
                    or state not in PULL_REQUEST_STATES):
                    raise AuditError('Invalid pull request')
                pulls[number] = state
        discussion_numbers = issue_numbers.union(pulls or {})
        if not isinstance(releases, dict) or not all(
            tag and isinstance(assets, dict)
            and all(name and type(size) is int and size >= 0 for name, size in assets.items())
            for tag, assets in releases.items()
        ):
            raise AuditError('Invalid release assets')
        if not isinstance(data['comments'], list):
            raise AuditError('Invalid discussion comments')
        comments = defaultdict(dict)
        comment_number_key = 'number' if version == SNAPSHOT_VERSION else 'issue'
        for comment in data['comments']:
            number, comment_id, digest = comment[comment_number_key], comment['id'], comment['sha256']
            if (type(number) is not int or number not in discussion_numbers or type(comment_id) is not int
                or comment_id <= 0 or comment_id in comments[number]
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
                raise AuditError('Invalid discussion comment')
            comments[number][comment_id] = (utc_timestamp(comment['created_at']), digest)
        return Snapshot(repo.url, refs, issue_numbers, comments, releases, captured_at, pull_requests=pulls)
    except (AuditError, OSError, KeyError, TypeError, ValueError) as error:
        raise AuditError(f'Invalid snapshot {str(path)!r}: {error}') from error


def fetch_repository(value, *, github, token_env=None, include_pulls=True):
    repo = Repository.parse(value, github=github)
    token = None
    if github and token_env:
        token = os.environ.get(token_env)
        if not token:
            raise AuditError(f'Environment variable {token_env} is empty or unset')
    return fetch(repo, token=token, include_pulls=include_pulls)


def comparison_inputs(github, forgejo, token_env):
    source = None if '://' in github else read_snapshot(Path(github), github=True)
    target = None if '://' in forgejo else read_snapshot(Path(forgejo), github=False)
    include_pulls = all(data is None or data.pull_requests is not None for data in (source, target))
    if source is None:
        source = fetch_repository(github, github=True, token_env=token_env, include_pulls=include_pulls)
    if target is None:
        target = fetch_repository(forgejo, github=False, include_pulls=include_pulls)
    return source, target


def unmatched_comments(source, target, number):
    available = Counter(target.comments.get(number, {}).values())
    for comment_id, content in sorted(source.comments.get(number, {}).items()):
        if available[content]:
            available[content] -= 1
        else:
            yield comment_id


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
        for comment_id in unmatched_comments(source, target, number):
            findings.append({'kind': 'missing_comment', 'number': number, 'source_id': comment_id})
    if source.pull_requests is not None and target.pull_requests is not None:
        for number, state in sorted(source.pull_requests.items()):
            if number not in target.pull_requests:
                findings.append({'kind': 'missing_pull_request', 'number': number})
                continue
            if state != target.pull_requests[number]:
                findings.append({'kind': 'changed_pull_request_state', 'number': number,
                                 'source': state, 'target': target.pull_requests[number]})
            for comment_id in unmatched_comments(source, target, number):
                findings.append({'kind': 'missing_pull_request_comment', 'number': number, 'source_id': comment_id})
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
    'missing_pull_request': 'Missing pull request #{number}',
    'changed_pull_request_state': 'Changed pull request state for #{number} ({source} -> {target})',
    'missing_pull_request_comment': 'No matching discussion comment on pull request #{number} (GitHub comment ID {source_id})',
    'missing_release': 'Missing release {tag!r}',
    'missing_asset': 'Missing release asset {asset!r} in {tag!r} ({source_size} bytes on GitHub)',
    'changed_asset_size': 'Changed release asset size for {asset!r} in {tag!r} ({source_size} -> {target_size} bytes)',
}


def markdown_text(value):
    text = escape(' '.join(str(value).splitlines()), quote=False)
    return re.sub(r'([\\`*_\[\]~|])', r'\\\1', text)


def markdown_link(label, url):
    return f'[{markdown_text(label)}](<{quote(url, safe=":/%#[]")}>)'


def markdown_report(source, target, findings, pull_requests_checked):
    lines = ['# Forge Audit', '']
    for label, data in (('GitHub', source), ('Forgejo', target)):
        captured = f' (snapshot {markdown_text(data.captured_at)})' if data.captured_at else ''
        lines.append(f'- **{label}** {markdown_link(data.url, data.url)}{captured}')
    lines.extend(['', f'Pull requests checked: **{"yes" if pull_requests_checked else "no"}**', ''])
    if not findings:
        lines.append('**No differences in the checked data.**')
        return '\n'.join(lines)

    lines.extend([f'## Differences ({len(findings)})', ''])
    for finding in findings:
        message = markdown_text(MESSAGES[finding['kind']].format(**finding))
        path = None
        if 'number' in finding:
            section = 'pull' if 'pull_request' in finding['kind'] else 'issues'
            path = f'{section}/{finding["number"]}'
            if 'source_id' in finding:
                path += f'#issuecomment-{finding["source_id"]}'
        elif 'tag' in finding:
            path = f'releases/tag/{quote(finding["tag"], safe="")}'
        if path:
            message += ' ' + markdown_link('View on GitHub', f'{source.url}/{path}')
        lines.append(f'- {message}')
    return '\n'.join(lines)


def demo_snapshots(scenario):
    examples = Path(__file__).resolve().parent / 'examples'
    if scenario == 'pull-request':
        examples /= 'pull-request'
    for platform in ('github', 'forgejo'):
        with (examples / f'{platform}.json').open(encoding='utf-8') as file:
            yield snapshot(**json.load(file))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=f'Forge Audit {VERSION}')
    commands = parser.add_subparsers(dest='command', required=True)
    pair = commands.add_parser('compare', help='Compare public repository URLs or saved snapshots')
    pair.add_argument('github', metavar='GITHUB', help='GitHub repository URL or snapshot file')
    pair.add_argument('forgejo', metavar='FORGEJO', help='Forgejo repository URL or snapshot file')
    capture = commands.add_parser('snapshot', help='Save the current state of a public GitHub or Forgejo repository')
    capture.add_argument('url', metavar='REPOSITORY_URL')
    capture.add_argument('-o', '--output', type=Path, required=True, help='path to a new JSON snapshot')
    for command in (pair, capture):
        command.add_argument('--github-token-env', metavar='VARIABLE', help='read an optional GitHub API token from VARIABLE')
    demo = commands.add_parser('demo', help='Run an offline example')
    demo.add_argument('--scenario', choices=('release', 'pull-request'), default='release')
    for command in (pair, demo):
        command.add_argument('--format', choices=('text', 'json', 'markdown'), default='text')
    args = parser.parse_args(argv)

    try:
        if args.command == 'snapshot':
            if args.output.exists():
                raise AuditError(f'Snapshot already exists: {args.output}')
            data = fetch_repository(args.url, github=urlsplit(args.url).hostname == 'github.com',
                                    token_env=args.github_token_env)
            write_snapshot(args.output, data)
            print(f'Saved snapshot of {data.url} to {args.output}')
            return 0
        if args.command == 'demo':
            source, target = demo_snapshots(args.scenario)
        else:
            source, target = comparison_inputs(args.github, args.forgejo, args.github_token_env)
        findings = compare(source, target)
    except (AuditError, OSError, KeyError, TypeError, ValueError) as error:
        if args.command == 'snapshot':
            print(f'Snapshot not saved: {error}', file=sys.stderr)
        elif args.format == 'json':
            print(json.dumps({'status': 'incomplete', 'error': str(error)}))
        elif args.format == 'markdown':
            print(f'# Forge Audit\n\n**Comparison incomplete.**\n\n{markdown_text(error)}')
        else:
            print(f'Comparison incomplete: {error}', file=sys.stderr)
        return 2

    pull_requests_checked = source.pull_requests is not None and target.pull_requests is not None
    if args.format == 'json':
        report = {'status': 'differences' if findings else 'match', 'source': source.url,
                  'target': target.url, 'findings': findings, 'pull_requests_checked': pull_requests_checked}
        for side, data in (('source', source), ('target', target)):
            if data.captured_at:
                report[f'{side}_captured_at'] = data.captured_at
        print(json.dumps(report, indent=2))
    elif args.format == 'markdown':
        print(markdown_report(source, target, findings, pull_requests_checked))
    else:
        for label, data in (('GitHub ', source), ('Forgejo', target)):
            captured = f' (snapshot {data.captured_at})' if data.captured_at else ''
            print(f'{label} {data.url}{captured}')
        if args.command == 'compare' and not pull_requests_checked:
            print('Pull request checks require pull request data in both inputs.')
        for finding in findings:
            print(f'- {MESSAGES[finding["kind"]].format(**finding)}')
        print(f'Differences: {len(findings)}' if findings else 'No differences in the checked data.')
    return 1 if findings else 0


if __name__ == '__main__':
    sys.exit(main())
