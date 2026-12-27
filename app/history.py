"""历史：数据存在数据目录（%APPDATA%\\VideoDownloader）的 history.db（手机版在 App 私有目录），电脑版和手机版共用这份代码。

两种记录：
- downloads 下载记录：下载好的视频。用于「已下载过」提示、侧边栏「最近下载」和视频分区。
- parses 解析记录：解析过的链接（视频和网盘分享都记），同一个视频 / 分享只留一条，再解析时更新。
  用于「历史记录」页和网盘分区——网盘下载下来的文件常常会被移走、解压，所以网盘只记分享链接，点一下重新解析。
分区分两大类：视频分区（B站 / X / YouTube / 抖音 / 快手 / 视频号 + 自建）放下载好的视频；
网盘分区（百度网盘 / 夸克网盘 / 123云盘 / Mega / PikPak… + 自建）放网盘分享的解析记录。都按平台自动归入，可以移到同一类的其它分区。
重命名：只改软件里显示的名字（custom_title），不动文件本身。
pan_batches：网盘下载的批次（一批对应网盘引擎里的多个任务），给「下载」页用。
"""
import collections
import hashlib
import json
import os
import sqlite3
import threading
import time

from . import details
from .config import DATA
from .task_files import signature

DB_PATH = os.path.join(DATA, 'history.db')
SCHEMA = 11
VIDEO, PAN = 'video', 'pan'

# 内置分区：(平台键, 名称, 图标, 类别)；记录里的平台名 → 平台键
BUILTIN_SECTIONS = [('bilibili', 'B站', 'brand_bilibili', VIDEO), ('x', 'X', 'brand_x', VIDEO),
                    ('youtube', 'YouTube', 'brand_youtube', VIDEO), ('douyin', '抖音', 'brand_douyin', VIDEO),
                    ('kuaishou', '快手', 'brand_kuaishou', VIDEO),
                    ('channels', '视频号', 'brand_channels', VIDEO),         # 9：微信视频号（2.8.0）
                    ('baidu', '百度网盘', 'brand_baidupan', PAN), ('quark', '夸克网盘', 'brand_quark', PAN),
                    ('pan123', '123云盘', 'brand_123pan', PAN), ('mega', 'Mega', 'brand_mega', PAN),
                    ('telegram', 'Telegram', 'brand_telegram', PAN),       # 5：Telegram 频道（2.6.0）
                    ('torrent', 'BT 种子', 'magnet', PAN),                    # 6：磁力链接 / BT 种子（2.7.0）
                    ('pikpak', 'PikPak', 'brand_pikpak', PAN),               # 7：PikPak 分享（2.8.0）
                    ('uc', 'UC网盘', 'drive_uc', PAN), ('xunlei', '迅雷云盘', 'drive_xunlei', PAN)]
PLATFORM_KEYS = {'B站': 'bilibili', 'B站番剧': 'bilibili', 'X': 'x', 'YouTube': 'youtube', '抖音': 'douyin', '快手': 'kuaishou',
                 '视频号': 'channels',
                 '百度网盘': 'baidu', '夸克网盘': 'quark', '123云盘': 'pan123', 'Mega': 'mega', 'Telegram': 'telegram',
                 'UC网盘': 'uc', '迅雷云盘': 'xunlei', 'BT 种子': 'torrent', 'PikPak': 'pikpak'}

_COLS = ('id', 'title', 'platform', 'uploader', 'url', 'quality', 'filepath', 'size', 'ts', 'section_id', 'orig_title',
         'kind', 'count')
_BATCH_COLS = ('id', 'provider', 'share_id', 'title', 'url', 'save_dir', 'task_ids', 'ts', 'state', 'record_id')
_PARSE_COLS = ('id', 'kind', 'pkey', 'title', 'orig_title', 'platform', 'uploader', 'url', 'info', 'count', 'size', 'ts',
               'section_id')


def like_arg(search):
    """搜索词 → LIKE 的参数：% 和 _ 是 LIKE 的通配符，按字面搜要转义（SQL 里配 ESCAPE '\\'）。"""
    return '%' + search.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def _web_key(old, url):
    # 通用网页的 id 常常只是文件名。保留页内作品编号，另按来源区分路径和查询参数。
    # 不把可能带临时凭据的网址明文复制到任务键里。
    return 'web-v1:' + hashlib.sha256(json.dumps([old, url]).encode()).hexdigest()


def video_key(info):
    """有平台作品编号的站点沿用原键，不受短链、分享参数影响。"""
    extractor = info.get('extractor_key') or info.get('extractor') or ''
    url = info.get('webpage_url')
    key = f'{extractor}:{info.get("id") or url}'
    if extractor in ('Generic', 'generic') and url:
        return _web_key(key, url)
    return key


