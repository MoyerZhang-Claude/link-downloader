"""借用软件的下载位置、YouTube 组件和系统通知。只读，自制的假数据目录。"""
import base64
import hashlib
import json
import os
import subprocess
import tempfile
import _winapi
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase, mock, skipUnless

from app.single_instance import SingleInstance, name_for
from link_agent import desktop, local_login
from link_agent.catalog import media_item
from link_agent.entry import parse_timeout
from link_agent.inspect import Inspector
from link_agent.output import identity, verify_files
from link_agent.runtime import NO_WINDOW, Problem, Runtime, default_runtime
from link_agent.site_reader import Reader
from link_agent.sites import candidates, checked_formats
from link_agent.store import Store

from .fixture import app_login


def default_runtime_at(folder):
    with mock.patch.dict(os.environ, APPDATA=str(folder.parent)):
        return default_runtime()


class Bridge(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='共用 设置 ')))
        self.folder = self.root / 'roaming' / 'VideoDownloader'
        self.folder.mkdir(parents=True)
        self.runtime = Runtime(self.root / 'home', self.root / 'fallback', (), desktop=self.folder)

    def config(self, **fields):
        (self.folder / 'config.json').write_text(json.dumps(fields, ensure_ascii=False), 'utf-8')

    def test_redirected_downloads(self):
        moved = self.root / '系统下载' / '链接解析下载器'
        with mock.patch('app.fsutil.default_download_dir', return_value=str(moved)):
            runtime = default_runtime_at(self.folder)
        expected = moved.resolve() / 'AI 下载'
        self.assertEqual(desktop.downloads(runtime), expected)
        old = str(Path.home() / 'Downloads' / '链接解析下载器')
        self.config(download_dir=old)
        self.assertEqual(desktop.downloads(runtime), expected)
        self.assertEqual(desktop.settings(self.folder), {'download_dir': old})
        self.config(download_dir=old, extra={'default_download_dir': str(moved)})
        self.assertEqual(desktop.downloads(runtime), Path(old).resolve() / 'AI 下载')

    def test_downloads_follow_the_app(self):
        self.assertEqual(desktop.downloads(self.runtime), self.root / 'fallback')
        self.assertEqual(desktop.downloads(Runtime(self.root, self.root / 'fallback', ())), self.root / 'fallback')
        chosen = self.root / '我的 下载'
        self.config(download_dir=str(chosen))
        self.assertEqual(desktop.downloads(self.runtime), chosen.resolve() / 'AI 下载')
        for bad in (r'\\\\server\\share', '相对目录', '', 7, None, 'x' + chr(0)):
            with self.subTest(bad=bad):
                self.config(download_dir=bad)
                self.assertEqual(desktop.downloads(self.runtime), self.root / 'fallback')
        # 不少人把下载文件夹搬到别的盘，原地留一个链接
        moved = self.root / '另一个盘'
        moved.mkdir()
        _winapi.CreateJunction(str(moved), str(chosen))
        try:
            self.config(download_dir=str(chosen))
            self.assertEqual(desktop.downloads(self.runtime), moved.resolve() / 'AI 下载')
        finally:
            chosen.rmdir()

    def junction(self, place):
        """把一个文件夹搬到「另一个盘」，原处留个链接，和用 mklink /J 搬家一样"""
        moved = self.root / '搬过去的' / place.name
        moved.parent.mkdir(exist_ok=True)
        place.rename(moved)
        _winapi.CreateJunction(str(moved), str(place))
        self.addCleanup(place.rmdir)
        return moved

    def test_data_folder_moved_away(self):
        """软件的数据文件夹搬到了别的盘：登录开关、代理、保存位置、YouTube 组件照样读得到。原来都当成没设，也不说"""
        from app import secure_store
        row = b'\t'.join((b'.bilibili.com', b'TRUE', b'/', b'TRUE', b'0', b'SESSDATA', b'x' * 20)) + b'\n'
        app_login(self.folder, 'bilibili.com', row)
        exe = self.folder / 'runtime' / 'deno.exe'
        exe.parent.mkdir()
        exe.write_bytes(b'deno')
        exe.with_name('runtime.json').write_text(json.dumps({'deno': {'sha256': hashlib.sha256(b'deno').hexdigest()}}))
        self.config(ai_login=True, download_dir=str(self.root / '下载'),
                    extra={'encrypted_proxy': base64.b64encode(secure_store.protect(b'http://127.0.0.1:7890')).decode()})
        for moved in (None, self.junction(self.folder)):
            self.assertTrue(desktop.shares_login(self.folder))
            self.assertEqual(desktop.saved_proxy(self.folder), 'http://127.0.0.1:7890')
            self.assertEqual(desktop.downloads(self.runtime), (self.root / '下载').resolve() / 'AI 下载')
            self.assertEqual(desktop.deno(self.folder), (moved or self.folder).resolve() / 'runtime' / 'deno.exe')
            self.assertEqual([c.name for c in local_login.site_login(self.runtime, '哔哩哔哩')], ['SESSDATA'])
        instance = SingleInstance(name_for(str(self.folder)))       # 软件和助手靠同一个路径认出对方，不能一边换了一边没换
        self.addCleanup(instance.close)
        self.assertTrue(desktop.app_open(default_runtime_at(self.folder).desktop))
        inner = self.junction(moved / 'cookies')                    # 里面的文件夹另外做成链接的，照旧不认
        self.assertTrue(inner.is_dir())
        with self.assertRaises(Problem):
            local_login.site_login(self.runtime, '哔哩哔哩')

    def test_user_folder_moved_away(self):
        """整个用户文件夹搬到了别的盘：助手照样能用，给 AI 看的位置里也不带真实路径"""
        user = self.root / '用户'
        user.mkdir()
        moved = self.junction(user)
        with mock.patch.object(Path, 'home', return_value=user), mock.patch('app.single_instance.is_standard', return_value=True), \
                mock.patch.dict(os.environ, APPDATA=str(self.folder.parent)):
            runtime = default_runtime()
            self.assertEqual((runtime.home, runtime.desktop), (moved.resolve() / '.link-downloader', self.folder))
            with mock.patch.dict(os.environ):
                runtime.prepare()
            self.assertEqual(Store(runtime).recent()['jobs'], [])
            done = desktop.downloads(runtime) / '下载 - 样品' / '视频.mp4'
            done.parent.mkdir(parents=True)
            done.write_bytes(b'x')
            report, = verify_files([{'path': str(done), '_stamp': identity(done)}])
            self.assertEqual((report['availability'], report['path']),
                             ('available', r'%USERPROFILE%\Downloads\链接解析下载器\AI 下载\下载 - 样品\视频.mp4'))
            self.junction(moved / '.link-downloader')               # 记录自己的文件夹是链接的，照旧不用
            with self.assertRaises(Problem):
                default_runtime().prepare()

    def test_damaged_settings_mean_defaults(self):
        for raw in (b'', b'[]', b'{"ai_login": true', b'{"ai_login": 1}', b'{"ai_login": "true"}', b'\\xff' * 9):
            with self.subTest(raw=raw):
                (self.folder / 'config.json').write_bytes(raw)
                self.assertFalse(desktop.shares_login(self.folder))
                self.assertEqual(desktop.saved_proxy(self.folder), '')
        self.config(ai_login=True)
        self.assertTrue(desktop.shares_login(self.folder))

    def test_places_do_not_depend_on_appdata_redirection(self):
        with mock.patch.dict(os.environ, APPDATA=str(self.folder.parent)):
            isolated = default_runtime()
        self.assertEqual((isolated.home, isolated.desktop), (self.folder / 'ai', self.folder))
        real = os.path.join(os.environ['USERPROFILE'], 'AppData', 'Roaming')
        with mock.patch.dict(os.environ, APPDATA=real), mock.patch('app.single_instance.is_standard', return_value=True):
            normal = default_runtime()
        self.assertNotIn('AppData', str(normal.home))
        self.assertNotIn('AppData', str(normal.chat))
        self.assertNotIn(normal.home, normal.chat.parents)

    def test_youtube_component_must_match_the_apps_record(self):
        self.assertEqual(desktop.js_runtimes(self.runtime), {})
        exe = self.folder / 'runtime' / 'deno.exe'
        exe.parent.mkdir()
        exe.write_bytes(b'sample')
        meta = exe.with_name('runtime.json')
        self.assertIsNone(desktop.deno(self.folder))
        meta.write_text(json.dumps({'deno': {'sha256': hashlib.sha256(b'sample').hexdigest()}}), 'utf-8')
        self.assertEqual(desktop.deno(self.folder), exe)
        exe.write_bytes(b'changed')
        self.assertIsNone(desktop.deno(self.folder))
        self.assertEqual(exe.read_bytes(), b'changed')          # 只是不用，不替软件删
        inspector = Inspector(self.runtime)
        with Reader(inspector, 'YouTube') as reader:
            self.assertFalse(reader.params['js_runtimes'] or reader.params['remote_components'])
        self.assertEqual(inspector.warnings, [desktop.NO_DENO])
        with Reader(Inspector(self.runtime), 'X') as reader:
            self.assertFalse(reader.params['js_runtimes'])

    def test_open_app_is_noticed_and_asked(self):
        self.assertFalse(desktop.app_open(None))
        self.assertFalse(desktop.app_open(self.folder, ask=True))
        instance = SingleInstance(name_for(str(self.folder)))
        try:
            self.assertTrue(desktop.app_open(self.folder))
            self.assertFalse(instance.ai_requested())
            self.assertTrue(desktop.app_open(self.folder, ask=True))
            self.assertTrue(instance.ai_requested())
            self.assertFalse(instance.ai_requested())
            other = self.root / 'roaming2' / 'VideoDownloader'
            self.assertFalse(desktop.app_open(other))
            with ThreadPoolExecutor(1) as again:         # 又点了一次软件图标：不能把请求抢走
                second = again.submit(SingleInstance, name_for(str(self.folder))).result(5)
                self.assertFalse(second.primary)
                self.assertTrue(desktop.app_open(self.folder, ask=True))
                self.assertFalse(second.ai_requested())
                self.assertTrue(instance.ai_requested())
                again.submit(second.close).result(5)
        finally:
            instance.close()
        self.assertFalse(desktop.app_open(self.folder))


