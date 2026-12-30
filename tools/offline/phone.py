"""手机版断网、恢复和取消。"""
import copy
import itertools
import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from testkit import needs, BRIDGE
from app import core, fastdl
from .support import _Server, _small_buffer, slow_suite
from . import _TMP


@needs('yt_dlp', 'Cryptodome')
class PhoneDecryptTest(unittest.TestCase):
    """手机版没带 Cryptodome：加密的分片要交给系统自带的解密。yt-dlp 退回去用的纯 Python 在红米上一秒 60 KB，
    3 MB 的视频 0.7 秒收完、解了 50 秒，进度条停在 92%，暂停和取消也没反应（2026-12-22 发现，2.9.2 就有）"""
    KEY, IV = bytes(range(16)), bytes(range(50, 66))

    def test_same_as_desktop(self):
        sys.path.insert(0, BRIDGE)
        import bridge_download
        from Cryptodome.Cipher import AES
        asked = []

        class Cipher:           # 替身：手机上是 javax.crypto.Cipher
            def init(self, mode, key, iv):
                self.real = AES.new(key, AES.MODE_CBC, iv)
                asked.append(mode)

            def update(self, data):
                asked.append(len(data))
                return bytearray(self.real.decrypt(data))
        names = {'javax.crypto.Cipher': types.SimpleNamespace(getInstance=lambda name: Cipher() if name == 'AES/CBC/NoPadding' else None),
                 'javax.crypto.spec.SecretKeySpec': lambda key, kind: key if kind == 'AES' else None,
                 'javax.crypto.spec.IvParameterSpec': lambda iv: iv}

        def desktop(data, key, iv):
            return AES.new(key, AES.MODE_CBC, iv).decrypt(data)
        self.enterContext(mock.patch.dict(sys.modules, java=types.SimpleNamespace(jclass=names.__getitem__)))
        for size in (0, 16, 1 << 20, (5 << 19) + 48):
            data = os.urandom(size)
            asked.clear()
            self.assertTrue(bridge_download._aes_cbc(bytearray(data), self.KEY, self.IV) == desktop(data, self.KEY, self.IV), size)
            self.assertEqual(asked, [2, *(min(1 << 20, size - at) for at in range(0, size, 1 << 20))])      # 一次最多交 1 MB
        for bad in ((b'x' * 17, self.KEY, self.IV), (b'x' * 16, b'<html>', self.IV), (b'x' * 16, self.KEY, b'short')):
            said = []
            for f in (bridge_download._aes_cbc, desktop):
                with self.assertRaises(ValueError) as e:
                    f(*bad)
                said.append(str(e.exception))
            self.assertEqual(*said)         # 报的错和电脑版一样，后面换成大白话也就一样

    def test_used_when_the_library_is_missing(self):
        """照手机上启动的顺序走一遍，再真的解一片；电脑上有 Cryptodome 的不换"""
        import subprocess
        from testkit import ROOT
        code = """
import os, struct, sys
sys.path.insert(0, sys.argv[1])
if sys.argv[2] == 'phone':
    sys.modules['Cryptodome'] = sys.modules['Crypto'] = None
import android_bridge as bridge
bridge.init(os.environ['APPDATA'], os.environ['APPDATA'])
bridge.preload()
from yt_dlp import YoutubeDL, aes
from yt_dlp.dependencies import Cryptodome
from yt_dlp.downloader import fragment
ours = bridge._part_download._aes_cbc
print(bool(Cryptodome.AES), aes.aes_cbc_decrypt_bytes is ours, fragment.aes_cbc_decrypt_bytes is ours)
got = []
if fragment.aes_cbc_decrypt_bytes is ours:
    fragment.aes_cbc_decrypt_bytes = lambda *a: got.append(a) or b'video' + bytes([11]) * 11
    with YoutubeDL({'quiet': True}, auto_init=False) as ydl:
        one = fragment.FragmentFD(ydl, {}).decrypter({})
        print(one({'decrypt_info': {'METHOD': 'AES-128', 'KEY': b'k' * 16}, 'media_sequence': 7}, b'x' * 16))
    print(got == [(b'x' * 16, b'k' * 16, struct.pack('>8xq', 7))])
"""
        for where, want in (('phone', "False True True|b'video'|True"), ('desktop', 'True False False')):
            with tempfile.TemporaryDirectory(dir=_TMP) as data:
                p = subprocess.run([sys.executable, '-B', '-c', code, BRIDGE, where], cwd=ROOT, timeout=60,
                                   env=dict(os.environ, APPDATA=data), capture_output=True, text=True)
            self.assertEqual((p.returncode, '|'.join(p.stdout.split('\n')).strip('|')), (0, want), p.stderr[-900:])


@needs('yt_dlp')
class PhoneCoreInfoTest(unittest.TestCase):
    """第一次导入必须在独立进程。使用本机依赖的副本或自制坏包，测试目录与登录资料隔离。"""
    def setUp(self):
        import importlib.util
        from app import core_update as cu
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.root = self.data / 'VideoDownloader'
        self.root.mkdir()
        (self.root / 'config.json').write_bytes(b'{}')
        self.neighbor = self.root / 'core_update.mine'
        self.neighbor.write_bytes(b'keep')
        self.source = Path(importlib.util.find_spec('yt_dlp').origin).parent
        self.bundled = cu._read_version(self.source / 'version.py')
        self.assertTrue(self.bundled)

    def stage(self, good=False, corrupt=True):
        from app import core_update as cu
        pkg = self.root / 'core_update.next' / 'yt_dlp'
        if good:
            shutil.copytree(self.source, pkg, ignore=shutil.ignore_patterns('__pycache__'))
        else:
            pkg.mkdir(parents=True)
            (pkg / '__init__.py').write_bytes(b'raise RuntimeError("bad")')
        version = pkg / 'version.py'
        content = version.read_text(encoding='utf8').replace(self.bundled, '2099.01.01') if good else "__version__ = '2099.01.01'\n"
        version.write_text(content, encoding='utf8')
        cu._write_manifest(str(pkg.parent))
        if not good and corrupt:
            (pkg / '__init__.py').write_bytes(
                b'from pathlib import Path\n(Path(__file__).parents[2] / "executed").touch()\n'
                b'raise RuntimeError("corrupt fixture")')

    def launch(self, mode=''):
        import subprocess
        from testkit import ROOT
        code = """
import json, os, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import android_bridge as bridge
from app import core_update as cu
cu.bundled_version = lambda: sys.argv[2]
mode = sys.argv[3]
if mode == 'locked':
    patch.object(cu, '_retire', side_effect=PermissionError('locked')).start()
bridge.init(os.environ['APPDATA'], os.environ['APPDATA'])
if mode != 'info-first':
    # PyBridge.init 设置这三项之后才允许页面查版本、后台预加载。
    bridge.set_media_caps(object())
    bridge.set_js_engine(object())
    bridge.set_page_fetcher(object())
    import bridge_js
    assert bridge_js._V8_REGISTERED
before = json.loads(bridge.core_info())
bridge._core.yt()
after = json.loads(bridge.core_info())
if mode == 'reset':
    bridge.core_reset()
print(json.dumps([before, after, json.loads(bridge.core_info()), cu.override_active(), cu.current_version()]))
"""
        result = subprocess.run([sys.executable, '-B', '-c', code, BRIDGE, self.bundled, mode],
                                cwd=ROOT, timeout=60, env=dict(os.environ, APPDATA=str(self.data)), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr[-900:])
        self.assertFalse((self.root / 'executed').exists(), '自检前已执行损坏的更新包')
        self.assertEqual(self.neighbor.read_bytes(), b'keep')
        before, after, last, active, version = json.loads(result.stdout)
        self.assertEqual((after['version'], after['active']), (version, active))
        self.assertEqual(before, after)  # 启动时设置页刷新与后台预加载可能先后到达
        return after, last

    def test_bad_update_then_restart(self):
        self.stage()
        failed, _ = self.launch()
        self.assertEqual((failed['active'], failed['version'], failed['downloaded']), (False, self.bundled, ''))
        self.assertIn('内置', failed['error'])
        fresh, _ = self.launch()
        self.assertEqual((fresh['active'], fresh['version'], fresh['downloaded'], fresh['error']),
                         (False, self.bundled, '', ''))

    def test_failed_update_left_on_disk_is_not_pending(self):
        self.stage()
        failed, _ = self.launch('locked')
        self.assertTrue((self.root / 'core_update' / 'versions.json').is_file())
        self.assertEqual((failed['active'], failed['version'], failed['downloaded']), (False, self.bundled, ''))
        self.assertIn('内置', failed['error'])

    def test_info_before_js_registration(self):
        self.stage()
        failed, _ = self.launch('info-first')
        self.assertFalse(failed['active'])
        self.assertIn('内置', failed['error'])

    def test_js_registration_after_failed_smoke_test(self):
        self.stage(corrupt=False)
        failed, _ = self.launch()
        self.assertEqual((failed['active'], failed['version']), (False, self.bundled))
        self.assertIn('内置', failed['error'])

    def test_good_update_and_deliberate_reset(self):
        self.stage(good=True)
        active, reset = self.launch('reset')
        self.assertEqual((active['active'], active['version'], active['downloaded'], active['error']),
                         (True, '2099.01.01', '2099.01.01', ''))
        self.assertEqual((reset['active'], reset['downloaded'], reset['error']), (True, '', ''))
        fresh, _ = self.launch()
        self.assertEqual((fresh['active'], fresh['version'], fresh['downloaded'], fresh['error']),
                         (False, self.bundled, '', ''))


@needs('yt_dlp')
class PhoneFinishTest(unittest.TestCase):
    """卡在普通流末尾或附件网络读取。只让假响应等待，文件仍由原下载线程处理。"""
    def setUp(self):
        sys.path.insert(0, BRIDGE)
        self.addCleanup(sys.path.remove, BRIDGE)
        import android_bridge as b
        import bridge_extras as extras
        self.b, self.extras = b, extras
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.stop = threading.Event()
        self.cb = mock.Mock()
        self.cb.is_cancelled.side_effect = self.stop.is_set
        self.info = dict(id='demo', title='test', formats=[dict(format_id='v', protocol='m3u8_native')])
        self.opt = core.QualityOption('test', 'test', 'v', 'video', streams=[('v', 100)])
        self.ydl = core.yt().YoutubeDL
        self.enterContext(mock.patch.object(b, '_core', core))
        self.enterContext(mock.patch.object(core, 'folder_cookies', return_value=[]))
        self.enterContext(mock.patch.object(core, 'base_options', return_value={'quiet': True}))
        self.enterContext(mock.patch.object(core, 'pick_subtitles', return_value=(['zh'], [])))
        self.enterContext(mock.patch.object(core, 'fix_hls_subs', return_value=self.info))
        self.enterContext(mock.patch.object(extras.results, 'video', return_value=(self.info, [])))
        self.enterContext(mock.patch.object(b, '_cover_url', return_value='https://offline.invalid/cover'))

    def stalled(self, work, cancel=True):
        entered, release, closed, left = (threading.Event() for _ in range(4))
        result = []

        def read(*args):
            entered.set()
            release.wait(5)
            return b'late'
        response = types.SimpleNamespace(read=read, close=closed.set, headers={})
        def process(ydl, info, download):
            if not ydl.params.get('skip_download'):
                ydl.params['progress_hooks'][0](dict(status='downloading', info_dict={'format_id': 'v'},
                                                     total_bytes=100, downloaded_bytes=99))
            ydl.urlopen('https://offline.invalid/body').read()
            return {}
        def run():
            try:
                result.append(work())
            except Exception as e:
                result.append(e)
            finally:
                left.set()

        def urlopen(self, req):
            return response
        with mock.patch.object(self.ydl, 'urlopen', urlopen), mock.patch.object(self.ydl, 'process_ie_result', process):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(2), result)
                if cancel:
                    self.stop.set()
                self.assertTrue(left.wait(1), '队列仍在等卡住的响应')
            finally:
                release.set()
                thread.join(2)
            self.assertTrue(closed.wait(2))
        return result[0]

    def test_cancel_stalled_network_check(self):
        import bridge_download
        self.info['formats'][0]['url'] = 'https://offline.invalid/video'
        self.assertFalse(self.stalled(lambda: bridge_download._answers(self.info, self.opt, self.cb)))

    def test_cancel_stalled_last_read(self):
        result = self.stalled(lambda: self.b._download_option(self.info, self.opt, self.tmp, self.cb))
        self.assertIsInstance(result, self.b._Cancelled)
        self.assertEqual(self.cb.on_progress.call_args.args[:2], (99, 100))

    def test_cancel_subtitle(self):
        self.assertEqual(self.stalled(lambda: self.extras._download_subs(self.info, self.opt, self.tmp, self.cb)), [])

    def test_cancel_cover_and_danmaku(self):
        result = self.stalled(lambda: self.extras.cover('test', self.tmp, self.cb))
        self.assertIn('error', json.loads(result))
        self.stop.clear()
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(core, 'has_danmaku', return_value=True):
            result = self.stalled(lambda: self.extras.danmaku_prepare('test', 0, self.tmp, callback=self.cb))
        self.assertIn('error', json.loads(result))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_cover_uses_bytes_not_mime_or_url(self):
        def download(data, mime):
            response = mock.MagicMock(headers={'Content-Type': mime})
            response.read.return_value = data
            response.__enter__.return_value = response
            with mock.patch.object(core, 'new_ydl') as factory:
                factory.return_value.__enter__.return_value.urlopen.return_value = response
                return json.loads(self.extras.cover('test', self.tmp))

        for head, ext in ((b'GIF89a', 'gif'), (b'\x89PNG\r\n\x1a\n', 'png'),
                          (b'RIFF----WEBP', 'webp'), (b'\xff\xd8\xff', 'jpg'),
                          (b'\0\0\0\x18ftypheic', 'heic'), (b'\0\0\0\x18ftypavif', 'avif')):
            for mime in ('image/jpeg', 'image/png', 'application/octet-stream', ''):
                data = head + bytes(31)
                result = download(data, mime)
                self.assertEqual(result['ext'], ext, (head, mime))
                path = Path(result['path'])
                self.assertEqual(path.suffix, '.' + ext)
                self.assertEqual(path.read_bytes(), data)
                path.unlink()
        for bad in (b'<html>', b'', b'\0\0\0\x18ftypmp42'):
            self.assertIn('error', download(bad, 'image/jpeg'))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_naming_uses_collection_without_changing_cached_info(self):
        from app import collection
        results = self.extras.results
        entries = collection._season_entries([dict(bvid='A'), dict(bvid='B', pages=[{'page': 1}, {'page': 2}])])
        col = dict(kind='合集', current=2, entries=entries)
        key = results.remember((self.info, [self.opt]), col)
        try:
            info = results.selection(key, 0)[0]
            self.assertEqual(results.file_info(info)['episode'], '第02集 P2')
            self.assertNotIn('vd_episode', self.info)
        finally:
            results.release_result(key)
        selected = dict(self.info)
        self.assertTrue(collection.apply_selection(selected, entries[1]['numbering']))
        self.assertEqual(results.file_info(selected)['episode'], '第02集 P1')
        self.assertEqual(results.file_info(self.info)['episode'], '')

    def test_filename_information_uses_actual_result(self):
        self.info.update(channel='测试作者', upload_date='20261003')
        video = Path(self.tmp) / 'finished.mp4'
        video.write_bytes(b'video')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(self.b, '_download_option', return_value=([str(video)], [])):
            result = json.loads(self.b.download('test', 0, self.tmp, self.cb, False))
        self.assertEqual((result['author'], result['workId'], result['published']), ('测试作者', 'demo', '20261003'))

    def test_mp3_and_original_do_not_replace_each_other(self):
        native = core.QualityOption('仅音频', '音频', 'a', 'audio', streams=[('a', 100)])
        mp3 = core.QualityOption('转为 MP3', 'MP3', 'v', 'audio', streams=[('v', 100)], convert='mp3')
        for opt in (native, mp3):
            self.assertEqual(self.b._fallback_options([native, mp3], opt), [])
        video = Path(self.tmp) / 'input.mp4'
        video.write_bytes(b'test')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [mp3], 0)), \
                mock.patch.object(self.b, '_download_option', return_value=([str(video)], [])), \
                mock.patch.object(self.b._part_clip, '_clip_fragments', return_value=(str(video), 0.)):
            result = json.loads(self.b.download('test', 0, self.tmp, self.cb, False))
            clip = json.loads(self.b.clip_prepare('test', 0, 0, 5, self.tmp, self.cb))
        self.assertTrue(result['convertMp3'] and clip['convertMp3'])
        self.assertEqual((result['ext'], result['extractAudio'], clip['streams'][0]['kind']), ('mp4', False, 'audio'))
        self.assertEqual(result['choice'], clip['choice'])
        self.assertNotEqual(self.b._choice(native), clip['choice'])

    def test_incomplete_danmaku_is_not_an_attachment(self):
        from app import danmaku
        with open(os.path.join(self.tmp, 'dm.danmaku.xml.part'), 'wb') as f:
            f.write(b'<i/>')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(core, 'has_danmaku', return_value=True), \
                mock.patch.object(self.ydl, 'process_ie_result', return_value={}), \
                mock.patch.object(danmaku, 'layout', return_value={'items': []}) as layout:
            result = self.extras.danmaku_prepare('test', 0, self.tmp, callback=self.cb)
        self.assertIn('error', json.loads(result))
        layout.assert_not_called()

    def test_subtitle_timeout_preserves_download_and_warns(self):
        video = os.path.join(self.tmp, 'finished.mp4')
        with open(video, 'wb') as f:
            f.write(b'video')
        with mock.patch.object(self.extras.results, 'selection', return_value=(self.info, [self.opt], 0)), \
                mock.patch.object(self.extras, '_EXTRA_TIMEOUT', 0.15), \
                mock.patch.object(self.b, '_download_option', return_value=([video], [])):
            result = json.loads(self.stalled(lambda: self.b.download('test', 0, self.tmp, self.cb), cancel=False))
        self.assertEqual(result['files'], [video])
        self.assertEqual(result['subs'], [])
        self.assertIs(result['cover'], True)
        self.assertIn('字幕', result['note'])
        with open(video, 'rb') as f:
            self.assertEqual(f.read(), b'video')

    def test_cover_timeout_never_writes_late(self):
        with mock.patch.object(self.extras, '_EXTRA_TIMEOUT', 0.15, create=True):
            result = self.stalled(lambda: self.extras.cover('test', self.tmp), cancel=False)
        self.assertIn('error', json.loads(result))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_incomplete_subtitle_is_not_an_attachment(self):
        def broken(*a, **kw):
            with open(os.path.join(self.tmp, 'subs.zh.srt.part'), 'wb') as f:
                f.write(b'partial')
            raise OSError('offline')
        with mock.patch.object(self.ydl, 'process_ie_result', broken):
            self.assertEqual(self.extras._download_subs(self.info, self.opt, self.tmp, self.cb), [])
            complete = os.path.join(self.tmp, 'subs.zh.srt')
            with open(complete, 'wb') as f:
                f.write(b'finished')
            subs = self.extras._download_subs(self.info, self.opt, self.tmp, self.cb)
            self.assertEqual([s['path'] for s in subs], [complete])


class MotionExtractBridgeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge
        from app import motion_video
        self.b = android_bridge
        self.extract = self.enterContext(mock.patch.object(motion_video, 'extract', wraps=motion_video.extract))
        work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.source, self.dest = work / 'picked', work / 'extracted'
        self.source.write_bytes(b'original')

    def run_bridge(self):
        return json.loads(self.b.extract_motion_video(str(self.source), str(self.dest)))

    def test_creates_empty_binary_file_and_returns_real_extension(self):
        for ext in ('mp4', 'mov'):
            def write_movie(source, output):
                self.assertEqual(Path(source), self.source)
                self.assertEqual(output.tell(), 0)
                output.write(b'movie')
                return ext
            self.extract.side_effect = write_movie
            self.assertEqual(self.run_bridge(), {'ext': ext})
            self.assertEqual(self.dest.read_bytes(), b'movie')
            self.assertEqual(self.source.read_bytes(), b'original')
            self.dest.unlink()

    def test_extracts_local_motion_photo_without_a_filename_extension(self):
        from app import motion_photo

        def box(kind, data):
            return (len(data) + 8).to_bytes(4, 'big') + kind + data

        hdlr = box(b'hdlr', bytes(8) + b'vide')
        video = box(b'ftyp', b'mp42isom') + box(b'moov', box(b'trak', box(b'mdia', hdlr))) + box(b'mdat', b'frames')
        clip = self.dest.with_name('movie.mp4')
        clip.write_bytes(video)
        photo = self.source.with_name('photo.jpg')
        photo.write_bytes(b'\xff\xd8\xff\xdb\0\x02\xff\xd9')
        motion_photo.join(str(photo), str(clip), str(self.source), style='xiaomi')
        self.assertEqual(self.run_bridge(), {'ext': 'mp4'})
        self.assertEqual(self.dest.read_bytes(), video)
        self.assertTrue(self.source.read_bytes().endswith(video))
        self.dest.unlink()
        self.source = photo
        self.assertIn('实况视频', self.run_bridge()['error'])
        self.assertFalse(self.dest.exists())

    def test_never_overwrites_previous_output_or_the_photo(self):
        self.dest.write_bytes(b'previous')
        self.assertIn('error', self.run_bridge())
        self.assertEqual(self.dest.read_bytes(), b'previous')
        self.assertIn('error', json.loads(self.b.extract_motion_video(str(self.source), str(self.source))))
        self.extract.assert_not_called()
        self.assertEqual(self.source.read_bytes(), b'original')

    def test_photo_without_video_unsafe_extension_or_partial_write_leaves_no_video(self):
        for problem in (ValueError('只有静态照片'), OSError('private/path'), '../movie', None):
            def write_invalid_movie(_source, output):
                if problem is not None:
                    output.write(b'partial')
                if isinstance(problem, Exception):
                    raise problem
                return problem or 'mp4'
            self.extract.side_effect = write_invalid_movie
            message = self.run_bridge()['error']
            self.assertNotIn('private/path', message)
            if isinstance(problem, ValueError):
                self.assertIn('静态照片', message)
            self.assertFalse(self.dest.exists())
            self.assertEqual(self.source.read_bytes(), b'original')