def pixiv_gallery_tag(count, total):
    return f'原图 · {total} 张' if count == total else f'选页 · {count}/{total} 张'


def _pixiv_pages(folder, total):
    """只认 gallery_paths 的页码和可用图片，忽略分片、空文件和同一页的其他扩展名。"""
    from .core.gallery import IMAGE_EXTS
    if not folder:
        return {}
    width = max(3, len(str(total)))
    pages = {}
    try:
        with os.scandir(folder) as files:
            for f in files:
                name, ext = os.path.splitext(f.name)
                if (len(name) != width or not name.isascii() or not name.isdecimal()
                        or not 1 <= int(name) <= total or ext[1:].lower() not in IMAGE_EXTS):
                    continue
                if f.is_file(follow_symlinks=False) and (size := f.stat(follow_symlinks=False).st_size):
                    pages[int(name)] = size
    except OSError:
        return {}
    return pages


class History:
    def __init__(self, path=DB_PATH):
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute('''CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            vkey TEXT NOT NULL, title TEXT, platform TEXT, uploader TEXT, url TEXT,
            quality TEXT, filepath TEXT, size INTEGER, ts REAL)''')
        self.conn.execute('CREATE INDEX IF NOT EXISTS idx_vkey ON downloads(vkey)')
        # 电脑版的图文存在哪：有几张没下成、从列表里移除的不在下载记录里，再下时也要认得是哪个文件夹。手机版只记名字（own_name）
        self.conn.execute('CREATE TABLE IF NOT EXISTS places (path TEXT PRIMARY KEY, vkey TEXT, ts REAL)')
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        ver = self.conn.execute('PRAGMA user_version').fetchone()[0]
        if ver >= SCHEMA:
            # 回退到旧版后再升级，旧程序仍可能在当前版本的库里写入 Generic 键。
            if ver == SCHEMA:
                self._upgrade_web_keys()
            return
        cols = {r[1] for r in self.conn.execute('PRAGMA table_info(downloads)')}
        for col, typ in (('section_id', 'INTEGER'), ('custom_title', 'TEXT'), ('kind', "TEXT DEFAULT 'video'"),
                         ('count', 'INTEGER DEFAULT 0'), ('meta', 'TEXT')):     # 8：meta 详细信息（app/details.py，2.8.0）
            if col not in cols:
                self.conn.execute(f'ALTER TABLE downloads ADD COLUMN {col} {typ}')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, icon TEXT, platform TEXT,
            builtin INTEGER DEFAULT 0, sort INTEGER DEFAULT 0, ts REAL)''')
        sec_cols = {r[1] for r in self.conn.execute('PRAGMA table_info(sections)')}
        if 'kind' not in sec_cols:
            self.conn.execute("ALTER TABLE sections ADD COLUMN kind TEXT DEFAULT 'video'")
        if 'hidden' not in sec_cols:        # 4：内置分区可以从侧边栏隐藏（不用抖音、快手的人）
            self.conn.execute('ALTER TABLE sections ADD COLUMN hidden INTEGER DEFAULT 0')
        self.conn.execute('''CREATE TABLE IF NOT EXISTS pan_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT, provider TEXT, share_id TEXT, title TEXT, url TEXT, save_dir TEXT,
            task_ids TEXT, ts REAL, state TEXT DEFAULT 'active', record_id INTEGER)''')
        have = {r[0] for r in self.conn.execute('SELECT platform FROM sections WHERE builtin=1')}
        for i, (key, name, icon, kind) in enumerate(BUILTIN_SECTIONS):
            if key not in have:
                self.conn.execute('INSERT INTO sections (name, icon, platform, builtin, sort, ts, kind) VALUES (?,?,?,1,?,?,?)',
                                  (name, icon, key, i, time.time(), kind))
        if ver < 1:
            # 以前的记录按平台归入内置分区（只在升级时做一次，之后用户「移出分区」的不会被放回去）
            for plat, key in PLATFORM_KEYS.items():
                self.conn.execute('UPDATE downloads SET section_id=(SELECT id FROM sections WHERE builtin=1 AND platform=?) '
                                  'WHERE section_id IS NULL AND platform=?', (key, plat))
        self.conn.execute('''CREATE TABLE IF NOT EXISTS parses (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, pkey TEXT, title TEXT, platform TEXT, uploader TEXT, url TEXT,
            info TEXT, count INTEGER DEFAULT 0, size INTEGER DEFAULT 0, ts REAL, custom_title TEXT, section_id INTEGER)''')
        self.conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_parse_key ON parses(pkey)')
        if ver < 3:
            # 2.0 测试版里网盘记的是「下载记录」，改成网盘分享的解析记录
            for (vkey, title, plat, url, ts, sec, custom, count, size) in self.conn.execute(
                    "SELECT vkey, title, platform, url, ts, section_id, custom_title, count, size FROM downloads "
                    "WHERE kind='pan' ORDER BY ts").fetchall():
                self.conn.execute('INSERT OR REPLACE INTO parses (kind, pkey, title, platform, uploader, url, info, count, '
                                  'size, ts, custom_title, section_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                                  (PAN, vkey, title, plat, '', url, '', count or 0, size or 0, ts, custom, sec))
            self.conn.execute("DELETE FROM downloads WHERE kind='pan'")
        self._upgrade_web_keys()
        self.conn.execute(f'PRAGMA user_version={SCHEMA}')

    def _upgrade_web_keys(self):
        """用两个前缀走索引，只处理有明确来源的旧记录，保留原行、改名和分区。"""
        for table, col in (('downloads', 'vkey'), ('parses', 'pkey')):
            rows = self.conn.execute(
                f"SELECT id, {col}, url FROM {table} WHERE ({col} GLOB 'Generic:*' OR {col} GLOB 'generic:*') "
                "AND url <> ''").fetchall()
            for rid, key, url in rows:
                new = _web_key(key, url)
                update = f'UPDATE OR IGNORE {table} SET {col}=? WHERE id=? AND {col}=? AND url=?'
                changed = self.conn.execute(update, (new, rid, key, url)).rowcount
                if not changed and table == 'parses':
                    # 同一来源已被新旧两版分别改名或分区。两行都留，释放旧键给旧版的下一条。
                    self.conn.execute(update, (f'{new}:legacy:{rid}', rid, key, url))

    def add(self, task):
        v = task.video
        size = 0
        try:
            # 图文存成一个文件夹：大小用下载时统计的总字节数
            size = (task.total if os.path.isdir(task.filepath) else os.path.getsize(task.filepath)) \
                if task.filepath else 0
        except OSError:
            pass
        count = len(v.info.get('vd_gallery') or []) if task.option.kind == 'gallery' else 0
        meta = details.collect(v.info, task.option)
        if getattr(task, 'outputs', None) is not None:
            meta['outputs'] = task.outputs
        if count and v.info.get('extractor_key') == 'Pixiv':
            meta['pixiv_pages'] = list(task.pick or range(1, count + 1))
            meta['pixiv_total'] = count
        return self.add_record(video_key(v.info), v.title, v.platform, v.uploader, v.info.get('webpage_url') or v.url,
                               task.tag, task.filepath, size, count=count, meta=meta)

    def _merge_pixiv(self, key, folder, meta, pages):
        """同一作品同一目录多次选页，合成一条记录。页码用于查缺页，上传仍只认下载时登记的文件签名。"""
        total = meta['pixiv_total']
        picked = set(meta['pixiv_pages'])
        outputs = {}
        rows = self.conn.execute('SELECT id, meta FROM downloads WHERE vkey=? AND filepath=?', (key, folder)).fetchall()
        for rid, data in rows:
            old = details.loads(data)
            if old.get('pixiv_total') != total:
                continue
            # 查目录期间另一个选页任务可能刚刚交付。已交付的不能被较早的目录快照抹掉，
            # 是否仍然在盘上由 lookup 在显示徽标和跳过下载前逐页确认。
            picked.update(old['pixiv_pages'])
            outputs.update((f['index'], f) for f in old.get('outputs', ()))
            self.conn.execute('DELETE FROM downloads WHERE id=?', (rid,))
        # 已存在的图不会登记第二次。留下以前的签名，不能因碰到同名文件就给它补新签名。
        outputs.update((f['index'], f) for f in meta.get('outputs', ()))
        meta['outputs'] = [outputs[i] for i in sorted(outputs)]
        meta['pixiv_pages'] = sorted(picked)
        size = sum(outputs[i]['stamp'][2] if i in outputs else pages.get(i, 0) for i in picked)
        return pixiv_gallery_tag(len(picked), total), len(picked), size

    def add_record(self, vkey, title, platform, uploader, url, quality, filepath, size, kind=VIDEO, count=0, meta=None):
        """写一条下载记录，返回记录 ID（手机版的 filepath 是系统分配的 content:// 地址）。meta：详细信息（details.collect）。
        同一个视频 / 分享之前放进过哪个分区、改过名字，新记录沿用；否则按平台放进内置分区。"""
        # 只在电脑版的 Pixiv 画集上合并，读慢盘不持有历史库锁。
        pages = None
        if isinstance(meta, dict) and meta.get('pixiv_total'):
            pages = {} if len(meta.get('outputs') or ()) == count else _pixiv_pages(filepath, count)
        with self._lock:
            prev = self.conn.execute('SELECT section_id, custom_title FROM downloads WHERE vkey=? ORDER BY ts DESC LIMIT 1',
                                     (vkey,)).fetchone()
            if prev:
                section, custom = prev
            else:
                section, custom = self._platform_section(platform), None
            if pages is not None:
                quality, count, size = self._merge_pixiv(vkey, filepath, meta, pages)
            else:
                # 同一视频同一清晰度只留最新一条
                self.conn.execute('DELETE FROM downloads WHERE vkey=? AND quality=?', (vkey, quality))
            cur = self.conn.execute(
                'INSERT INTO downloads (vkey, title, platform, uploader, url, quality, filepath, size, ts, section_id, '
                'custom_title, kind, count, meta) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (vkey, title, platform, uploader, url, quality, filepath, size, time.time(), section, custom, kind, count,
                 details.dumps(meta)))
            self.conn.commit()
            return cur.lastrowid

    def details(self, row_ids):
        """这些记录的详细信息：{记录 ID: {…}}（见 details.collect；旧版本下载的是空的）。列表里不带它：简介可能很长。"""
        ids = [int(i) for i in row_ids]
        out = {}
        with self._lock:
            for k in range(0, len(ids), 500):           # SQLite 一条语句里的参数有上限
                part = ids[k:k + 500]
                out.update(self.conn.execute(f'SELECT id, meta FROM downloads WHERE id IN ({",".join("?" * len(part))})', part).fetchall())
        return {i: details.loads(m) for i, m in out.items()}

    def update_record(self, row_id, **fields):
        """改一条记录（网盘批次继续下完更多文件时更新文件数、大小）。记录已被删掉时返回 False。"""
        allowed = {k: v for k, v in fields.items() if k in ('quality', 'filepath', 'size', 'count', 'title')}
        if not allowed:
            return False
        with self._lock:
            cur = self.conn.execute(f'UPDATE downloads SET {", ".join(k + "=?" for k in allowed)} WHERE id=?',
                                    [*allowed.values(), int(row_id)])
            self.conn.commit()
            return cur.rowcount > 0

    def lookup_key(self, vkey):
        """按键查下载过的记录（网盘分享用 pan:平台:分享ID）：[{id, quality, filepath, ts, exists}]"""
        with self._lock:
            rows = self.conn.execute('SELECT id, quality, filepath, ts FROM downloads WHERE vkey=? ORDER BY ts DESC',
                                     (vkey,)).fetchall()
        return [{'id': i, 'quality': q, 'filepath': p, 'ts': ts, 'exists': bool(p) and os.path.exists(p)}
                for i, q, p, ts in rows]

    def places(self, stem, only=False):
        """名字是 stem 开头的图文各归哪个作品：[(存在哪, 作品, 靠不靠得住)]，靠得住的在前（几张图的是文件夹，只选了一张时是里面那张）。
        only：只要叫这个名字的。2.9.2 把标题一样的几篇存在一个地方，后面几篇其实没下，一起下的还会互相盖掉（议题 74），不能只看谁新：
        3 登记过的、2 图都是它自己下的，新的在前；1 旧版本没有记是哪些图，多半是最早那篇；0 里面有别的图"""
        likes = (like_arg(stem)[1:-1], like_arg(stem + os.sep)[1:]) if only else (like_arg(stem)[1:],) * 2
        try:
            with self._lock:
                rows = [(3, ts, path, key) for path, key, ts in
                        self.conn.execute("SELECT path, vkey, ts FROM places WHERE path LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\'", likes)]
                # 登记过、后来又没人动过的不用再看图：标题一样的可能有几百篇，网络盘上一张张看很慢
                saved = self.conn.execute(
                    "SELECT filepath, vkey, ts, count, meta FROM downloads d WHERE count > 0 AND (filepath LIKE ? ESCAPE '\\' OR filepath LIKE ? ESCAPE '\\') "
                    'AND NOT EXISTS (SELECT 1 FROM places WHERE path=d.filepath AND (vkey=d.vkey OR ts > d.ts))', likes).fetchall()
        except sqlite3.Error:
            return []
        saved = [(path, key, ts, count, details.loads(meta).get('outputs')) for path, key, ts, count, meta in saved]
        # 一起下的，一篇刚存好、还没记下来就被另一篇盖掉：两篇记的是同一个文件，分不清是谁的
        seen = collections.Counter(stamp for stamp, _key in {(tuple(f['stamp']), key) for _p, key, _t, _c, outputs in saved for f in outputs or ()})
        for path, key, ts, count, outputs in saved:
            own = {f['path']: f['kind'] for f in outputs or ()
                   if seen[tuple(f['stamp'])] < 2 and signature(f['path']) in (f['stamp'], None)}      # None：后来删掉的
            whole = outputs and len(own) == len(outputs) and list(own.values()).count('image') >= count
            if own and not whole:           # 只选了几张的：文件夹里只有这几张，也都是它的
                folder = os.path.dirname(next(iter(own)))
                whole = os.path.isdir(folder) and all(os.path.join(folder, x) in own for x in os.listdir(folder))
            rows.append((2 if whole else int(outputs is None), ts, path, key))
        rows.sort(key=lambda r: (-min(r[0], 2), -r[1] if r[0] > 1 else r[1]))
        return [(path, key, sure) for sure, _ts, path, key in rows]

    def placed(self, vkey, path):
        """这个作品的图文存在这里（一个位置只记最后归谁）。vkey 给空的：里面几篇混在一起，谁也不归"""
        try:
            with self._lock:
                self.conn.execute('INSERT OR REPLACE INTO places VALUES (?,?,?)', (path, vkey, time.time()))
                self.conn.commit()
        except sqlite3.Error:
            pass

    def own_name(self, vkey, name, title):
        """手机上的图文存成什么名字（几张图的是相册里的文件夹，只有一张的是文件名）：标题一样的别的作品用过了，就换成「标题 (2)」；
        同一个作品再下一次、补下别的几张，还用它自己的那个。电脑版看得到文件夹里有什么，见 manager._gallery_place"""
        with self._lock:
            used = {path.lower(): key for path, key in self.conn.execute(
                "SELECT path, vkey FROM places WHERE path LIKE ? ESCAPE '\\'", (like_arg(name)[1:],))}
            # 以前的版本没有登记，标题一样的几篇都在第一个名字里：只有一篇的还是它的，不止一篇就谁也别再用
            old = {key for key, in self.conn.execute('SELECT vkey FROM downloads WHERE count > 0 AND title=?', (title,))} - set(used.values())
            if old and name.lower() not in used:
                used[name.lower()] = old.pop() if len(old) == 1 else ''
                self.conn.execute('INSERT INTO places VALUES (?,?,?)', (name, used[name.lower()], time.time()))
            names = [name, *(f'{name} ({n})' for n in range(2, len(used) + 3))]
            name = next((n for n in names if used.get(n.lower()) == vkey), None) or next(n for n in names if n.lower() not in used)
            self.conn.execute('INSERT OR REPLACE INTO places VALUES (?,?,?)', (name, vkey, time.time()))
            self.conn.commit()
        return name

    def _platform_section(self, platform):
        key = PLATFORM_KEYS.get(platform or '')
        if not key:
            return None
        row = self.conn.execute('SELECT id FROM sections WHERE builtin=1 AND platform=?', (key,)).fetchone()
        return row[0] if row else None

    def lookup(self, info):
        """这个视频下载过的记录（最新在前）：[{id, quality, filepath, ts, exists}]"""
        key = video_key(info)
        with self._lock:
            rows = self.conn.execute(
                'SELECT id, quality, filepath, ts, count FROM downloads WHERE vkey=? ORDER BY ts DESC', (key,)).fetchall()

        def ours(path, count):  # 2.9.2 里标题一样的图文，后一篇没下，记的却是前一篇的位置：不能说下载过，点开也是别人的图
            if count > 1 and os.path.isfile(path):          # 只选了一张：记的是文件夹里的那张
                path = os.path.dirname(path)
            owners = self.places(path, only=True)
            return all(owner == key for _path, owner, _sure in owners) or owners[0][1] == key and owners[0][2] > 0
        recs = [{'id': rid, 'quality': q, 'filepath': p, 'ts': ts,
                 'exists': bool(p) and os.path.exists(p) and (not count or ours(p, count))}
                for rid, q, p, ts, count in rows]
        if info.get('extractor_key') == 'Pixiv' and (total := len(info.get('vd_gallery') or [])):
            metas = self.details(r['id'] for r in recs if r['exists'])
            for r in recs:
                if not r['exists']:
                    continue
                if r['id'] not in metas:   # 等磁盘时，这条记录刚被另一条替换或删除
                    r['exists'] = False
                    continue
                meta = metas[r['id']]
                wanted = meta.get('pixiv_pages') or range(1, total + 1)
                present = set(wanted).intersection(_pixiv_pages(r['filepath'], total))
                r['exists'] = bool(present) and r['quality'] == pixiv_gallery_tag(len(present), total)
                if present and not r['exists'] and len(present) < total:
                    r['partial'] = pixiv_gallery_tag(len(present), total)
        elif info.get('extractor_key') == 'PixivNovel' and (info.get('vd_novel') or {}).get('kind') == 'series':
            # 连载增加章节后仍可在历史中打开旧版，不能据此跳过新版。
            from .core import novel_tag
            for r in recs:
                r['exists'] = r['exists'] and r['quality'] == novel_tag(info['vd_novel'])
        return recs

    @staticmethod
    def _scope(mode, kind, section, search):
        """列表、跨页全选、删除前复核共用筛选条件。表名只允许应用内的两种。"""
        if mode not in ('downloads', 'parses') or kind not in (None, '', VIDEO, PAN):
            raise ValueError('未知历史记录类别')
        where, args = [], []
        if kind:
            where.append("COALESCE(kind, 'video')=?" if mode == 'downloads' else 'kind=?')
            args.append(kind)
        if search:
            cols = ['title', 'custom_title', 'uploader', 'platform']
            if mode == 'parses':
                cols.append('url')
            where.append('(' + ' OR '.join(f"{col} LIKE ? ESCAPE '\\'" for col in cols) + ')')
            args += [like_arg(search)] * len(cols)
        if section == 0:
            where.append('section_id IS NULL')
        elif section:
            where.append('section_id=?')
            args.append(int(section))
        return (' WHERE ' + ' AND '.join(where) if where else ''), args

    def targets(self, mode, kind, section, search):
        """全选包含尚未翻到的记录，只取编号和链接。"""
        clause, args = self._scope(mode, VIDEO if mode == 'downloads' else kind, section, search)
        with self._lock:
            return self.conn.execute(f"SELECT id, COALESCE(url,'') FROM {mode}" + clause +
                                     ' ORDER BY ts DESC, id DESC', args).fetchall()

    def delete_selected(self, mode, kind, section, search, row_ids):
        """只删除确认时选中且仍在当前范围的记录，保留文件和其他清晰度的归属信息。"""
        clause, args = self._scope(mode, VIDEO if mode == 'downloads' else kind, section, search)
        ids = list(dict.fromkeys(int(i) for i in row_ids))
        removed = []
        with self._lock, self.conn:
            for offset in range(0, len(ids), 500):
                block = ids[offset:offset + 500]
                match = clause + (' AND ' if clause else ' WHERE ') + 'id IN (' + ','.join('?' * len(block)) + ')'
                cols = 'id, vkey' if mode == 'downloads' else 'id'
                rows = self.conn.execute(f'SELECT {cols} FROM {mode}' + match, [*args, *block]).fetchall()
                self.conn.execute(f'DELETE FROM {mode}' + match, [*args, *block])
                removed.extend(r[0] for r in rows)
                if mode == 'downloads' and rows:
                    marks = ','.join('?' * len(rows))
                    self.conn.execute(f'DELETE FROM places WHERE vkey IN ({marks}) AND NOT EXISTS '
                                      '(SELECT 1 FROM downloads WHERE vkey=places.vkey)', [r[1] for r in rows])
        return removed

    def recent(self, search='', limit=500, section=None, kind=None):
        """最近的下载记录。title 是显示用的名字（改过名就是新名字），orig_title 是原标题。
        section：None = 全部，0 = 没有分区的，其它 = 某个分区；kind：None = 两类都要，'video' / 'pan' = 只要一类。"""
        sql = ('SELECT id, COALESCE(NULLIF(custom_title, \'\'), title), platform, uploader, url, quality, filepath, size, ts, '
               "section_id, title, COALESCE(kind, 'video'), COALESCE(count, 0) FROM downloads")
        clause, args = self._scope('downloads', kind, section, search)
        with self._lock:
            rows = self.conn.execute(sql + clause + ' ORDER BY ts DESC, id DESC LIMIT ?', [*args, limit]).fetchall()
        return [dict(zip(_COLS, r)) for r in rows]

    def record(self, row_id):
        """按 ID 取一条下载记录，没有返回 None"""
        with self._lock:
            r = self.conn.execute("SELECT id, COALESCE(NULLIF(custom_title, ''), title), platform, uploader, url, quality, filepath, size, "
                                  "ts, section_id, title, COALESCE(kind, 'video'), COALESCE(count, 0) FROM downloads WHERE id=?",
                                  (int(row_id),)).fetchone()
        return dict(zip(_COLS, r)) if r else None

    def count(self, section=None, kind=None):
        sql, args = 'SELECT COUNT(*) FROM downloads', []
        if section:
            sql, args = sql + ' WHERE section_id=?', [int(section)]
        elif kind:
            sql, args = sql + " WHERE COALESCE(kind, 'video')=?", [kind]
        with self._lock:
            return self.conn.execute(sql, args).fetchone()[0]

    def rename(self, row_id, title):
        """改显示的名字；留空 = 恢复成视频原标题。同一个视频的其它清晰度一起改。"""
        title = (title or '').strip() or None
        with self._lock:
            row = self.conn.execute('SELECT vkey FROM downloads WHERE id=?', (int(row_id),)).fetchone()
            if row:
                self.conn.execute('UPDATE downloads SET custom_title=? WHERE vkey=?', (title, row[0]))
                self.conn.commit()

    def move(self, row_ids, section_id):
        """把记录移进某个分区（section_id 为 None = 移出分区）。同一个视频的其它清晰度一起移。"""
        ids = [int(i) for i in row_ids]
        if not ids:
            return
        with self._lock:
            marks = ','.join('?' * len(ids))
            self.conn.execute(f'UPDATE downloads SET section_id=? WHERE vkey IN '
                              f'(SELECT vkey FROM downloads WHERE id IN ({marks}))', [section_id, *ids])
            self.conn.commit()

    def delete(self, row_id):
        self.delete_selected('downloads', VIDEO, None, '', [row_id])

    def clear(self):
        with self._lock:
            self.conn.execute('DELETE FROM downloads')
            self.conn.execute('DELETE FROM places')
            self.conn.commit()

    # ------------------------------------------------------------ 分区
    def sections(self, kind=None):
        """[{id, name, icon, platform, builtin, count, kind, hidden}]，内置分区在前，自建的按创建先后。kind 为空 = 两类都要。
        count：视频分区是下载好的视频数，网盘分区是网盘分享的解析记录数。"""
        sql = ('SELECT s.id, s.name, s.icon, s.platform, s.builtin, '
               '(SELECT COUNT(*) FROM downloads d WHERE d.section_id=s.id) + '
               "(SELECT COUNT(*) FROM parses p WHERE p.section_id=s.id), COALESCE(s.kind, 'video'), "
               'COALESCE(s.hidden, 0) FROM sections s')
        args = []
        if kind:
            sql += " WHERE COALESCE(s.kind, 'video')=?"
            args.append(kind)
        with self._lock:
            rows = self.conn.execute(sql + ' ORDER BY s.builtin DESC, s.sort, s.id', args).fetchall()
        keys = ('id', 'name', 'icon', 'platform', 'builtin', 'count', 'kind', 'hidden')
        return [dict(zip(keys, r)) for r in rows]

    def set_section_hidden(self, section_id, hidden=True):
        """从侧边栏隐藏 / 找回一个分区。只是不显示，里面的记录都还在，以后同平台的下载照样放进去。"""
        with self._lock:
            self.conn.execute('UPDATE sections SET hidden=? WHERE id=?', (1 if hidden else 0, int(section_id)))
            self.conn.commit()

    def create_section(self, name, icon='folder', kind=VIDEO):
        with self._lock:
            sort = self.conn.execute('SELECT COALESCE(MAX(sort), 0) + 1 FROM sections').fetchone()[0]
            cur = self.conn.execute('INSERT INTO sections (name, icon, platform, builtin, sort, ts, kind) '
                                    'VALUES (?,?,NULL,0,?,?,?)',
                                    (name.strip() or '新分区', icon or 'folder', sort, time.time(), kind))
            self.conn.commit()
            return cur.lastrowid

    def update_section(self, section_id, name=None, icon=None):
        with self._lock:
            if name is not None and name.strip():
                self.conn.execute('UPDATE sections SET name=? WHERE id=?', (name.strip(), int(section_id)))
            if icon:
                self.conn.execute('UPDATE sections SET icon=? WHERE id=? AND builtin=0', (icon, int(section_id)))
            self.conn.commit()

    def delete_section(self, section_id):
        """删除自建分区：里面的视频回到所属平台的内置分区（其它网站的就不在分区里），记录和文件都还在。内置分区不能删。"""
        with self._lock:
            row = self.conn.execute('SELECT builtin FROM sections WHERE id=?', (int(section_id),)).fetchone()
            if not row or row[0]:
                return False
            for table in ('downloads', 'parses'):
                rows = self.conn.execute(f'SELECT id, platform FROM {table} WHERE section_id=?', (int(section_id),)).fetchall()
                for rid, plat in rows:
                    self.conn.execute(f'UPDATE {table} SET section_id=? WHERE id=?', (self._platform_section(plat), rid))
            self.conn.execute('DELETE FROM sections WHERE id=?', (int(section_id),))
            self.conn.commit()
            return True

    # ------------------------------------------------------------ 解析记录
    def add_parse(self, kind, pkey, title, platform, uploader, url, info='', count=0, size=0):
        """记一条解析记录，返回 ID。同一个视频 / 分享只留一条：再解析时更新时间和信息，改过的名字和所在分区保留。
        网盘分享第一次解析时按平台放进内置的网盘分区。"""
        with self._lock:
            row = self.conn.execute('SELECT id FROM parses WHERE pkey=?', (pkey,)).fetchone()
            if row:
                self.conn.execute('UPDATE parses SET kind=?, title=?, platform=?, uploader=?, url=?, info=?, count=?, size=?, '
                                  'ts=? WHERE id=?', (kind, title, platform, uploader, url, info, count, size, time.time(),
                                                      row[0]))
                rid = row[0]
            else:
                section = self._platform_section(platform) if kind == PAN else None
                rid = self.conn.execute(
                    'INSERT INTO parses (kind, pkey, title, platform, uploader, url, info, count, size, ts, section_id) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                    (kind, pkey, title, platform, uploader, url, info, count, size, time.time(), section)).lastrowid
            self.conn.commit()
            return rid

    def video_source(self, *, key=None, row_id=None):
        """任务恢复只引用已有的视频解析记录。记录被清掉时不再找回原链接。"""
        field, value = ('pkey', key) if key is not None else ('id', row_id)
        with self._lock:
            return self.conn.execute(
                f"SELECT id, pkey, url FROM parses WHERE kind='video' AND {field}=?", (value,)).fetchone()

    def parses(self, search='', limit=500, kind=None, section=None):
        """解析记录（最近的在前）。title 是显示用的名字，orig_title 是原标题。section：None = 不限，0 = 不在分区里的。"""
        sql = ("SELECT id, kind, pkey, COALESCE(NULLIF(custom_title, ''), title), title, platform, uploader, url, info, "
               'count, size, ts, section_id FROM parses')
        clause, args = self._scope('parses', kind, section, search)
        with self._lock:
            rows = self.conn.execute(sql + clause + ' ORDER BY ts DESC, id DESC LIMIT ?', [*args, limit]).fetchall()
        return [dict(zip(_PARSE_COLS, r)) for r in rows]

    def parse_count(self, kind=None, section=None):
        sql, where, args = 'SELECT COUNT(*) FROM parses', [], []
        if kind:
            where.append('kind=?')
            args.append(kind)
        if section:
            where.append('section_id=?')
            args.append(int(section))
        if where:
            sql += ' WHERE ' + ' AND '.join(where)
        with self._lock:
            return self.conn.execute(sql, args).fetchone()[0]

    def rename_parse(self, row_id, title):
        """改解析记录显示的名字；留空 = 恢复原标题。"""
        with self._lock:
            self.conn.execute('UPDATE parses SET custom_title=? WHERE id=?', ((title or '').strip() or None, int(row_id)))
            self.conn.commit()

    def move_parses(self, row_ids, section_id):
        ids = [int(i) for i in row_ids]
        if ids:
            with self._lock:
                self.conn.execute(f'UPDATE parses SET section_id=? WHERE id IN ({",".join("?" * len(ids))})',
                                  [section_id, *ids])
                self.conn.commit()

    def delete_parse(self, row_id):
        with self._lock:
            self.conn.execute('DELETE FROM parses WHERE id=?', (int(row_id),))
            self.conn.commit()

    def clear_parses(self, kind=None):
        with self._lock:
            if kind:
                self.conn.execute('DELETE FROM parses WHERE kind=?', (kind,))
            else:
                self.conn.execute('DELETE FROM parses')
            self.conn.commit()

    # ------------------------------------------------------------ 网盘批次
    def add_batch(self, provider, share_id, title, url, save_dir, task_ids):
        with self._lock:
            cur = self.conn.execute(
                'INSERT INTO pan_batches (provider, share_id, title, url, save_dir, task_ids, ts, state) '
                "VALUES (?,?,?,?,?,?,?,'active')",
                (provider, share_id, title, url, save_dir, json.dumps(list(task_ids)), time.time()))
            self.conn.commit()
            return cur.lastrowid

    def batches(self, states=('active', 'done')):
        marks = ','.join('?' * len(states))
        with self._lock:
            rows = self.conn.execute(f'SELECT {", ".join(_BATCH_COLS)} FROM pan_batches WHERE state IN ({marks}) '
                                     'ORDER BY ts', list(states)).fetchall()
        out = []
        for r in rows:
            d = dict(zip(_BATCH_COLS, r))
            try:
                d['task_ids'] = json.loads(d['task_ids'] or '[]')
            except ValueError:
                d['task_ids'] = []
            out.append(d)
        return out

    def update_batch(self, batch_id, **fields):
        allowed = {k: (json.dumps(list(v)) if k == 'task_ids' else v) for k, v in fields.items()
                   if k in ('state', 'record_id', 'task_ids', 'title', 'share_id', 'url', 'save_dir')}
        if allowed:
            with self._lock:
                self.conn.execute(f'UPDATE pan_batches SET {", ".join(k + "=?" for k in allowed)} WHERE id=?',
                                  [*allowed.values(), int(batch_id)])
                self.conn.commit()
