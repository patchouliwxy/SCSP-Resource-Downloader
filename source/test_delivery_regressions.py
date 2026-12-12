"""Offline regression tests for task recovery, delivery and wardrobe browsing."""
import io
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import scsp_cache
import scsp_download as core
from scsp_wardrobe import Wardrobe
import scsp_web as web
from song_delivery import index_mouths, mouth_candidates
from test_scsp_web import catalog, resource


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entries = [resource(name) for name in
                        ('m_head_14.prefab', 'extra.png', 'other.prefab', 'extra.json')]
        self.manager = self.open()
        self.get = patch.object(core, 'get_file', return_value=b'1234UnityFS\0').start()
        self.addCleanup(patch.stopall)
        patch.object(web, 'export_animations', return_value={'clips': []}).start()

    def open(self):
        manager = web.Downloads(catalog(self.entries), self.root/'out', self.root/'cache')
        self.addCleanup(manager.pool.shutdown)
        return manager

    def test_restart_before_worker_start(self):
        with patch.object(self.manager.pool, 'submit'):
            job = self.manager.submit({'ids': [self.entries[-1]['id']], 'include_raw': False})
        other = self.open()
        self.assertEqual(other.jobs[job['id']]['status'], 'interrupted')
        other.retry(job['id'])
        other.pool.shutdown()
        result = other.jobs[job['id']]
        self.assertEqual(result['status'], 'completed', result['error'])
        self.assertFalse(result['can_reexport'])

    def test_cancel_during_validation(self):
        start, stop = threading.Event(), threading.Event()

        def validate(*args):
            start.set()
            stop.wait(5)
            return {}

        with patch.object(self.manager, 'valid_inputs', side_effect=validate):
            job = self.manager.submit({'ids': [self.entries[-1]['id']]})
            self.assertTrue(start.wait(3))
            self.manager.cancel(job['id'])
            stop.set()
            self.manager.pool.shutdown()
        self.assertEqual(self.manager.jobs[job['id']]['status'], 'canceled')
        self.get.assert_not_called()

    def test_failed_write_never_leaves_a_queued_job(self):
        with patch.object(core, 'write_json', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.manager.submit({'ids': [self.entries[-1]['id']]})
        self.assertFalse(self.manager.jobs)
        write = core.write_json
        def fail_after_queue(path, data):
            if path.name == 'manifest.json' and path.exists():
                raise OSError('disk full')
            write(path, data)
        with patch.object(core, 'write_json', side_effect=fail_after_queue):
            job = self.manager.submit({'ids': [self.entries[-1]['id']]})
            self.manager.pool.shutdown()
        self.assertEqual(self.manager.jobs[job['id']]['status'], 'failed')

    def models(self, folder, progress):
        (folder/'models').mkdir()
        (folder/'models/head.fbx').write_bytes(b'fbx')
        report = dict(models=[dict(resource=self.entries[0]['id'], fbxs=['head.fbx'])],
                      files=[dict(file='models/head.fbx')])
        core.write_json(folder/'models/export-report.json', report)
        return report

    def test_mixed_package_keeps_each_selection(self):
        def textures(folder):
            (folder/'models/extra.png').write_bytes(b'png')
            return [dict(file='models/extra.png', source=self.entries[1]['id'])]
        with patch.object(web, 'export_models', self.models), patch.object(web, 'export_textures', textures):
            job = self.manager.submit({'ids': [e['id'] for e in self.entries], 'include_raw': False})
            self.manager.pool.shutdown()
        result = self.manager.jobs[job['id']]
        self.assertEqual(result['status'], 'completed', result['error'])
        with zipfile.ZipFile(self.manager.output/(job['id']+'.zip')) as z:
            self.assertEqual(z.read('models/extra.png'), b'png')
            self.assertIn('resources/'+self.entries[2]['id'], z.namelist())
            self.assertIn('data/extra.json', z.namelist())
            self.assertIn('models/head.fbx', z.namelist())

    def test_explicit_raw_keeps_model_inputs(self):
        with patch.object(web, 'export_models', self.models):
            job = self.manager.submit({'ids': [self.entries[0]['id']], 'include_raw': True})
            self.manager.pool.shutdown()
        self.assertTrue(self.manager.jobs[job['id']]['can_reexport'])
        with zipfile.ZipFile(self.manager.output/(job['id']+'.zip')) as z:
            self.assertTrue(any(n.startswith('bundles/') for n in z.namelist()))


class IndexTests(unittest.TestCase):
    def test_local_digest_and_eviction(self):
        entry = resource('example.asset')
        entry.pop('sha256')
        payload = b'1234UnityFS\0'
        with tempfile.TemporaryDirectory() as tmp, patch.object(
                core.urllib.request, 'urlopen', side_effect=[io.BytesIO(payload), io.BytesIO(payload)]) as get:
            cache = Path(tmp)
            path = cache / core.real_name(entry)
            path.write_bytes(b'x'*len(payload))
            self.assertEqual(core.get_file(entry, cache), payload)
            self.assertEqual(core.get_file(entry, cache), payload)
            path.write_bytes(b'y'*len(payload))
            self.assertEqual(core.get_file(entry, cache), payload)
            self.assertEqual(get.call_count, 2)
            scsp_cache.clear_cache(cache, mode='budget', max_mb=0)
            self.assertFalse(list(cache.iterdir()))

    def test_mouth_index_matches_song_filter(self):
        entries = [resource(n) for n in ('song_a.asset','song_lmv.asset','sub/SONG_B.asset','other_a.asset')]
        self.assertEqual(index_mouths(entries)['song'], mouth_candidates(entries, '001_song'))

    def test_common_dresses_deduplicate_and_include_unlisted(self):
        entries = [resource(n) for n in ('m_dress_0001_shared_00.prefab',
                   'sub/m_dress_0002_extra_00.prefab','m_dress_0003_single_00.prefab')]
        data = dict(game_version='v', resource_version='r')
        records = [dict(group='dress', character=owner, id=i, models=[entries[j]], icon=str(i))
                   for i, owner, j in [(1,'01',0),(2,'02',0),(3,'01',2)]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'wardrobe.json'
            core.write_json(path, dict(**data, records=records))
            wardrobe = Wardrobe(SimpleNamespace(data=data, entries=entries, character_names={}), path)
            self.assertEqual(wardrobe.search('02','common')['total'], 2)
            self.assertEqual(wardrobe.search('02','common','shared')['items'][0]['icon'], '2')
            self.assertEqual(wardrobe.search('02','common','unlisted','extra')['total'], 1)
            self.assertEqual(wardrobe.search('02','common','all')['total'], 3)
            self.assertEqual(wardrobe.search('02','dress')['total'], 1)
            self.assertEqual(len(wardrobe.metadata()['characters']), 2)