@needs('yt_dlp')
class VideoRestoreTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from app.history import History, video_key
        self.b = b
        core.yt()
        self.h = History(':memory:')
        self.video_key = video_key
        self.addCleanup(self.h.conn.close)
        self.tmp = tempfile.TemporaryDirectory(dir=_TMP)
        self.addCleanup(self.tmp.cleanup)
        self.cb = mock.Mock()
        self.cb.is_cancelled.return_value = False
        self.net = _FakeNet()
        self.addCleanup(self.net.srv.close)
        self.d = self.tmp.name
        self.fs = self.net.formats('direct')
        self.fs[0].update(width=3840, height=2160, filesize=self.net.SIZE)
        self.url = 'https://example.invalid/watch?private=secret'
        self.i = dict(id='video', title='Test', extractor_key='DouyinShare', webpage_url=self.url, formats=self.fs)
        self.opts = [core.QualityOption(q, q, q, 'video', res=h, streams=[(q, self.net.SIZE)]) for q, h in [('hi', 2160), ('lo', 720)]]
        self.choice = b.results._choice(self.opts[0])
        self.key = b.results.remember((self.i, self.opts))
        self.addCleanup(b.release_result, self.key)
        self.rid = self.h.add_parse('video', video_key(self.i), 'Test', '', '', self.url)
        self.real_options = b._phone_options
        for p in (mock.patch.object(b, '_history', self.h), mock.patch.object(b, '_core', core),
                  mock.patch.object(core, 'extract', return_value=self.i),
                  mock.patch.object(b, '_phone_options', lambda i, **_: (i, self.opts))):
            p.start()
            self.addCleanup(p.stop)

    def restore(self, token):
        r = json.loads(self.b.video_resume(token, self.d, self.cb))
        if 'key' in r:
            self.addCleanup(self.b.release_result, r['key'])
        return r

    def test_history(self):
        n = self.b.history_add(self.key, self.choice, 'content://media/1', 42)
        self.assertIsInstance(n, int)
        self.assertEqual(json.loads(self.b.history_item(n))['filepath'], 'content://media/1')
        result = self.b._video_result(self.i, self.url, None, types.SimpleNamespace(locked_formats=''), probe=False)
        self.addCleanup(self.b.release_result, result['key'])
        self.assertEqual([hit['id'] for hit in result['history']], [n])
        self.b.history_delete(n)
        self.assertFalse(json.loads(self.b.history_item(n)))

    def test_details(self):
        """「详细信息」：下载好的和解析好、还没下载的，都能单独复制标题、简介"""
        self.i.update(title='第一行 第二行', description='第一行\n第二行', uploader='作者', comment_count=7)
        n = self.b.history_add(self.key, self.choice, 'content://media/1', 42)
        got = json.loads(self.b.history_details(n, '{"w": 1920, "h": 1080}', '下载/a.mp4'))
        rows = {name: value for name, value, _ in got['rows']}
        self.assertEqual((rows['分辨率'], rows['文件位置'], rows['下载时的数据'], rows['文案']), ('1920×1080', '下载/a.mp4', '评论 7', '第一行\n第二行'))
        self.assertEqual(got['texts'], [['文案', '第一行\n第二行']])
        got = json.loads(self.b.parsed_details(self.key, self.url))
        self.assertEqual([name for name, _, _ in got['rows']], ['作者', '平台', '数据', '原链接', '文案'])
        self.assertEqual(got['texts'], [['文案', '第一行\n第二行']])
        self.i.update(title='标题')
        self.assertEqual(json.loads(self.b.parsed_details(self.key, self.url))['texts'], [['标题', '标题'], ['简介', '第一行\n第二行']])
        self.assertEqual((self.b.history_details(n + 1, '', ''), self.b.parsed_details('没有这个', '')), ('{}', '{}'))

    def test_gallery_names(self):
        """标题一样的图文（X 上同一个作者没写字的都叫「甲 的图片」）存进手机时各用各的名字，同一条再下、补下别的几张还用原来的。
        原来全混在相册里的同一个文件夹，分不清是哪条的（议题 74）"""
        def save(post, title='甲 的图片', name=None):          # name：Kotlin 那边去掉不能用的字、截短以后的
            info = dict(id=post, title=title, vd_gallery=[dict(url=f'https://example.invalid/{post}.jpg', ext='jpg')])
            key = self.b.results.remember((info, core.gallery_options(info)))
            try:
                got = self.b.gallery_name(key, name or title)
                self.b.history_add(key, 0, f'content://media/{post}', 1)
                return got
            finally:
                self.b.release_result(key)
        names = [save(f'p{i}') for i in range(40)]
        self.assertEqual((names[:3], len(set(names))), (['甲 的图片', '甲 的图片 (2)', '甲 的图片 (3)'], 40))
        self.assertEqual([save('p0'), save('p2')], [names[0], names[2]])
        # 以前的版本没有登记，都存在第一个名字里：新的一条不能再放进去，原来那条还是它自己的
        self.h.add_record(':old', '乙 的图片', 'X', '', '', '原图', 'content://media/0', 1, count=1)
        self.assertEqual([save(post, '乙 的图片') for post in ('new', 'new', 'old')], ['乙 的图片 (2)', '乙 的图片 (2)', '乙 的图片'])
        # 以前就有两条混在第一个名字里的：分不清哪张是谁的，再下哪条都另起一个，不再往里放
        for post in ('o1', 'o2'):
            self.h.add_record(f':{post}', '丙 的图片', 'X', '', '', '原图', f'content://media/{post}', 1, count=1)
        self.assertEqual([save(post, '丙 的图片') for post in ('o1', 'o2', 'o1', 'o2')], ['丙 的图片 (2)', '丙 的图片 (3)'] * 2)
        # 手机上只差大小写的是同一个文件夹；标题前 40 个字一样的，截短以后也重名
        self.assertEqual([save('u1', 'Tom'), save('u2', 'TOM')], ['Tom', 'TOM (2)'])
        self.assertEqual([save(f'l{i}', '长' * 50 + str(i), '长' * 40) for i in (1, 2)], ['长' * 40, '长' * 40 + ' (2)'])
        # 压缩版和原图都按最终名字登记。另一篇的标题恰好自带 [压缩图] 也要分开。
        self.assertEqual([save('g1', '旅行'), save('g1', '旅行', '旅行 [压缩图]'),
                          save('g2', '旅行 [压缩图]'), save('g1', '旅行', '旅行 [压缩图]')],
                         ['旅行', '旅行 [压缩图]', '旅行 [压缩图] (2)', '旅行 [压缩图]'])

    def test_says_which_one(self):
        """重新解析时说明原来选的是哪一档：抖音只写在作品网页里的那几档，说了要它才会再去拿。以前的版本存下来的记录里没有这一项，照样能接着下"""
        token = self.b.video_resume_token(self.key, self.choice)
        self.assertEqual(self.restore(token)['choice'], self.choice)
        self.assertEqual(core.extract.call_args.args[0]['vd_want'], {'hi': None})
        self.assertTrue(self.b._refresh_info(self.key, self.opts[1], self.cb))
        self.assertEqual(core.extract.call_args.args[0]['vd_want'], {'lo': None})
        self.assertEqual(self.restore(json.dumps(json.loads(token)[:4]))['choice'], self.choice)

    def test_refresh_leaves_the_others(self):
        """同一张卡片下两种清晰度，一种的地址过期、重新解析：另一种这次给的是别的文件（编号没变）的话，留着原来那一份，不能悄悄下成别的"""
        old = self.fs[1]
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], url='new'), dict(old, url='new', height=576, filesize=1)])
        got = self.b._refresh_info(self.key, self.opts[0], self.cb)
        self.assertEqual([(f['format_id'], f['url']) for f in got['formats']], [('hi', 'new'), ('lo', old['url']), ('a', self.fs[2]['url'])])

    def test_new_address_is_used(self):
        """重开以后接着下的（不是抖音），地址过期、重新解析：用新的地址。原来大小时有时无的，又换回过期的那个，怎么都下不下来"""
        for was, now in ((None, 9), (9, None), (9, 10)):
            with self.subTest(was=was, now=now):
                info = dict(self.i, extractor_key='Youtube', _vd_restored=True, formats=[dict(self.fs[0], url='expired', filesize=was)])
                key = self.b.results.remember((info, self.opts))
                self.addCleanup(self.b.release_result, key)
                core.extract.return_value = dict(info, formats=[dict(self.fs[0], url='new', filesize=now)])
                self.assertEqual([f['url'] for f in self.b._refresh_info(key, self.opts[0], self.cb)['formats']], ['new'])

    def test_phone_keeps_what_is_saved(self):
        """存进手机的任务记录里，只收认得的样子（VideoJobs.kt 的 resumeFormat），别的都不写：这里给的要一条不少都认得。
        原来抖音的多了一项「选的是哪几档」，手机不认，整条扔掉，下到一半重开以后就接不上了"""
        with open(os.path.join(BRIDGE, '..', 'java', 'com', 'videodl', 'app', 'VideoJobs.kt'), encoding='utf-8') as f:
            rule = re.compile(re.search(r'resumeFormat = Regex\("""(.+?)"""\)', f.read())[1])
        self.assertEqual(len(json.loads(self.b.video_resume_token(self.key, self.choice))), 5)
        names = ['original', 'default', '1080p', '2160p60-h265-hdr', '720p-h264', 'music', 'main']
        for streams in (*([name] for name in names), ['137', '140'], ['bestvideo+bestaudio', 'hls-1080p.0_a']):
            self.opts[0].streams = [(fid, self.net.SIZE) for fid in streams]
            for site in ('DouyinShare', 'BiliBili'):
                with self.subTest(streams, site=site):
                    self.i['extractor_key'] = site
                    self.h.add_parse('video', self.video_key(self.i), 'Test', '', '', self.url)
                    self.assertRegex(self.b.video_resume_token(self.key, self.b.results._choice(self.opts[0])), rule)
        token = self.b.video_resume_token(self.key, self.b.results._choice(self.opts[0]))
        for bad in ('https://a/1.mp4', 'a b', '', 'x' * 41):
            self.assertNotRegex(json.dumps([*json.loads(token)[:4], [bad]]), rule)

    def test_not_listed_this_time(self):
        """重新解析以后，同样分辨率的多了一种更合适的编码，列表里就不列原来选的那种了：它还在，照样接着下"""
        token = self.b.video_resume_token(self.key, self.choice)
        with mock.patch.object(self.b, '_phone_options', lambda i, **_: (i, self.opts[1:] if len(i['formats']) > 1 else self.opts[:1])):
            self.assertTrue(self.b._refresh_info(self.key, self.opts[0], self.cb))
            got = self.restore(token)
            self.assertEqual(got['choice'], self.choice)
            self.assertGreaterEqual(self.b.results.selection(got['key'], self.choice)[2], 0)
            core.extract.return_value = dict(self.i, formats=[f for f in self.fs if f['format_id'] != 'hi'])
            self.assertFalse(self.b._refresh_info(self.key, self.opts[0], self.cb))
        with mock.patch.object(self.b, '_phone_options', self.real_options):
            self.assertIn('没拿到原来的画质', self.restore(token)['error'])   # 解析是成功的，不能说成网络、登录的事

    def test_same_file_other_name(self):
        """原来选的那一份，这次是从另一个播放入口拿到的，名字就不一样（1080p 和原画常常是同一份文件）：照文件认，没关过软件的、重开以后的都接得上。
        名字被别的文件占着也一样；大小差一点的、没说有多大的，不当成同一份。电脑上是 media.py 里同名的那条"""
        def one(fid, height, size, note=None):
            return dict(format_id=fid, url=f'https://example.invalid/{fid}', width=height * 16 // 9, height=height, vcodec='h264', acodec='aac', ext='mp4', filesize=size, format_note=note, dynamic_range='SDR')
        low = one('540p', 576, 50)
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        for was, now, where, size in (('1080p', [one('original', 1080, 300, '原画')], 'original', 300), ('original', [one('original', 720, 90), one('1080p', 1080, 300)], '1080p', 300),
                                      ('original', [one('1080p', 1080, 300)], '1080p', 300), ('1080p', [one('original', 1080, 301, '原画')], '', 300), ('1080p', [one('original', 1080, None, '原画')], '', 0)):
            info, opts = self.real_options(dict(self.i, formats=[low, one(was, 1080, size or None, '原画' if was == 'original' else None)]))
            key, opt = self.b.results.remember((info, opts)), opts[0]
            self.addCleanup(self.b.release_result, key)
            token = self.b.video_resume_token(key, self.b.results._choice(opt))
            core.extract.return_value = dict(self.i, formats=[low, *now])
            want = {'540p': low['url'], was: f'https://example.invalid/{where}'}
            with self.subTest(was, where=where, size=size):
                self.assertEqual(opt.streams, [(was, size)])
                again = self.restore(token)
                if where:
                    self.assertEqual({f['format_id']: f['url'] for f in self.b._refresh_info(key, opt, self.cb)['formats']}, want)
                    self.assertEqual(again['choice'], self.b.results._choice(opt))
                    fresh, _, _ = self.b.results.selection(again['key'], again['choice'])
                    self.assertEqual({f['format_id']: f['url'] for f in fresh['formats']}, want)
                    self.assertEqual(self.b.results.selection(again['key'], again['choice'])[1][0].size, 300)          # 选中的是这一份，不是占着名字的那份
                else:
                    self.assertIsNone(self.b._refresh_info(key, opt, self.cb))
                    self.assertIn('没拿到原来的画质', again.get('error', ''))
        core.extract.return_value = {**{k: v for k, v in self.i.items() if k != 'formats'}, 'vd_gallery': [{'url': 'https://example.invalid/1.jpg'}]}       # 这次成了图文
        self.assertIn('没拿到原来的画质', self.restore(token)['error'])

    def test_same_file_written_as_hdr(self):
        """网页里写着 HDR 的那一份，这次是从播放入口拿到的（入口不说是不是 HDR），反过来也一样：重开以后接得上，那一行照选的时候写的"""
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))

        def one(fid):
            return dict(self.fs[0], format_id=fid, url=f'https://example.invalid/{fid}', vcodec='h265', filesize=300, format_note='原画' if fid == 'original' else None,
                        dynamic_range='HDR10' if fid.endswith('-hdr') else 'SDR')
        for was, now in (('2160p-h265-hdr', 'original'), ('original', '2160p-h265-hdr')):
            info, opts = self.real_options(dict(self.i, formats=[one(was)]))
            key, choice = self.b.results.remember((info, opts)), self.b.results._choice(opts[0])
            self.addCleanup(self.b.release_result, key)
            core.extract.return_value = dict(self.i, formats=[one(now)])
            with self.subTest(was):
                again = self.restore(self.b.video_resume_token(key, choice))
                self.assertEqual(again.get('choice'), choice)
                self.assertEqual(self.b.results.selection(again['key'], choice)[0]['formats'][0], {**self.b.results.video(key)[0]['formats'][0], 'url': one(now)['url'], 'fps': None})

    def test_refresh_changed_music(self):
        """图文的配乐都叫 music，也不说有多大：原来选的是 M4A，这次给的是 MP3，不当成同一份。电脑上是 media.py 里同名的那条"""
        m4a, mp3 = (dict(format_id='music', url=f'https://example.invalid/a.{ext}', ext=ext, vcodec='none', acodec=codec) for ext, codec in (('m4a', 'aac'), ('mp3', 'mp3')))
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        info, opts = self.real_options(dict(self.i, formats=[m4a]))
        key, choice = self.b.results.remember((info, opts)), self.b.results._choice(opts[0])
        self.addCleanup(self.b.release_result, key)
        token = self.b.video_resume_token(key, choice)
        for now, same in ((m4a, True), (mp3, False)):
            core.extract.return_value = dict(self.i, formats=[now])
            with self.subTest(now['ext']):
                self.assertEqual((bool(self.b._refresh_info(key, opts[0], self.cb)), self.restore(token).get('choice') == choice), (same, same))
        # 下着图片，图片的地址过期、重新解析了一次：配乐那一行还是原来的 M4A。原来换成了这次的 MP3，再点「仅音频 · M4A」，下到的是 MP3
        info, opts = self.real_options(dict(self.i, formats=[m4a], vd_gallery=[{'url': 'https://example.invalid/old.jpg', 'ext': 'jpg'}]))
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        core.extract.return_value = dict(self.i, formats=[mp3], vd_gallery=[{'url': 'https://example.invalid/new.jpg', 'ext': 'jpg'}])
        import bridge_download
        bridge_download._refresh_gallery(key, self.cb)
        now = self.b.results.video(key)[0]
        self.assertEqual((now['vd_gallery'][0]['url'], [(f['ext'], f['acodec'], f['url']) for f in now['formats']]),
                         ('https://example.invalid/new.jpg', [('m4a', 'aac', 'https://example.invalid/a.m4a')]))
        # 反过来，下着配乐时重新解析，图片这次多了一张：配乐照样接着下，卡片上还是原来那几张
        core.extract.return_value = dict(self.i, formats=[{**m4a, 'url': 'https://example.invalid/b.m4a'}], vd_gallery=[{'url': f'https://example.invalid/{n}.jpg', 'ext': 'jpg'} for n in range(2)])
        got = self.b._refresh_info(key, next(o for o in opts if o.kind == 'audio'), self.cb)
        self.assertEqual((got['formats'][0]['url'], [x['url'] for x in got['vd_gallery']]), ('https://example.invalid/b.m4a', ['https://example.invalid/new.jpg']))

    def test_expired_and_not_given_again(self):
        """没关过软件的，地址过期、重新解析成功了，这次却没给原来那一份：和重开以后、和电脑一样照实说。
        原来说的是「服务器拒绝访问 (403)…登录这个网站」，抖音下载不用登录，照着做没有用。再解析也是一样的，只解析这一次，网络又断断续续的也不反复去问"""
        from yt_dlp.networking.exceptions import TransportError
        from yt_dlp.utils import DownloadError
        flaky = fastdl.ChangedStream('返回的文件大小与所选画质不符')
        flaky.__context__ = TransportError('断了')
        self.enterContext(mock.patch.object(core, '_retry_sleep', return_value=0))
        other = dict(self.fs[0], width=1920, height=1080, filesize=self.net.SIZE - 1)
        for site, error in itertools.product(('DouyinShare', 'Youtube'), (DownloadError('ERROR: unable to download video data: HTTP Error 403: Forbidden'), flaky)):
            info = dict(self.i, extractor_key=site, _vd_restored=site == 'Youtube')
            core.extract.reset_mock()
            core.extract.return_value = dict(info, formats=[other, self.fs[1]])
            key = self.b.results.remember((info, self.opts))
            self.addCleanup(self.b.release_result, key)
            with self.subTest(site, error=str(error)), mock.patch.object(self.b, '_download_option', side_effect=error) as tried, mock.patch.object(self.b, '_answers') as asked:
                said = json.loads(self.b.download(key, self.choice, self.d, self.cb))['error']
                self.assertEqual(('没拿到原来的画质' in said, core.extract.call_count), (True, 1), said)
                self.assertEqual((tried.call_count, asked.call_count), (1, 0))          # 马上停下。原来拿着旧的地址又试了几十次、三分钟，最后还说成是公共 Wi-Fi

    def test_two_jobs_of_one_card(self):
        """同一张卡片下着两种，地址都过期了，先后各自重新解析：后回来的接在先回来的后面，不把它换好的又换回去；各自都还是原来那一份"""
        given, opts = self.fs, self.opts
        hi, lo = ({**f, 'filesize': self.net.SIZE - n, 'width': 1920 - n, 'height': 1080 - n} for n, f in enumerate(given[:2]))
        info = dict(self.i, formats=[hi, lo])
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)

        def answer(which, tag):         # 这一次只给了其中一种，地址是新的
            return dict(self.i, formats=[{**which, 'url': f'https://example.invalid/{tag}'}])

        def slow(*_a, **_k):            # 前一个还在等网站回话的时候，后一个先回来了
            core.extract.side_effect, core.extract.return_value = None, answer(lo, 'lo2')
            self.assertTrue(self.b._refresh_info(key, opts[1], self.cb))
            return answer(hi, 'hi2')
        core.extract.side_effect = slow
        got = self.b._refresh_info(key, opts[0], self.cb)
        self.assertEqual({f['format_id']: f['url'] for f in got['formats']}, {'hi': 'https://example.invalid/hi2', 'lo': 'https://example.invalid/lo2'})
        self.assertIs(self.b.results.video(key)[0], got)
        self.b.release_result(key)          # 等的时候卡片移除了：不再塞回去
        core.extract.side_effect, core.extract.return_value = None, answer(hi, 'hi3')
        self.assertIsNone(self.b._refresh_info(key, opts[0], self.cb))

    def test_only_one_address(self):
        """有的网站整个视频只给一个地址，不分各档（内核里写在最外面，没有 formats）：下得了，剪得了，过期了也换得到新的。原来手机上一点下载就说「没有找到视频格式」"""
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        f = self.net.formats('direct')[0]
        one = dict(self.i, extractor_key='Small', webpage_url=self.url, format_id='0', url=f['url'], ext='mp4', protocol='http', http_headers={'User-Agent': 'UA'}, thumbnails=[{'url': 'x'}])
        del one['formats']
        info, opts = self.real_options(one)
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        self.assertEqual([(x['format_id'], x['url'], x['http_headers']) for x in info['formats']], [('0', f['url'], {'User-Agent': 'UA'})])
        got = json.loads(self.b.download(key, 0, tempfile.mkdtemp(dir=self.d), self.cb))
        self.assertEqual(Path(got['files'][0]).read_bytes() if 'files' in got else got, self.net.data['hi'])
        cut = json.loads(self.b.clip_prepare(key, 0, 10, 20, self.d, self.cb))
        for s in cut.get('streams') or ():
            self.addCleanup(self.b.clip_close, s['id'])
        self.assertEqual([s['size'] for s in cut.get('streams') or ()], [self.net.SIZE], cut)
        core.extract.return_value = {**one, 'url': 'https://example.invalid/new'}
        self.assertEqual(self.b._refresh_info(key, opts[0], self.cb)['formats'][0]['url'], 'https://example.invalid/new')
        restored = self.b.results.remember((dict(one, formats=self.fs, _vd_restored=True), self.opts))          # 原来有好几档的，这次只给了一个地址、不是那一份：说没拿到，不说要登录
        self.addCleanup(self.b.release_result, restored)
        self.assertRaisesRegex(Exception, '没拿到原来的画质', self.b._refresh_info, restored, self.opts[0], self.cb, True)

    def test_only_one_address_again(self):
        """只给一个地址的网站，编号是内核凑的，换成了别的清晰度、别的一集也还叫这个：过期了重新解析，要看是不是原来那一份，不是就照实说，原来的不动。
        原来 1080p 的后半截接成了 720p，或者下成了另一集。2.9.8 留下的任务没有记是哪一档，重开以后也接得上"""
        import bridge_resume
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        one = dict(self.i, extractor_key='Small', format_id='0', url='https://example.invalid/old', ext='mp4', protocol='https', width=1920, height=1080, vcodec='avc1', acodec='mp4a')
        del one['formats']
        self.h.add_parse('video', self.video_key(one), 'Test', '', '', self.url)
        info, opts = self.real_options(one)
        choice = self.b.results._choice(opts[0])
        for now, same in (({}, True), ({'width': 1280, 'height': 720}, False), ({'id': 'other'}, False), ({'is_live': True}, False)):
            key = self.b.results.remember((info, opts))
            self.addCleanup(self.b.release_result, key)
            token = self.b.video_resume_token(key, choice)
            before = json.loads(token)[:3] + [bridge_resume._signature({**info, 'formats': []}, opts[0])]
            core.extract.return_value = {**one, 'url': 'https://example.invalid/new', **now}
            with self.subTest(now):
                if same:
                    self.assertEqual(self.b._refresh_info(key, opts[0], self.cb)['formats'][0]['url'], 'https://example.invalid/new')
                else:
                    said = ''
                    try:
                        self.assertIsNone(self.b._refresh_info(key, opts[0], self.cb, True))
                    except core.yt().DownloadError as e:
                        said = str(e)
                    self.assertEqual(('没拿到原来的画质' in said, self.b.results.video(key)[0]), ('is_live' not in now, info))
                for saved in (token, json.dumps(before)):
                    self.assertEqual(self.restore(saved).get('choice'), choice if same else None)

    def test_refresh_one_of_several(self):
        """一个网页、一条推文里有好几个视频，一个一张卡片：地址过期了重新解析，拿到的是一串，从里面找回原来那个。没关过软件的、重开以后的都一样。
        原来说「找不到对应的解析记录」。电脑上是 media.py 里同名的那条"""
        info = dict(self.i, extractor_key='Twitter')            # 编号是网站给的
        self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
        key = self.b.results.remember((info, self.opts))
        self.addCleanup(self.b.release_result, key)
        token = self.b.video_resume_token(key, self.choice)
        mine, other = (dict(info, id=n, formats=[{**f, 'url': f'https://example.invalid/{n}'} for f in self.fs]) for n in ('video', 'other'))
        for given, found in (((other, mine), True), ((other,), False), ((mine, mine), False)):
            core.extract.return_value = {'_type': 'playlist', 'id': 'page', 'entries': list(given)}
            with self.subTest([x['id'] for x in given]):
                got = self.b._refresh_info(key, self.opts[0], self.cb)
                self.assertEqual({f['url'] for f in got['formats']} if got else got, {'https://example.invalid/video'} if found else None)
                self.assertEqual(self.restore(token).get('choice'), self.choice if found else None)

    def test_named_by_its_place(self):
        """网站没给编号，内核照第几个、照文件名起的（〈网页〉-2、main）：网页改过以后不能接到另一个视频、另一种清晰度上。重开以后没有原来的地址可以核对，不接。电脑上是 media.py 里同名的那条"""
        def one(name, where, less=0, key='Generic'):
            return dict(self.i, id=name, extractor_key=key, formats=[{**f, 'url': f'https://cdn.example.invalid/{where}', **({'height': f['height'] - less} if f.get('height') else {})} for f in self.fs])
        first, second = one('page-1', 's/a.mp4?t=2'), one('page-2', 's/b.mp4?t=2')
        for name, info, given, found in (('先后没变', one('page-2', 's/b.mp4?t=1'), (first, second), True), ('换了先后', one('page-2', 's/a.mp4?t=1'), (first, second), False),
                                         ('变成了低的', one('page-2', 's/b.mp4?t=1', -2), (first, second), False), ('换了一集', one('main', '1/main.mp4'), (first, one('main', '2/main.mp4')), False),
                                         ('别的解析器，换了先后', one('page-2', 's/a.mp4', key='HTML5MediaEmbed'), (first, one('page-2', 's/b.mp4', key='HTML5MediaEmbed')), False),
                                         ('前面不是网页的编号，也是照第几个起的', one('777_2', 's/old.mp4', key='VKWallPost'), (one('777_1', 's/a.mp4', key='VKWallPost'), one('777_2', 's/b.mp4?t=2', key='VKWallPost')), False),
                                         ('有几个没解析成，数字比个数大', one('page-7', 's/old.mp4', key='Gab'), (one('page-5', 's/a.mp4', key='Gab'), one('page-7', 's/b.mp4?t=2', key='Gab')), False),
                                         ('只差 ? 后面的编号，换了先后', one('page-2', 'play?id=a&sign=1'), (one('page-1', 'play?id=b&sign=2'), one('page-2', 'play?id=c&sign=2')), False),
                                         ('过期时间叫 exp', one('page-2', 'play?video_id=b&sig=0&exp=1'), (one('page-1', 'play?video_id=a&sig=1&exp=2'), one('page-2', 'play?video_id=b&sig=1&exp=2')), True),
                                         ('? 后面换了先后', one('page-2', 'play?id=b&q=1080&sign=1'), (one('page-1', 'play?sign=2&q=1080&id=a'), one('page-2', 'play?sign=2&q=1080&id=b')), True),
                                         ('照作者的编号分得出', one('page-2', 'play?author_id=2&auth_key=1'), (one('page-1', 'play?author_id=1&auth_key=2'), one('page-2', 'play?author_id=2&auth_key=2')), True),
                                         ('同一个名字写两遍、换了先后', one('page-2', 'play?part=a&part=b&sign=1'), (one('page-1', 'play?part=c&part=d&sign=2'), one('page-2', 'play?part=b&part=a&sign=2')), False),
                                         ('签名叫 authCode、auth_info', one('page-2', 'play?id=b&authCode=1&auth_info=1'), (one('page-1', 'play?id=a&authCode=2&auth_info=2'), one('page-2', 'play?id=b&authCode=2&auth_info=2')), True),
                                         ('照从第几秒开始分得出', one('page-2', 'play?start_time=30&wsTime=1'), (one('page-1', 'play?start_time=0&wsTime=2'), one('page-2', 'play?start_time=30&wsTime=2')), True),
                                         ('网站自己的编号正好这样结尾', one('777_121', 's/old.mp4', key='VKWallPost'), (one('777_120', 's/a.mp4', key='VKWallPost'), one('777_121', 's/b.mp4?t=2', key='VKWallPost')), True)):
            self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
            key = self.b.results.remember((info, self.opts))
            self.addCleanup(self.b.release_result, key)
            token = self.b.video_resume_token(key, self.choice)
            core.extract.return_value = {'_type': 'playlist', 'id': 'page', 'entries': list(given)}
            with self.subTest(name):
                got = self.b._refresh_info(key, self.opts[0], self.cb)
                self.assertEqual({f['url'] for f in got['formats']} if got else got, {given[-1]['formats'][0]['url']} if found else None)
                self.assertEqual(bool(self.restore(token).get('choice')), name == '网站自己的编号正好这样结尾')
        # 有好几档的，看的是选的那一档：网页只换了没选的低清，选的照样接着下。原来不接，把下好的清掉，换成了旧地址还能用的低一档
        mine, now = one('page-2', 's/b.mp4?t=1'), one('page-2', 's/b.mp4?t=2')
        for info, where in ((mine, 's/low.mp4'), (now, 's/low_new.mp4')):
            info['formats'].append(dict(info['formats'][0], format_id='low', height=360, url=f'https://cdn.example.invalid/{where}'))
        for name, opt, found in (('选的没变', self.opts[0], True), ('选的变了', core.QualityOption('360p', '360p', 'low', 'video', res=360, streams=[('low', 1)]), False)):
            key = self.b.results.remember((mine, [self.opts[0], opt]))
            self.addCleanup(self.b.release_result, key)
            core.extract.return_value = {'_type': 'playlist', 'id': 'page', 'entries': [first, now]}
            with self.subTest(name):
                self.assertEqual(bool(self.b._refresh_info(key, opt, self.cb)), found)
                self.assertEqual({f['format_id']: f['url'] for f in self.b.results.video(key)[0]['formats']}['low'], 'https://cdn.example.invalid/s/low.mp4')       # 换过了的那一档还是原来的地址，不能悄悄换成别的

    def test_kuaishou_names(self):
        """快手的同一档，电脑网页里叫 h264-720p，手机分享页里叫 avc-720p，这次打得开的是哪个网页说不准：重新解析以后照原来的叫，不能说没有这一档了"""
        def video(*names):
            return {'id': '3x', 'extractor_key': 'KuaishouShare', 'formats': [{'format_id': n, 'url': f'https://a.invalid/{n}'} for n in names]}
        pick = lambda name: core.QualityOption('', '', name, 'video', streams=[(name, 0)])         # noqa: E731
        for was, opt, now, want in (
                (['h264-720p', 'hevc-720p'], None, ['avc-720p', 'hevc-720p'], ['h264-720p', 'hevc-720p']),
                (['avc-720p'], None, ['h264-720p', 'h264-540p'], ['avc-720p', 'h264-540p']),
                (['h264-720p'], None, ['avc-540p'], ['avc-540p']),                      # 真的没有了
                (['avc-720p', 'h264-720p'], None, ['avc-720p'], ['avc-720p']),
                ([], 'avc-720p', ['h264-720p', 'hevc-720p'], ['avc-720p', 'hevc-720p'])):       # 重开以后的任务，只记着选的是哪一档
            with self.subTest(was, now=now):
                got = core.same_one(video(*now), 'kuaishou:3x', video(*was), opt and pick(opt))
                self.assertEqual([(f['format_id'], f['url']) for f in got['formats']], [(a, f'https://a.invalid/{b}') for a, b in zip(want, now)])

    def test_named_by_its_place_every_way(self):
        """上一条，网页改过以后的样子都走一遍（电脑、手机用的是同一个 same_one）：原来的网页上有甲、乙两个，现在多了、少了、换了先后，每个少了一档、换了一档、排得不一样；视频是哪一个，写在路径里、写在 ? 后面、
        两种混着。接上的，列着的每一档都还是原来那个视频的那一档；还在原来的位置、选的那一档没变，就接得上。只有签名不一样的，还有别的视频在就不接"""
        from itertools import permutations, product

        from app.history import video_key
        where = {'路径': lambda v, q: f'{v}/{q}.mp4?', '? 后面': lambda v, q: f'play.mp4?video_id={v}&q={q}&', '混着': lambda v, q: f'play.mp4?video_id={v}&' if q == 1080 else f'{v}/{q}.mp4?', '只有签名': lambda v, q: f'play.mp4?token={v}{q}&'}

        def entry(n, v, qs, how, numbered, sign):
            return dict(id=f'page-{n}', extractor='html5', extractor_key='HTML5MediaEmbed', webpage_url='https://example.invalid/page', what=v,
                        formats=[dict(format_id=str(i) if numbered else f'{q}p', url=f'https://cdn.example.invalid/{where[how](v, q)}sign={sign}', width=q * 16 // 9, height=q, what=(v, q)) for i, q in enumerate(qs)])
        seen = [0, 0]
        for how, numbered, at, chosen in product(where, (True, False), (1, 2), (0, 1, None)):
            old = entry(at, 'ab'[at - 1], (720, 1080), how, numbered, 1)
            had = {f['format_id']: f['what'] for f in old['formats']}
            fid = None if chosen is None else old['formats'][chosen]['format_id']
            opt = None if fid is None else core.QualityOption('', '', fid, 'video', streams=[(fid, 0)])
            for videos, qs in product((p for n in (1, 2, 3) for p in permutations('abc', n)), ((720, 1080), (1080, 720), (1080,), (720,), (540, 1080), (720, 1440), (540,), (540, 720, 1080))):
                new = [entry(n, v, qs, how, numbered, 2) for n, v in enumerate(videos, 1)]
                given = {'_type': 'playlist', 'id': 'page', 'entries': new}
                now = {f['format_id']: f['what'] for f in new[at - 1]['formats']} if len(new) >= at else {}
                same = {i for i in had if now.get(i) == had[i]}
                want = bool(same) and (fid not in now or fid in same) and (how != '只有签名' or len(videos) == 1)
                if how == '只有签名' and len(videos) == 1 and now and videos[0] != old['what']:
                    continue            # 原来那个不在了，剩下的又只有签名不一样：看不出来
                got = core.same_one(given, video_key(old), old, opt)
                seen[want] += 1
                with self.subTest(how=how, numbered=numbered, at=at, chosen=fid, videos=videos, qs=qs):
                    self.assertEqual(got is not given, want)
                    if want:
                        self.assertFalse([f for f in got['formats'] if had.get(f['format_id'], f['what']) != f['what']])
                        self.assertEqual({f['format_id'] for f in got['formats'] if 'sign=2' in f['url']}, set(now) - (had.keys() - same))
                        self.assertEqual({f['format_id'] for f in got['formats']}, set(now))            # 变了的留着原来的地址，不是没有了
        self.assertGreater(min(seen), 200)

    def test_found_in_a_page_expired(self):
        """在网页里找到的（sniff_ 开头），地址过期了：拿网页的地址去解析，给的是网页上别的视频，不能当成它。照实说要重新解析，和电脑一样。原来接到了别的视频上，还写着原来的 1080p"""
        info = dict(self.i, id='sniff_0123456789', extractor_key='Generic')
        key = self.b.results.remember((info, self.opts))
        self.addCleanup(self.b.release_result, key)
        core.extract.reset_mock()
        core.extract.return_value = dict(self.i, id='other', extractor_key='HTML5MediaEmbed', formats=[{**f, 'url': 'https://example.invalid/other.mp4'} for f in self.fs])
        self.assertIsNone(self.b._refresh_info(key, self.opts[0], self.cb))
        self.assertRaisesRegex(Exception, '重新解析', self.b._refresh_info, key, self.opts[0], self.cb, True)
        self.assertEqual((core.extract.call_count, self.b.results.video(key)[0]), (0, info))

    def test_cancel_reaches_the_parser(self):
        """重新解析的时候点了取消：后面的请求一个也不再发。原来手机上马上回话说取消了，后台那一次还接着问播放入口、下载服务器，十几次，碰到人机验证的话后面的还要跟着歇"""
        import bridge_download
        info = dict(self.i, vd_gallery=[{'url': 'https://example.invalid/1.jpg', 'ext': 'jpg'}])
        key = self.b.results.remember((info, self.opts))
        self.addCleanup(self.b.release_result, key)
        token = self.b.video_resume_token(key, self.choice)
        for name, run in (('下载', lambda: self.b._refresh_info(key, self.opts[0], self.cb)), ('图文', lambda: bridge_download._refresh_gallery(key, self.cb)), ('重开以后', lambda: self.restore(token))):
            core.extract.reset_mock()
            with self.subTest(name):
                self.cb.is_cancelled.return_value = False
                run()
                stop = core.extract.call_args.args[0].get('vd_reparse_stop')
                self.assertIs(stop and stop(), False)
                self.cb.is_cancelled.return_value = True            # 这时候才点的取消
                self.assertIs(stop(), True)

    def test_lives_not_seen_again(self):
        """图片的地址过期了，重新解析：张数一样，这次没能打开作品的网页，不知道哪几张带着实况视频。原来就知道的照旧要。电脑上是 GalleryCancelTest 里同名的那条"""
        import bridge_download
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))

        def post(where, live):
            return dict(self.i, formats=[dict(format_id='music', url=f'https://example.invalid/{where}.m4a', ext='m4a', vcodec='none', acodec='aac')], vd_gallery=[
                {'url': f'https://example.invalid/{where}{i}.jpg', 'ext': 'jpg', **({'live': {'url': f'https://example.invalid/{where}{i}.mp4'}} if live and i == 2 else {})} for i in (1, 2)])
        info, opts = self.real_options(post('old', True))
        core.extract.return_value = post('new', False)
        for how in ('下着图片', '先换了配乐'):
            key = self.b.results.remember((info, opts))
            self.addCleanup(self.b.release_result, key)
            with self.subTest(how):
                if how == '下着图片':
                    self.assertEqual(core.gallery_files(bridge_download._refresh_gallery(key, self.cb))[2][1], ['https://example.invalid/old2.mp4'])
                else:
                    self.assertTrue(self.b._refresh_info(key, next(o for o in opts if o.kind == 'audio'), self.cb))
                self.assertEqual([urls[0].rpartition('/')[2] for _, urls, *_ in core.gallery_files(self.b.results.video(key)[0])], ['new1.jpg', 'new2.jpg', 'old2.mp4'])

    def test_codec_switched(self):
        """下到一半改了「编码偏好」：重开以后照样接着下。照新的偏好，同一个清晰度列的是另一种编码，原来那一份网站明明还在给"""
        def one(fid, vcodec, rate, **more):
            return dict(format_id=fid, url=f'https://example.invalid/{fid}', width=1920, height=1080, fps=30, vcodec=vcodec, acodec='none', ext='mp4', tbr=rate, protocol='https', **more)
        sound = [dict(format_id=fid, url=f'https://example.invalid/{fid}', vcodec='none', acodec=codec, ext=ext, abr=rate, tbr=rate) for fid, codec, ext, rate in (('140', 'mp4a.40.2', 'm4a', 129), ('251', 'opus', 'webm', 140))]
        tube = [one('137', 'avc1.640028', 3500), one('399', 'av01.0.08M.08', 1500), {**one('248', 'vp09.00.40.08', 2500), 'ext': 'webm'}, *sound]
        bili = [one(f'3008{n}', codec, rate, quality=80, format='1080P 高清') for n, codec, rate in ((0, 'avc1.640032', 2000), (1, 'hev1.1.6.L150.90', 1100), (2, 'av01.0.09M.08', 1000))] + sound[:1]
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        self.enterContext(mock.patch.object(self.b, '_media_caps', mock.Mock(**{'container_for.side_effect': lambda fam, *_: 'webm' if fam == 'vp9' else 'mp4'})))
        for site, formats in (('Youtube', tube), ('BiliBili', bili)):
            core.extract.return_value = info = dict(self.i, extractor_key=site, duration=240, formats=formats)
            self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
            picked = set()
            for was, now in itertools.product(core.CODEC_PREFS, core.CODEC_PREFS):
                with mock.patch.object(self.b, '_codec_pref', was):
                    given, opts = self.real_options(copy.deepcopy(info))
                key = self.b.results.remember((given, opts))
                self.addCleanup(self.b.release_result, key)
                for opt in opts:
                    choice = self.b.results._choice(opt)
                    picked.add(opt.streams[0][0])
                    with self.subTest(site, was=was, now=now, opt=opt.label), mock.patch.object(self.b, '_codec_pref', now):
                        self.assertEqual(self.restore(self.b.video_resume_token(key, choice)).get('choice'), choice)
            self.assertLessEqual({f['format_id'] for f in formats}, picked)           # 每一种编码都有人选过，这一条才有用

    def test_nothing_to_list(self):
        """一个格式也没有的：一行也不列，手机上照实说处理不了，不当场出错"""
        self.assertEqual(self.real_options({'formats': []})[1], [])

    def test_hdr_switched_off(self):
        """下着 HDR 的，关掉了「显示 HDR / 杜比视界版本」：重开以后照样接着下，那个开关只管列不列。抖音的同一份这次换了叫法也一样"""
        def one(fid, dr='HDR10', note=None):
            return dict(format_id=fid, url=f'https://example.invalid/{fid}', width=1920, height=1080, vcodec='h265', acodec='aac', ext='mp4', filesize=300, dynamic_range=dr, format_note=note)
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        for site, now in (('Youtube', one('1080p-h265-hdr')), ('DouyinShare', one('1080p-h265-hdr')), ('DouyinShare', one('original', 'SDR', '原画'))):
            info, opts = self.real_options(dict(self.i, extractor_key=site, formats=[one('1080p-h265-hdr')]))
            self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
            key, choice = self.b.results.remember((info, opts)), self.b.results._choice(opts[0])
            self.addCleanup(self.b.release_result, key)
            token = self.b.video_resume_token(key, choice)
            core.extract.return_value = dict(info, formats=[now])
            with self.subTest(site, now=now['format_id']), mock.patch.object(self.b, '_show_hdr', False):
                self.assertEqual(self.restore(token).get('choice'), choice)

    def test_mp3_without_mp3_stream(self):
        for vcodec, acodec, ext in [('avc1', 'mp4a.40.2', 'mp4'), ('none', 'opus', 'webm'), ('none', 'aac', 'm4a')]:
            f = dict(format_id='src', url='https://example.invalid/movie', vcodec=vcodec, acodec=acodec, ext=ext, filesize=100)
            if vcodec != 'none':
                f.update(height=720, width=1280)
            info, opts = self.real_options(dict(self.i, extractor_key='Generic', formats=[f]))
            self.assertEqual([r['convertMp3'] for r in self.b._option_rows(info, opts)], [False] * (len(opts) - 1) + [True])
            self.assertEqual((opts[-1].convert, opts[-1].tag, opts[-1].kind), ('mp3', 'MP3', 'audio'))
            self.assertEqual(opts[-1].streams, [('src', 100)])
            self.assertIn('m4a' if vcodec != 'none' else '', [o.convert for o in opts[:-1] if o.kind == 'audio'])
            self.assertNotEqual(self.b.results._choice(opts[-1]), self.b.results._choice(opts[-2]))
        _, opts = self.real_options(dict(self.i, formats=[dict(f, vcodec='avc1', acodec='none', height=720, ext='mp4')]))
        self.assertFalse(any(o.kind == 'audio' for o in opts))

    def test_preview_is_not_a_full_song(self):
        import bridge_resume
        source = dict(format_id='audio', url='https://example.invalid/audio.m4a', vcodec='none', acodec='aac', ext='m4a')
        info, opts = self.real_options(dict(self.i, formats=[source]))
        sample = dict(info, formats=[dict(source, vd_preview='试听 30 秒')])
        for opt in opts:
            self.assertNotEqual(bridge_resume._signature(info, opt), bridge_resume._signature(sample, opt))

    def test_mp3_restore_keeps_conversion(self):
        """同一份源文件可提取 M4A 或转成 MP3，重启后仍选原来的存法。"""
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        source = dict(format_id='src', url='https://example.invalid/video.mp4', vcodec='avc1', acodec='mp4a.40.2',
                      ext='mp4', width=1280, height=720, filesize=100)
        info, opts = self.real_options(dict(self.i, extractor_key='Generic', formats=[source]))
        self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        core.extract.return_value = info
        tokens = set()
        for convert in ('m4a', 'mp3'):
            choice = self.b.results._choice(next(o for o in opts if o.convert == convert))
            token = self.b.video_resume_token(key, choice)
            self.assertEqual(self.restore(token).get('choice'), choice)
            tokens.add(token)
        self.assertEqual(len(tokens), 2)

    def test_only_the_sound(self):
        """提取声音的，挑的是列着的里面最小的那份视频：选的时候列没列 HDR，挑的不是同一份。开关后来改没改过，重开以后都照样接着下（不是抖音的也一样）"""
        plain, dolby = (dict(format_id=fid, url=f'https://example.invalid/{fid}', width=1920, height=1080, vcodec=vcodec, acodec='mp4a.40.2', ext='mp4', tbr=rate, dynamic_range=dr)
                        for fid, vcodec, rate, dr in (('plain', 'avc1.640028', 4000, 'SDR'), ('dolby', 'dvh1.05.06', 3000, 'DV')))
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        for was in (False, True):
            with mock.patch.object(self.b, '_show_hdr', was):
                info, opts = self.real_options(dict(self.i, extractor_key='Generic', duration=120, formats=[plain, dolby]))
            opt = next(o for o in opts if o.convert == 'm4a')
            self.assertEqual(opt.format, 'dolby' if was else 'plain')
            self.h.add_parse('video', self.video_key(info), 'Test', '', '', self.url)
            key, choice = self.b.results.remember((info, opts)), self.b.results._choice(opt)
            self.addCleanup(self.b.release_result, key)
            token = self.b.video_resume_token(key, choice)
            core.extract.return_value = dict(info, formats=[plain, dolby])
            for show in (False, True):
                with self.subTest(was=was, show=show), mock.patch.object(self.b, '_show_hdr', show):
                    self.assertEqual(self.restore(token).get('choice'), choice)

    def test_needs_a_person(self):
        """重新解析时网站要人机验证：照实说，任务上才有「去验证」。原来说成画质没有了、「请检查网络」"""
        from app import explain, human_check
        from app.history import video_key
        from yt_dlp.utils import DownloadError
        self.i['webpage_url'] = 'https://www.douyin.com/video/812'
        self.h.add_parse('video', video_key(self.i), 'Test', '', '', self.i['webpage_url'])
        token = self.b.video_resume_token(self.key, self.choice)
        core.extract.return_value = dict(self.i, vd_source_side=2160, vd_shut=True, formats=[dict(self.fs[1], width=1280, height=720)])
        with self.assertRaisesRegex(Exception, '抖音要求人机验证'):
            self.b._refresh_info(self.key, self.opts[0], self.cb, True)
        self.assertIsNone(self.b._refresh_info(self.key, self.opts[0], self.cb))
        said = [self.restore(token)['error']]
        core.extract.side_effect = DownloadError('ERROR: [douyin:share] 812: 抖音要求人机验证（这个网络解析得太频繁了）：过一个小时左右，或者换一个网络再试')
        said.append(self.restore(token)['error'])
        core.extract.side_effect = DownloadError('ERROR: [douyin:share] 812: timed out')
        self.assertEqual([human_check.asked(x, self.i['webpage_url']) for x in (*said, self.restore(token)['error'])], ['douyin.com'] * 2 + [''])
        core.extract.side_effect = DownloadError('ERROR: [douyin:share] 812: ' + explain.PAID)          # 限时免费过了：再检查网络、重试多少次也一样
        self.assertIn('抖音的付费内容', self.restore(token)['error'])

    def test_gallery_sizes_are_distinct_on_phone(self):
        items = [{'url': 'photo.jpg', 'live': {'url': 'video.mp4'}}, {'url': 'page.jpg'}]
        info, opts = self.real_options({'id': 'g', 'vd_gallery': items})
        rows = self.b._option_rows(info, opts)
        self.assertEqual(opts[0].format, 'gallery+live')
        self.assertEqual(len(rows), 13)
        self.assertEqual(len({row['choice'] for row in rows}), 13)
        # 卡片上的「全部下载」用历史标签跳过已经完成的格式。保存过图片不能拦住实况和动态照片。
        self.assertEqual(len({row['tag'] for row in rows}), 13)
        for suffix in ('', '+compressed'):
            got = [(row['save'], row['compressed']) for o, row in zip(opts, rows)
                   if o.format.endswith('+compressed') == bool(suffix)]
            modes = ['图片 + 视频', '动态照片', '图片', '图片 + 动态照片', '视频 + 动态照片', '图片 + 视频 + 动态照片']
            if not suffix:
                modes.append('视频')
            self.assertCountEqual(got, [(s, bool(suffix)) for s in modes])
            motion = next(o for o in opts if o.format == 'gallery+motion' + suffix)
            self.assertEqual('压缩图' in motion.tag, bool(suffix))
            self.assertIn('动态照片', motion.label)
        from bridge_history import pixiv_gallery_tag
        partial = pixiv_gallery_tag('压缩图 · 12 张', 12, [3, 3, 7])
        self.assertIn('压缩图', partial)
        self.assertIn('2/12', partial)

    def test_missing_motion_url_does_not_offer_live_or_motion_download(self):
        info, opts = self.real_options({'extractor_key': 'KuaishouShare', 'id': 'g', 'title': '只有图片', 'vd_gallery': [
            {'url': 'page.jpg', 'live': {'url': '', 'ext': 'mp4'}}]})
        self.assertEqual([o.format for o in opts], ['gallery', 'gallery+compressed'])
        self.assertNotIn('实况', core.gallery_summary(info))
        card = self.b._video_card(self.key, info, opts, self.url, None, '')
        self.assertIn('未提供实况视频', card['notice'])
        self.assertIn('静图也无法还原', card['notice'])
        self.assertNotIn('提取实况视频', card['notice'])
        self.assertNotIn('快手分享页', self.b._video_card(
            self.key, dict(info, extractor_key='Test'), opts, self.url, None, '')['notice'])

    def test_manual_ks_live_separate_result_and_permission(self):
        from app import ks_request
        url = 'https://v.kuaishou.com/abcd'
        endpoint = 'https://tool.example/lookup'
        info, options = self.real_options({'id': '3xwork', 'title': '配乐单图', 'extractor_key': 'KuaishouShare',
            'webpage_url': 'https://www.kuaishou.com/short-video/3xwork', 'vd_ks_photo_id': '1234',
            'vd_gallery': [{'url': 'https://p.a.yximgs.com/upic/one.jpg'}],
            'vd_photo_movie': True, 'vd_still_soundtrack': True,
            'formats': [{'format_id': 'music', 'url': 'https://cdn.example/music.m4a', 'vcodec': 'none', 'acodec': 'aac', 'ext': 'm4a'}]})
        key = self.b.results.remember((info, options))
        self.addCleanup(self.b.release_result, key)
        text = json.dumps({'data': {'extra': {'aweme_id': '1234'}, 'live_photo': [
            {'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/one.mp4'}]}})
        self.assertEqual(options[0].convert, 'photo_movie')
        with mock.patch.object(ks_request, 'query', return_value=text) as ask, \
                mock.patch.object(self.b, '_phone_options', self.real_options):
            plan = json.loads(self.b.complete_ks_live(key, url + '?origin=test', endpoint))
            self.assertEqual(plan, {'endpoint': endpoint, 'share_url': url})
            self.assertIn('error', json.loads(self.b.complete_ks_live(key, url, endpoint + '?x=1')))
            self.assertIn('error', json.loads(self.b.complete_ks_live(key, url, '[]')))
            for body, confirm in ((text, False), (endpoint, True)):
                ask.assert_not_called()
                card = json.loads(self.b.complete_ks_live(key, url, body, confirm))
                self.assertEqual(card.get('added'), 1)
                self.addCleanup(self.b.release_result, card['key'])
                self.assertNotEqual(card['key'], key)
                chosen = self.b.results.video(card['key'])[1][0]
                self.assertEqual(chosen.format, 'gallery+live')
                self.assertTrue(chosen.tag.endswith('实况视频（1 段）'), chosen.tag)
                self.assertTrue(card['images'][0][2])
                self.assertFalse(card['notice'])
                self.assertNotIn('tool.example', str(card))
            ask.assert_called_once_with(endpoint, url)
        self.assertNotIn('live', info['vd_gallery'][0])
        self.assertEqual(self.b.results.video(key)[1][0].convert, 'photo_movie')

    def test_ks_settings_only_save_on_request_and_can_be_cleared(self):
        from app import ks_service
        endpoint = 'https://tool.example/api'
        default = 'https://default.example/api'
        with mock.patch.object(ks_service, 'default_endpoint', return_value=default, create=True), \
                mock.patch.object(ks_service, 'load', return_value=(default, True)) as load, \
                mock.patch.object(ks_service, 'save', side_effect=lambda address, auto: (address, auto)) as save:
            self.assertEqual(json.loads(self.b.ks_settings()), {'endpoint': default, 'auto': True, 'defaultEndpoint': default})
            load.assert_called_once_with()
            save.assert_not_called()
            for address, auto in ((endpoint, False), (endpoint, True), ('', False)):
                self.assertEqual(json.loads(self.b.ks_settings(address, auto)),
                                 {'endpoint': address, 'auto': auto, 'defaultEndpoint': default})
            self.assertEqual(save.call_count, 3)
            save.side_effect = ValueError('请填写公开的 HTTPS 接口地址')
            self.assertIn('error', json.loads(self.b.ks_settings('http://tool.example', True)))

    def test_ks_automatic_requires_caller_permission_and_keeps_previous_result(self):
        from app import ks_service
        url, endpoint = 'https://v.kuaishou.com/abcd', 'https://tool.example/api'
        info, options = self.real_options({'id': '3xwork', 'title': '静图', 'extractor_key': 'KuaishouShare',
            'webpage_url': 'https://www.kuaishou.com/short-video/3xwork',
            'vd_gallery': [{'url': 'https://p.a.yximgs.com/upic/one.jpg'}]})
        key = self.b.results.remember((info, options))
        self.addCleanup(self.b.release_result, key)
        stop = types.SimpleNamespace(stopped=lambda: False)
        updated = dict(info, vd_ks_supplemented=True,
                       vd_gallery=[dict(info['vd_gallery'][0], live={'url': 'https://v1-plat-fdl.wsukwai.com/ksc2/one.mp4'})])
        with mock.patch.object(ks_service, 'automatic') as ask, mock.patch.object(self.b, '_phone_options', self.real_options):
            self.assertFalse(json.loads(self.b.auto_ks_live(key, url, '', stop)).get('key'))
            self.assertFalse(json.loads(self.b.auto_ks_live(key, url, endpoint, types.SimpleNamespace(stopped=lambda: True))).get('key'))
            self.assertFalse(json.loads(self.b.auto_ks_live('removed', url, endpoint, stop)).get('key'))
            ask.assert_not_called()
            ask.return_value = (info, 0, '网络异常，请重试')
            self.assertEqual(json.loads(self.b.auto_ks_live(key, url, endpoint, stop)), {'note': '网络异常，请重试'})
            ask.return_value = (info, 0, '')
            self.assertFalse(json.loads(self.b.auto_ks_live(key, url, endpoint, stop)).get('note'))
            ask.return_value = (updated, 1, '')
            card = json.loads(self.b.auto_ks_live(key, url, endpoint, stop))
            self.addCleanup(self.b.release_result, card['key'])
            self.assertNotEqual(key, card['key'])
            self.assertTrue(card['images'][0][2])
            self.assertNotIn('tool.example', str(card))
            self.assertNotIn('live', info['vd_gallery'][0])
            self.assertEqual(ask.call_count, 3)
            self.assertFalse(json.loads(self.b.auto_ks_live(card['key'], url, endpoint, stop)).get('key'))
            self.assertEqual(ask.call_count, 3)

    def test_ks_saved_cards_and_cache_reads_never_send_by_themselves(self):
        from app import ks_service, ks_request
        short, address = 'https://v.kuaishou.com/abcd', 'https://api.example/lookup'
        url = short + '?shareToken=secret'
        info = {'id': '3xwork', 'title': '配乐照片', 'extractor_key': 'KuaishouShare',
                'webpage_url': 'https://www.kuaishou.com/short-video/3xwork',
                'vd_gallery': [{'url': 'https://p.a.yximgs.com/upic/one.jpg'}]}
        payload = json.dumps({'photoId': '3xwork', 'live_photo': [
            {'video': 'https://v1-plat-fdl.wsukwai.com/ksc2/new.mp4'}]})
        kept = types.SimpleNamespace(videos=[(info, '')], at=42, col=None)
        stop = types.SimpleNamespace(stopped=lambda: False)
        with mock.patch.object(self.b, '_phone_options', self.real_options), \
                mock.patch.object(self.b, '_parsed', types.SimpleNamespace(get=lambda *_: kept)), \
                mock.patch.object(ks_service, 'load', return_value=(address, True)) as permission, \
                mock.patch.object(ks_request, 'query', return_value=payload) as query:
            restored = self.b._part_results._card({'url': url}, {'info': info})
            self.addCleanup(self.b.release_result, restored['key'])
            cached = json.loads(self.b.recall(url))
            self.addCleanup(self.b.release_result, cached['key'])
            self.assertEqual(cached['cached'], 42)
            self.assertFalse(cached['images'][0][2])
            self.assertFalse(restored['images'][0][2])
            query.assert_not_called()   # 重新摆卡片、打开历史和收藏同样走这些入口
            permission.return_value = (address, False)
            self.assertFalse(json.loads(self.b.auto_ks_live(cached['key'], url, address, stop)).get('key'))
            query.assert_not_called()
            permission.return_value = (address, True)
            result = json.loads(self.b.auto_ks_live(cached['key'], url, address, stop))
            self.addCleanup(self.b.release_result, result['key'])
            self.assertEqual(query.call_args.args, (address, short))
            self.assertEqual(query.call_count, 1)
            self.assertTrue(result['images'][0][2])
            self.assertNotIn('live', info['vd_gallery'][0])
            self.assertNotIn('secret', str(result))

    def test_kuaishou_mixed_gallery_keeps_live_files_and_history_separate(self):
        info, opts = self.real_options({'extractor_key': 'KuaishouShare', 'id': 'g', 'title': '快手图集',
                                        'vd_gallery': [{'url': 'one.jpg'},
                                                       {'url': 'two.jpg', 'compressed': {'url': 'two.webp', 'ext': 'webp'},
                                                        'live': {'url': 'two.mp4', 'alt_urls': ['backup.mp4'],
                                                                 'http_headers': {'Referer': 'movie'}}},
                                                       {'url': 'three.jpg'}]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        card = self.b._video_card(key, info, opts, self.url, None, '')
        self.assertEqual([r[2] for r in card['images']], [False, True, False])
        self.assertIn('1 段实况', card['gallery'])
        self.assertIn('3 张图片中只有 1 张', card['notice'])
        self.assertEqual(opts[0].format, 'gallery+live')
        seen = []

        def fetch(_ydl, urls, headers, path, _bytes, _stop):
            seen.append((urls, headers))
            Path(path).write_bytes(urls[0].encode())
            return os.stat(path).st_size, path

        def save(mode, pick, expected):
            opt = next(o for o in opts if o.format == mode)
            seen.clear()
            folder = tempfile.mkdtemp(dir=self.d)
            with mock.patch.object(core, 'fetch_file', fetch):
                got = json.loads(self.b.download(key, self.b.results._choice(opt), folder, self.cb, pick=pick))
            self.assertEqual([Path(f).name for f in got['files']], expected)
            outputs = [{'number': n, 'role': 'live' if f.endswith('.mp4') else 'image', 'uri': f'file:///{f}'}
                       for n, f in zip(got['numbers'], got['files'])]
            rid = self.b.history_add(key, got['choice'], outputs[0]['uri'], 20, '', json.dumps(outputs))
            self.assertEqual(self.h.record(rid)['quality'], got['tag'])
            return got

        still = save('gallery', '', [f'快手图集_0{i}.jpg' for i in (1, 2, 3)])
        self.assertEqual(len(seen), 3)
        self.assertNotEqual(still['tag'], opts[0].tag)
        page = save('gallery+live', '1', ['快手图集_01.jpg'])
        self.assertEqual(page['tag'], '图文 · 选图 1/3 张')
        page = save('gallery+live', '2', ['快手图集_02.jpg', '快手图集_02.mp4'])
        self.assertEqual(page['numbers'], [2, 2])
        self.assertIn((['two.mp4', 'backup.mp4'], {'Referer': 'movie'}), seen)
        self.assertIn('1/3', page['tag'])
        self.assertNotEqual(page['tag'], opts[0].tag)
        small = save('gallery+live+compressed', '2', ['快手图集_02.webp', '快手图集_02.mp4'])
        self.assertIn('压缩图', small['tag'])
        self.assertEqual(Path(small['files'][1]).read_bytes(), b'two.mp4')
        all_files = save('gallery+live', '', ['快手图集_01.jpg', '快手图集_02.jpg', '快手图集_02.mp4', '快手图集_03.jpg'])
        self.assertEqual(all_files['tag'], opts[0].tag)
        self.assertIn('实况', all_files['tag'])

    def test_android_gallery_video_only(self):
        info, opts = self.real_options({'id': 'g', 'title': '片段', 'vd_gallery': [
            {'url': '1.jpg'}, {'url': '2.jpg', 'live': {'url': '2.mp4'}},
            {'url': '3.jpg', 'live': {'url': '3.mp4'}}],
            'formats': [dict(format_id='music', url='music.m4a', ext='m4a', vcodec='none', acodec='aac')]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        opt = next(o for o in opts if o.format == 'gallery+video')
        seen = []

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            seen.append(urls[0])
            Path(path).write_bytes(b'video')
            return 5, path

        def save(pick):
            return json.loads(self.b.download(key, self.b.results._choice(opt), tempfile.mkdtemp(dir=self.d), self.cb, pick=pick))

        with mock.patch.object(core, 'fetch_file', fetch):
            self.assertIn('实况视频', save('1')['error'])
            self.assertEqual(seen, [])
            some = save('1,3')
            self.assertEqual(seen, ['3.mp4'])
            self.assertEqual(some['numbers'], [3])
            self.assertNotEqual(some['tag'], opt.tag)
            seen.clear()
            full = save('')
        self.assertCountEqual(seen, ['2.mp4', '3.mp4'])
        self.assertEqual(full['numbers'], [2, 3])
        self.assertEqual(full['tag'], opt.tag)
        self.assertEqual([Path(f).name for f in full['files']], ['片段_02.mp4', '片段_03.mp4'])

    def test_android_gallery_combinations(self):
        from app import motion_photo
        info, opts = self.real_options({'id': 'g', 'title': '实况', 'vd_ks_supplemented': True, 'vd_gallery': [
            {'url': 'one.jpg'}, {'url': 'two.jpg', 'live': {'url': 'two.mp4'}}]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            data = b'\xff\xd8\xffphoto' if path.endswith('.jpg') else b'video'
            Path(path).write_bytes(data)
            return len(data), path

        def join(jpg, video, dest, style, stopped=None):
            Path(dest).write_bytes(Path(jpg).read_bytes() + Path(video).read_bytes())

        def save(opt, expected):
            result = json.loads(self.b.download(key, self.b.results._choice(opt), tempfile.mkdtemp(dir=self.d), self.cb))
            self.assertEqual([Path(f).name for f in result['files']], ['实况_01.jpg'] + ['实况_02.' + ext for ext in expected])
            self.assertEqual(result['numbers'], [1] + [2] * len(expected))
            self.assertTrue(all(Path(f).is_file() for f in result['files']))
            outputs = [{'number': n, 'role': 'live' if ext == 'mp4' else 'image', 'format': ext, 'uri': 'file:///' + f}
                       for n, f, ext in zip(result['numbers'], result['files'], ['jpg'] + expected)]
            rid = self.b.history_add(key, result['choice'], outputs[0]['uri'], 20, '', json.dumps(outputs))
            self.assertEqual(self.h.record(rid)['quality'], result['tag'])
            return result

        for mode, parts in (('motion', []), ('image+motion', ['jpg']), ('video+motion', ['mp4']), ('live+motion', ['jpg', 'mp4'])):
            with self.subTest(mode=mode), mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(motion_photo, 'join', join):
                opt = next(o for o in opts if o.format == 'gallery+' + mode)
                got = save(opt, parts + ['MP.jpg'])
                self.assertEqual(got['tag'], opt.tag)
                self.assertIn('1 段', got['tag'])
                self.assertNotIn('分开保存', got['note'])
                with mock.patch.object(motion_photo, 'join', side_effect=ValueError('不兼容')):
                    split = save(opt, ['jpg', 'mp4'])
                    self.assertIn('分开保存', split['note'])
                    self.assertIn('实况视频', split['tag'])
                    self.assertNotIn('动态照片', split['tag'])

    @needs('PySide6')
    def test_motion_real_join_and_animated_image_fallback_keep_video_bytes(self):
        from PySide6.QtGui import QImage
        photo = Path(self.d) / 'test.jpg'
        image = QImage(64, 48, QImage.Format_RGB32)
        image.fill(0xff3366cc)
        self.assertTrue(image.save(str(photo), 'JPG'))
        movie = b'\0\0\0\x18ftypmp42\0\0\0\0mp42isom' + bytes(range(256))
        gif = b'GIF89a' + bytes(range(16))
        info, opts = self.real_options({'id': 'g', 'title': '动图', 'vd_gallery': [
            {'url': 'one.jpg', 'live': {'url': 'one.mp4'}},
            {'url': 'two.gif', 'ext': 'gif', 'live': {'url': 'two.mp4'}}]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            data = photo.read_bytes() if path.endswith('.jpg') else gif if path.endswith('.gif') else movie
            Path(path).write_bytes(data)
            return len(data), path

        def save(mode, page):
            opt = next(o for o in opts if o.format == mode)
            return json.loads(self.b.download(key, self.b.results._choice(opt), self.d, self.cb, pick=page))

        with mock.patch.object(core, 'fetch_file', fetch):
            joined = save('gallery+motion', '1')
            split = save('gallery+motion+compressed', '2')
        self.assertEqual(joined['numbers'], [1])
        generated = Path(joined['files'][0])
        self.assertEqual(generated.name, '动图_01.MP.jpg')
        self.assertTrue(generated.read_bytes().endswith(movie))
        self.assertEqual(QImage(str(generated)).size(), image.size())
        self.assertIn('动态照片', joined['tag'])
        self.assertFalse(joined['note'])
        self.assertEqual(split['numbers'], [2, 2])
        self.assertEqual([Path(p).read_bytes() for p in split['files']], [gif, movie])
        self.assertIn('实况视频', split['tag'])
        self.assertNotIn('动态照片', split['tag'])
        self.assertIn('分开保存', split['note'])
        self.assertIn('保留原图', split['note'])

    def test_motion_join_limits_memory_keeps_both_files_and_explains_partial_fallback(self):
        from app import motion_photo
        info, opts = self.real_options({'id': 'g', 'title': '实况', 'vd_gallery': [
            {'url': f'{i}.jpg', 'live': {'url': f'{i}.mp4'}} for i in range(1, 4)]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)
        opt = next(o for o in opts if o.format == 'gallery+motion')
        joined = []

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            with open(path, 'wb') as f:
                f.write(b'\xff\xd8\xffphoto' if path.endswith('.jpg') else b'video')
                if urls[0] == '2.jpg':
                    f.truncate(33 << 20)
            return os.stat(path).st_size, path

        def join(jpg, video, dest, style, stopped=None):
            joined.append(Path(video).name)
            if video.endswith('_03.mp4'):
                raise MemoryError()
            Path(dest).write_bytes(Path(jpg).read_bytes() + Path(video).read_bytes())

        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(motion_photo, 'join', join):
            got = json.loads(self.b.download(key, self.b.results._choice(opt), self.d, self.cb))
        self.assertEqual(joined, ['实况_01.mp4', '实况_03.mp4'])
        self.assertEqual(got['numbers'], [1, 2, 2, 3, 3])
        self.assertEqual([Path(p).name for p in got['files']],
                         ['实况_01.MP.jpg', '实况_02.jpg', '实况_02.mp4', '实况_03.jpg', '实况_03.mp4'])
        self.assertIn('2 组实况', got['note'])
        self.assertIn('分开保存', got['note'])
        self.assertEqual(Path(got['files'][1]).stat().st_size, 33 << 20)
        self.assertEqual(Path(got['files'][4]).read_bytes(), b'video')
        self.assertFalse(list(Path(self.d).glob('*.part')))

    def test_compressed_gallery_refreshes_each_source_and_preserves_live_and_page_numbers(self):
        import bridge_download
        seen = []
        def fetch(_ydl, urls, headers, path, _bytes, _stop):
            seen.append((urls[0], headers))
            if urls[0] in ('small-old', 'expired', 'bad'):
                raise OSError('HTTP Error 403: Forbidden')
            Path(path).write_bytes(urls[0].encode() * 80)
            return os.stat(path).st_size, path

        def encode(src, dest, jpeg, compact):
            self.assertFalse(jpeg)
            self.assertTrue(compact)
            Path(dest).write_bytes(b'RIFF....WEBP' + Path(src).read_bytes()[:5])
            return True

        def post(refreshed):
            return {'title': '图文', 'webpage_url': 'https://example.invalid/g', 'vd_gallery': [
                {'url': 'skipped'},
                {'url': 'photo2', 'compressed': {'url': 'small-new' if refreshed else 'small-old',
                                                'ext': 'png', 'http_headers': {'X-Variant': 'small'}}},
                {'url': 'photo3', 'live': {'url': 'movie'}},
                {'url': 'photo4', 'compressed': {'url': 'bad' if refreshed else 'expired'}},
            ]}

        info = post(False)
        opt = core.QualityOption('压缩图', '图文 · 压缩图', 'gallery+live+compressed', 'gallery')
        renew = mock.Mock(return_value=post(True))
        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(bridge_download, '_encode_image', encode):
            paths, numbers = self.b._download_gallery(info, opt, self.d, self.cb, (2, 3, 4), renew=renew)
        renew.assert_called_once()
        self.assertEqual(numbers, [2, 3, 3, 4])
        self.assertEqual([os.path.basename(f) for f in paths], ['图文_02.png', '图文_03.webp', '图文_03.mp4', '图文_04.webp'])
        self.assertIn(('small-new', {'X-Variant': 'small'}), seen)
        self.assertEqual([s for s, _ in seen].count('movie'), 1)
        self.assertFalse({'skipped', 'photo2'} & {s for s, _ in seen})
        self.assertTrue(Path(paths[0]).read_bytes().startswith(b'small-new'))

    def test_local_gallery_compression_never_replaces_original_on_failure_or_growth(self):
        import bridge_download
        source = Path(self.d) / '图文_01.webp'
        original = b'RIFF....WEBP' + b'x' * 100
        source.write_bytes(original)
        for body, ok in ((b'RIFF....WEBP', False), (b'', True), (b'no image', True),
                         (original, True), (original * 2, True), (b'RIFF....WEBPsmall', True)):
            def encode(src, dest, jpeg, compact):
                Path(dest).write_bytes(body)
                return ok
            with mock.patch.object(bridge_download, '_encode_image', encode):
                path = bridge_download._compact_image(str(source))
            saved = body == b'RIFF....WEBPsmall'
            self.assertEqual(path != str(source), saved)
            self.assertEqual(Path(path).read_bytes(), body if saved else original)
            self.assertEqual(source.read_bytes(), original)
            if not saved:
                self.assertEqual(list(Path(self.d).iterdir()), [source])
        self.assertEqual([p.name for p in Path(self.d).rglob('*') if p.is_file()], [source.name] * 2)

    def test_gallery_paused_and_retried_by_choice_never_switches_between_sizes(self):
        import bridge_download
        info, opts = self.real_options({'id': 'g', 'title': '图文', 'vd_gallery': [
            {'url': 'photo1', 'compressed': {'url': 'small1'}},
            {'url': 'photo2', 'thumb': 'tiny2'}, {'url': 'photo3', 'thumb': 'tiny3'}]})
        key = self.b.results.remember((info, list(reversed(opts))))
        self.addCleanup(self.b.release_result, key)
        original, small = [self.b.results._choice(o) for o in opts]
        seen, encodes = [], []

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            seen.append(urls[0])
            Path(path).write_bytes(urls[0].encode() * 100)
            return os.stat(path).st_size, path

        def encode(src, dest, jpeg, compact):
            encodes.append(Path(src).name)
            if len(encodes) == 1:
                self.cb.is_cancelled.return_value = True
            Path(dest).write_bytes(b'RIFF....WEBPcompact')
            return True

        def save(choice, folder):
            return json.loads(self.b.download(key, choice, os.path.join(self.d, folder), self.cb, pick='1,2,3'))

        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(bridge_download, '_encode_image', encode):
            self.assertTrue(save(small, 'small')['cancelled'])
            self.assertEqual(encodes, ['图文_02.jpg'])
            self.cb.is_cancelled.return_value = False
            seen.clear()
            regular = save(original, 'normal')
            self.assertEqual(sorted(seen), ['photo1', 'photo2', 'photo3'])
            self.assertEqual(regular['choice'], original)
            self.assertEqual([Path(f).suffix for f in regular['files']], ['.jpg'] * 3)
            self.assertEqual(len(encodes), 1)
            seen.clear()
            resumed = save(small, 'small')
            self.assertEqual(sorted(seen), ['photo2', 'photo3', 'small1'])
            self.assertEqual(resumed['choice'], small)
            self.assertEqual([Path(f).suffix for f in resumed['files']], ['.jpg', '.webp', '.webp'])
            self.assertEqual(Path(regular['files'][0]).read_bytes(), b'photo1' * 100)
            self.assertFalse(resumed.get('note'))
            self.assertFalse(list((Path(self.d) / 'small').glob('*_02.jpg')))

    def test_kept_originals_are_distinguished_from_server_supplied_small_photos(self):
        import bridge_download
        info, opts = self.real_options({'id': 'g', 'title': '图文', 'vd_gallery': [
            {'url': 'one.gif', 'ext': 'gif'}, {'url': 'two.jpg', 'compressed': {'url': 'small.jpg'}}]})
        key = self.b.results.remember((info, opts))
        self.addCleanup(self.b.release_result, key)

        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            Path(path).write_bytes(urls[0].encode())
            return os.stat(path).st_size, path

        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(bridge_download, '_encode_image', return_value=False):
            result = json.loads(self.b.download(key, self.b.results._choice(opts[1]), self.d, self.cb))
        self.assertEqual([Path(f).read_bytes() for f in result['files']], [b'one.gif', b'small.jpg'])
        self.assertIn('1 张图片保留原图', result['note'])

    def test_compressed_motion_keeps_moving_photos_and_static_fallback(self):
        import bridge_download
        from app import motion_photo
        def fetch(_ydl, urls, _headers, path, _bytes, _stop):
            Path(path).write_bytes(urls[0].encode() * 100)
            return os.stat(path).st_size, path

        def encode(src, dest, jpeg, compact):
            self.assertTrue(compact)
            Path(dest).write_bytes(b'\xff\xd8\xffcompact' if jpeg else b'RIFF....WEBPcompact')
            return True

        def join(jpg, video, dest, style, stopped=None):
            Path(dest).write_bytes(Path(jpg).read_bytes() + Path(video).read_bytes())

        opt = core.QualityOption('动态照片', '图文 · 压缩图', 'gallery+motion+compressed', 'gallery')
        info = {'title': '图文', 'vd_gallery': [{'url': 'photo', 'live': {'url': 'video'}}, {'url': 'page'}]}
        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(bridge_download, '_encode_image', encode), \
                mock.patch.object(motion_photo, 'join', join):
            paths, numbers = self.b._download_gallery(info, opt, self.d, self.cb)
        self.assertEqual(numbers, [1, 2])
        self.assertEqual([Path(p).name for p in paths], ['图文_01.MP.jpg', '图文_02.webp'])
        self.assertEqual(Path(paths[0]).read_bytes(), b'\xff\xd8\xffcompact' + b'video' * 100)

        # 图片和动态照片同时勾选：各自按格式压缩，不能提前删除源文件，视频也不应被处理两次。
        opt = core.QualityOption('全选', '图文 · 压缩图 · 图片 + 视频 + 动态照片', 'gallery+live+motion+compressed', 'gallery')
        with mock.patch.object(core, 'fetch_file', fetch), mock.patch.object(bridge_download, '_encode_image', encode), \
                mock.patch.object(motion_photo, 'join', join):
            paths, numbers = self.b._download_gallery(info, opt, tempfile.mkdtemp(dir=self.d), self.cb, pick=(1,))
        self.assertEqual(numbers, [1, 1, 1])
        self.assertEqual([Path(p).name for p in paths], ['图文_01.webp', '图文_01.mp4', '图文_01.MP.jpg'])
        self.assertEqual([Path(p).read_bytes() for p in paths],
                         [b'RIFF....WEBPcompact', b'video' * 100, b'\xff\xd8\xffcompact' + b'video' * 100])

    def test_pictures_expired(self):
        """图片地址过期了：和视频一样重新解析一次，用新地址接着下没下好的。原来只说失败，点「重试」还是拿旧地址去下"""
        def pics(where, n=5):
            return [{'url': f'https://example.invalid/{where}/{i}.jpg', 'ext': 'jpg'} for i in range(1, n + 1)]

        def fetch(_ydl, urls, _headers, path, _on_bytes, _stopped):
            where, i = urls[0].split('/')[-2:]
            asked.append(f'{where}{i[0]}')
            if where == 'old' and i > '2.jpg':
                raise OSError('HTTP Error 403: Forbidden')
            with open(path, 'w', encoding='utf-8') as f:
                f.write(where)
            return 3, path
        self.enterContext(mock.patch.object(core, 'fetch_file', fetch))
        self.enterContext(mock.patch.object(self.b, '_phone_options', self.real_options))
        info = {'id': 'g', 'title': '旅行', 'webpage_url': 'https://www.douyin.com/note/812', 'vd_gallery': pics('old')}
        for new, want in ((pics('new'), ''), (pics('new', 4), '图片的张数和原来不一样'), (None, '抖音要求人机验证')):
            key = self.b.results.remember((dict(info), core.gallery_options(info)))
            self.addCleanup(self.b.release_result, key)
            core.extract.reset_mock()
            core.extract.return_value = dict(info, vd_gallery=new)
            core.extract.side_effect = None if new else OSError('抖音要求人机验证（这个网络解析得太频繁了）')
            folder, asked = tempfile.mkdtemp(dir=self.d), []
            with self.subTest(want=want):
                got = json.loads(self.b.download(key, 0, folder, self.cb))
                self.assertEqual(core.extract.call_count, 1)
                self.assertIn(want, got.get('error', ''))
                self.assertEqual(sorted(asked), sorted([f'old{i}' for i in range(1, 6)] + [f'new{i}' for i in (3, 4, 5) if not want]))
                if not want:
                    self.assertEqual([Path(p).read_text(encoding='utf-8') for p in got['files']], ['old'] * 2 + ['new'] * 3)
                    self.assertIn('/new/', self.b.results.video(key)[0]['vd_gallery'][0]['url'])           # 卡片上的也换了，再下一次不用又解析

    def test_choice_and_identity(self):
        token = self.b.video_resume_token(self.key, self.choice)
        self.assertTrue(token)
        self.assertNotRegex(token, r'secret|127\.0|https?://|watch|\.invalid')
        self.assertEqual(self.restore(token)['choice'], self.choice)
        core.extract.return_value = dict(self.i, id='other')
        self.assertIn('error', self.restore(token))
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], height=1080)])
        self.assertIn('error', self.restore(token))
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], filesize=40)])
        self.assertIn('error', self.restore(token))
        self.assertIn('error', self.restore('broken'))
        core.extract.reset_mock()
        self.cb.is_cancelled.return_value = True
        self.assertTrue(self.restore(token)['cancelled'])
        self.cb.is_cancelled.return_value = False
        self.b.parse_delete(self.rid)
        self.assertIn('error', self.restore(token))
        core.extract.assert_not_called()

    def test_no_silent_fallback(self):
        with mock.patch.object(self.b, '_download_option', side_effect=ValueError('bad data')) as fetch:
            r = json.loads(self.b.download(self.key, self.choice, self.d, self.cb))
        self.assertIn('error', r)
        self.assertEqual({c.args[1].res for c in fetch.call_args_list}, {2160})

    def test_refresh_cannot_swap_quality(self):
        core.extract.return_value = dict(self.i, formats=[dict(self.fs[0], height=1080)])
        self.assertIsNone(self.b._refresh_info(self.key, self.opts[0], self.cb))
        self.assertEqual(self.b.results.video(self.key)[0]['formats'][0]['height'], 2160)

    def test_phone_starts_from_ranked_node(self):
        """测速排在最后的地址只作备用。快节点中途失效时仍允许换过去。"""
        from pathlib import Path
        import bridge_download
        from .support import _urlopen
        first, spare = 'http://fast.invalid/a', 'http://backup.invalid/a'
        f = dict(self.fs[0], url=spare, url_candidates=[spare, first])
        info = dict(self.i, extractor_key='BiliBili')
        known = {'fast.invalid': 1000000, 'backup.invalid': -1}
        for fail in (False, True):
            requests = []

            def open_url(url, headers):
                probe = headers.get('Range') == 'bytes=0-0'
                if not probe:
                    requests.append(url)
                    if (url == first) == fail:
                        raise OSError('当前节点不可用')
                resp = _urlopen(self.fs[0]['url'], headers)
                resp.url = url
                return resp

            with mock.patch.object(core, 'ydl_opener', return_value=open_url), mock.patch.object(self.b, '_connections', 4):
                path, _ = bridge_download._fast_download(info, f, str(fail), self.d, self.cb, lambda *_: None, known, lambda *_: None)
            self.assertEqual(Path(path).read_bytes(), self.net.data['hi'])
            self.assertIn(first, requests)
            self.assertEqual(spare in requests, fail)

    def test_wrong_video_size(self):
        self.fs[0]['filesize'] += 1
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertIn('error', result)
        self.assertFalse(os.listdir(self.d))
        core.extract.assert_called_once()

    def test_swapped_during_download(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4.part'
        def swap(done, *_):
            if done == self.net.SIZE and path.exists() and not (root / 'old').exists():
                path.rename(root / 'old')
                path.write_bytes(b'keep')
        self.cb.on_progress.side_effect = swap
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'keep')

    def test_unknown_finished_stream(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4'
        path.write_bytes(b'keep')
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'keep')


    def test_swapped_part_before_continue(self):
        from pathlib import Path
        from app import fastdl
        from bridge_resume import resource
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        path = root / 'video.hi.mp4.part'
        state = str(path) + '.vdstate'
        path.write_bytes(self.net.data['hi'])
        transfer = fastdl.FastDownloader([], {}, str(path), None, bind_part=True, resource=resource(self.i, 'hi'))
        transfer.etag = '"original"'
        with open(state, 'w') as f:
            json.dump(transfer.progress_data(self.net.SIZE, [[0, self.net.SIZE, 4096]]), f)
        path.rename(root / 'old')
        path.write_bytes(b'x' * self.net.SIZE)
        with mock.patch.object(fastdl, '_strong_tag', return_value=transfer.etag):
            result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(result.get('restart'))
        self.assertEqual(path.read_bytes(), b'x' * self.net.SIZE)

    def test_restart_between_direct_streams(self):
        from pathlib import Path
        self.net.data['a'] = self.net.data['lo']
        self.opts[0].streams.append(('a', self.net.SIZE))
        self.choice = self.b.results._choice(self.opts[0])
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        token = self.b.video_resume_token(self.key, self.choice)
        stop = threading.Event()
        self.cb.on_progress.side_effect = lambda done, *_: stop.set() if done > self.net.SIZE else None
        self.cb.is_cancelled.side_effect = stop.is_set
        with mock.patch.object(self.b, '_connections', 1):
            r = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertTrue(r['cancelled'])
        stop.clear()
        self.cb.on_progress.side_effect = None
        self.b._halfway.pop(self.d, None)
        video = root / 'video.hi.mp4.part'
        self.assertEqual(video.read_bytes(), self.net.data['hi'])
        self.assertTrue((root / 'video.a.mp4.part').is_file())
        r = self.restore(token)
        self.assertFalse(r['restart'])
        self.net.asked.clear()
        out = json.loads(self.b.download(r['key'], r['choice'], self.d, self.cb, False))
        self.assertNotIn('error', out)
        self.assertEqual([Path(path).read_bytes() for path in out['files']], [self.net.data[q] for q in ('hi', 'a')])
        self.assertFalse(any(q == 'hi' for q, *_ in self.net.asked))
        video.write_bytes(b'other')
        self.assertTrue(self.restore(token)['restart'])
        self.assertEqual(video.read_bytes(), b'other')


    def test_frames_not_written_this_time(self):
        """先前写着 60 帧，软件关掉再打开，网站这次没写是几帧：同一份文件，下完了还没存的、下到一半的都照样接着用"""
        from pathlib import Path
        self.net.data['a'] = self.net.data['lo']
        self.opts[0].streams.append(('a', self.net.SIZE))
        self.choice = self.b.results._choice(self.opts[0])
        self.fs[0]['fps'] = 60
        self.fs.append(dict(self.fs[1], format_id='a', url=self.fs[1]['url'].replace('lo', 'a'), fps=60))
        self.i['formats'] = self.fs
        self.key = self.b.results.remember((self.i, self.opts))
        self.addCleanup(self.b.release_result, self.key)
        (Path(self.d) / '.job-owner').write_bytes(b'our job')
        token, stop = self.b.video_resume_token(self.key, self.choice), threading.Event()
        self.cb.on_progress.side_effect = lambda done, *_: stop.set() if done > self.net.SIZE else None
        self.cb.is_cancelled.side_effect = stop.is_set
        with mock.patch.object(self.b, '_connections', 1):
            self.assertTrue(json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))['cancelled'])
        stop.clear()
        self.assertEqual({p.name for p in Path(self.d).iterdir()},
                         {'.job-owner', 'video.hi.mp4.part', 'video.hi.mp4.part.vdready', 'video.a.mp4.part', 'video.a.mp4.part.vdstate'})
        core.extract.return_value = dict(self.i, formats=[{k: v for k, v in f.items() if k != 'fps'} for f in self.fs])
        self.assertIs(self.restore(token)['restart'], False)

    def test_still_the_same_one_later(self):
        """重开以后接上的，哪个网站的都一样：地址又过期、又换了一次，下不成也只认原来那一种，不能悄悄换成低一档的"""
        self.i['extractor_key'] = 'Youtube'
        self.rid = self.h.add_parse('video', self.video_key(self.i), 'Test', '', '', self.url)
        r = self.restore(self.b.video_resume_token(self.key, self.choice))
        self.assertTrue(self.b._refresh_info(r['key'], self.opts[0], self.cb))
        with mock.patch.object(self.b, '_download_option', side_effect=ValueError('bad data')) as fetch:
            self.assertIn('error', json.loads(self.b.download(r['key'], r['choice'], self.d, self.cb)))
        self.assertEqual({c.args[1].res for c in fetch.call_args_list}, {2160})

    def test_phone_without_hard_links(self):
        from pathlib import Path
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        other = root.parent / (root.name + '.other')
        other.write_bytes(b'other task')
        self.addCleanup(other.unlink)
        token = self.b.video_resume_token(self.key, self.choice)
        with mock.patch.object(os, 'link', side_effect=PermissionError('blocked by device')):
            out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertNotIn('error', out)
        self.assertEqual(out['ext'], 'mp4')
        saved = Path(out['files'][0])
        self.assertEqual(saved.read_bytes(), self.net.data['hi'])
        self.assertFalse(self.restore(token)['restart'])
        self.net.asked.clear()
        out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]), saved)
        self.assertFalse(self.net.asked)
        clash = root / 'video.hi.mp4'
        clash.write_bytes(b'foreign')
        self.assertTrue(self.restore(token)['restart'])
        self.assertTrue(json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))['restart'])
        self.assertEqual(clash.read_bytes(), b'foreign')
        self.assertEqual(saved.read_bytes(), self.net.data['hi'])
        self.assertEqual(other.read_bytes(), b'other task')

    def test_ctts_before_completion_stamp(self):
        from pathlib import Path
        from app import extractors
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        self.i['extractor_key'] = 'Twitter'
        self.net.data['hi'] = b'\0\0\0\x10ctts\0\0\0\1\0\0\0\0' + self.net.data['hi'][16:]
        real_fix = extractors.fix_mp4_ctts

        def fix(path):
            if real_fix(path):
                os.utime(path, (1700000000, 1700000000))

        with mock.patch.object(extractors, 'fix_mp4_ctts', side_effect=fix):
            out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]).read_bytes()[8:12], bytes(4))
        from bridge_resume import completed
        self.assertTrue(completed(out['files'][0], self.i, self.fs[0], 'hi'))

    def test_legacy_completed_stream(self):
        from pathlib import Path
        from bridge_resume import remember_completed
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        original = root / 'video.hi.mp4'
        original.write_bytes(self.net.data['hi'])
        remember_completed(str(original), self.i, self.fs[0], 'hi')
        token = self.b.video_resume_token(self.key, self.choice)
        self.assertFalse(self.restore(token)['restart'])
        out = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertEqual(out['ext'], 'mp4')
        self.assertEqual(Path(out['files'][0]), original)
        self.assertFalse(self.net.asked)
        self.assertEqual(original.read_bytes(), self.net.data['hi'])

    def test_direct_metadata_may_be_estimated(self):
        from pathlib import Path
        (Path(self.d) / '.job-owner').write_bytes(b'our job')
        self.i['extractor_key'] = 'Generic'
        self.fs[0]['filesize'] += 1
        result = json.loads(self.b.download(self.key, self.choice, self.d, self.cb, False))
        self.assertNotIn('error', result)
        self.assertEqual(Path(result['files'][0]).read_bytes(), self.net.data['hi'])


    def test_restore_partial(self):
        from pathlib import Path
        token = self.b.video_resume_token(self.key, self.choice)
        root = Path(self.d)
        (root / '.job-owner').write_bytes(b'our job')
        self.assertFalse(self.b._half_done(self.d))
        stop = threading.Event()
        self.cb.on_progress.side_effect = lambda done, *_: stop.set() if done > 0 else None
        self.cb.is_cancelled.side_effect = stop.is_set
        with mock.patch.object(self.b, '_connections', 1):
            self.b.download(self.key, self.choice, self.d, self.cb, False)
        stop.clear()
        self.cb.on_progress.side_effect = None
        part, = root.glob('*.part')
        other = root / 'user'
        other.write_bytes(b'keep')
        self.assertTrue(self.restore(token)['restart'])
        self.assertEqual(other.read_bytes(), b'keep')
        other.unlink()
        r = self.restore(token)
        self.assertFalse(r['restart'])
        old = part.rename(root / 'old')
        part.write_bytes(old.read_bytes())
        other_dir = Path(self.tmp.name).parent
        with tempfile.TemporaryDirectory(dir=other_dir) as temp:
            saved = old.rename(Path(temp) / 'saved')
            self.assertTrue(self.restore(token)['restart'])
            part.unlink()
            saved.rename(part)
        out = json.loads(self.b.download(r['key'], r['choice'], self.d, self.cb, False))
        self.assertEqual(Path(out['files'][0]).read_bytes(), self.net.data['hi'])
        self.assertEqual((root / '.job-owner').read_bytes(), b'our job')