@skipUnless(os.environ.get('LD_DENO'), '没有给出 LD_DENO（deno.exe 的位置）')
class RealDeno(TestCase):
    def test_component_runs_without_permissions(self):
        from yt_dlp.extractor.youtube.jsc._builtin.deno import DenoJCP
        flags = DenoJCP._DENO_BASE_OPTIONS
        self.assertTrue({'--no-prompt', '--no-remote', '--no-config'} <= set(flags))
        self.assertFalse(any('allow-' in flag for flag in flags))
        script = b"""
        for (const name of ["env", "read", "write", "net", "run", "ffi"]) {
            if ((await Deno.permissions.query({name})).state === "granted") Deno.exit(5);
        }
        console.log(7 * 9);
        """
        with tempfile.TemporaryDirectory() as d:
            result = subprocess.run([os.environ['LD_DENO'], 'run', *flags, '--no-npm', '--cached-only', '-'], cwd=d,
                                    env=dict(os.environ, DENO_DIR=d, DENO_NO_UPDATE_CHECK='1'),
                                    input=script, capture_output=True, timeout=20, creationflags=NO_WINDOW)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, b'63'))


class Formats(TestCase):
    def test_storyboards_and_protected_media_never_become_options(self):
        entry = dict(fragments=[{}], url='https://example.org/photo')
        self.assertEqual(candidates(dict(entry, protocol='mhtml')), [])
        self.assertEqual(candidates(dict(entry, has_drm=True)), [])
        self.assertEqual(parse_timeout('https://example.org/file'), 42)
        self.assertEqual(parse_timeout('https://youtu.be/AAAAAAAAAAA'), 90)
        self.assertEqual(parse_timeout('https://b23.tv/1 https://v.douyin.com/2'), 135)

    def test_the_original_voice_comes_first(self):
        """配了很多种语言的视频：核对的名额有限，先给原声。原来码率低的原声轮不到，最高画质就配上了外语"""
        def video(h):
            return dict(vcodec='h264', acodec='none', height=h, width=h * 16 // 9, tbr=h * 3, url=f'https://v.googlevideo.com/{h}', protocol='https')

        def voice(n, dubs):
            own = n == dubs
            return dict(vcodec='none', acodec='opus', tbr=90 if own else 130 + n, abr=90 if own else 130 + n, protocol='https',
                        url=f'https://a.googlevideo.com/{n}', language_preference=10 if own else -1)
        for dubs in (0, 1, 20):
            formats = [voice(n, dubs) for n in range(dubs + 1)] + [video(h) for h in (144, 240, 360, 480, 720, 1080, 1440, 2160)]
            table, asked = {f['url']: f for f in formats}, []

            def read(url, ref, table=table, asked=asked):
                asked.append(url)
                return [{k: table[url].get(k, 0) for k in ('vcodec', 'acodec', 'width', 'height')} | dict(url=url, duration=9.0, protocol='https', filesize=1)]
            inspector = Inspector(Runtime(Path.cwd(), Path.cwd(), ()))
            inspector.read = read
            item = media_item('多语言', checked_formats(inspector, {'formats': formats}, 'https://www.youtube.com/'), platform='YouTube')
            own = f'https://a.googlevideo.com/{dubs}'
            with self.subTest(dubs=dubs):
                for option in item['options']:
                    if option['kind'] == 'video':
                        self.assertEqual(option['_streams'][-1]['url'], own)
                self.assertEqual(next(o for o in item['options'] if o['kind'] == 'audio')['_streams'][0]['url'], own)
                self.assertEqual(asked[0], own)

    def test_ordered_probes_use_fixed_request_budget(self):
        inspector = Inspector(Runtime(Path.cwd(), Path.cwd(), ()))
        inspector.read = mock.Mock(side_effect=lambda url, ref: [{'height': int(url.split('/')[-1])}])
        formats = [dict(height=i, url=f'https://media.googlevideo.com/{i}', protocol='https')
                   for i in range(1, 29)]
        values = checked_formats(inspector, {'formats': formats}, 'https://www.youtube.com/')
        self.assertEqual(inspector.read.call_count, 18)
        self.assertEqual([s['height'] for s in values], list(range(28, 10, -1)))
        self.assertTrue(inspector.warnings)
