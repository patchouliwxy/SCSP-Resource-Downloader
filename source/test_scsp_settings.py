from types import SimpleNamespace
import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import scsp_cache
import scsp_diff
import scsp_download as core
import scsp_update
import scsp_web as web
from test_scsp_web import catalog, resource


class CacheTests(unittest.TestCase):
    def test_inspect_and_clear_temp_budget_and_all(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / '.scsp-cache'
            thumbs = root / 'wardrobe-thumbnails'
            cache.mkdir()
            thumbs.mkdir()
            old_file = cache / 'AAAA'
            new_file = cache / 'BBBB'
            part_file = cache / 'CCCC.part'
            old_file.write_bytes(b'x' * (600 * 1024))
            new_file.write_bytes(b'y' * (600 * 1024))
            part_file.write_bytes(b'z' * (100 * 1024))
            os.utime(old_file, (1000, 1000))
            os.utime(new_file, (2000, 2000))
            (thumbs / 'icon1.png').write_bytes(b'pngdata')

            stats = scsp_cache.inspect_cache(cache, thumbs)
            self.assertEqual(stats['cached_files'], 2)
            self.assertEqual(stats['cached_bytes'], 1200 * 1024)
            self.assertEqual(stats['temp_files'], 1)
            self.assertEqual(stats['temp_bytes'], 100 * 1024)
            self.assertEqual(stats['thumbnails']['files'], 1)

            temp_result = scsp_cache.clear_cache(cache, mode='temp', thumbnails_dir=thumbs)
            self.assertEqual(temp_result['removed_files'], 1)
            self.assertFalse(part_file.exists())
            self.assertTrue(old_file.exists())

            budget_result = scsp_cache.clear_cache(cache, mode='budget', max_mb=0.8, thumbnails_dir=thumbs)
            self.assertEqual(budget_result['removed_files'], 1)
            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())

            all_result = scsp_cache.clear_cache(cache, mode='all', include_thumbnails=True, thumbnails_dir=thumbs)
            self.assertEqual(all_result['removed_files'], 1)
            self.assertEqual(all_result['removed_thumbnails'], 1)
            self.assertFalse(new_file.exists())
            self.assertFalse((thumbs / 'icon1.png').exists())

    def test_rejects_symlink_or_reparse_point_inside_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / '.scsp-cache'
            cache.mkdir()
            item = cache / 'fake_junction'
            item.write_bytes(b'abc')
            orig_lstat = Path.lstat

            def fake_lstat(path_self):
                res = orig_lstat(path_self)
                if path_self.name == 'fake_junction':
                    return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT, st_mode=res.st_mode)
                return res

            with patch.object(Path, 'lstat', fake_lstat):
                with self.assertRaises(core.DownloadError):
                    scsp_cache.inspect_cache(cache)
            self.assertTrue(item.exists())