class _FakeNet:
    """假的网站和网络：两个清晰度（hi / lo）和单独的声音（a），直链、HLS、DASH 三种给法。能在下到一半时出各种毛病：
    mode：'' 正常 / 'drop' 一连上就断（断网）/ 503、429 服务器忙 / 不管要什么都给登录网页（公共 Wi-Fi）：'page'、
    'bare' 没写类型的、'static' 跳转到支持分段的静态网页 / 'say' 服务器忙，回 200 加一句话
    ip：手机现在的出口 IP。地址里带着解析时的 IP，对不上就 403（YouTube 这样）"""
    SIZE, SEGS, SEG = 12_000_000, 60, 20_000
    PAGE = ('<!DOCTYPE html><html><body>请先登录 Wi-Fi' + ' ' * 1500 + '</body></html>').encode()
    SAY = b'{"code":50013,"msg":"busy"}'

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {q: os.urandom(self.SIZE) for q in ('hi', 'lo')}
        self.parts = {q: [bytes([i]) + os.urandom(self.SEG - 1) for i in range(self.SEGS)] for q in ('hi', 'lo', 'a')}
        self.mode, self.ip, self.refused = '', 0, 0
        self.at = []                # [(直链一共发了多少字节时, 做什么)]
        self.before = lambda q, name: None      # 每个请求回答之前
        self.gone = set()           # 服务器上没有的片（s12）。只有这个清晰度的写 hi/s12，下面这个也是
        self.denied = set()         # 这几片不给（403）
        self.cut = set()            # 一要这几片就断开（网络是好的）
        self.soft = set()           # 这几片（或者这个清晰度）给的是网页，不是 404
        self.empty = set()          # 这几片是空的
        self.init = b''             # 头部单独放（#EXT-X-MAP）
        self.tail_cut = ''          # 这个清晰度的后半截给不出来（网络是好的）
        self.hates_range = False    # 请求里有 Range 就断开
        self.page_if_range = False  # 请求里有 Range 就给网页
        self.free_list = False      # 换了出口 IP，列表（m3u8）还拿得到，只有分片 403
        self.sent = {'hi': 0, 'lo': 0, 'a': 0}
        self.rate, self.queued = 0, 0.0     # 一共就这么快（字节/秒，0 不限），几条连接排队用
        self.asked = []
        self.srv = _Server(self.handle)
        self.srv.srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)      # 发数据的缓冲也改小，见 _small_buffer

    def formats(self, kind, ip=0):
        base, out = f'http://127.0.0.1:{self.srv.port}/{ip}', []
        for q in ('hi', 'lo', 'a'):
            f = {'format_id': q, 'ext': 'mp4', 'vcodec': 'none' if q == 'a' else 'avc1', 'acodec': 'mp4a'}
            if kind == 'direct':
                f.update(url=f'{base}/{q}/v.mp4', protocol='http')
            elif kind == 'hls':
                f.update(url=f'{base}/{q}/i.m3u8', protocol='m3u8_native')
            else:
                f.update(url=f'{base}/{q}/i.m3u8', protocol='http_dash_segments',
                         fragments=[{'url': f'{base}/{q}/s{i}', 'duration': 4.0} for i in range(self.SEGS)])
            out.append(f)
        return out

    def queue(self, size):
        """信号弱：排到了才送得到。这里的 time.sleep 被测试改短了，用 Event 等"""
        with self.lock:
            now = time.monotonic()
            self.queued = max(self.queued, now) + size / self.rate if self.rate else now
            wait = self.queued - now
        threading.Event().wait(wait)

    @staticmethod
    def drop(h):
        h.close_connection = True
        try:
            h.connection.shutdown(2)
        except OSError:
            pass

    @staticmethod
    def reply(h, code, body=b'', ctype='video/mp4', extra=()):
        h.send_response(code)
        for k, v in (('Content-Type', ctype), ('Content-Length', str(len(body))), *extra):
            h.send_header(k, v)
        h.end_headers()

    def page(self, h, ctype, rng=''):
        m, size = re.match(r'bytes=(\d+)-(\d*)', rng), len(self.PAGE)
        a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
        if a >= size:
            return self.reply(h, 416, ctype=ctype)
        h.send_response(206 if m else 200)
        if ctype:
            h.send_header('Content-Type', ctype)
        h.send_header('Content-Length', str(z - a + 1))
        if m:
            h.send_header('Content-Range', f'bytes {a}-{z}/{size}')
        h.end_headers()
        h.wfile.write(self.PAGE[a:z + 1])

    def handle(self, h, _n):
        rng = h.headers.get('Range') or ''
        if h.path == '/login.html':
            return self.page(h, 'text/html', rng)
        _, ip, q, name = h.path.split('/')
        self.before(q, name)
        self.queue(5 * 1024)                # 加密握手
        with self.lock:
            mode = self.mode
            self.refused += bool(mode)
            self.asked.append((q, name, rng))
        if mode == 'drop' or name in self.cut or self.hates_range and rng:
            return self.drop(h)
        if mode == 'static':
            return self.reply(h, 302, extra=[('Location', f'http://127.0.0.1:{self.srv.port}/login.html')])
        if mode == 'say':
            self.reply(h, 200, self.SAY, 'application/json')
            return h.wfile.write(self.SAY)
        if mode in ('page', 'bare') or not mode and (name in self.soft or q in self.soft or self.page_if_range and rng):
            return self.page(h, '' if mode == 'bare' else 'text/html; charset=utf-8')
        if mode or int(ip) != self.ip and not (self.free_list and name == 'i.m3u8') or {name, f'{q}/{name}'} & (self.gone | self.denied):
            return self.reply(h, mode or (404 if {name, f'{q}/{name}'} & self.gone else 403))
        if name in self.empty:
            return self.reply(h, 200)
        if name == 'v.mp4':
            m, size = re.match(r'bytes=(\d+)-(\d*)', rng), self.SIZE
            a, z = (int(m[1]), min(int(m[2] or size), size - 1)) if m else (0, size - 1)
            body, off = memoryview(self.data[q])[a:z + 1], a
            self.reply(h, 206 if m else 200, body, extra=[('Content-Range', f'bytes {a}-{z}/{size}')] if m else ())
        else:
            off = 0
            body = self.init if name == 'init' else self.parts[q][int(name[1:])] if name[0] == 's' else (
                '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + '#EXT-X-MAP:URI="init"\n' * bool(self.init)
                + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.SEGS)) + '#EXT-X-ENDLIST\n').encode()
            self.reply(h, 200, body)
        i = 0
        while i < len(body):
            piece = body[i:i + (14 * 1024 if self.rate else 65536)]
            self.queue(len(piece))
            with self.lock:
                if self.mode or int(ip) != self.ip and not self.free_list or self.tail_cut == q and off + i >= self.SIZE // 2:
                    return self.drop(h)
                self.sent[q] += len(piece)
                if self.at and sum(self.sent.values()) >= self.at[0][0]:
                    self.at.pop(0)[1]()
            h.wfile.write(piece)
            i += len(piece)


