"""Version-bound wardrobe browsing and on-demand official icon extraction."""
from collections import OrderedDict, defaultdict
import json
from pathlib import Path
import re
import tempfile
import threading

import scsp_download as core
from scsp_cache import THUMBNAIL_BUDGET_BYTES
from wardrobe_headwear import attach_headwear
from appearance_resources import attach_makeup_models

CATEGORY_LABELS = {'headwear':'头饰','glasses':'眼镜','earring':'耳饰','makeup':'妆容','eye_l':'左眼 / 瞳孔','eye_r':'右眼 / 瞳孔','teeth':'牙饰','other':'其他饰品'}


class Wardrobe:
    def __init__(self, catalog, path):
        self.catalog = catalog
        self.data = json.loads(Path(path).read_text(encoding='utf-8')) if Path(path).is_file() else {}
        if (self.data.get('game_version'), self.data.get('resource_version')) != (catalog.data['game_version'], catalog.data['resource_version']):
            self.data = {}
        if self.data:
            self.data = attach_makeup_models(attach_headwear(self.data, getattr(catalog, 'entries', [])), getattr(catalog, 'entries', []))
        self.records = self.data.get('records', [])
        self.by_key = {(r['group'], r['id']): r for r in self.records}

        self.dress_catalog = []
        if self.data:
            by_model = defaultdict(list)
            for record in self.records:
                if record['group'] == 'dress':
                    for model in record['models']:
                        by_model[model['id']].append(record)
            for entry in getattr(catalog, 'entries', []):
                if entry['type'] != 'prefab':
                    continue
                match = re.fullmatch(r'm_dress_(\d+)_.+\.prefab', Path(entry['name']).name, re.I)
                if not match:
                    continue
                links = by_model.get(entry['id'], [])
                owners = sorted({row['character'] for row in links})
                scope = 'shared' if len(owners) > 1 else 'single' if owners else 'unlisted'
                model = {k: entry[k] for k in ('id', 'name', 'size', 'type')}
                model['category'] = 'dress'
                self.dress_catalog.append((int(match[1]), scope, owners, model, links))

    def common_dresses(self, character, category, query, page):
        scopes = {'': ('shared','unlisted'), 'shared': ('shared',),
                  'unlisted': ('unlisted',), 'all': ('shared','unlisted','single')}
        if category not in scopes:
            raise ValueError('无效服装范围')
        rows = []
        for resource, scope, owners, model, links in self.dress_catalog:
            if scope not in scopes[category]:
                continue
            if query and query.casefold() not in ' '.join(
                    [model['name'], *(str(r['id']) for r in links),
                     *(self.catalog.character_names.get(k, k) for k in owners)]).casefold():
                continue
            ref = next((r for r in links if r['character'] == character), links[0] if links else {})
            rows.append(dict(group='dress', id=ref.get('id', 'catalog-'+str(resource)),
                             display_id=f'{resource:04d}', resource=resource, scope=scope,
                             owners=owners, linked=character in owners, models=[model],
                             icon=ref.get('icon',''), icon_hash=ref.get('icon_hash','')))
        rows.sort(key=lambda r: (r['resource'],r['models'][0]['id']), reverse=True)
        page = max(page, 1)
        return dict(items=rows[(page-1)*24:page*24], total=len(rows), page=page, page_size=24)

    def metadata(self):
        characters = dict(self.catalog.character_names)
        for record in self.records:
            characters.setdefault(record['character'], '角色 ' + record['character'])
        return dict(available=bool(self.data), version=self.data.get('game_version'), counts=self.data.get('counts', {}),
                    characters=[dict(id=k, name=v, count=sum(r['character']==k for r in self.records))
                                for k,v in characters.items() if any(r['character']==k for r in self.records)],
                    accessory_categories=[dict(id=k, label=v) for k,v in CATEGORY_LABELS.items()])

    def search(self, character='12', group='dress', category='', query='', page=1):
        if group == 'common':
            return self.common_dresses(character, category, query, page)
        if group not in ('dress','hair','accessory','set'):
            raise ValueError('无效换装类别')
        rows = self.data.get('sets', []) if group == 'set' else [r for r in self.records if r['group']==group]
        rows = [r for r in rows if r['character']==character and (not category or r.get('subtype')==category)
                and query.casefold() in (str(r['id'])+' '+r.get('name','')+' '+ ' '.join(m['name'] for m in r.get('models',[]))).casefold()]
        rows = sorted(rows, key=lambda r:(r.get('resource',0) if r.get('subtype')=='headwear' else int(r['id'])), reverse=True)
        result=[]
        for row in rows[(max(page,1)-1)*24:max(page,1)*24]:
            if group == 'set':
                parts=[self.by_key[(p['group'],p['id'])] for p in row['parts']]
                result.append({**row,'components':parts, 'icon':next((p['icon'] for p in parts if p['group']=='dress'),''),
                               'icon_hash':next((p.get('icon_hash','') for p in parts if p['group']=='dress'),''),
                               'missing':sum(not p['models'] and not p.get('textures') for p in parts)})
            else:
                result.append(row)
        return dict(items=result, total=len(rows), page=max(page,1), page_size=24)


