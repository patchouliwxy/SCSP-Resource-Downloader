"""Offline regression checks for catalog indexes and crash recovery."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import scsp_download as core
import scsp_web as web
from scsp_wardrobe import Thumbnails
from test_scsp_web import resource, catalog


class CatalogIndexes(unittest.TestCase):
    def test_grouped_selection_includes_nested_companions_and_preserves_ambiguity(self):
        entries = [resource(n) for n in (
            'sub/003_hikari_01.anim', '003_hikari_01_exp.json', '003_hikari_01_root.asset',
            'sub/hikari.playable', 'hikari_abc.asset', 'hikari_lmv.asset',
            '003_hikari_sequence.json', 'elsewhere/003_other_01.anim')]
        code = '003_hikari'
        c = catalog(entries)
        self.assertEqual(core.select_song(entries, code), core.select_song(c.song_groups[code], code))
        entries.append(resource('other/003_hikari_sequence.json'))
        with self.assertRaisesRegex(core.DownloadError, 'ambiguous'):
            catalog(entries).plan({'song_code': code.upper()})

    def test_size_paging_and_dynamic_audio_search(self):
        entries = [resource(f'bank_{i:02}.acb') for i in range(43)]
        for i, e in enumerate(entries):
            e['size'] = 1 + i % 3
        c = catalog(entries)
        result = c.search(sort='size', page=2)
        expected = sorted(entries, key=lambda e: (-e['size'], e['name']))[30:]
        self.assertEqual([r['id'] for r in result['items']], [e['id'] for e in expected])
        c.row_by_id[entries[2]['id']].update(audio_character_ids=['99'], audio_character_search='voice actor')
        self.assertEqual(c.search('BANK actor', sort='size', character='99')['total'], 1)
        self.assertEqual(c.search('voice', character='01')['total'], 0)

    def test_thumbnail_eviction_and_atomic_publication(self):
        e = resource('product_icon_24_0001001.png')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thumbs = Thumbnails(catalog([e]), root, root/'cache')
            image = Image.new('RGB', (20, 20), 'blue')
            first = root/(e['file']+'.png')
            thumbs._publish(first, image)
            size = first.stat().st_size
            with patch('scsp_wardrobe.THUMBNAIL_BUDGET_BYTES', size*2), \
                    patch.object(thumbs, '_load_budget', side_effect=AssertionError('rescanned')):
                thumbs._publish(root/'second.png', image)
                self.assertEqual(thumbs.get(e['id']), first)
                thumbs._publish(root/'third.png', image)
                self.assertFalse((root/'second.png').exists())
                self.assertTrue(first.exists())
                self.assertEqual(thumbs.total_bytes, size*2)
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(lambda i: thumbs._publish(root/f'icon{i}.png', image), range(10)))
                self.assertEqual(len(list(root.glob('*.png'))), 2)
                self.assertFalse(list(root.glob('*.part')))
            thumbs.reset_budget()
            thumbs._publish(first, image)
            self.assertEqual(thumbs.total_bytes, sum(p.stat().st_size for p in root.glob('*.png')))


class TransferSnapshots(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.entries = [resource(f'{i}.asset') for i in range(6)]
        self.manager = self.open(catalog(self.entries))

    def open(self, c):
        manager = web.Downloads(c, self.root/'out', self.root/'cache')
        self.addCleanup(manager.pool.shutdown)
        return manager

    def test_interrupted_tail_replays_only_verified_inputs(self):
        with patch.object(self.manager.pool, 'submit'):
            job = self.manager.submit({'ids': [e['id'] for e in self.entries]})
        folder = self.manager.output/job['id']
        items = []
        for i, e in enumerate(self.entries[:2]):
            path = folder/f'{i}.bin'
            path.write_bytes(b'good' if not i else b'corrupt')
            items.append(dict(file=e['file'], output=path.name, sha256=hashlib.sha256(b'good').hexdigest()))
        log = folder/web.JOURNAL
        log.write_bytes(b''.join(json.dumps(r).encode()+b'\n' for r in items+items)+b'{"file":"\xe4')
        manager = self.open(catalog([]))
        with patch.object(core, 'get_file', return_value=b'1234UnityFS\0') as get, \
                patch.object(web, 'export_animations', return_value={'clips': []}):
            manager.retry(job['id'])
            manager.pool.shutdown()
        done = manager.jobs[job['id']]
        self.assertEqual(done['status'], 'completed', done['error'])
        self.assertEqual(done['reused_files'], 1)
        self.assertEqual(get.call_count, 5)
        self.assertFalse(log.exists())
        manifest = json.loads((folder/'manifest.json').read_text('utf8'))
        self.assertEqual([o['file'] for o in manifest['outputs']], [e['file'] for e in self.entries])

    def test_snapshot_frequency_and_polling(self):
        counts = []
        write = core.write_json
        def record(path, data):
            if path.name == 'manifest.json' and 'export_checkpoints' not in data:
                counts.append(len(data['outputs']))
            write(path, data)
        rev = self.manager.changes(None)['revision']
        with patch.object(core, 'get_file', return_value=b'1234UnityFS\0'), \
                patch.object(web, 'SNAPSHOT_INTERVAL', 3), patch.object(core, 'write_json', record), \
                patch.object(web, 'export_animations', return_value={'clips': []}):
            job = self.manager.submit({'ids': [e['id'] for e in self.entries]})
            self.manager.pool.shutdown()
        self.assertEqual(counts, [0, 0, 3, 6])
        changed = self.manager.changes(rev)
        self.assertEqual(changed['jobs'][0]['status'], 'completed')
        with patch.object(self.manager, 'listing', side_effect=AssertionError('full history requested')):
            self.assertIsNone(self.manager.changes(changed['revision'])['jobs'])
            self.assertEqual(self.manager.changes(None, summary=True)['count'], 1)
        self.manager.remove(job['id'], False)
        self.assertEqual(self.manager.changes(changed['revision'])['jobs'], [])