@needs('yt_dlp')
@slow_suite
class PhoneOfflineTest(unittest.TestCase):
    """手机版下到一半网络出毛病（换 Wi-Fi、VPN 重连、服务器忙）：等一会儿接着下，已经下好的不重下、不换清晰度、一片都不能少；
    一直连不上才报错，下好的留着"""
    WAIT = '网络没有反应，正在重新连接'

    def setUp(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        self.b, self.net = b, _FakeNet()
        self.addCleanup(self.net.srv.close)
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(b._halfway.clear)
        self.stages, self.dones, self.said = [], [], 0
        self.back_after = 0         # 卡片上说了几次「正在重新连接」以后，网络恢复正常
        self.stop = lambda: False
        from app import fastdl
        real, base = time.sleep, core.base_options
        core.yt()
        from yt_dlp.networking.exceptions import TransportError
        for p in (mock.patch.object(b, '_core', core), mock.patch.object(b, '_download_subs', lambda *a: []),
                  mock.patch.object(socket.socket, 'connect', _small_buffer),
                  mock.patch.object(core, 'extract', mock.Mock(side_effect=TransportError('getaddrinfo failed'))),     # 重新解析：默认连不上
                  mock.patch.object(core, '_retry_sleep', lambda n: 0.01),
                  mock.patch.object(fastdl, 'RETRY_STEP', 0.01),  # 分段退避改用事件等待，下面的 sleep 替身不再覆盖
                  mock.patch.object(core, 'base_options', lambda *a, **k: dict(base(*a, **k), fixup='never')),
                  mock.patch.object(time, 'sleep', lambda sec: real(min(sec, 0.01)))):
            p.start()
            self.addCleanup(p.stop)

    def say(self, stage):
        if stage == self.WAIT or stage.endswith('等一会儿接着下'):
            self.said += 1
            if self.said == self.back_after:
                self.net.mode = ''

    page = 'http://x/v'

    def run_phone(self, kind='direct', options=2, audio=False):
        size = self.net.SIZE if kind == 'direct' else self.net.SEGS * self.net.SEG

        def opt(tag, res, q):
            return core.QualityOption(tag, tag, q, 'video', res=res, streams=[(q, size)] + ([('a', size)] if audio else []))
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'extractor': 't', 'extractor_key': 'T', 'webpage_url': self.page,
                                 'duration': 4 * self.net.SEGS, 'formats': self.net.formats(kind)},
                                [opt('1080p', 1080, 'hi'), opt('720p', 720, 'lo')][:options])
        self.addCleanup(self.b._infos.pop, 'off', None)
        return self.again()

    def again(self):
        """同一个任务接着下（暂停后继续、失败后点「重试」）"""
        outer = self

        class _Cb:
            def on_progress(self, done, total, speed, stage):
                outer.stages.append(stage)
                outer.dones.append(done)
                outer.say(stage)

            def is_cancelled(self):
                return outer.stop()
        return json.loads(self.b.download('off', 0, self.dir, _Cb()))

    def complete(self, r, kind='direct', audio=False):
        """选的那个清晰度，一个字节不少"""
        self.assertNotIn('error', r)
        self.assertEqual((r['tag'], r['fallback'], r['note'], r['cover']), ('1080p', '', '', False))
        want = [self.net.data['hi'] if kind == 'direct' else self.net.init + b''.join(self.net.parts['hi'])] + (
            [b''.join(self.net.parts['a'])] if audio else [])
        for path, data in zip(r['files'], want, strict=True):
            with open(path, 'rb') as f:
                self.assertTrue(f.read() == data, f'{path} 的内容不对')
        self.assertFalse([x for x in self.stages if x.startswith('换成')])

    def drop_at(self, size, mode='drop'):
        self.net.at.append((size, lambda: setattr(self.net, 'mode', mode)))

    # ---------------------------------------------------------- 直链

    def test_network_comes_back(self):
        self.drop_at(6_000_000)
        self.back_after = 3
        self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)                    # 从头下的话至少要发 1800 万字节
        cut = next(i for i, d in enumerate(self.dones) if d > 3_000_000)
        self.assertGreater(min(self.dones[cut:]), 2_000_000)                # 进度没有回到 0

    def test_weak_signal_halfway(self):
        """下到一半信号变得很弱，光是几条连接握手就占满了：慢慢往前走，不能停住，更不能清掉已经下好的、换低一档"""
        from app import fastdl
        for name in ('STALL', 'STALL_FIRST', 'STALL_MAX', 'GIVE_UP', 'MORE_WAIT', 'SPARE_WAIT', 'CRAWL_WAIT'):
            self.enterContext(mock.patch.object(fastdl, name, getattr(fastdl, name) / 10))      # 时间都缩成十分之一，速度放大十倍
        for name in ('CROWD', 'CRAWL'):
            self.enterContext(mock.patch.object(fastdl, name, getattr(fastdl, name) * 10))
        end, began, say = time.monotonic() + 40, [], self.say
        self.net.at.append((6_000_000, lambda: (setattr(self.net, 'rate', 90 * 1024), began.append(max(self.dones)))))

        def better(stage):          # 信号一直弱着，手机上真的又往前走了 100 KB 才好起来：停住不动的话等到时间就失败
            say(stage)
            if began and self.dones[-1] > began[0] + 100 * 1024:
                with self.net.lock:
                    self.net.rate = 0
        self.say = better
        self.stop = lambda: time.monotonic() > end
        self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)
        cut = next(i for i, d in enumerate(self.dones) if d > 3_000_000)
        self.assertGreater(min(self.dones[cut:]), 2_000_000)

    def test_nodes_are_measured_once(self):
        """有几个下载地址，服务器一直不给剩下的数据、又来一轮：不用把每个地址再测一遍速（每次多用几 MB 流量）。断过网的重新测"""
        from app import fastdl
        run = fastdl.FastDownloader.run
        for error, want in ((fastdl.Starved('不给'), [0, 1, 1]), (fastdl.Broken('断开'), [0, 0, 0])):
            fails, seen = [error, error], []

            def rank(urls, *a, known, **k):
                seen.append(len(known))
                known['节点'] = 1.0
                return urls

            def broken(dl):
                if fails:
                    raise fails.pop()
                return run(dl)
            with self.subTest(want=want), mock.patch.object(fastdl, 'rank_urls', rank), mock.patch.object(fastdl.FastDownloader, 'run', broken):
                self.complete(self.run_phone())
                self.assertEqual(seen, want)
                self.b._clear_dir(self.dir)

    def test_update_says_its_own_words(self):
        """更新软件时服务器一直不给剩下的数据：更新窗口里没有清晰度可换，不能照下视频的那句说"""
        from app import app_update, fastdl
        for error, want in ((fastdl.Starved('一直这样就换一个清晰度'), '用浏览器下载'), (fastdl.DownloadFailed('原话'), '原话')):
            with self.subTest(want=want), mock.patch.object(app_update, 'download_package', side_effect=error):
                r = json.loads(self.b.app_download('{}', self.dir, mock.Mock(is_cancelled=lambda: False)))
            self.assertIn(want, r['error'])
            self.assertNotIn('清晰度', r['error'])

    def test_network_never_comes_back_then_retry(self):
        self.drop_at(6_000_000)
        with mock.patch.object(self.b, '_NET_WAIT', -1):
            r = self.run_phone()
        self.assertTrue(r['error'].startswith('网络连接失败'), r)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.mode, self.dones = '', []                                  # 网络好了，用户点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'], 18_000_000)
        self.assertGreater(self.dones[0], 2_000_000)                        # 一开始就从原来的地方显示

    def test_no_network_at_the_start(self):
        """一开始就连不上：等网络好了还是选的那个清晰度、还是多连接；只断一下的也一样"""
        for says in (1, 5):
            with self.subTest(says=says):
                self.net.mode, self.back_after, self.said = 'drop', says, 0
                self.net.asked.clear()
                self.complete(self.run_phone())
                self.assertGreater(sum(r.startswith('bytes=') and r != 'bytes=0-0' for _q, _n, r in self.net.asked), 3)
                self.b._clear_dir(self.dir)

    def test_address_expires_twice(self):
        """地址绑着出口 IP：换了两次网络，其中一次重新解析时还没连上"""
        fails = [1]

        def extract(opts, url, **kw):
            if fails.pop() if fails else 0:
                from yt_dlp.networking.exceptions import TransportError
                raise TransportError('Network is unreachable')
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'formats': self.net.formats('direct', self.net.ip)}
        self.net.at += [(3_000_000, lambda: setattr(self.net, 'ip', 1)), (8_000_000, lambda: setattr(self.net, 'ip', 2))]
        with mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, [])):
            self.complete(self.run_phone())
        self.assertLess(self.net.sent['hi'], 18_000_000)

    def test_this_quality_cannot_be_finished(self):
        """网络是好的、就是这个清晰度的后半截给不出来：换低一档下完，不能一直等"""
        self.net.tail_cut = 'hi'
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
        with open(r['files'][0], 'rb') as f:
            self.assertTrue(f.read() == self.net.data['lo'])

    def test_server_is_busy(self):
        for code, text in ((503, '服务器出错（503），等一会儿接着下'), (429, '请求太频繁，等一会儿接着下')):
            with self.subTest(code=code):
                self.drop_at(sum(self.net.sent.values()) + 6_000_000, code)
                self.back_after, self.said, before = 2, 0, self.net.sent['hi']
                self.complete(self.run_phone())
                self.assertIn(text, self.stages)
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_wifi_login_page(self):
        """连上了要登录的公共 Wi-Fi，或者服务器忙、只回一句话：不能把它存成视频，也不能盖掉下了一半的"""
        for at, mode in itertools.product((0, 6_000_000), ('page', 'bare', 'static', 'say')):
            with self.subTest(at=at, mode=mode):
                if at:
                    self.drop_at(sum(self.net.sent.values()) + at, mode)
                else:
                    self.net.mode = mode
                self.back_after, self.said, before = 7, 0, self.net.sent['hi']     # 等得再久，也不能以为是这个清晰度的毛病、换低一档
                self.complete(self.run_phone())
                self.assertLess(self.net.sent['hi'] - before, 18_000_000)
                self.b._clear_dir(self.dir)

    def test_quality_is_always_a_page(self):
        """这个清晰度的地址给的总是网页（不是 Wi-Fi 的事，别的清晰度好好的）：换低一档，不能把网页存下来"""
        self.net.soft = {'hi'}
        for kind in ('direct', 'hls'):
            with self.subTest(kind=kind):
                r = self.run_phone(kind)
                self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
                with open(r['files'][0], 'rb') as f:
                    self.assertTrue(f.read() == (self.net.data['lo'] if kind == 'direct' else b''.join(self.net.parts['lo'])))
                self.b._clear_dir(self.dir)

    def reparse(self, kind='direct', fails=(), have=('hi', 'lo', 'a')):
        """重新解析：前几次抛 fails 里的异常，之后给新地址（have：新的里还有哪几个格式）"""
        left, calls = list(fails), []

        def extract(opts, url, **kw):
            calls.append(url)
            if left:
                raise left.pop(0)
            return {'id': 'v', 'title': 'v', 'webpage_url': url, 'duration': 240,
                    'formats': [f for f in self.net.formats(kind, self.net.ip) if f['format_id'] in have]}
        for p in (mock.patch.object(core, 'extract', extract), mock.patch.object(self.b, '_phone_options', lambda info: (info, []))):
            p.start()
            self.addCleanup(p.stop)
        return calls

    def test_site_refuses_to_parse_again(self):
        """地址过期，重新解析时网站要验证「不是机器人」：已经下好的留着，说清楚原因，换了节点点「重试」接着下"""
        from yt_dlp.utils import DownloadError
        self.reparse(fails=[DownloadError('ERROR: [youtube] v: Sign in to confirm you are not a bot')])
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('拦截了当前网络', r['error'])
        self.assertTrue(self.b._half_done(self.dir))
        before = self.net.sent['hi']
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_site_asks_for_a_person(self):
        """地址给的变成了网页，重新解析时网站明说要人机验证：马上停下、留着进度。原来当成网络不好，三分钟里反复去问、去下"""
        from yt_dlp.utils import DownloadError
        calls = self.reparse(fails=[DownloadError('ERROR: [kuaishou:share] v: 快手要求人机验证（这个网络解析得太频繁了）：过一个小时左右，或者换一个网络再试')])
        self.page = 'https://www.kuaishou.com/short-video/3x'
        # 已经连上的也得在这里断掉。只给新请求返回网页时，原来的连接有时就把整个文件下完了。
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'mode', 'page')))
        self.stop = lambda: len(calls) > 3
        r = self.run_phone()
        self.assertIn('快手要求人机验证', r['error'], calls)
        self.assertEqual((len(calls), self.b._half_done(self.dir)), (1, True))
        self.net.mode, before = '', self.net.sent['hi']          # 验证好了，接着下
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_quality_is_gone_after_parsing_again(self):
        """地址过期，重新解析后没有这个清晰度了：换低一档，用的是新地址"""
        calls = self.reparse(have=('lo', 'a'))
        self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertEqual((r.get('tag'), r.get('fallback'), len(calls)), ('720p', '1080p', 1), r)

    def test_only_one_address_this_time(self):
        """原来有好几档，过期以后重新解析，网站这次只给了一个地址、不是选的那一份：不能拿它当成 1080p。别的清晰度还能下的照旧换低一档，不能整个停下。
        过期了回 403 的、给一个网页的都一样；只重新解析一次，不能当成断了网反复去问"""
        fs, calls = self.net.formats('direct'), []

        def extract(_opts, url, **_k):
            calls.append(url)
            return {'id': 'v', 'title': 'v', 'extractor_key': 'T', 'webpage_url': url, 'format_id': '0', 'url': fs[1]['url'], 'ext': 'mp4', 'protocol': 'https'}
        self.enterContext(mock.patch.object(self.net, 'formats', return_value=fs))
        self.enterContext(mock.patch.object(core, 'extract', extract))
        self.enterContext(mock.patch.object(self.b, '_phone_options', lambda info: (self.b._phone_formats(info), [])))
        good = fs[0]['url']
        for how in ('403', '网页'):
            fs[0]['url'], self.net.soft = (good.replace('/0/hi/', '/1/hi/'), set()) if how == '403' else (good, {'hi'})
            calls.clear()
            with self.subTest(how):
                r = self.run_phone()
                self.assertEqual((r.get('tag'), r.get('fallback'), len(calls)), ('720p', '1080p', 1), r)
                with open(r['files'][0], 'rb') as f:
                    self.assertTrue(f.read() == self.net.data['lo'])
            self.b._clear_dir(self.dir)
        # 从网页里找到的：不去重新解析，就不能说正在重新解析
        self.stages.clear()
        calls.clear()
        self.run_phone()
        self.assertIn('下载地址过期，重新解析', self.stages)
        self.b._clear_dir(self.dir)
        self.stages.clear()
        self.b._infos['off'][0]['id'] = 'sniff_1'
        r = self.again()
        self.assertEqual((r.get('tag'), len(calls), [x for x in self.stages if '重新解析' in x]), ('720p', 1, []), r)

    def test_not_given_when_half_done(self):
        """下了一半，重新解析成功、这次没给原来那一档：下好的留着，照实说，不能清掉去换低一档，也不能跳过还差的那几片当成下完了。
        已经换到低一档、下到一半才这样的，点「重试」接着低的那一档下"""
        def extract(_opts, url, **_k):
            return {'id': 'v', 'title': 'v', 'extractor_key': 'T', 'webpage_url': url, 'format_id': '0', 'url': 'http://127.0.0.1:9/x.mp4', 'ext': 'mp4', 'protocol': 'https'}
        self.enterContext(mock.patch.object(self.b, '_phone_options', lambda info: (self.b._phone_formats(info), [])))
        self.enterContext(mock.patch.object(self.b, '_NET_WAIT', 5))          # 改坏了的，不要在这里等上几分钟
        for how in ('403', '网页'):
            with self.subTest(how), mock.patch.object(core, 'extract', side_effect=extract) as asked:
                self.net.sent = dict.fromkeys(self.net.sent, 0)
                self.net.at.append((8_000_000, (lambda: setattr(self.net, 'ip', 1)) if how == '403' else lambda: (self.net.soft.add('hi'), setattr(self.net, 'tail_cut', 'hi'))))
                r = self.run_phone()
                self.assertEqual(('没拿到原来的画质' in r['error'], asked.call_count, self.net.sent['lo'], self.b._half_done(self.dir)), (True, 1, 0, True), r)
                self.net.ip, self.net.soft, self.net.tail_cut, before = 0, set(), '', self.net.sent['hi']
                self.complete(self.again())
                self.assertLess(self.net.sent['hi'] - before, 9_000_000)
                self.b._clear_dir(self.dir)
        # 点「重试」先再要一次地址，不拿旧的去试（一片要等七十几秒）：给了就下全。还是没给，和原来一样再试一下就跳过那一片、写明缺了多少，不能一直停在 99%。
        # 才下了不到 1 MB 也一样，下面还有低一档的也不换
        for (piece, bad), back, options, single in itertools.product((('s40', self.net.denied), ('s12', self.net.gone)), (True, False), (1, 2), (True, False)):
            def tried(piece=piece):
                return sum(name == piece for _q, name, _r in self.net.asked)

            def less(*_a, single=single, high=False, **_k):         # 这次整个只给一个地址 / 照样分着档，就是没有选的那一档
                return extract(None, self.page) if single else {**extract(None, self.page), 'url': None, 'formats': [f for f in self.net.formats('hls') if high or f['format_id'] != 'hi']}

            def now(*_a, back=back, bad=bad, less=less, **_k):
                left.append(tried())
                return bad.clear() or less(single=False, high=True) if back else less()
            with self.subTest('就差一片', piece=piece, back=back, options=options, single=single), mock.patch.object(core, 'extract', side_effect=less) as asked:
                bad.add(piece)
                r = self.run_phone('hls', options=options)
                self.assertEqual(('没拿到原来的画质' in r.get('error', ''), self.b._half_done(self.dir)), (True, True), r)
                asked.side_effect, left, before = now, [], tried()
                r = self.again()
                self.assertEqual((left, tried() - before), ([before], 1 if back else 2))
                if back:
                    self.complete(r, 'hls')
                else:
                    self.assertRegex(r.get('note', ''), '1 小段视频.*已跳过', r)
                    self.assertEqual((r['tag'], r['fallback']), ('1080p', ''))
                self.b._clear_dir(self.dir)
            bad.clear()
        with self.subTest('最后一片'), mock.patch.object(core, 'extract', side_effect=extract):           # 不能跳过：先要过一次地址以后，还照旧拿手里的地址去试，它自己好了就下得全
            self.net.gone.add(last := f's{self.net.SEGS - 1}')
            for r in (self.run_phone('hls', options=1), self.again()):
                self.assertEqual(('error' in r, self.b._half_done(self.dir)), (True, True), r)
            self.net.gone.discard(last)
            self.complete(self.again(), 'hls')
            self.b._clear_dir(self.dir)
            self.net.SEGS = 30                      # 不到 1 MB、下面还有低一档的，照旧自己换过去
            self.net.gone.add('hi/s29')
            r = self.run_phone('hls')
            self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
            del self.net.SEGS
            self.net.gone.clear()
            self.b._clear_dir(self.dir)
        # 高清的分片成批给不出来，不是就差几片：下面还有低一档的，照旧自己换过去，不用再点一次「重试」
        for had, bad, init in ((0, self.net.denied, bytes(1024)), (1, self.net.denied, b''), (10, self.net.gone, b'')):
            self.net.init = init
            bad.update(f'hi/s{i}' for i in range(had, self.net.SEGS))
            with self.subTest('成批给不出来', had=had), mock.patch.object(core, 'extract', side_effect=extract) as asked:
                r = self.run_phone('hls')
                self.assertEqual((r.get('tag'), r.get('fallback'), asked.call_count), ('720p', '1080p', 1), r)
            bad.clear()
            self.net.init = b''
            self.b._clear_dir(self.dir)
        with self.subTest('刚开了个头'), mock.patch.object(core, 'extract', side_effect=extract):          # 才几十 KB，没有什么好留的：照旧换低一档
            self.net.tail_cut = 'hi'
            self.net.at.append((60_000, lambda: self.net.soft.add('hi')))
            r = self.run_phone()
            self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
            self.net.soft, self.net.tail_cut = set(), ''
            self.b._clear_dir(self.dir)
        with self.subTest('已经换到低一档'), mock.patch.object(core, 'extract', side_effect=extract):
            self.net.soft, self.net.sent = {'hi'}, dict.fromkeys(self.net.sent, 0)
            self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
            r = self.run_phone()
            self.assertEqual(('没拿到原来的画质' in r.get('error', ''), self.b._half_done(self.dir)), (True, True), r)
            self.net.ip, before = 0, self.net.sent['lo']
            r = self.again()
            self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
            self.assertLess(self.net.sent['lo'] - before, 9_000_000)
            self.b._clear_dir(self.dir)
        with self.subTest('已经换到最后一档，才下了几十 KB'), mock.patch.object(core, 'extract', side_effect=extract):         # 没有再低的了：也留着，不回头从高的重来
            self.net.at.append((sum(self.net.sent.values()) + 60_000, lambda: setattr(self.net, 'ip', 1)))
            r = self.run_phone()
            self.assertEqual(('没拿到原来的画质' in r.get('error', ''), self.b._half_done(self.dir)), (True, True), r)
            self.net.ip = 0
            self.net.asked.clear()
            r = self.again()
            self.assertEqual((r.get('tag'), r.get('fallback'), {q for q, *_ in self.net.asked}), ('720p', '1080p', {'lo'}), r)

    def test_retry_original_if_fallback_also_lost_pieces(self):
        """两档都缺第一片或成批缺片。低一档也刚开头就断，网站恢复后点「重试」应当拿到原来选的那档。"""
        def extract(_opts, url, **_k):
            base = {'id': 'v', 'title': 'v', 'extractor_key': 'T', 'webpage_url': url, 'duration': 240}
            formats = self.net.formats('hls')
            if reply == '一个地址':
                return {**base, **formats[1], 'format_id': '0'}
            if reply == '好了':
                self.net.gone.clear()
            return dict(base, formats=formats[1:] if reply == '只剩低的' else formats)

        self.enterContext(mock.patch.object(core, 'extract', extract))
        self.enterContext(mock.patch.object(self.b, '_phone_options', lambda info: (self.b._phone_formats(info), [])))
        for missing in ({'s0'}, {f's{n}' for n in range(5, 45)}):
            with self.subTest(count=len(missing)):
                self.net.gone.update(missing)
                reply = '只剩低的'
                self.assertIn('error', self.run_phone('hls'))
                reply = '一个地址'
                self.assertIn('error', self.again())
                reply = '好了'
                self.stages.clear()
                self.complete(self.again(), 'hls')
                self.b._clear_dir(self.dir)

    def test_every_quality_is_gone_after_parsing_again(self):
        """重新解析以后原来的清晰度一个都没有了：换哪一档都下不了，已经下好的要留着"""
        calls = self.reparse(have=('a',))
        self.net.at.append((8_000_000, lambda: setattr(self.net, 'ip', 1)))
        r = self.run_phone()
        self.assertIn('403', r['error'])
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.b._half_done(self.dir))
        self.net.ip, before = 0, self.net.sent['hi']        # 过一会儿又能下了，点「重试」
        self.complete(self.again())
        self.assertLess(self.net.sent['hi'] - before, 9_000_000)

    def test_range_gives_a_page(self):
        """请求里带 Range 就给网页、不带才给视频的服务器：单连接能下，不能当成登录网页"""
        self.net.page_if_range = True
        self.complete(self.run_phone())

    def test_cancel_while_parsing_again(self):
        """重新解析时网站不回应：点了取消马上停，已经下好的留着（暂停也是这样停的）"""
        hold, started = threading.Event(), threading.Event()
        self.addCleanup(hold.set)
        with mock.patch.object(core, 'extract', lambda *a, **k: started.set() or hold.wait(30)):
            self.net.at.append((6_000_000, lambda: setattr(self.net, 'ip', 1)))
            self.stop = started.is_set
            t0 = time.monotonic()
            r = self.run_phone()
        self.assertTrue(r.get('cancelled'), r)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertIn(self.dir, self.b._halfway)

    def test_server_that_hates_range(self):
        """请求里有 Range 就断开的服务器：网络是好的，改用单连接下"""
        self.net.hates_range = True
        for options in (1, 2):
            with self.subTest(options=options):
                self.complete(self.run_phone(options=options))
                self.b._clear_dir(self.dir)

    def test_single_connection_can_be_resumed(self):
        """单连接下了一半的，接着下时换成多连接补剩下的"""
        with open(os.path.join(self.dir, 'v.hi.mp4.part'), 'wb') as f:
            f.write(self.net.data['hi'][:7_000_000])
        self.complete(self.run_phone())
        ranges = [rng for q, _, rng in self.net.asked if q == 'hi' and rng != 'bytes=0-0']      # 0-0：只是问文件多大
        spans = [tuple(map(int, r[6:].split('-'))) for r in ranges]
        samples = [(a, b) for a, b in spans if a < 7_000_000]
        self.assertEqual(sum(b - a + 1 for a, b in samples), 3 * 128)  # 没有进度文件，只核对头、中、尾
        self.assertEqual(min(a for a, b in spans if (a, b) not in samples), 7_000_000)
        self.assertGreaterEqual(min(self.dones), 7_000_000)

    # ---------------------------------------------------------- 分片

    def trap(self, seg=20, q='hi'):
        """第 seg 片正在下的时候断网；它后面的几片已经下好了，在磁盘上等着合并"""
        later, sent = threading.Event(), set()

        def before(qq, name):
            if qq != q or name[0] != 's' or self.net.mode:
                return
            sent.add(int(name[1:]))
            if seg + 4 in sent:
                later.set()
            if int(name[1:]) == seg and later.wait(5):
                self.net.mode, self.net.before = 'drop', lambda *a: None
        self.net.before = before

    def test_segments_lose_nothing(self):
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind):
                self.trap()
                self.back_after, self.said = 2, 0
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_audio_after_video_is_complete(self):
        """画面已经下完、声音刚开始时断网：画面不能重下"""
        self.trap(0, 'a')
        self.back_after = 2
        self.complete(self.run_phone('hls', audio=True), 'hls', True)
        self.assertEqual(self.net.sent['hi'], self.net.SEGS * self.net.SEG + len(self.playlist()))
        self.assertEqual(self.net.sent['lo'], 0)

    def playlist(self):
        return '#EXTM3U\n#EXT-X-TARGETDURATION:4\n' + ''.join(f'#EXTINF:4,\ns{i}\n' for i in range(self.net.SEGS)) + '#EXT-X-ENDLIST\n'

    def test_segments_behind_login_page(self):
        """下到第 20 片时连上了要登录的 Wi-Fi，之后每个请求（m3u8 也是）都回登录网页；或者服务器忙，都只回一句话：
        不能混进视频里、跳过去，也不能当成下完了"""
        def before(_q, name):
            if name == 's20' and not self.said:
                self.net.mode = mode
        for kind, mode in itertools.product(('hls', 'dash'), ('page', 'say')):
            with self.subTest(kind=kind, mode=mode):
                self.net.before, self.back_after, self.said = before, 2, 0
                self.complete(self.run_phone(kind), kind)
                self.b._clear_dir(self.dir)

    def test_bad_segment_is_still_skipped(self):
        """网络是好的、就是某一片下不下来：跳过它，把别的都下完，并告诉用户（断网时不跳过，见上面几个）"""
        for kind in ('hls', 'dash'):
            for why, note in (('gone', '服务器上缺了 1 小段视频（约 4 秒），已跳过'),
                              ('cut', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载')):
                with self.subTest(kind=kind, why=why):
                    self.net.gone, self.net.cut = {'s12'} if why == 'gone' else set(), {'s12'} if why == 'cut' else set()
                    r = self.run_phone(kind)
                    self.assertEqual((r.get('tag'), r.get('note')), ('1080p', note), r)
                    with open(r['files'][0], 'rb') as f:
                        self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 12))
                    self.b._clear_dir(self.dir)

    def test_segment_is_a_page_or_empty(self):
        """缺的那一片给的是网页（跳到首页）、或者是空的，不是 404：也跳过，不能当成断网一直等"""
        for kind, what in itertools.product(('hls', 'dash'), ('soft', 'empty')):
            with self.subTest(kind=kind, what=what):
                self.net.soft, self.net.empty = set(), set()
                setattr(self.net, what, {'s55'})
                r = self.run_phone(kind)
                self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '有 1 小段视频（约 4 秒）一直下不下来，已跳过；想要完整的可以过会儿重新下载'), r)
                with open(r['files'][0], 'rb') as f:
                    self.assertTrue(f.read() == b''.join(p for i, p in enumerate(self.net.parts['hi']) if i != 55))
                self.b._clear_dir(self.dir)

    def test_header_segment_is_not_repeated(self):
        """头部单独放的 HLS（fMP4）：断网，刚连上又断一次。头部不能重复，前面下好的也不能再来一遍"""
        self.net.init = b'\0\0\0\x18ftypINIT' + os.urandom(100)
        for times in (1, 2):
            with self.subTest(times=times):
                cuts, self.said = [], 0

                def before(_q, name):
                    if name == 's24' and len(cuts) < 1 or name[0] == 's' and len(cuts) == 1 < times and self.said:
                        cuts.append(name)
                        self.net.mode = 'drop'

                def say(stage):
                    if stage == self.WAIT:
                        self.said += 1
                        self.net.mode = ''
                self.net.before = before
                with mock.patch.object(self, 'say', say):
                    self.complete(self.run_phone('hls'), 'hls')
                self.assertEqual(len(cuts), times)
                self.b._clear_dir(self.dir)

    def test_expired_segments_without_network(self):
        """换了出口 IP、分片全是 403，重新解析连着好几次没连上：等网络，不能清空换清晰度。
        列表还拿得到的也一样：列表给，不等于分片给"""
        from yt_dlp.networking.exceptions import TransportError
        for kind, free, fails in (('hls', False, 3), ('dash', False, 3), ('hls', True, 8), ('dash', True, 8)):
            with self.subTest(kind=kind, free=free):
                self.net.ip, self.net.before, self.net.free_list = 0, lambda q, name: name == 's20' and setattr(self.net, 'ip', 1), free
                calls = self.reparse(kind, [TransportError('Network is unreachable')] * fails)
                self.complete(self.run_phone(kind), kind)
                self.assertEqual(len(calls), fails + 1)
                self.b._clear_dir(self.dir)

    def test_empty_segments_for_a_while(self):
        """服务器有几秒给的分片全是空的：等一会儿接着下，不能当成这几片坏了"""
        def say(stage):
            if stage == self.WAIT:
                self.said += 1
                if self.said == 2:
                    self.net.empty = set()
        every = {f's{i}' for i in range(self.net.SEGS)}
        for kind in ('hls', 'dash'):
            with self.subTest(kind=kind), mock.patch.object(self, 'say', say):
                self.said, self.net.empty = 0, set()
                self.net.before = lambda q, name: name == 's20' and not self.said and setattr(self.net, 'empty', every)
                self.complete(self.run_phone(kind), kind)
                self.assertGreaterEqual(self.said, 2)
                self.b._clear_dir(self.dir)

    def test_clip_of_expired_segments(self):
        """只下一段（DASH）时地址过期：重新解析以后能接着下完"""
        calls = self.reparse('dash')
        self.net.ip = 1
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': 'http://x/v', 'duration': 240, 'formats': self.net.formats('dash')},
                                [core.QualityOption('1080p', '1080p', 'hi', 'video', res=1080, streams=[('hi', 1)])])
        self.addCleanup(self.b._infos.pop, 'off', None)
        cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None, is_cancelled=lambda: False)
        r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
        self.assertEqual((r.get('error'), len(calls)), (None, 1))
        self.assertIs(r['cover'], False)            # 本来就没有封面：手机不会说「部分附件未保存」

    def test_cancel_clip_while_server_is_silent(self):
        """只下一段：服务器收了请求不回话，点取消马上停，不等它超时。直链、分片都一样"""
        hold, asked = threading.Event(), []

        def silent(_h, _n):
            asked.append(time.monotonic())      # 从这时候算起：软件要是一直卡着，连「取消了没有」都不会来问
            hold.wait(20)
        srv = _Server(silent)
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        url = f'http://127.0.0.1:{srv.port}/'
        for f in ({'url': url + 'a.mp4', 'protocol': 'http', 'ext': 'mp4'}, {'url': url + 'a.m3u8', 'protocol': 'm3u8_native', 'ext': 'mp4'}):
            with self.subTest(protocol=f['protocol']):
                self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': url, 'duration': 240, 'formats': [{'format_id': '0', **f}]},
                                        [core.QualityOption('原画', '原画', '0', 'video', streams=[('0', 0)])])
                self.addCleanup(self.b._infos.pop, 'off', None)
                asked.clear()
                cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None,
                                           is_cancelled=lambda: bool(asked) and time.monotonic() > asked[0] + 0.3)
                r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
                self.assertTrue(r.get('cancelled'), r)
                self.assertLess(time.monotonic() - asked[0], 2)

    def clips(self, size):
        """只给分段的假服务器，size：{路径: 多大}。返回 (网址, 哪几个过期了, 问过的)"""
        dead, asked = set(), []

        def handle(h, _n):
            name = h.path
            asked.append(name)
            if name in dead:
                h.send_error(403)
                return
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{size[name]}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            h.wfile.write(bytes(b - a + 1))
        srv = _Server(handle)
        self.addCleanup(srv.close)
        return f'http://127.0.0.1:{srv.port}', dead, asked

    def clip(self, info, *fids):
        """卡片上有 fids 这几档，剪第一档。info 是 None：还是刚才那张卡片，剪第二档"""
        cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None, is_cancelled=lambda: False)
        if info:
            self.b._infos['off'] = info, [core.QualityOption(fid, fid, fid, 'video', streams=[(fid, 500_000)]) for fid in fids]
            self.addCleanup(self.b._infos.pop, 'off', None)
        r = json.loads(self.b.clip_prepare('off', 0 if info else 1, 10, 130, self.dir, cb))
        for s in r.get('streams') or ():
            self.addCleanup(self.b.clip_close, s['id'])
        return r

    def test_clip_takes_the_checked_address(self):
        """抖音只下一段：用核实过的那个地址。它过期了，播放入口给的又是另一份（大小不一样）：重新解析，不能剪成别的清晰度"""
        size = {'/good': 500_000, '/entry': 300_000}
        at, dead, asked = self.clips(size)
        f = {'format_id': '720p', 'url': at + '/entry', 'vd_verified_url': at + '/good', 'filesize': 500_000, 'protocol': 'http', 'ext': 'mp4'}
        info = {'id': 'v', 'title': 'v', 'extractor_key': 'DouyinShare', 'webpage_url': at, 'duration': 240, 'formats': [f]}

        def cut():
            asked.clear()
            return self.clip(info, '720p')
        r = cut()
        self.assertEqual((r['streams'][0]['size'], asked), (500_000, ['/good']))
        dead.add('/good')
        size['/again'] = 500_000
        fresh = {**info, 'formats': [{**f, 'vd_verified_url': at + '/again'}]}
        with mock.patch.object(self.b, '_refresh_info', return_value=fresh) as again:
            r = cut()
        self.assertEqual((r['streams'][0]['size'], again.call_count, asked[-1]), (500_000, 1, '/again'))
        with mock.patch.object(self.b, '_refresh_info', return_value=None) as again:
            r = cut()
        self.assertEqual((r['whole'], r.get('streams'), again.call_count), (False, None, 1))
        self.assertIn('大小', r['error'])
        # 重新解析时网站要人机验证：照实说，任务上才有「去验证」。读到一半才过期的也一样
        gate = OSError('抖音要求人机验证（这个网络解析得太频繁了）')
        with mock.patch.object(self.b, '_refresh_info', side_effect=gate) as again:
            r = cut()
        self.assertEqual((r['error'][:8], r['whole'], again.call_count, again.call_args.args[3]), ('抖音要求人机验证', False, 1, True))
        dead.clear()
        n = cut()['streams'][0]['id']
        dead.add('/good')
        with mock.patch.object(self.b, '_refresh_info', side_effect=gate), self.assertRaisesRegex(OSError, '人机验证'):
            self.b.clip_read(n, 100_000, 200_000)
        r = json.loads(self.b.clip_error(n))
        self.assertEqual((r['error'][:8], r['whole']), ('抖音要求人机验证', False))
        with mock.patch.object(self.b, '_refresh_info', side_effect=self.b._Cancelled):
            self.assertTrue(cut()['cancelled'])
        # 重新解析成功了，这次却没给这一档：照实说。原来说的是 403，还当成服务器不让只读一段，改成下整个视频
        dead.update(size)
        with mock.patch.object(core, 'extract', return_value={**info, 'formats': [{**f, 'format_id': '1080p', 'filesize': 900_000}]}):
            r = cut()
        self.assertEqual(('没拿到原来的画质' in r['error'], r['whole']), (True, False), r)
        dead.clear()
        dead.add('/good')
        f.pop('vd_verified_url')            # 入口自己就给文件，没有转到别的地址：大小照样核实过，也要对得上
        with mock.patch.object(self.b, '_refresh_info', return_value=fresh) as again:
            r = cut()
        self.assertEqual((r['streams'][0]['size'], again.call_count, asked), (500_000, 1, ['/entry', '/again']))

    def test_clip_renews_its_own_address(self):
        """同一张卡片，低的一档正在剪，剪高的那一档时地址过期、先重新解析了，那次没给低的，低的留着旧地址。
        低的读到一半也过期：要自己再解析一次，不能把留着的旧地址当成新的"""
        at, dead, asked = self.clips({p: 500_000 for p in ('/low', '/high', '/low2', '/high2')})
        info = {'id': 'v', 'title': 'v', 'webpage_url': at, 'duration': 240, 'formats': [
            {'format_id': x, 'url': f'{at}/{x}', 'protocol': 'http', 'ext': 'mp4'} for x in ('low', 'high')]}
        calls = []

        def again(key, opt, callback, strict):
            now, options = self.b._infos[key]
            calls.append(opt.tag)
            now = {**now, 'formats': [{**f, 'url': f'{at}/{opt.tag}2'} if f['format_id'] == opt.tag else f for f in now['formats']]}
            self.b._infos[key] = now, options
            return now
        with mock.patch.object(self.b, '_refresh_info', again):
            low = self.clip(info, 'low', 'high')['streams'][0]['id']
            dead.update(('/low', '/high'))
            self.assertIsNone(self.clip(None).get('error'))
            self.assertEqual((len(self.b.clip_read(low, 100_000, 200_000)), calls, asked[-1]), (100_000, ['high', 'low'], '/low2'))

    def test_clip_segments_say_why(self):
        """只下一段（DASH）时地址过期，重新解析又没成：说没成的原因"""
        for bad, want in ((OSError('抖音要求人机验证（这个网络解析得太频繁了）'), '抖音要求人机验证'), (self.b._Cancelled(), '已取消')):
            with self.subTest(want):
                self.net.ip = 1
                self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': 'http://x/v', 'duration': 240, 'formats': self.net.formats('dash')},
                                        [core.QualityOption('1080p', '1080p', 'hi', 'video', res=1080, streams=[('hi', 1)])])
                self.addCleanup(self.b._infos.pop, 'off', None)
                cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=lambda *a: None, is_cancelled=lambda: False)
                with mock.patch.object(self.b, '_refresh_info', side_effect=bad):
                    r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
                self.assertIn(want, r['error'])

    def test_clip_swaps_a_dead_connection(self):
        """只下一段：读到一半连接不给数据了，几秒就另开一条接着要，也说一声。以前剪到最后停在 98%，等到超时才换"""
        data, sick, hold, said = os.urandom(600 * 1024), [], threading.Event(), []

        def handle(h, _n):
            a, b = (int(x) for x in h.headers['Range'][6:].split('-'))
            b = min(b, len(data) - 1)
            h.send_response(206)
            h.send_header('Content-Range', f'bytes {a}-{b}/{len(data)}')
            h.send_header('Content-Length', str(b - a + 1))
            h.end_headers()
            if a and not sick:
                sick.append(a)
                h.wfile.write(data[a:a + 100_000])
                h.wfile.flush()
                hold.wait(30)
                return
            h.wfile.write(data[a:b + 1])
        srv = _Server(handle)
        self.addCleanup(srv.close)
        self.addCleanup(hold.set)
        self.b._infos['off'] = ({'id': 'v', 'title': 'v', 'webpage_url': '', 'duration': 240, 'formats': [
            {'format_id': '0', 'url': f'http://127.0.0.1:{srv.port}/a.mp4', 'protocol': 'http', 'ext': 'mp4'}]},
            [core.QualityOption('原画', '原画', '0', 'video', streams=[('0', 0)])])
        self.addCleanup(self.b._infos.pop, 'off', None)
        for name, value in (('STALL', 0.5), ('STALL_FIRST', 0.5)):
            self.enterContext(mock.patch.object(fastdl, name, value))
        cb = types.SimpleNamespace(on_progress=lambda *a: None, on_retry=said.append, is_cancelled=lambda: False)
        r = json.loads(self.b.clip_prepare('off', 0, 10, 130, self.dir, cb))
        n = r['streams'][0]['id']
        self.addCleanup(self.b.clip_close, n)
        began = time.monotonic()
        self.assertTrue(bytes(self.b.clip_read(n, 200_000, 500_000)) == data[200_000:500_000])
        self.assertEqual((sick, said), ([200_000], ['网络没有反应，正在重新连接', '']))       # 又有数据了就收回去，不等这一块（1 MB）收齐
        self.assertLess(time.monotonic() - began, 15)       # 平时一两秒，以前要等到连接超时

    def test_network_lost_before_the_first_segment(self):
        """刚拿到 m3u8 就断网，一片都还没下成：等网络好了接着下，不换清晰度"""
        self.net.before = lambda q, name: name[0] == 's' and not self.said and setattr(self.net, 'mode', 'drop')
        self.back_after = 2
        self.complete(self.run_phone('hls'), 'hls')

    def test_playlist_fails_once(self):
        self.net.mode, self.back_after = 'drop', 1
        self.complete(self.run_phone('hls'), 'hls')

    def test_missing_segments_are_still_told_after_pause(self):
        """跳过了一片以后暂停过（流量保护会自动暂停），下完还是要告诉用户缺了多少"""
        self.net.gone, pause = {'s12'}, []
        self.net.before = lambda q, name: pause.append(1) if name == 's40' else None
        self.stop = lambda: bool(pause)
        r = self.run_phone('hls')
        self.assertTrue(r.get('cancelled'), r)
        self.stop = lambda: False
        r = self.again()
        self.assertEqual((r.get('tag'), r.get('note')), ('1080p', '服务器上缺了 1 小段视频（约 4 秒），已跳过'), r)
        self.assertFalse(self.b._halfway)

    def test_too_many_are_missing(self):
        """缺了一大半，重新解析拿到的还是这样：每次点「重试」都再要一次地址，要到好的就下全。原来只拿旧的去试，网站好了也怎么点都下不完"""
        def extract(*_a, **_k):
            if mended:
                self.net.gone.clear()
            return {**self.b._infos['off'][0], 'formats': self.net.formats('hls')}
        for sniffed in (False, True):
            self.net.gone, mended = {f's{i}' for i in range(5, 45)}, False
            with self.subTest(sniffed=sniffed), mock.patch.object(core, 'extract', side_effect=extract) as asked, \
                    mock.patch.object(core, '_sniffed', lambda _info, yes=sniffed: yes):        # 网页里找到的没法重新解析，照实说
                for tap in range(2):
                    asked.reset_mock()
                    r = self.again() if tap else self.run_phone('hls', options=1)
                    self.assertIn('可能已经过期' if sniffed else '缺了太多段', r['error'])
                    self.assertEqual(asked.called, not sniffed)
                mended = True
                if sniffed:
                    self.net.gone.clear()
                self.complete(self.again(), 'hls')
            self.b._clear_dir(self.dir)
        # 重新解析的那一下连不上，等一会儿再来：那几片已经记着了，不用再一遍遍去问，照旧换低一档
        self.net.denied.update(f'hi/s{i}' for i in range(self.net.SEGS))
        from yt_dlp.networking.exceptions import TransportError
        with mock.patch.object(core, 'extract', side_effect=TransportError('getaddrinfo failed')) as asked:
            r = self.run_phone('hls')
            self.assertEqual((r.get('tag'), r.get('fallback')), ('720p', '1080p'), r)
            self.assertLessEqual(asked.call_count, 2)