class SettingsHTTPTests(unittest.TestCase):
    def _start_server(self, root: Path, initial_entries=None):
        c = catalog(initial_entries if initial_entries is not None else [resource('m_head_10.prefab')])
        manager = web.Downloads(c, root / 'out', root / '.scsp-cache')
        handler = web.make_handler(c, manager, root / 'official-current-index.json', root=root)
        server = web.LocalHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, manager

    def test_settings_and_cache_endpoints_with_busy_guard(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / '.scsp-cache'
            cache.mkdir()
            (cache / 'ABC').write_bytes(b'12345')
            server, manager = self._start_server(root)
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
                headers = {'Content-Type': 'application/json', 'X-SCSP-Client': '1'}

                conn.request('GET', '/api/settings')
                res = conn.getresponse()
                self.assertEqual(res.status, 200)
                data = json.loads(res.read())
                self.assertEqual(data['cache']['cached_files'], 1)
                self.assertEqual(data['cache']['cached_bytes'], 5)

                # Guard without header returns 403.
                conn.request('POST', '/api/cache/clear', json.dumps({'mode': 'all'}), {'Content-Type': 'application/json'})
                res = conn.getresponse(); res.read()
                self.assertEqual(res.status, 403)

                # Busy download job blocks cache cleanup with 409.
                manager.jobs['busy'] = {'id': 'busy', 'status': 'running'}
                conn.request('POST', '/api/cache/clear', json.dumps({'mode': 'all'}), headers)
                res = conn.getresponse(); res.read()
                self.assertEqual(res.status, 409)
                self.assertTrue((cache / 'ABC').exists())

                manager.jobs.clear()
                conn.request('POST', '/api/cache/clear', json.dumps({'mode': 'all'}), headers)
                res = conn.getresponse()
                self.assertEqual(res.status, 200)
                cleared = json.loads(res.read())
                self.assertEqual(cleared['freed_bytes'], 5)
                self.assertFalse((cache / 'ABC').exists())
                conn.close()
            finally:
                server.shutdown(); server.server_close(); manager.pool.shutdown(wait=True)

    def test_update_endpoint_validates_runs_and_reloads_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, manager = self._start_server(root)
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
                headers = {'Content-Type': 'application/json', 'X-SCSP-Client': '1'}

                # Invalid input returns 400.
                conn.request('POST', '/api/update', json.dumps({'game_version': '2.20.0', 'resource_version': '20006500'}), headers)
                res = conn.getresponse(); res.read()
                self.assertEqual(res.status, 400)

                valid_rv = '20006500@TkHYgi/Lu2Foi1INOxKTmmw='
                new_entry = resource('m_head_09.prefab')

                def fake_update(gv, rv, root=None, progress=None):
                    if progress:
                        progress('catalog', '下载目录', 1, 6)
                    Path(root, 'official-current-index.json').write_text(
                        json.dumps({'schema': 1, 'game_version': gv, 'resource_version': rv, 'entries': [new_entry]}),
                        encoding='utf-8',
                    )
                    report = {'game_version': gv, 'resource_version': rv, 'status': 'published', 'entries': 1}
                    Path(root, 'update-report.json').write_text(json.dumps(report), encoding='utf-8')
                    return report

                with patch.object(scsp_update, 'update', side_effect=fake_update):
                    conn.request('POST', '/api/update', json.dumps({
                        'console_log': f'Plugin Loaded - Game Version: 2.20.0, Resource Version: {valid_rv}'
                    }), headers)
                    res = conn.getresponse()
                    self.assertEqual(res.status, 202)
                    res.read()

                    deadline = time.monotonic() + 5
                    state = {}
                    while time.monotonic() < deadline:
                        conn.request('GET', '/api/update')
                        state = json.loads(conn.getresponse().read())
                        if state['status'] in ('completed', 'failed'):
                            break
                        time.sleep(0.02)
                    self.assertEqual(state['status'], 'completed')
                    self.assertFalse(state['pending_reload'])

                conn.request('GET', '/api/resources?q=m_head_09')
                found = json.loads(conn.getresponse().read())
                self.assertEqual(found['total'], 1)
                self.assertFalse((root / '.update.lock').exists())
                conn.close()
            finally:
                server.shutdown(); server.server_close(); manager.pool.shutdown(wait=True)

    def test_update_failure_preserves_old_catalog_and_active_job_blocks_update(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            server, manager = self._start_server(root)
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
                headers = {'Content-Type': 'application/json', 'X-SCSP-Client': '1'}
                valid_rv = '20006500@TkHYgi/Lu2Foi1INOxKTmmw='

                manager.jobs['busy'] = {'id': 'busy', 'status': 'running'}
                conn.request('POST', '/api/update', json.dumps({'game_version': '2.20.0', 'resource_version': valid_rv}), headers)
                res = conn.getresponse(); res.read()
                self.assertEqual(res.status, 409)
                manager.jobs.clear()

                with patch.object(scsp_update, 'update', side_effect=RuntimeError('simulated network error')):
                    conn.request('POST', '/api/update', json.dumps({'game_version': '2.20.0', 'resource_version': valid_rv}), headers)
                    res = conn.getresponse(); res.read()
                    self.assertEqual(res.status, 202)
                    deadline = time.monotonic() + 5
                    state = {}
                    while time.monotonic() < deadline:
                        conn.request('GET', '/api/update')
                        state = json.loads(conn.getresponse().read())
                        if state['status'] in ('completed', 'failed'):
                            break
                        time.sleep(0.02)
                    self.assertEqual(state['status'], 'failed')
                    self.assertIn('simulated network error', state['error'])

                conn.request('GET', '/api/resources?q=m_head_10')
                found = json.loads(conn.getresponse().read())
                self.assertEqual(found['total'], 1)
                self.assertFalse((root / '.update.lock').exists())

                conn.request('GET', '/')
                html = conn.getresponse().read().decode('utf-8')
                self.assertIn('id="settings-button"', html)
                self.assertIn('id="settings-dialog"', html)
                conn.request('GET', '/wardrobe')
                wardrobe_html = conn.getresponse().read().decode('utf-8')
                self.assertIn('/#settings', wardrobe_html)
                conn.close()
            finally:
                server.shutdown(); server.server_close(); manager.pool.shutdown(wait=True)

    def test_empty_catalog_placeholder_starts_cleanly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            c = web.Catalog(dict(web.EMPTY_CATALOG))
            manager = web.Downloads(c, root / 'out', root / '.scsp-cache')
            server = web.LocalHTTPServer(('127.0.0.1', 0), web.make_handler(c, manager, None, root=root))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
                conn.request('GET', '/api/meta')
                meta = json.loads(conn.getresponse().read())
                self.assertEqual(meta['source_kind'], 'empty')
                self.assertEqual(meta['entry_count'], 0)
                conn.close()
            finally:
                server.shutdown(); server.server_close(); manager.pool.shutdown(wait=True)


class DiffTests(unittest.TestCase):
    def test_initial_zero_to_full_diff_is_suppressed_and_incremental_diff_works(self):
        old_head = resource('m_head_10.prefab')
        old_dress = resource('m_dress_0015_12pl01_00.prefab')
        new_head = resource('m_head_10.prefab')
        new_dress = resource('m_dress_0015_12pl01_00.prefab')
        new_dress['size'] += 100
        added_hair = resource('m_hair_12_001_00000.prefab')

        initial_index = {'schema': 1, 'game_version': '2.19.0', 'resource_version': '20006100@a=', 'entries': [old_head, old_dress]}
        initial_diff = scsp_diff.compute_diff(None, initial_index)
        self.assertFalse(initial_diff['available'])
        self.assertEqual(initial_diff['reason'], 'initial_full_index')
        self.assertEqual(initial_diff['added_ids'], [])

        next_index = {'schema': 1, 'game_version': '2.20.0', 'resource_version': '20006500@b=', 'entries': [new_head, added_hair, new_dress]}
        inc_diff = scsp_diff.compute_diff(initial_index, next_index)
        self.assertTrue(inc_diff['available'])
        self.assertEqual(inc_diff['added_ids'], [added_hair['id']])
        self.assertEqual(inc_diff['updated_ids'], [new_dress['id']])
        self.assertEqual(inc_diff['removed'], [])

        preserved = scsp_diff.compute_diff(next_index, next_index, inc_diff)
        self.assertEqual(preserved, inc_diff)

    def test_diff_api_and_search_filtering(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            head = resource('m_head_10.prefab')
            dress = resource('m_dress_0015_12pl01_00.prefab')
            hair = resource('m_hair_12_001_00000.prefab')
            diff_doc = {
                'schema': 1,
                'available': True,
                'from_game_version': '2.19.0',
                'from_resource_version': '20006100@a=',
                'to_game_version': 'test',
                'to_resource_version': 'test',
                'generated_at': '2026-12-03T00:00:00Z',
                'counts': {'added': 1, 'updated': 1, 'removed': 1},
                'added_ids': [hair['id']],
                'updated_ids': [dress['id']],
                'removed': [{'id': 'root/old.prefab', 'name': 'old.prefab', 'type': 'prefab', 'size': 42}],
            }
            (root / 'latest-diff.json').write_text(json.dumps(diff_doc), encoding='utf-8')
            c = web.Catalog({'schema': 1, 'game_version': 'test', 'resource_version': 'test', 'entries': [head, dress, hair]}, diff_root=root)
            manager = web.Downloads(c, root / 'out', root / '.scsp-cache')
            server = web.LocalHTTPServer(('127.0.0.1', 0), web.make_handler(c, manager, root=root))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
                conn.request('GET', '/api/meta')
                meta = json.loads(conn.getresponse().read())
                self.assertTrue(meta['latest_diff']['available'])
                self.assertEqual(meta['latest_diff']['total_changed'], 2)

                conn.request('GET', '/api/resources?diff=all')
                all_diff = json.loads(conn.getresponse().read())
                self.assertEqual(all_diff['total'], 2)
                self.assertEqual({item['id']: item['diff_status'] for item in all_diff['items']},
                                 {hair['id']: 'added', dress['id']: 'updated'})

                conn.request('GET', '/api/resources?diff=added')
                added_only = json.loads(conn.getresponse().read())
                self.assertEqual([item['id'] for item in added_only['items']], [hair['id']])

                conn.request('GET', '/api/latest-diff')
                latest = json.loads(conn.getresponse().read())
                self.assertEqual(latest['removed_total'], 1)
                self.assertEqual(latest['removed'][0]['name'], 'old.prefab')

                conn.request('GET', '/')
                html = conn.getresponse().read().decode('utf-8')
                self.assertIn('id="updates-nav-button"', html)
                self.assertIn('id="updates-banner"', html)
                self.assertIn('id="lookup-latest-button"', html)

                mocked = {
                    'game_version': '2.20.0',
                    'resource_version': '20006700@Pu/8IBuE+gZo98Th6E0Y9mY=',
                    'updated_at': '2026-12-14T00:00:00Z',
                    'source': 'imas-versions',
                }
                with patch.object(scsp_update, 'fetch_imas_versions', return_value=mocked):
                    conn.request(
                        'POST',
                        '/api/version-lookup',
                        body=b'{}',
                        headers={
                            'Host': f'127.0.0.1:{server.server_port}',
                            'Origin': f'http://127.0.0.1:{server.server_port}',
                            'X-SCSP-Client': '1',
                            'Content-Type': 'application/json',
                        },
                    )
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read())
                    self.assertEqual(data['game_version'], '2.20.0')
                    self.assertEqual(data['resource_version'], '20006700@Pu/8IBuE+gZo98Th6E0Y9mY=')
                conn.close()
            finally:
                server.shutdown(); server.server_close(); manager.pool.shutdown(wait=True)


if __name__ == '__main__':
    unittest.main()
