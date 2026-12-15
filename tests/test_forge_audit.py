from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import forge_audit


ROOT = Path(__file__).resolve().parents[1]


def load_example(platform):
    return json.loads((ROOT / 'examples' / f'{platform}.json').read_text(encoding='utf-8'))


class AuditTests(unittest.TestCase):
    def test_demo_reports_exactly_one_missing_release_asset(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / 'forge_audit.py'), 'demo', '--format', 'json'],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['findings'], [{
            'kind': 'missing_asset', 'tag': 'v2.4.0', 'asset': 'field-notes-windows-amd64.zip',
            'source_size': 1258291,
        }])

    def test_restoring_the_asset_makes_demo_repositories_match(self):
        github, forgejo = load_example('github'), load_example('forgejo')
        forgejo['releases'][0]['assets'].append(github['releases'][0]['assets'][1])
        self.assertEqual(forge_audit.compare(forge_audit.snapshot(**github), forge_audit.snapshot(**forgejo)), [])

    def test_an_extra_comment_does_not_hide_a_lost_comment(self):
        github, forgejo = load_example('github'), load_example('forgejo')
        forgejo['comments'][0]['body'] = 'Written after the migration.'
        differences = forge_audit.compare(forge_audit.snapshot(**github), forge_audit.snapshot(**forgejo))
        self.assertIn({'kind': 'missing_comment', 'number': 184, 'source_id': 800}, differences)

    def test_compare_fetches_paginated_release_assets_from_both_platforms(self):
        github, forgejo = load_example('github'), load_example('forgejo')
        source = forge_audit.Repository.parse(github['url'], github=True)
        target = forge_audit.Repository.parse(forgejo['url'], github=False)
        requests = []

        def fake_json(url, *, token=None):
            parts = urlsplit(url)
            repo = source if parts.netloc == 'api.github.com' else target
            data = github if repo.github else forgejo
            endpoint = parts.path.removeprefix(urlsplit(repo.api).path)
            params = parse_qs(parts.query)
            requests.append((repo.github, endpoint, params))
            if not endpoint:
                return {'private': False}, {}
            size_parameter = 'per_page' if repo.github else 'limit'
            self.assertIn(size_parameter, params)
            if endpoint == '/issues':
                self.assertEqual(params['state'], ['all'])
                return data['issues'], {}
            if endpoint == '/issues/comments':
                return data['comments'], {}
            if endpoint == '/releases':
                return [{**data['releases'][0], 'assets': []}], {}
            release = data['releases'][0]
            self.assertEqual(endpoint, f'/releases/{release["id"]}/assets')
            if repo.github and params['page'] == ['1']:
                link = url.removesuffix('page=1') + 'page=2'
                return release['assets'][:1], {'Link': f'<{link}>; rel="next"'}
            return release['assets'][1:] if repo.github else release['assets'], {}

        output = StringIO()
        with patch.object(forge_audit, 'get_json', side_effect=fake_json), patch.object(
            forge_audit, 'git_refs', side_effect=[github['refs'], forgejo['refs']]
        ), redirect_stdout(output):
            result = forge_audit.main(['compare', source.url, target.url, '--format', 'json'])
        self.assertEqual(result, 1)
        self.assertEqual([item['kind'] for item in json.loads(output.getvalue())['findings']], ['missing_asset'])
        self.assertIn((True, '/releases/13/assets', {'page': ['2'], 'per_page': ['100']}), requests)
        self.assertIn((False, '/releases/3/assets', {'page': ['1'], 'limit': ['50']}), requests)

    def test_truncated_result_is_an_incomplete_check(self):
        output = StringIO()
        with patch.object(forge_audit, 'get_json', side_effect=[
            ({'private': False}, {}), ([], {'X-Total-Count': '1'}),
        ]), redirect_stdout(output):
            result = forge_audit.main([
                'compare', 'https://github.com/x/y', 'https://codeberg.org/x/y', '--format', 'json',
            ])
        self.assertEqual(result, 2)
        report = json.loads(output.getvalue())
        self.assertEqual(report['status'], 'incomplete')
        self.assertNotIn('findings', report)

    def test_a_size_mismatch_and_missing_ref_are_reported(self):
        github = load_example('github')
        forgejo = deepcopy(github)
        forgejo['releases'][0]['assets'][0]['size'] = 1
        del forgejo['refs']['refs/tags/v2.4.0']
        result = forge_audit.compare(forge_audit.snapshot(**github), forge_audit.snapshot(**forgejo))
        self.assertEqual([finding['kind'] for finding in result], ['missing_ref', 'changed_asset_size'])

    def test_saved_snapshots_compare_offline_without_exporting_comment_text(self):
        github, forgejo = load_example('github'), load_example('forgejo')
        source, target = forge_audit.snapshot(**github), forge_audit.snapshot(**forgejo)
        with TemporaryDirectory() as directory:
            before, after = Path(directory) / 'before.json', Path(directory) / 'after.json'
            with patch.object(forge_audit, 'fetch', side_effect=[source, target]), redirect_stdout(StringIO()):
                self.assertEqual(forge_audit.main(['snapshot', source.url, '-o', str(before)]), 0)
                self.assertEqual(forge_audit.main(['snapshot', target.url, '-o', str(after)]), 0)

            saved = before.read_text(encoding='utf-8')
            self.assertNotIn(github['comments'][0]['body'], saved)
            self.assertEqual(len(json.loads(saved)['comments'][0]['sha256']), 64)
            output = StringIO()
            with patch.object(forge_audit, 'fetch') as fetch, redirect_stdout(output):
                result = forge_audit.main(['compare', str(before), str(after), '--format', 'json'])
                fetch.assert_not_called()
            self.assertEqual(result, 1)
            report = json.loads(output.getvalue())
            self.assertEqual(report['findings'], forge_audit.compare(source, target))
            self.assertTrue(report['source_captured_at'].endswith('+00:00'))
            self.assertTrue(report['target_captured_at'].endswith('+00:00'))

    def test_saved_baseline_ignores_issues_created_on_github_after_capture(self):
        github, forgejo = load_example('github'), load_example('forgejo')
        forgejo['releases'][0]['assets'].append(github['releases'][0]['assets'][1])
        target = forge_audit.snapshot(**forgejo)
        with TemporaryDirectory() as directory:
            before = Path(directory) / 'before.json'
            forge_audit.write_snapshot(before, forge_audit.snapshot(**github))
            github['issues'].append({'number': 185})
            self.assertEqual(forge_audit.compare(forge_audit.snapshot(**github), target), [
                {'kind': 'missing_issue', 'number': 185},
            ])
            output = StringIO()
            with patch.object(forge_audit, 'fetch', return_value=target) as fetch, redirect_stdout(output):
                result = forge_audit.main(['compare', str(before), target.url, '--format', 'json'])
                fetch.assert_called_once_with(forge_audit.Repository.parse(target.url, github=False), token=None)
            self.assertEqual(result, 0)
            self.assertEqual(json.loads(output.getvalue())['findings'], [])

    def test_unsupported_snapshot_schema_cannot_produce_a_comparison(self):
        with TemporaryDirectory() as directory:
            before = Path(directory) / 'before.json'
            before.write_text('{"version": 2}', encoding='utf-8')
            output = StringIO()
            with patch.object(forge_audit, 'fetch') as fetch, redirect_stdout(output):
                result = forge_audit.main(['compare', str(before), 'https://codeberg.org/x/y', '--format', 'json'])
                fetch.assert_not_called()
            self.assertEqual(result, 2)
            report = json.loads(output.getvalue())
            self.assertEqual(report['status'], 'incomplete')
            self.assertIn('Unsupported snapshot version', report['error'])
            self.assertNotIn('findings', report)

    def test_snapshot_never_overwrites_a_baseline(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'before.json'
            path.write_text('existing baseline', encoding='utf-8')
            error = StringIO()
            with patch.object(forge_audit, 'fetch') as fetch, redirect_stderr(error):
                result = forge_audit.main(['snapshot', 'https://github.com/x/y', '-o', str(path)])
                fetch.assert_not_called()
            self.assertEqual(result, 2)
            self.assertIn('Snapshot already exists', error.getvalue())
            self.assertEqual(path.read_text(encoding='utf-8'), 'existing baseline')

    def test_capture_failure_leaves_no_snapshot(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'before.json'
            with patch.object(forge_audit, 'fetch', side_effect=forge_audit.AuditError('HTTP 503')), redirect_stderr(StringIO()):
                result = forge_audit.main(['snapshot', 'https://github.com/x/y', '-o', str(path)])
            self.assertEqual(result, 2)
            self.assertFalse(path.exists())


if __name__ == '__main__':
    unittest.main()