class HistoryBatchTest(unittest.TestCase):
    def setUp(self):
        from app.history import History
        self.h = History(':memory:')
        self.addCleanup(self.h.conn.close)

    @staticmethod
    def output(number, mark='same'):
        return {'uri': f'content://media/external/images/media/{number}', 'identity': f'[{number},"{mark}"]',
                'role': 'image', 'format': 'jpg', 'number': number}

    def gallery(self, quality, numbers, **kwargs):
        files = [self.output(i) for i in numbers]
        return self.h.add_record('Pixiv:1234', '画册', 'Pixiv', '', 'art', quality, files[0]['uri'], 8,
                                 meta={'outputs': files, 'description': '说明不应传给删除操作'}, count=len(files), **kwargs)

    def test_recent_selection_protects_other_copies(self):
        """选页和整本共用同一张图片。只删选页时保留它，两个都选才删除。"""
        one = self.gallery('选页', [2])
        full = self.gallery('整本', [1, 2, 3])
        self.h.add_parse('video', 'key', '画册', 'Pixiv', '', 'art')
        data = self.h.download_files(None, '', [one, one, 999])
        self.assertEqual(data, {'rows': [{'id': one, 'album': '1234', 'files': [self.output(2)]}],
                                'shared': [self.output(2)['uri']]})
        data = self.h.download_files(None, '', [one, full])
        self.assertEqual(data['shared'], [])
        self.assertEqual({r['id'] for r in data['rows']}, {one, full})
        self.assertEqual(self.h.parse_count(), 1)
        self.assertEqual(len(self.h.recent()), 2)

    def test_recent_selection_rechecks_scope_and_ownership(self):
        """确认后移出分区的、后来才到的、网盘记录和无法确认归属的成品都不碰。"""
        h = self.h
        section = h.create_section('漫画')
        first = self.gallery('一', [1])
        # 同一作品的其他清晰度会一起移动，这里是另一本。
        moved = h.add_record('Pixiv:5678', '画册二', 'Pixiv', '', 'second', '二', self.output(2)['uri'], 8,
                             meta={'outputs': [self.output(2)]})
        h.move([first, moved], section)
        snapshot = [first, moved]
        h.move([moved], None)
        later = self.gallery('新增', [3, 1])
        h.move([later], section)
        pan = self.gallery('网盘', [4], kind='pan')
        plan = h.download_files(section, '画册', snapshot + [pan])
        self.assertEqual([r['id'] for r in plan['rows']], [first])
        self.assertEqual(plan['shared'], [self.output(1)['uri']])
        self.assertEqual(h.download_files(section, '别的', snapshot)['rows'], [])
        self.assertEqual(h.download_files(None, '', [pan])['rows'], [])
        self.assertEqual(h.download_files(None, '', [])['rows'], [])
        old = h.add_record('a', '很早以前', 'X', '', 'a', 'mp4', 'old', 1)
        broken = h.add_record('b', '不匹配', 'X', '', 'b', 'mp4', 'different', 2, meta={'outputs': [self.output(1)]})
        bad = h.download_files(None, '', [old, broken])
        self.assertEqual({r['id']: r['files'] for r in bad['rows']}, {old: [], broken: []})

    def test_recent_over_a_page_and_same_file_under_other_uri(self):
        ids = []
        for n in range(1, 550):
            ids.append(self.gallery(f'条目{n}', [n]))
        other = dict(self.output(35), uri='content://media/external/file/35')
        self.h.add_record('other', '另一条记录', 'X', '', '', 'other', other['uri'], 2, meta={'outputs': [other]})
        plan = self.h.download_files(None, '', ids)
        self.assertEqual([r['id'] for r in plan['rows']], ids)
        self.assertEqual(plan['shared'], [self.output(35)['uri']])

    def test_remove_only_empty_pixiv_folder(self):
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as bridge
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        book = root / '画集 [Pixiv 1234]'
        book.mkdir()
        extra = book / '自己放的文件.txt'
        extra.write_text('留着', 'utf-8')
        self.assertFalse(bridge.remove_empty_album(str(book), '1234'))
        self.assertEqual(extra.read_text('utf-8'), '留着')
        extra.unlink()
        self.assertFalse(bridge.remove_empty_album(str(book), '2'))
        self.assertFalse(bridge.remove_empty_album(str(root), '1234'))
        self.assertTrue(book.is_dir())
        self.assertTrue(bridge.remove_empty_album(str(book), '1234'))
        self.assertFalse(book.exists())
        book.write_text('换成同名文件', 'utf-8')
        self.assertFalse(bridge.remove_empty_album(str(book), '1234'))
        self.assertTrue(book.is_file())

    def test_all_results_and_selection_snapshot(self):
        h = self.h
        section = h.create_section('样本', kind='pan')
        ids = [h.add_parse('pan', f'q{i}', '子分区_1', '测试', '', f'https://example.org/{i}') for i in range(1003)]
        other = h.add_parse('pan', 'other', '子分区A1', '测试', '', 'other')
        h.move_parses([other, *ids], section)
        scope = ('parses', 'pan', section, '_1')
        targets = h.targets(*scope)
        self.assertEqual([x[0] for x in targets], ids[::-1])
        h.move_parses([ids[0]], None)  # 确认时有一条已移出，一条新加入
        extra = h.add_parse('pan', 'new', '子分区_1', '测试', '', 'new')
        h.move_parses([extra], section)
        self.assertEqual(set(h.delete_selected(*scope, ids + [other])), set(ids[1:]))
        self.assertEqual(h.targets(*scope), [(extra, 'new')])
        self.assertEqual(h.parse_count(), 3)

    def test_downloads_and_parses_with_same_id(self):
        h = self.h
        parsed = h.add_parse('video', 'q1', '1', 'B站', '', 'parse')
        one, two = [h.add_record('v1', '1', 'B站', '', 'video', q, 'keep', 1) for q in ('1080p', '720p')]
        self.assertEqual(parsed, one)
        sid = h.record(one)['section_id']
        other = h.add_record('v2', '2', 'X', '', 'other', '720p', 'keep', 1)
        scope = ('downloads', '', sid, '')
        self.assertEqual(h.delete_selected(*scope, []), [])
        self.assertEqual(h.delete_selected(*scope, [one, one, other]), [one])
        self.assertEqual(h.targets(*scope), [(two, 'video')])
        self.assertEqual(h.targets('parses', 'video', None, ''), [(parsed, 'parse')])
        self.assertEqual(h.count(), 2)
        with self.assertRaises(ValueError):
            h.delete_selected('unknown', '', None, '', [two])

    def test_single_delete_keeps_another_quality_and_its_owner(self):
        h = self.h
        one, two = [h.add_record('post', '图文', '测试', '', 'post', q, 'same', 1)
                    for q in ('普通', '高清')]
        h.placed('post', 'same')
        h.delete(one)
        self.assertEqual(h.places('same', only=True), [('same', 'post', 3)])
        h.delete(two)
        self.assertEqual(h.places('same', only=True), [])