class Thumbnails:
    def __init__(self, catalog, root, cache):
        self.catalog, self.root, self.cache = catalog, Path(root), Path(cache)
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.limit = threading.Semaphore(4)
        self.locks = [threading.Lock() for _ in range(64)]
        self.reset_budget()
        self.fallback_lookup = None
        if not hasattr(catalog, 'dependency_index'):
            self.fallback_lookup = core.dependency_lookup(catalog.entries)

    @property
    def lookup(self):
        return getattr(self.catalog, 'dependency_index', self.fallback_lookup)

    def reset_budget(self):
        with self.lock:
            self.sizes = None
            self.total_bytes = 0

    def _load_budget(self):
        files = []
        for path in self.root.glob('*.png'):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            files.append((stat.st_mtime_ns, path, stat.st_size))
        self.sizes = OrderedDict((p, size) for _, p, size in sorted(files))
        self.total_bytes = sum(self.sizes.values())

    def _publish(self, path, image):
        # Decode outside the budget lock, publish only complete PNGs.
        with tempfile.NamedTemporaryFile(dir=self.root, suffix='.part', delete=False) as stream:
            temp = Path(stream.name)
        try:
            image.save(temp, 'PNG')
            size = temp.stat().st_size
            with self.lock:
                if self.sizes is None:
                    self._load_budget()
                temp.replace(path)
                self.total_bytes += size - self.sizes.pop(path, 0)
                self.sizes[path] = size
                while self.total_bytes > THUMBNAIL_BUDGET_BYTES and len(self.sizes) > 1:
                    old = next(iter(self.sizes))
                    try:
                        old.unlink(missing_ok=True)
                    except PermissionError:
                        # Windows may still be serving it. Retry on the next insert.
                        break
                    self.total_bytes -= self.sizes.pop(old)
        finally:
            temp.unlink(missing_ok=True)

    def get(self, identity):
        catalog = self.catalog
        entry = catalog.by_id.get(identity)
        name = entry['name'].rsplit('/',1)[-1] if entry else ''
        if not name.startswith(('product_icon_24_', 'product_icon_25_', 'product_icon_26_')) or entry['type']!='png':
            raise ValueError('不是换装缩略图资源')
        path = core.safe_output(self.root, entry['file']+'.png')
        with self.lock:
            if path.is_file():
                if self.sizes is not None and path in self.sizes:
                    self.sizes.move_to_end(path)
                return path
            lookup = getattr(catalog, 'dependency_index', self.fallback_lookup)
            mutex = self.locks[hash(entry['file']) % len(self.locks)]
        with mutex, self.limit:
            if path.is_file():
                return path
            import UnityPy
            entries, missing = core.resolve_dependencies(catalog.entries,[entry], lookup)
            if sum(e['size'] for e in entries)>8*1048576 or missing:
                raise ValueError('缩略图依赖缺项或超过8MiB')
            env=UnityPy.load(*[core.decode_asset(e,core.get_file(e,self.cache)) for e in entries])
            candidates=[o for o in env.objects if o.type.name in ('Sprite','Texture2D')]
            candidates.sort(key=lambda o:o.type.name!='Sprite')
            for obj in candidates:
                data=obj.read()
                if data.m_Name.casefold() not in (name.casefold(),Path(name).stem.casefold()):
                    continue
                img = data.image
                img.thumbnail((320,320))
                self._publish(path, img)
                return path
            raise ValueError('包中未找到对应换装图片')
