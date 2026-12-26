"""Offline tests for the cumulative release badge, with no GitHub writes."""
import base64
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('counter', Path(__file__).resolve().parents[1] / 'scripts/update-downloads.py')
counter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(counter)


def release(*pairs, draft=False):
    return {'id': 12, 'draft': draft, 'tag_name': 'v1', 'assets': [
        {'id': key, 'download_count': count, 'state': 'uploaded', 'name': 'same-name.zip'} for key, count in pairs
    ]}


def stored(data):
    return {'sha': 'previous', 'content': base64.b64encode(json.dumps(data).encode()).decode()}


class DownloadContracts(unittest.TestCase):
    def test_deletion_replacement_and_duplicates(self):
        initial = counter.observe({}, [release((1, 1000), (2, 5))])
        self.assertEqual(counter.observe(initial, []), initial)
        self.assertEqual(counter.observe(initial, [release((2, 4)), release((2, 5))]), initial)
        updated = counter.observe(initial, [release((2, 8), (3, 2)), release((3, 2)), release((4, 9), draft=True)])
        self.assertEqual(counter.snapshot(updated)['display'], '1,010+')
        self.assertEqual(counter.snapshot(initial)['total'], 1005)

    def test_expected_branch_and_no_empty_commits(self):
        state = stored(counter.snapshot(counter.observe({}, [release((1, 2))])))
        with patch.object(counter, 'gh', side_effect=[state, [[release((1, 2))]]]) as api:
            counter.main()
            self.assertEqual(api.call_count, 2)
        with patch.object(counter, 'gh', side_effect=[state, [[release((1, 3))], [release((2, 4))]], {}]) as api:
            counter.main()
            write = api.call_args
            self.assertIn('PUT', write.args)
            body = json.loads(write.kwargs['body'])
            self.assertEqual((body['branch'], body['sha']), ('download-stats', 'previous'))
            self.assertEqual(json.loads(base64.b64decode(body['content']))['total'], 7)

    def test_paginated_assets_and_incomplete_upload(self):
        large = release(*[(i, 1) for i in range(1, 31)])
        last = release((31, 6), (32, 9))
        last['assets'][1]['state'] = 'starter'
        with patch.object(counter, 'gh', side_effect=[[[large]], [large['assets'], last['assets']]]):
            self.assertEqual(counter.snapshot(counter.observe({}, counter.public_releases()))['total'], 36)

    def test_invalid_data_never_resets_history(self):
        with patch.object(counter, 'gh', return_value=stored(dict(counter.snapshot({}), total=42))) as api:
            with self.assertRaises(ValueError):
                counter.main()
            api.assert_called_once()
        for invalid in (True, -1, 1.5, None, '7'):
            with self.assertRaises(ValueError):
                counter.observe({}, [release((1, invalid))])


if __name__ == '__main__':
    unittest.main()
