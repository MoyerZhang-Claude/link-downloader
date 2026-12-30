"""清晰度、分段、字幕和片段。"""
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
from testkit import PROGRAMS, needs, needs_program, net_drive, unplugged, BRIDGE
from app import core, fastdl
from app.config import exe_name
from .support import core_settings
from . import _TMP


class IwaraQualityTest(unittest.TestCase):
    """Source 与 preview 都没写分辨率，顺序和大小都不能决定哪条是原画。"""

    def setUp(self):
        from unittest import mock
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import android_bridge as b
        self.b = b
        self.enterContext(mock.patch.multiple(b, _core=core, _codec_pref='compat', _show_hdr=True, _history=mock.Mock(lookup=lambda *_: [])))

    @staticmethod
    def info(*ids):
        levels = ['preview', '360', '540', 'Source']
        return dict(id='test', title='t', extractor_key='Iwara', formats=[
            dict(format_id=fid, height=int(fid) if fid.isdigit() else None, quality=levels.index(fid),
                 ext='mp4', url=f'https://media.example.invalid/{fid}.mp4') for fid in ids or levels])

    def both(self, info):
        return core.build_options(info), self.b._phone_options(info)[1]

    def test_order(self):
        from itertools import permutations
        # 覆盖两组实测顺序 360、540、Source、preview 和 Source、540、360、preview。
        want = [('Source', '原画', 0), ('540', '540p', 540), ('360', '360p', 360), ('preview', '预览', 0)]
        failures = []
        for order in permutations(['preview', '360', '540', 'Source']):
            info = self.info(*order)
            for platform, opts in zip(('pc', 'phone'), self.both(info)):
                videos = [(o.format, o.tag, o.res) for o in opts if o.kind == 'video']
                summary = core.short_summary(info, opts)
                if videos != want or summary != '最高 原画':
                    failures.append((platform, order, videos, summary))
        self.assertFalse(failures, f'{len(failures)}/48 选项或摘要有误：{failures[:1]}')

    def test_not_the_original_after_all(self):
        """原画那一档列着的是 1080p，后来才知道作者传的是 4K：卡片上那句「最高」和菜单里一样，不说它是原画。存下来的叫法照旧"""
        f = dict(format_id='default', width=1920, height=1080, format_note='原画', ext='mp4', vcodec='h264', acodec='aac', url='https://media.example.invalid/1')
        for why, said in ((None, '最高 原画1080p'), ('timeout', '最高 1080p')):
            info = dict(id='1', title='t', extractor_key='DouyinShare', formats=[dict(f, vd_unconfirmed=why)])
            for opts in self.both(info):
                self.assertEqual((core.short_summary(info, opts), opts[0].tag), (said, '原画1080p'))

    def test_without_source(self):
        for info in (self.info('preview', '540', '360'), self.info('360', '540', 'preview')):
            for height in (None, 540):
                next(f for f in info['formats'] if f['format_id'] == 'preview').update(height=height, tbr=9999)
                for opts in self.both(info):
                    self.assertEqual([o.format for o in opts if o.kind == 'video'], ['540', '360', 'preview'])
                    self.assertEqual(core.short_summary(info, opts), '最高 540p')

    def test_webm_and_audio(self):
        from unittest.mock import patch
        self.enterContext(patch.object(self.b, '_media_caps', types.SimpleNamespace(container_for=lambda *args: 'webm')))
        for fid in ('Source', '540', 'preview'):
            info = self.info()
            next(f for f in info['formats'] if f['format_id'] == fid).update(vcodec='vp09', acodec='none', ext='webm')
            info['formats'].append(dict(format_id='opus', vcodec='none', acodec='opus', ext='webm'))
            for opts in self.both(info):
                self.assertEqual([o.streams[0][0] for o in opts if o.kind == 'video'], ['Source', '540', '360', 'preview'])
                self.assertIn(fid + '+opus', [o.format for o in opts])

    def test_source_tied_with_webm(self):
        from unittest.mock import patch
        self.enterContext(patch.object(self.b, '_media_caps', types.SimpleNamespace(container_for=lambda *args: 'webm')))
        for webm in ('Source', '540'):
            for height, want in [(540, ['Source', '540', '360', 'preview']),
                                 (360, ['540', 'Source', '360', 'preview'])]:
                with self.subTest(webm=webm, height=height):
                    info = self.info()
                    info['formats'][-1]['height'] = height
                    next(f for f in info['formats'] if f['format_id'] == webm).update(vcodec='vp09', acodec='none', ext='webm')
                    info['formats'].append(dict(format_id='opus', vcodec='none', acodec='opus', ext='webm'))
                    for opts in self.both(info):
                        self.assertEqual([o.streams[0][0] for o in opts if o.kind == 'video'], want)

    def test_hdr(self):
        info = self.info()
        info['formats'][-1]['dynamic_range'] = 'HDR10'
        for opts in self.both(info):
            self.assertEqual(opts[0].label.split(' · ')[0], '原画 HDR')
        self.b._show_hdr = False
        for opts in (core.build_options(info, hdr=False), self.b._phone_options(info)[1]):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['540', '360', 'preview'])
        info['formats'] = info['formats'][-1:]          # 只有 HDR 的：一行也不列，照实说只有 HDR。原来写成「默认」，悄悄下成 HDR
        alone = {**info, **info['formats'][0], 'formats': None}         # 只有一个地址、没有分档的也一样
        for info in (info, alone):
            for opts in (core.build_options(info, hdr=False), self.b._phone_options(info)[1]):
                self.assertEqual((opts, core.needs_hdr(info, opts, False)), ([], True))
        self.assertEqual([o.kind for o in core.build_options(alone)][:1], ['video'])
        sound = {'format_id': 'a', 'url': 'https://example.invalid/a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 128}
        for info in (alone, {**alone, 'formats': [{**alone, 'acodec': 'none'}, sound]}):          # 列着的时候才关掉的，照旧列着：声音单独放的，原来只剩下声音
            video = types.SimpleNamespace(info=info, options=core.build_options(info))
            was = video.options
            core.relist(video, types.SimpleNamespace(codec_preference='compat', show_hdr=False))
            self.assertIs(video.options, was)

    @needs('PySide6')
    def test_presets(self):
        from app.results_page import ResultsPage
        settings = types.SimpleNamespace(save_data=False)
        for info, preset, want in [(self.info(), 'best', 'Source'), (self.info(), 540, '540'), (self.info(), 480, '360'),
                                   (self.info('Source', '540', 'preview'), 360, '540'),
                                   (self.info('Source', 'preview'), 720, 'Source')]:
            opts = core.build_options(info)
            picked = []
            combo = types.SimpleNamespace(count=lambda: len(opts), itemData=opts.__getitem__, setCurrentIndex=picked.append)
            ResultsPage._apply_preset(types.SimpleNamespace(_preset_value=lambda: preset, settings=settings), types.SimpleNamespace(combo=combo))
            self.assertEqual(opts[picked[0]].format, want, preset)
        # 都比要的高：最低那一档里最普通的那一行（菜单里的最后一行），不是最大的原画、60 帧、HDR
        one = {'url': 'https://example.invalid/v', 'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac', 'width': 1920, 'height': 1080, 'filesize': 300}
        opts = core.build_options({'extractor_key': 'DouyinShare', 'formats': [{**one, 'format_id': 'original', 'format_note': '原画', 'fps': 30}, {**one, 'format_id': '1080p60-h264', 'fps': 60},
                                                                              {**one, 'format_id': '2160p-h265', 'width': 3840, 'height': 2160, 'vcodec': 'h265'}]})
        self.assertEqual([o.format for o in opts if o.kind == 'video'], ['2160p-h265', 'original', '1080p60-h264'])
        combo = types.SimpleNamespace(count=lambda: len(opts), itemData=opts.__getitem__, setCurrentIndex=picked.append)
        ResultsPage._apply_preset(types.SimpleNamespace(_preset_value=lambda: 720, settings=settings), types.SimpleNamespace(combo=combo))
        self.assertEqual(opts[picked[-1]].format, '1080p60-h264')
        opts = core.build_options({'extractor_key': 'Youtube', 'formats': [{**one, 'format_id': 'plain', 'fps': 30}, {**one, 'format_id': 'fast', 'fps': 60},
                                                                          {**one, 'format_id': 'hdr', 'fps': 60, 'dynamic_range': 'HDR10'}]})
        self.assertEqual([o.format for o in opts if o.kind == 'video'], ['hdr', 'fast', 'plain'])
        ResultsPage._apply_preset(types.SimpleNamespace(_preset_value=lambda: 480, settings=settings), types.SimpleNamespace(combo=combo))
        self.assertEqual(opts[picked[-1]].format, 'plain')

    def test_audio(self):
        info = self.info()
        for i, f in enumerate(info['formats']):
            f.update(filesize=i+1, acodec='aac')
        for opts in self.both(info):
            self.assertEqual({o.format for o in opts if o.kind == 'audio'}, {'360'})

    def test_phone_retry(self):
        info = self.info()
        for f in info['formats']:
            f['format_note'] = f['format_id']
        opts = self.b._phone_options(info)[1]
        by_id = {o.format: o for o in opts if o.kind == 'video'}
        self.assertNotIn(by_id['preview'], self.b._fallback_options(opts, by_id['Source']))
        self.assertFalse(self.b._fallback_options(opts, by_id['preview']))

    def test_requests_and_reopen(self):
        from unittest import mock
        from app.core import direct_media
        from bridge_resume import _signature
        info = self.info()
        other = self.info('Source', '540', '360', 'preview')
        b = self.b
        result = b._video_result(info, 'unused', None, core._Logger(), probe=False)
        self.addCleanup(b.release_result, result['key'])
        desktop = core.build_options(info)
        fresh = b._phone_options(other)[1]
        cb = mock.Mock(is_cancelled=lambda: False)
        for index, fid in enumerate(['Source', '540', '360', 'preview']):
            item = result['options'][index]
            self.assertEqual(item.get('preview', False), fid == 'preview')
            self.assertEqual(direct_media._format(info, desktop[index])['format_id'], fid)
            old = core.QualityOption(fid, fid, fid, 'video', res=int(fid) if fid.isdigit() else 0, streams=[(fid, 0)])
            self.assertEqual(b._choice(old), item['choice'])
            self.assertEqual(_signature(info, old), _signature(other, fresh[index]))
            with tempfile.TemporaryDirectory(dir=_TMP) as dest, mock.patch.object(
                    b, '_download_option', return_value=(['video.mp4'], [])) as request:
                reply = json.loads(b.download(result['key'], item['choice'], dest, cb, want_subs=False))
                self.assertEqual(request.call_args.args[1].streams[0][0], fid)
                self.assertEqual(reply['choice'], item['choice'])

    @needs('yt_dlp')
    def test_old_tasks(self):
        from unittest import mock
        from app import task_store
        from app.history import History, video_key
        b = self.b
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        self.enterContext(mock.patch.object(b, '_history', history))
        url = 'https://media.example.invalid/test'
        info = dict(self.info('360', '540', 'Source', 'preview'), webpage_url=url)
        other = dict(self.info('Source', '540', '360', 'preview'), webpage_url=url)
        history.add_parse('video', video_key(info), 't', '', '', url)
        parsed = self.enterContext(mock.patch.object(core, 'extract', return_value=other))
        cb = mock.Mock(is_cancelled=lambda: False)
        dest = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        work = self.enterContext(tempfile.TemporaryDirectory(dir=_TMP))
        self.enterContext(mock.patch.object(task_store, 'PATH', os.path.join(dest, 'tasks.json')))
        core.yt()
        for fid in ('Source', '540', 'preview'):
            opt = core.QualityOption(fid, fid, fid, 'video', res=540 if fid == '540' else 0, streams=[(fid, 0)])
            video = core.ParsedVideo(url=url, info=info, title='t', platform='Iwara', duration=1, uploader='', options=[opt])
            task = core.DownloadTask(video, opt, dest)
            task.status = core.PAUSED
            saved = task_store._snapshot([task])
            saved[0]['option'].pop('variant', None)
            with open(task_store.PATH, 'w', encoding='utf8') as out:
                json.dump(saved, out)
            restored, = task_store.load()
            params = core.DownloadManager(core_settings, None, None)._build_opts(restored, core._Logger())
            with core.new_ydl(dict(params, quiet=True, check_formats=False)) as ydl:
                selected = ydl.process_video_result(dict(other, formats=[dict(f) for f in other['formats']]), download=False)
            self.assertEqual(selected['format_id'], fid)
            key = b.results.remember((info, [opt]))
            self.addCleanup(b.release_result, key)
            token = b.video_resume_token(key, b._choice(opt))
            parsed.return_value = other
            back = json.loads(b.video_resume(token, work, cb))
            self.assertIn('key', back)
            self.addCleanup(b.release_result, back['key'])
            self.assertEqual(back['choice'], b._choice(opt))
            self.assertFalse(back['restart'])
            parsed.return_value = dict(other, formats=[f for f in other['formats'] if f['format_id'] != fid])
            self.assertIn('error', json.loads(b.video_resume(token, work, cb)))

    def test_official_tiers_and_hdr(self):
        def video(fid, q, title, dr):
            return dict(format_id=fid, quality=q, format=title, ext='mp4', height=1080, vcodec='avc1', dynamic_range=dr)
        info = dict(extractor_key='BiliBili', formats=[video('Source', 80, '1080P', 'SDR'),
                    video('hd', 112, '1080P 高码率', 'SDR'), video('hdr', 125, 'HDR 真彩', 'HDR10')])
        for opts in self.both(info):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['hdr', 'hd', 'Source'])
            self.assertEqual(opts[2].tag, '1080P')
        self.b._show_hdr = False
        for opts in (core.build_options(info, hdr=False), self.b._phone_options(info)[1]):
            self.assertEqual([o.format for o in opts if o.kind == 'video'], ['hd', 'Source'])


class QualityPreferenceTest(unittest.TestCase):
    """默认和批量都用实际信息，不能从显示文字或列表顺序猜码率。"""

    @staticmethod
    def info(res=1080):
        one = dict(url='https://example.invalid/test', ext='mp4', vcodec='h264', acodec='aac', width=res, height=res * 16 // 9)
        return {'extractor_key': 'DouyinShare', 'formats': [
            dict(one, format_id='normal', tbr=2900, filesize=40_000_000),
            dict(one, format_id='original', format_note='原画', tbr=17600, filesize=243_000_000)]}

    @staticmethod
    def v(res, size, original=False, **kw):
        return core.QualityOption('不靠字样辨别', '原画', str(size), 'video', res=res, size=size, original=original, **kw)

    def test_high_and_normal_are_separate_on_both_platforms(self):
        self.enterContext(mock.patch.object(sys, 'path', [BRIDGE, *sys.path]))
        import bridge_formats as phone
        self.enterContext(mock.patch.multiple(phone.bridge, _core=core, _show_hdr=True))
        for res in (2160, 1440, 1080, 720):
            info = self.info(res)
            for codec in ('compat', 'quality', 'best', 'h265'):
                data, mobile = phone._phone_options(info, codec=codec)
                for opts in (core.build_options(info, codec), mobile):
                    videos = [o for o in opts if o.kind == 'video']
                    self.assertEqual([(res, True), (res, False)], [(o.res, o.original) for o in videos])
                    for save, fid in ((False, 'original'), (True, 'normal')):
                        for cap in (0, res, res * 2):
                            self.assertEqual(fid, opts[core.pick_by_preference(opts, cap, save)].format)
                rows = [r for r in phone._option_rows(data, mobile) if r['kind'] == 'video']
                self.assertEqual([True, False], [r['original'] for r in rows])
                self.assertNotEqual(rows[0]['choice'], rows[1]['choice'])

    def test_save_data_never_reduces_resolution_or_changes_unmarked_order(self):
        v, pick = self.v, core.pick_by_preference
        mixed = [v(2160, 800, True), v(1080, 90, True), v(1080, 220, True),
                 v(720, 48), v(720, 21), v(360, 4), v(1080, 2, variant='preview')]
        for save in (True, False):
            for cap, wanted in ((0, 0), (2160, 0), (1440, 1), (1080, 1), (720, 3), (480, 5), (240, 5)):
                self.assertEqual(wanted, pick(mixed, cap, save), (cap, save))
            self.assertEqual(0, pick([v(1080, 70, True), v(720, 14)], 0, save))
            self.assertEqual(0, pick([v(1080, 0), v(1080, 22)], 1080, save))
            self.assertEqual(0, pick([v(1080, 70, True), v(720, 14, True)], 1080, save))
            self.assertEqual(0, pick([v(0, 200, True, variant='source'), v(720, 20)], 0, save))
        group = [v(1080, 20), v(1080, 12, True), v(1080, 80, True), v(1080, 5)]
        self.assertEqual(1, pick(group, 1080, False))
        self.assertEqual(0, pick(group, 1080, True))

    def test_structured_high_bitrate_and_unconfirmed(self):
        info = self.info()
        info['formats'][1]['vd_unconfirmed'] = 'timeout'
        self.assertFalse(any(o.original for o in core.build_options(info)))
        info = self.info()
        info['extractor_key'] = 'BiliBili'
        for f, qn in zip(info['formats'], (80, 112)):
            f.update(quality=qn, format='1080P', format_note=None)
        opts = [o for o in core.build_options(info) if o.kind == 'video']
        self.assertEqual([(False, True), (False, False)], [(o.original, o.premium) for o in opts])
        self.assertEqual(1, core.pick_by_preference(opts, 1080, True))
        self.assertEqual(0, core.pick_by_preference(opts, 1080, False))
        info = self.info()
        info['extractor_key'] = 'Youtube'
        info['formats'][1].update(format_note='1080p Premium', source_preference=99)
        opts = [o for o in core.build_options(info) if o.kind == 'video']
        self.assertEqual([True, False], [o.premium for o in opts])
        self.assertEqual(1, core.pick_by_preference(opts, 1080, True))

    def test_preference_with_estimated_rates(self):
        info = self.info()
        info['duration'] = 179.6
        for f, mb in zip(info['formats'], (44.7, 377.2)):
            f.update(filesize=int(mb * 1048576), tbr=None)
        opts = core.build_options(info)
        self.assertIn('2.1 Mbps', opts[1].label)
        self.assertIn('17.6 Mbps', opts[0].label)
        for cap in (0, 1080, 2160):
            self.assertEqual([1, 0], [core.pick_by_preference(opts, cap, save) for save in (True, False)], cap)


class CodecPreferenceTest(unittest.TestCase):
    """同一清晰度有几种编码时选哪个：兼容 / 体积 / 画质 / 指定编码，电脑版和手机版一致（2-8）"""

    @staticmethod
    def info():
        def v(fid, codec, h, tbr, proto='https'):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': 'mp4', 'vcodec': codec, 'acodec': 'none',
                    'width': h * 16 // 9, 'height': h, 'tbr': tbr, 'protocol': proto}

        def a(fid, codec, ext, abr):
            return {'format_id': fid, 'url': 'https://x/' + fid, 'ext': ext, 'vcodec': 'none', 'acodec': codec, 'abr': abr,
                    'protocol': 'https'}
        return {'id': '1', 'duration': 100, 'formats': [
            a('m4a', 'mp4a.40.2', 'm4a', 129), a('opus', 'opus', 'webm', 140),
            v('h720', 'avc1.64', 720, 2000), v('v720', 'vp09.00', 720, 1500),
            v('h1080', 'avc1.64', 1080, 4000), v('v1080', 'vp09.00', 1080, 2500), v('a1080', 'av01.0', 1080, 1800),
            v('hls1080', 'avc1.64', 1080, 4300, 'm3u8_native'),          # 和 h1080 是同一个版本，列表里写的码率高一点
            v('premium', 'vp09.00', 1080, 6000, 'm3u8_native'),          # YouTube 的「1080p 高码率版」只有 HLS
            v('v2160', 'vp09.00', 2160, 18000), v('a2160', 'av01.0', 2160, 12000)]}

    def picks(self, options):
        return [o.streams[0][0] for o in options if o.kind == 'video']

    def test_desktop(self):
        info = self.info()
        for pref, want in {'compat': ['v2160', 'h1080', 'h720'],
                           'quality': ['a2160', 'a1080', 'v720'],
                           'best': ['v2160', 'premium', 'h720'],
                           'h264': ['v2160', 'h1080', 'h720'],           # 4K 没有 H.264：按兼容优先选
                           'h265': ['v2160', 'h1080', 'h720'],           # 这个视频没有 H.265
                           'av1': ['a2160', 'a1080', 'h720'],
                           'vp9': ['v2160', 'v1080', 'v720']}.items():
            self.assertEqual(self.picks(core.build_options(info, pref)), want, pref)
        # 没有高码率版时，画质优先不会为了虚高一点的码率去选 HLS
        info['formats'] = [f for f in info['formats'] if f['format_id'] != 'premium']
        self.assertEqual(self.picks(core.build_options(info, 'best')), ['v2160', 'h1080', 'h720'])
        # 有的格式不知道码率：没法比，直链优先
        next(f for f in info['formats'] if f['format_id'] == 'h1080')['tbr'] = None
        self.assertEqual(self.picks(core.build_options(info, 'best'))[1], 'v1080')

    def test_every_setting_is_known(self):
        from app.config import CODEC_PREFERENCES
        self.assertEqual(set(CODEC_PREFERENCES), set(core.CODEC_PREFS))

    def test_phone(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b

        class Caps:                             # 安卓 14 以上的手机：AV1 能装进 MP4，VP9 只能存成 WebM
            @staticmethod
            def container_for(codec, w, h, fps, hdr):
                return {'av1': 'mp4', 'vp9': 'webm'}[codec]

        saved = (b._core, b._media_caps, b._codec_pref)
        b._core, b._media_caps = core, Caps
        try:
            for pref, want in {'compat': ['a2160', 'v2160', 'h1080', 'h720'],
                               'quality': ['a2160', 'v2160', 'a1080', 'v720', 'h720'],
                               'best': ['v2160', 'a2160', 'premium', 'h1080', 'h720'],
                               'av1': ['a2160', 'v2160', 'a1080', 'h720'],
                               'vp9': ['v2160', 'a2160', 'v1080', 'h1080', 'v720', 'h720'],
                               '不认识的': ['a2160', 'v2160', 'h1080', 'h720']}.items():
                b.set_codec_pref(pref)
                info, options = b._phone_options(self.info())
                self.assertEqual(self.picks(options), want, pref)
                from bridge_formats import _option_rows
                rows = _option_rows(info, options)
                for res in (2160, 1080, 720):
                    choices = [r for r in rows if r['kind'] == 'video' and r['res'] == res]
                    for save in (False, True):
                        self.assertEqual(choices[0]['label'], options[core.pick_by_preference(options, res, save)].label)
                for o in options:                   # VP9 配 Opus 存成 WebM，其余配 AAC
                    if o.kind == 'video':
                        self.assertEqual(o.streams[1][0], 'opus' if 'VP9' in o.label else 'm4a', o.label)
        finally:
            b._core, b._media_caps, b._codec_pref = saved


class SeparateHlsAudioTest(unittest.TestCase):
    """HLS 把声音单独放、又没写编码：要和画面合并，不能下出没有声音的视频"""

    INFO = {'id': '1', 'title': 't', 'duration': 60, 'extractor_key': 'Generic', 'formats': [
        {'format_id': 'aud1', 'url': 'a1', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'aud2', 'url': 'a2', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'none', 'acodec': None, 'language': 'en'},
        {'format_id': 'v720', 'url': 'v', 'ext': 'mp4', 'protocol': 'm3u8_native', 'vcodec': 'avc1.64001f', 'acodec': 'none', 'width': 1280, 'height': 720, 'tbr': 2000},
    ]}

    def test_merge(self):
        o = core.build_options(self.INFO)
        self.assertEqual(o[0].format, 'v720+aud2')
        self.assertNotIn('无音轨', o[0].label)
        self.assertEqual([x.label for x in o[1:]], ['仅音频 · 原始音轨 · MP4 · 约 938 KB', '仅音频 · 转为 MP3'])
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        saved, b._core = b._core, core
        try:
            phone = b._phone_options(self.INFO)[1]
            self.assertEqual([(x.kind, x.convert, [fid for fid, _ in x.streams]) for x in phone], [
                ('video', '', ['v720', 'aud2']),
                ('audio', '', ['aud2']),
                ('audio', 'mp3', ['aud2']),
            ])
        finally:
            b._core = saved

    def test_later_is_better_without_rate(self):
        """YouTube 的 233（低）、234（高）都没写码率：选后面的"""
        fs = [dict(f) for f in self.INFO['formats']]
        fs[0]['format_id'], fs[1]['format_id'] = '233', '234'
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+234')
        # 有写明编码和码率的 AAC 时还是选它
        fs.insert(2, {'format_id': '140', 'url': 'a', 'ext': 'm4a', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'abr': 129, 'language': 'en'})
        self.assertEqual(core.build_options({**self.INFO, 'formats': fs})[0].format, 'v720+140')

    @needs('yt_dlp')
    def test_codec_from_master(self):
        """苹果的例子：aud1 是 AAC、aud2 是 AC-3、aud3 是 E-AC-3，yt-dlp 都没写编码"""
        master = '\n'.join(['#EXTM3U', *(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud{i}",NAME="English",DEFAULT=YES,URI="a{i}/prog.m3u8"' for i in (1, 2, 3)),
                            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="sub1",NAME="English",URI="s1/prog.m3u8"',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,mp4a.40.2",RESOLUTION=960x540,AUDIO="aud1",SUBTITLES="sub1"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ac-3",RESOLUTION=960x540,AUDIO="aud2"', 'v5/prog.m3u8',
                            '#EXT-X-STREAM-INF:BANDWIDTH=2,CODECS="avc1.640020,ec-3",RESOLUTION=960x540,AUDIO="aud3"', 'v5/prog.m3u8'])
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                return types.SimpleNamespace(url='https://cdn.x/m/master.m3u8', read=lambda: master.encode())       # 跳转过：按跳转后的地址拼

            def write_debug(self, msg):
                raise AssertionError(msg)

        def info():
            return {'formats': [*({'format_id': f'aud{i}', 'vcodec': 'none', 'acodec': None, 'ext': 'mp4', 'protocol': 'm3u8_native',
                                   'url': f'https://cdn.x/m/a{i}/prog.m3u8', 'manifest_url': 'https://x/master.m3u8'} for i in (1, 3, 2)),
                                {'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'ext': 'mp4', 'protocol': 'm3u8_native', 'height': 540, 'width': 960,
                                 'url': 'https://cdn.x/m/v5/prog.m3u8'}], 'duration': 10}
        got = core.name_hls_audio(Ydl(), info())
        self.assertEqual({f['format_id']: f['acodec'] for f in got['formats'][:3]}, {'aud1': 'mp4a.40.2', 'aud2': 'ac-3', 'aud3': 'ec-3'})
        self.assertEqual((core.build_options(got)[0].format, asked), ('v+aud1', ['https://x/master.m3u8']))
        known = info()
        known['formats'].append({'format_id': '140', 'vcodec': 'none', 'acodec': 'mp4a.40.2', 'ext': 'm4a', 'url': 'u'})
        core.name_hls_audio(Ydl(), known)
        core.name_hls_audio(Ydl(), {'formats': [{'format_id': 'h', 'vcodec': 'avc1', 'acodec': 'mp4a', 'ext': 'mp4', 'url': 'u'}]})
        core.name_hls_audio(Ydl(), {'_type': 'playlist', 'entries': []})
        self.assertEqual(len(asked), 1)                 # 有写明编码的声音、或者没有单独的声音：不多读

    def test_strip_id3(self):
        from app import fragfix
        tag = b'ID3\x03\x00\x00\x00\x00\x00\x0fPRIV\x00\x00\x00\x05\x00\x00owner'
        self.assertEqual(len(tag), 25)
        aac = [b'\xff\xf1' + bytes([i]) * 500 + b'ID3 not a tag' + b'x' * 30 for i in range(3)]
        path = os.path.join(_TMP, 'packed.aac')
        with open(path, 'wb') as f:
            f.write(b''.join(tag + a for a in aac) + tag)
        self.assertEqual(fragfix.strip_id3(path), 4)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), b''.join(aac))
        self.assertEqual(fragfix.strip_id3(path), 0)            # 没有标签的不动
        self.assertFalse(os.path.exists(path + '.noid3'))
        with open(path, 'wb') as f:
            f.write(tag + b'not audio')                         # 后面不是声音：不动
        self.assertEqual(fragfix.strip_id3(path), 0)

    def test_storyboards_are_not_audio(self):
        self.assertFalse(core._is_audio({'vcodec': 'none', 'acodec': 'none', 'ext': 'mhtml'}))
        self.assertFalse(core._is_audio({'vcodec': 'none', 'ext': 'jpg'}))
        self.assertTrue(core._is_audio({'vcodec': 'none', 'acodec': 'opus', 'ext': 'webm'}))


class HlsSubsTest(unittest.TestCase):
    """片头和正片拼在一起的 HLS 字幕（TED）：时间要加上片头的长度，第一句不能和占位的空字幕粘在一起"""

    LIST = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:4', '#EXT-X-PLAYLIST-TYPE:VOD', '#EXTINF:3.5040,', 'en.vtt?segment=-2', '#EXT-X-DISCONTINUITY',
                      '#EXTINF:30.0,', 'en.vtt?segment=0', '#EXTINF:30.0,', 'en.vtt?segment=1', '#EXT-X-ENDLIST'])
    SEGS = {'en.vtt?segment=-2': 'WEBVTT\n\n00:00:00.000 --> 00:00:00.001\n\xa0',
            'en.vtt?segment=0': 'WEBVTT\n\n00:00:02.103 --> 00:00:04.678\nGood <c.x>morning</c>.\nHow &amp; <i>are</i> you?\n\n'
                                '00:29.000 --> 00:31.500 align:start\nacross',
            'en.vtt?segment=1': 'WEBVTT\r\n\r\n00:29.000 --> 00:31.500 align:start\r\nacross\r\n\r\n00:00:40.000 --> 00:00:41.000\r\nend\r\n'}

    def test_join(self):
        text = core._hls_srt(self.LIST, self.SEGS.__getitem__, True)
        self.assertEqual(text, '1\n00:00:05,607 --> 00:00:08,182\nGood morning.\nHow & <i>are</i> you?\n\n'
                               '2\n00:00:32,504 --> 00:00:35,004\nacross\n\n3\n00:00:43,504 --> 00:00:44,504\nend\n\n')
        self.assertIn('1\n00:00:02,103 --> 00:00:04,678\n', core._hls_srt(self.LIST, self.SEGS.__getitem__, False))       # 直链没有片头

    def test_left_alone(self):
        self.assertIsNone(core._hls_srt(self.LIST.replace('#EXT-X-DISCONTINUITY\n', ''), self.SEGS.__getitem__, True))
        stamped = {k: v.replace('WEBVTT', 'WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:900000,LOCAL:00:00:00.000') for k, v in self.SEGS.items()}
        self.assertIsNone(core._hls_srt(self.LIST, stamped.__getitem__, True))          # 自己写了时间对照的：yt-dlp 能处理

    @needs('yt_dlp')
    def test_replace_in_info(self):
        info = {'formats': [{'format_id': 'v', 'protocol': 'm3u8_native'}, {'format_id': 'd', 'protocol': 'https'}],
                'subtitles': {'en': [{'ext': 'vtt', 'protocol': 'm3u8_native', 'url': 'https://x/a/en.m3u8?z=1'}],
                              'fr': [{'ext': 'vtt', 'url': 'https://x/fr.vtt'}]}}
        asked = []

        class Ydl:
            def urlopen(self, req):
                asked.append(req.url)
                body = HlsSubsTest.LIST if 'm3u8' in req.url else HlsSubsTest.SEGS[req.url.rsplit('/', 1)[1]]
                return types.SimpleNamespace(read=lambda: body.encode())

            def write_debug(self, msg):
                raise AssertionError(msg)

        def opt(fid):
            return core.QualityOption('', '', fid, 'video', streams=[(fid, 0)])
        new = core.fix_hls_subs(Ydl(), info, ['en', 'fr', 'de'], opt('v'))
        self.assertIn('00:00:05,607', new['subtitles']['en'][0]['data'])
        self.assertEqual((new['subtitles']['en'][0]['ext'], new['subtitles']['fr']), ('srt', info['subtitles']['fr']))
        self.assertIn('https://x/a/en.vtt?segment=0', asked)
        self.assertIn('00:00:02,103', core.fix_hls_subs(Ydl(), info, ['en'], opt('d'))['subtitles']['en'][0]['data'])
        self.assertIs(core.fix_hls_subs(Ydl(), info, ['fr'], opt('v')), info)


class ClipTest(unittest.TestCase):
    """安卓「只下一段」（2-2）：裁分片列表、按需读取"""

    M3U8 = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:6', '#EXT-X-TARGETDURATION:6', '#EXT-X-MEDIA-SEQUENCE:10', '#EXT-X-PLAYLIST-TYPE:VOD',
                      '#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-KEY:METHOD=AES-128,URI="k1"', '#EXT-X-MAP:URI="init.mp4"',
                      *(x for i in range(10) for x in (
                          *(['#EXT-X-KEY:METHOD=AES-128,URI="k2"'] if i == 5 else []),
                          *(['#EXT-X-DISCONTINUITY'] if i == 6 else []), '#EXTINF:6.0,', f'seg{i}.m4s')), '#EXT-X-ENDLIST'])

    def test_m3u8(self):
        from app import clip
        text, offset = clip.trim_m3u8(self.M3U8, 31, 41)            # 第 5、6 片（30～42 秒）
        self.assertEqual(offset, 30.0)
        self.assertEqual([x for x in text.splitlines() if not x.startswith('#')], ['seg5.m4s', 'seg6.m4s'])
        self.assertIn('#EXT-X-MEDIA-SEQUENCE:15', text)             # 没写 IV 的加密分片用序号当 IV，不能变
        self.assertIn('k2', text)
        self.assertNotIn('k1', text)
        self.assertIn('init.mp4', text)
        self.assertLess(text.index('init.mp4'), text.index('seg5'))
        self.assertLess(text.index('DISCONTINUITY'), text.index('seg6'))
        self.assertTrue(text.startswith('#EXTM3U\n'))
        self.assertTrue(text.endswith('#EXT-X-ENDLIST\n'))
        text, offset = clip.trim_m3u8(self.M3U8, 0, 1000)
        self.assertEqual((offset, text.count('.m4s')), (0.0, 10))
        text, offset = clip.trim_m3u8(self.M3U8.replace('#EXT-X-INDEPENDENT-SEGMENTS', '#EXT-X-FOO'), 31, 41)
        self.assertEqual((offset, text.count('.m4s')), (24.0, 3))   # 没说每片都能单独解码：往前多留一片
        self.assertIsNone(clip.trim_m3u8(self.M3U8, 60, 70))        # 超出视频长度
        self.assertIsNone(clip.trim_m3u8(self.M3U8.replace('#EXT-X-ENDLIST', ''), 5, 9))         # 直播中
        self.assertIsNone(clip.trim_m3u8('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n#EXT-X-ENDLIST', 5, 9))

    def test_byterange(self):
        from app import clip
        src = '\n'.join(['#EXTM3U', '#EXT-X-INDEPENDENT-SEGMENTS', '#EXTINF:4,', '#EXT-X-BYTERANGE:100@50', 'a.ts', '#EXTINF:4,',
                         '#EXT-X-BYTERANGE:200', 'a.ts', '#EXTINF:4,', '#EXT-X-BYTERANGE:300', 'a.ts', '#EXT-X-ENDLIST'])
        text, offset = clip.trim_m3u8(src, 8.5, 9)
        self.assertEqual(offset, 8.0)
        self.assertIn('#EXT-X-BYTERANGE:300@350', text)             # 没写起点的接着上一片：裁掉前面的以后要写明白
        self.assertEqual(text.count('a.ts'), 1)

    def test_dash(self):
        from app import clip
        frags = [{'url': 'init'}] + [{'url': f's{i}', 'duration': 5.0} for i in range(6)]
        kept, offset = clip.trim_fragments(frags, 12, 16)
        self.assertEqual(([f['url'] for f in kept], offset), (['init', 's2', 's3'], 10.0))
        self.assertIsNone(clip.trim_fragments([{'url': 'a'}, {'url': 'b'}], 1, 2))
        self.assertIsNone(clip.trim_fragments(None, 1, 2))

    @needs_program('ffmpeg')
    def test_mp4_start(self):
        from app import clip
        ff = PROGRAMS['ffmpeg']
        d = tempfile.mkdtemp(dir=_TMP)
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=25:duration=12', '-g', '25', '-pix_fmt', 'yuv420p',
                        '-f', 'hls', '-hls_time', '3', '-hls_list_size', '0', '-hls_segment_type', 'fmp4', 'v.m3u8'], check=True, cwd=d)
        with open(os.path.join(d, 'v.m3u8'), encoding='utf-8') as f:
            text, offset = clip.trim_m3u8(f.read(), 7, 8)
        self.assertEqual(text.count('.m4s'), 2)                     # 没有 INDEPENDENT-SEGMENTS：多留前一片
        joined = os.path.join(d, 'cut.mp4')
        with open(joined, 'wb') as out:
            for name in ['init.mp4'] + [x for x in text.splitlines() if x.endswith('.m4s')]:
                with open(os.path.join(d, name), 'rb') as f:
                    out.write(f.read())
        self.assertAlmostEqual(clip.mp4_start(joined), offset, places=2)
        self.assertEqual(offset, 3.0)
        self.assertIsNone(clip.mp4_start(os.path.join(d, 'v.m3u8')))

    def test_range_reader(self):
        from app import clip
        data = bytes(range(256)) * 40
        asked = []

        class Resp:
            def __init__(self, status, body, headers):
                self.status, self.body, self.headers = status, body, headers

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            self.assertNotEqual(headers['Range'], 'x')
            if url == 'bad':
                raise OSError('断开了')
            if url == 'whole':
                return Resp(200, data, {})
            a, b = re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()
            a, b = int(a), min(int(b), len(data) - 1)
            return Resp(206, data[a:b + 1], {'Content-Range': f'bytes {a}-{b}/{len(data)}'})

        r = clip.RangeReader(['bad', 'good'], {'Range': 'x', 'User-Agent': 'u'}, urlopen)
        self.assertEqual(r.open(), len(data))
        self.assertEqual(asked, ['bad', 'good'])                    # 一个地址连不上换下一个
        self.assertEqual(r.read(1000, 3000), data[1000:3000])
        self.assertEqual(r.read(len(data) - 10, len(data) + 500), data[-10:])       # 最后一块不满
        with self.assertRaises(fastdl.RangeUnsupported):
            clip.RangeReader(['whole'], {}, urlopen).open()

    def reader(self, answers, **kw):
        """answers：每次请求依次怎么回（'ok'、状态码、异常）；返回 (reader, 请求过的地址, 重试时说的话)"""
        from app import clip
        asked, said = [], []

        class Resp:
            def __init__(self, a, b):
                self.status, self.body = 206, b'x' * (b - a + 1)
                self.headers = {'Content-Range': f'bytes {a}-{b}/5000'}

            def read(self, n):
                out, self.body = self.body[:n], self.body[n:]
                return out

            def close(self):
                pass

        def urlopen(url, headers):
            asked.append(url)
            a = answers.pop(0) if answers else 'ok'
            if a == 'ok' or isinstance(a, dict):
                r = Resp(*(int(x) for x in re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups()))
                vars(r).update(a if a != 'ok' else {})
                return r
            if isinstance(a, int):
                e = OSError(f'HTTP Error {a}')
                e.status = a
                raise e
            raise a

        r = clip.RangeReader(kw.pop('urls', ['u1']), {}, urlopen, on_retry=lambda e, n, total: said.append((str(e), n, total)), **kw)
        r._wait = lambda sec: r._check()                            # 测试不真的等
        return r, asked, said

    @staticmethod
    def tried(r, *at):
        """从这几处各读 100 个字节 → 各读到多少；不行的写错在哪"""
        def one(a):
            try:
                return len(r.read(a, a + 100))
            except Exception as e:  # noqa: BLE001
                return str(e)
        return [one(a) for a in at]

    def test_range_reader_retries(self):
        r, asked, said = self.reader([OSError('断开')] * 9)
        self.assertEqual(self.tried(r, 0), [100])                   # 断网一阵子：第 10 次连上了
        self.assertEqual((len(asked), said[0], said[-1]), (10, ('断开', 2, 10), ('断开', 10, 10)))
        self.assertIsNone(r.error)
        r, asked, said = self.reader([OSError('断开')] * 20)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((len(asked), str(r.error)), (10, '断开'))
        r, asked, said = self.reader([500] * 20)                    # 一开始服务器就报错：不用试那么多次
        with self.assertRaises(OSError):
            r.open()
        self.assertEqual(len(asked), 3)

    def test_range_reader_remembers_where_it_landed(self):
        """抖音的播放入口每次都转去下载服务器。以前剪一段，每一块都重新问一次入口，一秒几十次，很快就要人机验证"""
        r, asked, _said = self.reader([403, {'url': 'cdn1'}], urls=['old', 'entry'])
        self.assertEqual(r.open(), 5000)
        for a in (0, 1000, 2000):
            self.assertEqual(len(r.read(a, a + 1000)), 1000)
        self.assertEqual(asked, ['old', 'entry', 'cdn1', 'cdn1', 'cdn1'])
        # 转去的也过期了：再问一次入口，后面的直接去新转去的那里，不用重新解析。过期几次都一样
        r, asked, _said = self.reader([{'url': 'cdn1'}, 'ok', 403, {'url': 'cdn2'}, 'ok', 'ok', 403, {'url': 'cdn3'}], urls=['entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 700, 100)]), (5000, [100] * 7))
        self.assertEqual((asked, r._order(r.urls)), (['entry', 'cdn1', 'cdn1', 'entry', 'cdn2', 'cdn2', 'cdn2', 'entry', 'cdn3', 'cdn3'], ['cdn3', 'entry']))
        # 转去的地址只让用一次的网站：每一块都要重新问，不在它那里每次多碰一回钉子。只碰一回看不出来，也许正好那一次没给，换一台再看
        r, asked, _said = self.reader([{'url': 'one1'}, 403, {'url': 'one2'}, 403, {'url': 'one3'}, {'url': 'one4'}, {'url': 'one5'}], urls=['entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in (0, 100, 200, 300)], asked), (5000, [100] * 4, ['entry', 'one1', 'entry', 'one2', 'entry', 'entry', 'entry']))
        # 没有转的，地址还是那几个
        r, asked, _said = self.reader([{'url': 'u1'}], urls=['u1', 'u2'])
        r.open(), r.read(0, 100)
        self.assertEqual((asked, r._order(r.urls)), (['u1', 'u1'], ['u1', 'u2']))
        # 直接去要的断了网，两次也不是人家不给：换了入口问到的那个照样记着
        r, asked, _said = self.reader([{'url': 'cdn1'}, OSError('断开'), {'url': 'cdn2'}, OSError('断开'), {'url': 'cdn3'}], urls=['entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in (0, 100, 200, 300)], asked), (5000, [100] * 4, ['entry', 'cdn1', 'entry', 'cdn2', 'entry', 'cdn3', 'cdn3']))
        # 直接去要给过的，换到的下一台头一回就不给：再换一台，不能从此每一块都问入口
        r, asked, _said = self.reader([{'url': 'cdn1'}, 'ok', 403, {'url': 'cdn2'}, 403, {'url': 'cdn3'}], urls=['entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 500, 100)]), (5000, [100] * 5))
        self.assertEqual(asked, ['entry', 'cdn1', 'cdn1', 'entry', 'cdn2', 'entry', 'cdn3', 'cdn3'])
        # 转去的那台自己每次又转到别处：还问它，别处的说不定只让用一次。它和入口都不给了，重新解析
        r, asked, _said = self.reader([{'url': 'cdn'}, {'url': 'once1'}, {'url': 'once2'}, 403, 403], urls=['entry'], renew=lambda: ['new'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 400, 100)], asked), (5000, [100] * 4, ['entry', 'cdn', 'cdn', 'cdn', 'entry', 'new', 'new']))
        # 换过一台以后，原来那台一直没有反应：不去等它，现在这台和入口都不给了就重新解析。原来等够十次，说剪不了
        r, asked, _said = self.reader([{'url': 'cdn1'}, OSError('没有反应'), {'url': 'cdn2'}, 'ok', 403, 403], urls=['entry'], renew=lambda: ['new'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 300, 100)], asked), (5000, [100] * 3, ['entry', 'cdn1', 'entry', 'cdn2', 'cdn2', 'entry', 'new']))
        # 直接向转去的那台要，回的是一整个文件、一个网页：也算不给，还有入口可以问。原来当成不能只读一段，先下整个视频
        whole = {'status': 200, 'headers': {'Content-Length': '5000'}}
        for urls in (['entry'], ['entry', 'cdn1']):
            r, asked, _said = self.reader([{'url': 'cdn1'}, whole, {'url': 'cdn1'}, whole, {'url': 'cdn1'}], urls=urls)
            self.assertEqual((r.open(), self.tried(r, 0, 100, 200, 300), asked), (5000, [100] * 4, ['entry', 'cdn1', 'entry', 'cdn1', 'entry', 'entry', 'entry']))
        r, asked, _said = self.reader([whole], urls=['cdn1', 'entry'])         # 给的地址就这样的，还是先下整个
        self.assertRaises(fastdl.RangeUnsupported, r.open)
        # 给的头一个就是转去的那台，可是它只认从入口转来的：再碰两回就知道了，不能每一块都先去碰它
        r, asked, _said = self.reader([403, {'url': 'cdn1'}, 403, {'url': 'cdn1'}, 403, *({'url': 'cdn1'} for _ in range(9))], urls=['cdn1', 'entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 400, 100)], asked), (5000, [100] * 4, ['cdn1', 'entry', 'cdn1', 'entry', 'cdn1', 'entry', 'entry', 'entry']))
        # 先前的直接给，后来换到的都不给：接连几台都这样，也不再去碰
        r, asked, _said = self.reader([{'url': 'a'}, 'ok', 403, {'url': 'b'}, 403, {'url': 'c'}, 403, *({'url': 'd'} for _ in range(9))], urls=['entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 600, 100)], asked), (5000, [100] * 6, ['entry', 'a', 'a', 'entry', 'b', 'entry', 'c', 'entry', 'entry', 'entry']))
        # 原来给的地址过期了，不算转去的那台不给
        r, asked, _said = self.reader(['ok', 403, {'url': 'cdn1'}, 403, {'url': 'cdn2'}], urls=['u1', 'entry'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in range(0, 300, 100)], asked), (5000, [100] * 3, ['u1', 'u1', 'entry', 'cdn1', 'entry', 'cdn2']))
        self.assertEqual((len(r.read(300, 400)), asked[-1]), (100, 'cdn2'))
        # 转去的那台没有反应，入口又过期了：再试它一次，还是没有反应就重新解析。原来等上四十几秒，说剪不了
        r, asked, _said = self.reader([{'url': 'cdn1'}, OSError('没有反应'), 403, OSError('没有反应')], urls=['entry'], renew=lambda: ['new'])
        self.assertEqual((r.open(), len(r.read(0, 100)), asked), (5000, 100, ['entry', 'cdn1', 'entry', 'cdn1', 'new']))
        # 转去的那台说太忙：和没有反应不一样，等一会儿再来，不马上又去问一次入口
        for code in (429, 503, 408):
            r, asked, said = self.reader([{'url': 'cdn1'}, code, code, code, {'url': 'cdn2'}], urls=['entry'], renew=lambda: ['new'])
            self.assertEqual((r.open(), len(r.read(0, 100)), asked, len(said)), (5000, 100, ['entry', 'cdn1', 'entry', 'cdn1', 'entry'], 3))
        # 说的是别的（401、400）：不是忙，等也没用。它和入口都不给了就重新解析
        r, asked, said = self.reader([{'url': 'cdn1'}, 401, 403, 401], urls=['entry'], renew=lambda: ['new'])
        self.assertEqual((r.open(), len(r.read(0, 100)), asked, len(said)), (5000, 100, ['entry', 'cdn1', 'entry', 'cdn1', 'new'], 1))
        # 只是断了一下的，不用重新解析
        r, asked, _said = self.reader([{'url': 'cdn1'}, OSError('断开'), 403], urls=['entry'], renew=lambda: ['new'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in (0, 100)], asked), (5000, [100] * 2, ['entry', 'cdn1', 'entry', 'cdn1', 'cdn1']))
        # 转去的正好也在给的那几个地址里：一样直接去
        r, asked, _said = self.reader([{'url': 'cdn1'}], urls=['entry', 'cdn1'])
        self.assertEqual((r.open(), [len(r.read(a, a + 100)) for a in (0, 100)], asked), (5000, [100] * 2, ['entry', 'cdn1', 'cdn1']))

    def test_range_reader_one_fails_while_others_read(self):
        """几条一起读，转去的那台不给其中一条（断了网也是），别的照给，谁先回来都有可能：是能直接去要的，后面照样直接去。原来不给的先回来，就当成不让直接要，剩下的每一块都去问一次播放入口"""
        from app import clip
        for refused_first, code in ((True, 403), (False, 403), (True, None), (False, None)):
            asked, back = [], {100: threading.Event(), 200: threading.Event()}

            def urlopen(url, headers, refused_first=refused_first, code=code):
                a, b = map(int, re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups())
                asked.append(url)
                if url == 'cdn1' and a == (200 if refused_first else 100):
                    self.assertTrue(back[100 if refused_first else 200].wait(10))        # 等另一条读完
                if url == 'cdn1' and a == 100:
                    e = OSError('没给')
                    e.status = code
                    raise e
                body = io.BytesIO(b'x' * (b - a + 1))
                return types.SimpleNamespace(status=206, url=url if url != 'entry' else 'cdn2' if a else 'cdn1', read=body.read, close=body.close, headers={'Content-Range': f'bytes {a}-{b}/5000'})

            def read(a):
                part = r.read(a, a + 100)
                back[a].set()
                return len(part)
            r = clip.RangeReader(['entry'], {}, urlopen)
            r._wait = lambda sec: None
            with self.subTest(refused_first=refused_first, code=code), ThreadPoolExecutor(2) as pool:
                self.assertEqual((r.open(), r._order(r.urls)), (5000, ['cdn1', 'entry']))
                self.assertEqual(list(pool.map(read, (100, 200))), [100, 100])
                self.assertEqual([len(r.read(a, a + 100)) for a in range(300, 800, 100)], [100] * 5)
                self.assertEqual(asked.count('entry'), 2, asked)

    def test_range_reader_refused_together(self):
        """转去的那台过期了，几条一起读的同时碰钉子：只算一回。算成好几回，就当成它不让直接要，后面每一块都去问播放入口"""
        from app import clip
        asked, dead, gate = [], set(), []

        def urlopen(url, headers):
            asked.append(url)
            if gate:
                gate[0].wait(10)            # 四条都问到了，再一起回：转去的那台都说不给，入口都给
            if url in dead:
                e = OSError('HTTP Error 403')
                e.status = 403
                raise e
            a, b = map(int, re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups())
            body = io.BytesIO(b'x' * (b - a + 1))
            return types.SimpleNamespace(status=206, url=f'cdn{len(dead)}' if url == 'entry' else url, read=body.read, close=body.close, headers={'Content-Range': f'bytes {a}-{b}/5000'})
        r = clip.RangeReader(['entry'], {}, urlopen)
        self.assertEqual(r.open(), 5000)
        with ThreadPoolExecutor(4) as pool:
            for n in range(3):
                with self.subTest(n):
                    asked.clear()
                    self.assertEqual((len(r.read(0, 100)), asked), (100, [f'cdn{n}']))
                    dead.add(f'cdn{n}')
                    asked.clear()
                    gate[:] = [threading.Barrier(4)]
                    self.assertEqual([len(x) for x in pool.map(lambda a: r.read(a, a + 100), (0, 100, 200, 300))], [100] * 4)
                    gate.clear()
                    self.assertEqual(asked, [f'cdn{n}'] * 4 + ['entry'] * 4)

    def test_range_reader_any_server(self):
        """入口转去的服务器有各种脾气，地址什么时候过期也说不准，随机走几千遍：读到的内容总是对的，入口、现在转去的那台有一个给得出来就不报错。一起读过两批以后，
        入口不再反复问（直接要得到的）、不给的地方不再反复去碰（只认从入口转来的）"""
        from app import clip
        data = bytes(range(251)) * 200

        class Site:
            """kind：same 每次转到同一台；rotate 每次换一台；once 转去的只让用一次；gate 只认从入口转来的，whole 也是，直接去要回的是一整个文件；moody 每次换一台，隔一台才让直接要；
            resign 转去的那台自己还要再转一次，转到的只让用一次；plain 不转。live：{直接问得到的: 最后是哪里给的}。stuck：没有反应的"""
            def __init__(self, kind, n):
                self.kind, self.n, self.alive, self.live, self.count, self.sulks, self.drops, self.stuck = kind, n, True, {}, 0, 0, 0, set()

            def get(self, url):
                """→ 最后是哪个地址给的；不给的是空的"""
                name = url.partition('-')[2]
                if self.drops or name in self.stuck:
                    self.drops -= bool(self.drops)
                    raise OSError('断开')
                if name == 'entry':
                    if not self.alive:
                        return ''
                    self.count += 1
                    at = 'entry' if self.kind == 'plain' else f'cdn{self.count}' if self.kind in ('rotate', 'once', 'moody') else 'cdn'
                    return f"{self.n}-{self.live.setdefault(at, at) if self.kind in ('same', 'rotate', 'resign') or self.kind == 'moody' and self.count % 2 else at}"
                if name not in self.live:
                    return '整个' * (self.kind == 'whole')
                if self.sulks:          # 好好的，偏偏不给这一条
                    self.sulks -= 1
                    return ''
                return f'{self.n}-{self.live[name]}' + '?once' * (self.kind == 'resign')

        for seed in range(2000):
            pick = random.Random(seed)
            lock, mine, kinds = threading.Lock(), threading.local(), [pick.choice(('same', 'rotate', 'once', 'gate', 'whole', 'moody', 'resign', 'plain')) for _ in range(2)]
            sites, hits = [Site(k, n) for n, k in enumerate(kinds)], []

            def urlopen(url, headers):
                if vars(mine).pop('first', None):
                    gate.wait(10)
                with lock:
                    at = sites[int(url[0])].get(url)
                    hits.append((url, at not in ('', '整个')))
                if not at:
                    e = OSError('HTTP Error 403')
                    e.status = 403
                    raise e
                if at == '整个':
                    return types.SimpleNamespace(status=200, url=url, close=lambda: None, headers={'Content-Length': str(len(data))})
                a, b = map(int, re.match(r'bytes=(\d+)-(\d+)', headers['Range']).groups())
                body = io.BytesIO(data[a:b + 1])
                return types.SimpleNamespace(status=206, url=at, read=body.read, close=body.close, headers={'Content-Range': f'bytes {a}-{b}/{len(data)}'})
            front = ['cdn'] * (pick.random() < .3 and 'whole' not in kinds)         # 给的头一个就是转去的那台
            r = clip.RangeReader([f'0-{x}' for x in (*front, 'entry')], {}, urlopen, lambda front=front: [f'1-{x}' for x in (*front, 'entry')])
            r._wait = lambda sec: None
            gate = threading.Barrier(6) if pick.random() < .2 else None         # 六条同时去问：转去的那台不给，就一起碰钉子

            def read(a, r=r, mine=mine, gate=gate):
                mine.first = bool(gate)
                return r.read(a, a + 100)
            with self.subTest(seed, kinds=kinds, front=front, together=bool(gate)), ThreadPoolExecutor(6) as pool:
                self.assertEqual(r.open(), len(data))
                now = 0
                for step in range(8):
                    site = sites[now]
                    what = pick.choice(('', '', '转去的过期', '入口过期', '都过期', '有一条不给', '有一条断了网', '转去的搬了家', '搬走的，原处过期', '转去的没有反应')) if step else pick.choice(('', '有一条不给', '有一条断了网'))
                    site.sulks, site.drops = int(what == '有一条不给' and site.alive), int(what == '有一条断了网')
                    if what == '转去的搬了家':
                        site.live = {**{k: v + 'x' for k, v in site.live.items()}, **{v + 'x': v + 'x' for v in site.live.values()}}
                    if what == '搬走的，原处过期':
                        site.live = {k: v for k, v in site.live.items() if k == v}
                    if what == '转去的没有反应' and site.kind in ('rotate', 'moody'):
                        site.stuck |= site.live.keys()
                    if what in ('转去的过期', '都过期'):
                        site.live.clear()
                    if what in ('入口过期', '都过期'):
                        site.alive = False
                    direct = site.kind in ('same', 'rotate', 'resign')
                    if not site.alive and not (site.live.keys() - site.stuck) & {u.partition('-')[2] for u in r._order(r.urls)}:
                        if now:
                            break           # 新解析的也全过期了
                        now, direct = 1, sites[1].kind in ('same', 'rotate', 'resign')
                    for again in range(5 if gate else 3):           # 前几批看得出它的脾气
                        hits.clear()
                        at = [pick.randrange(len(data) - 100) for _ in range(6)]
                        self.assertEqual(list(pool.map(read, at)), [data[a:a + 100] for a in at], what)
                    if sites[now].kind != 'moody':
                        self.assertFalse([u for u, ok in hits if not ok], f'{what}：又去碰不给的')
                        self.assertEqual(sum(u.endswith('entry') for u, _ in hits), 0 if direct else 6, f'{what}：反复问入口')

    def test_range_reader_expired(self):
        new = []

        def renew():
            new.append(1)
            return ['v1']
        r, asked, said = self.reader([403, 403], urls=['u1', 'u2'], renew=renew)
        self.assertEqual(len(r.read(0, 100)), 100)
        self.assertEqual((asked, new, r.urls), (['u1', 'u2', 'v1'], [1], ['v1']))       # 两个地址都被拒绝了才重新解析
        self.assertEqual(len(r.read(100, 200)), 100)
        self.assertEqual(asked[-1], 'v1')
        r, asked, said = self.reader([403] * 9, renew=renew)
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual((asked, len(new)), (['u1', 'v1'], 2))      # 新地址也不行：不再折腾
        r, asked, said = self.reader([404])
        with self.assertRaises(OSError):
            r.read(0, 100)
        self.assertEqual(asked, ['u1'])

    def test_range_reader_many_addresses(self):
        """B站 一条流有四五个地址，放久了全过期：马上一个个换过去，不等也不算次数，都不行就重新解析。原来试满三个就不试了，改成先下整个视频"""
        urls, new = ['u1', 'u2', 'u3', 'u4', 'u5'], mock.Mock(return_value=['v1', 'v2'])
        r, asked, said = self.reader([403] * 5, urls=urls, renew=new)
        r._wait = mock.Mock()
        self.assertEqual((r.open(), asked, new.call_count), (5000, [*urls, 'v1'], 1))
        self.assertEqual((said, r._wait.call_count), ([], 0))
        r, asked, said = self.reader([403, 403], urls=urls)         # 后面的还能用：接着先用读成的那个，不用每一块都先碰一次过期的
        self.assertEqual((r.open(), len(r.read(100, 200)), asked), (5000, 100, ['u1', 'u2', 'u3', 'u3']))
        r, asked, said = self.reader([OSError('断开'), 403, OSError('断开')], urls=urls[:2])        # 断网和过期混着来：两种各算各的
        self.assertEqual((r.open(), asked, [n for _, n, _ in said]), (5000, ['u1', 'u2', 'u1', 'u1'], [2, 3]))

    def test_range_reader_wants_the_same_file(self):
        """核实过大小的：读到一半换了地址，那边给的是另一份、没说有多大、回的是一整个网页，都不能接着用，不然剪出来的是坏的。
        别的地址还能用就用别的，都不行才重新解析"""
        other = {'headers': {'Content-Range': 'bytes 100-199/6000'}}, {'headers': {'Content-Range': 'bytes 100-199/*'}}, {'headers': {}}, {'status': 200, 'headers': {}}, \
            {'status': 200, 'headers': {'Content-Length': '6000'}}
        for bad in other:
            with self.subTest(bad):
                r, asked, said = self.reader(['ok', OSError('断开'), bad], urls=['good', 'entry'], size=5000)
                self.assertEqual((r.open(), len(r.read(100, 200)), asked), (5000, 100, ['good', 'good', 'entry', 'good']))
                r, asked, said = self.reader(['ok', 403, bad], urls=['good', 'entry'], size=5000, renew=lambda: ['new'])
                self.assertEqual((r.open(), len(r.read(100, 200)), asked), (5000, 100, ['good', 'good', 'entry', 'new']))
                r, asked, said = self.reader([403, bad], urls=['good', 'entry'], size=5000)
                with self.assertRaises(fastdl.ChangedStream):
                    r.open()
                self.assertEqual((type(r.error), len(asked)), (fastdl.ChangedStream, 2))
        r, asked, said = self.reader([{'status': 200, 'headers': {'Content-Length': '5000'}}], size=5000)          # 是这个文件，只是不让只读一段
        with self.assertRaises(fastdl.RangeUnsupported):
            r.open()
        r, asked, said = self.reader(['ok', {'headers': {'Content-Range': 'bytes 100-199/*'}}])        # 本来就不知道大小的：照旧
        self.assertEqual((r.open(), len(r.read(100, 200))), (5000, 100))

    def test_range_reader_says_why(self):
        """地址过期了，重新解析又没成：说的是没解析成的原因。原来说的是「403」，网站要人机验证的看不出来"""
        def renew():
            raise OSError('要人机验证')
        r, asked, said = self.reader([403], renew=renew)
        with self.assertRaisesRegex(OSError, '要人机验证'):
            r.read(0, 100)
        self.assertEqual((str(r.error), asked), ('要人机验证', ['u1']))
        r, asked, said = self.reader([403], renew=mock.Mock(side_effect=fastdl.Cancelled('已取消')))
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertIsNone(r.error)

    def test_range_reader_stops(self):
        r, asked, said = self.reader([OSError('断开')] * 20)
        r.on_retry = lambda *a: setattr(r, 'closed', True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual((len(asked), r.error), (1, None))
        r, asked, said = self.reader([], is_cancelled=lambda: True)
        with self.assertRaises(fastdl.Cancelled):
            r.read(0, 100)
        self.assertEqual(asked, [])

    def test_label(self):
        from app import clip
        self.assertEqual(clip.label((83, 125.7)), '1m23s-2m05s')
        self.assertEqual(clip.label((0, 3723)), '0m00s-1h02m03s')


class SubtitlePickTest(unittest.TestCase):
    """选哪几种字幕、没写大小的声音怎么算（TED 上发现的）"""

    @staticmethod
    def info(*langs, **kw):
        return {'subtitles': {x: [{'url': 'u', 'ext': 'srt'}] for x in langs}, **kw}

    def test_case(self):
        """TED 的语言代码全是小写"""
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', 'zh-tw', language='en')), (['zh-cn', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh_TW', language='en')), (['zh_TW', 'en'], []))
        self.assertEqual(core.pick_subtitles(self.info('zh-Hant', 'zh-Hans', 'ja', language='ja')), (['zh-Hans', 'ja'], []))
        self.assertEqual(core.pick_subtitles(self.info('en', 'zh-cn', language='en'), 'zh'), (['zh-cn'], []))
        self.assertEqual([core.sub_name(x) for x in ('zh-cn', 'zh_TW', 'zh-Hans', 'en-US', 'pt-br', 'en-orig', 'mfe')],
                         ['简中', '繁中', '简中', '英文', '葡文', '英文', 'mfe'])

    def test_original_language(self):
        """选中的格式没写语言时，从声音那条格式上看；好几种配音、没说哪个是原声时不猜"""
        audio = {'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a'}
        got = core.pick_subtitles(self.info('pt-br', 'en', 'zh-cn', formats=[{**audio, 'language': 'en'}, {'format_id': 'v', 'vcodec': 'avc1'}]))
        self.assertEqual(got, (['zh-cn', 'en'], []))
        dubbed = [{**audio, 'language': 'fr', 'language_preference': -1}, {**audio, 'language': 'en-US', 'language_preference': 10}]
        self.assertEqual(core.pick_subtitles(self.info('fr', 'en', formats=dubbed)), (['en'], []))
        self.assertEqual(core._orig_lang({'formats': [{**audio, 'language': 'fr'}, {**audio, 'language': 'en'}]}), '')
        # 既有 pt 又有 pt-br：先要完全一样的
        self.assertEqual(core.pick_subtitles(self.info('pt-br', 'pt', language='pt'), 'zh_orig'), (['pt'], []))

    def test_all(self):
        """「全部」最多 20 种：中文、原语言、英文一定在里面"""
        langs = [f'x{i}' for i in range(30)] + ['en', 'ja', 'zh-cn']
        got = core.pick_subtitles(self.info(*langs, language='ja'), 'all')[0]
        self.assertEqual((got[:4], len(got)), (['zh-cn', 'ja', 'en', 'x0'], 20))
        self.assertEqual(core.pick_subtitles(self.info('en', 'fr'), 'all'), (['en', 'fr'], []))
        self.assertEqual(core.pick_subtitles(self.info('danmaku', 'live_chat'), 'all'), ([], []))

    def test_audio_size(self):
        """HLS 里单独放的声音不写码率：按 128 kbps 估，选项里的大小才和存下来的差不多"""
        hls = {'ext': 'mp4', 'protocol': 'm3u8_native', 'url': 'u'}
        info = {'duration': 1000, 'formats': [{**hls, 'format_id': 'a', 'vcodec': 'none', 'acodec': 'mp4a.40.2'},
                                              {**hls, 'format_id': 'd', 'vcodec': 'none', 'acodec': 'ec-3'},
                                              {**hls, 'format_id': 'v', 'vcodec': 'avc1', 'acodec': 'none', 'height': 360, 'width': 640, 'tbr': 800}]}
        best = core.build_options(info)[0]
        self.assertEqual((best.streams, best.size), ([('v', 100_000_000), ('a', 16_000_000)], 116_000_000))
        self.assertEqual(core._size(info['formats'][1], 1000), 0)       # 杜比的码率差很多：不猜
        self.assertEqual(core._size({'format_id': 'v', 'vcodec': 'avc1', 'height': 360}, 1000), 0)


@needs_program('ffmpeg')
class EmbedSubsTest(unittest.TestCase):
    """把字幕嵌入视频（2-4）：视频、声音、封面都不动，字幕按语言排好、第一条默认显示，放好后删掉单独的字幕文件"""

    FF = os.path.dirname(PROGRAMS['ffmpeg'])

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=_TMP)
        self.logs = []

    def ff(self, *args):
        subprocess.run([os.path.join(self.FF, exe_name('ffmpeg')), '-v', 'error', '-y', *args], check=True, cwd=self.dir)

    def make(self, name='片 [1080p].mp4', codec=('libx264', 'aac')):
        """和真下载的一样：先有视频，再把封面放进去（封面只有 MP4 有）"""
        self.ff('-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2', '-f', 'lavfi', '-i', 'sine=duration=2',
                '-pix_fmt', 'yuv420p', '-c:v', codec[0], '-c:a', codec[1], name)
        if name.endswith('.mp4'):
            self.ff('-f', 'lavfi', '-i', 'color=red:size=64x64', '-frames:v', '1', 'cover.jpg')
            self.ff('-i', name, '-i', 'cover.jpg', '-map', '0', '-map', '1', '-c', 'copy', '-disposition:v:1', 'attached_pic', 'tmp.mp4')
            os.replace(os.path.join(self.dir, 'tmp.mp4'), os.path.join(self.dir, name))
            os.remove(os.path.join(self.dir, 'cover.jpg'))
        path = os.path.join(self.dir, name)
        self.assertEqual([x['codec_type'] for x in self.streams(path)][:2], ['video', 'audio'])      # 素材本身要有画面和声音
        return path

    def sub(self, video, lang, text):
        path = f'{os.path.splitext(video)[0]}.{lang}.srt'
        with open(path, 'w', encoding='utf-8') as f:
            f.write(f'1\n00:00:00,500 --> 00:00:01,500\n{text}\n')
        return path

    def streams(self, path):
        out = subprocess.run([os.path.join(self.FF, exe_name('ffprobe')), '-v', 'error', '-show_streams', '-of', 'json', path],
                             capture_output=True, check=True).stdout
        return json.loads(out)['streams']

    def subs(self, path):
        return [x for x in self.streams(path) if x['codec_type'] == 'subtitle']

    def md5(self, path):
        return subprocess.run([os.path.join(self.FF, exe_name('ffmpeg')), '-v', 'error', '-i', path, '-map', '0:v:0', '-map', '0:a', '-c', 'copy',
                               '-f', 'streamhash', '-hash', 'md5', '-'], capture_output=True, check=True).stdout

    def embed(self, video, langs, autos=(), burned=''):
        from app.config import Settings
        m = core.DownloadManager(Settings, lambda t: None, lambda lv, msg: self.logs.append((lv, msg)))
        v = core.ParsedVideo(url='u', info={'id': '1'}, title='片', platform='X', duration=2, uploader='', options=[])
        t = core.DownloadTask(v, core.QualityOption('1080p', '1080p', 'x', 'video', streams=[('x', 0)]), self.dir)
        t.filepath, t.burned_path = video, burned
        m._embed_subs(t, list(langs), list(autos))
        return t

    def test_mp4(self):
        video = self.make()
        subs = [self.sub(video, 'zh-Hans', '你好'), self.sub(video, 'en', 'hello')]
        before = self.md5(video)
        t = self.embed(video, ['zh-Hans', 'en'], autos=['en'])
        self.assertTrue(t.subs_embedded, self.logs)
        self.assertEqual(self.md5(video), before)                       # 画面、声音一个字节都没变
        s = self.streams(video)                                         # 封面在 MP4 里不是一条轨道，ffprobe 总把它列在最后
        self.assertEqual([(x['codec_type'], x['codec_name']) for x in s],
                         [('video', 'h264'), ('audio', 'aac'), ('subtitle', 'mov_text'), ('subtitle', 'mov_text'), ('video', 'mjpeg')])
        self.assertEqual(s[4]['disposition']['attached_pic'], 1)        # 封面还在
        subs_in = self.subs(video)
        self.assertEqual([x['tags']['language'] for x in subs_in], ['chi', 'eng'])
        self.assertEqual([x['tags']['handler_name'] for x in subs_in], ['简中', '英文(自动)'])
        self.assertEqual([x['disposition']['default'] for x in subs_in], [1, 0])
        self.assertFalse([p for p in subs if os.path.exists(p)])
        self.assertEqual(os.listdir(self.dir), [os.path.basename(video)])      # 没留下临时文件
        self.sub(video, 'zh-Hans', '再来一次')                             # 重新下载：不会越放越多
        self.embed(video, ['zh-Hans'])
        self.assertEqual(len(self.subs(video)), 1)
        self.ff('-i', video, '-map', '0:s:0', 'out.srt')
        with open(os.path.join(self.dir, 'out.srt'), encoding='utf-8') as f:
            self.assertIn('再来一次', f.read())

    def test_only_burned_kept(self):
        video = self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')
        t = self.embed(video, ['zh-CN'], burned=video)
        self.assertTrue(t.subs_embedded)
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['mov_text'])

    def test_original_and_burned(self):
        video, burned = self.make(), self.make('片 [1080p] [弹幕版].mp4')
        self.sub(video, 'zh-CN', '你好')                                  # 两个都留时字幕和原视频同名
        self.embed(video, ['zh-CN'], burned=burned)
        for p in (video, burned):
            self.assertEqual([x['codec_name'] for x in self.subs(p)], ['mov_text'], p)

    def test_webm(self):
        video = self.make('片.webm', ('libvpx', 'libopus'))
        self.sub(video, 'zh-CN', '你好')
        self.embed(video, ['zh-CN'])
        self.assertEqual([x['codec_name'] for x in self.subs(video)], ['webvtt'])

    def test_failure_keeps_files(self):
        video = self.make()
        path = self.sub(video, 'en', 'x')
        with open(path, 'wb') as f:
            f.write(b'\0\1\2 not a subtitle')
        with open(video, 'rb') as f:
            before = f.read()
        t = self.embed(video, ['en'])
        self.assertFalse(t.subs_embedded)
        self.assertTrue(os.path.exists(path))
        with open(video, 'rb') as f:
            self.assertEqual(f.read(), before)
        self.assertEqual(len(os.listdir(self.dir)), 2)
        self.assertEqual(self.logs[-1][0], 'warning')


@needs('PySide6')
class SectionTwiceTest(unittest.TestCase):
    """同一段又点一次「下载片段」：正在下的提醒一声；下载过的先问；快速剪过、这次要精确剪的直接下"""

    def setUp(self):
        import types
        from unittest import mock
        from app import gui, results_page
        self.gui = gui
        opt = core.QualityOption('1080P', '1080P', '1080P', 'video')
        video = core.ParsedVideo(url='https://x.com/v', info={'id': 'v1', 'extractor_key': 'Generic'}, title='测试', platform='网页',
                                 duration=100, uploader='', options=[opt])
        self.recs, self.said, self.asked, self.answer = [], [], [], None
        manager = types.SimpleNamespace(tasks=[])
        manager.add = manager.tasks.append
        self.win = types.SimpleNamespace(
            rows={1: types.SimpleNamespace(state='ok', video=video, combo=None)}, manager=manager, settings=core_settings(), task_row={},
            notify=lambda text, *a: self.said.append(text), cloud_wanted=lambda: False, _history_of=lambda v: self.recs)
        self.win._ask_again = lambda *a: gui.MainWindow._ask_again(self.win, *a)
        self.pick = dict(section=(10.0, 20.0), precise=False)

        class Dialog:
            option = opt
            section = property(lambda d: self.pick['section'])
            precise = property(lambda d: self.pick['precise'])

            def __init__(self, *a):
                pass

            def exec(self):
                return True

        def ask(_win, title, *a, **k):
            self.asked.append(title)
            return self.answer
        for target, new in ((results_page, {'SectionDialog': Dialog}), (gui.ui, {'ask': ask})):
            p = mock.patch.multiple(target, **new)
            p.start()
            self.addCleanup(p.stop)

    def go(self):
        self.gui.MainWindow._download_section(self.win, 1)
        return self.win.manager.tasks

    def test_running(self):
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(len(self.go()), 1)
        self.assertEqual(self.said[-1], '这一段已经在下载列表里了')
        self.pick['precise'] = True
        self.assertEqual(len(self.go()), 2)                    # 精确剪切的是另一个文件

    def test_done(self):
        t = self.go().pop()
        self.recs = [dict(quality=t.tag, filepath='D:/x.mp4', ts=0, exists=True)]
        self.assertEqual(self.go(), [])                        # 点了「取消」
        self.assertEqual(self.asked, ['「1080P · 片段 0m10s-0m20s」已经下载过了'])
        self.answer = 'again'
        self.assertTrue(self.go().pop().overwrite)
        self.pick['precise'] = True
        self.assertFalse(self.go().pop().overwrite)            # 只有快速剪的：精确的没下载过，不问
        self.assertEqual(len(self.asked), 2)


class OriginalAudioTest(unittest.TestCase):
    def variants(self, *tracks):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from unittest.mock import patch
        info = dict(formats=[dict(format_id=str(i), ext='mp4', width=640, height=160 + i * 80,
                                  vcodec='none' if x == 'solo' else 'avc1', acodec='aac' if x == 'solo' else x,
                                  filesize=1024 * (i + 1)) for i, x in enumerate(tracks)])
        with patch.object(b, '_core', core):
            return core.build_options(info), b._phone_options(info)[1]

    def test_prefer_voice_and_show_transfer(self):
        for opts in self.variants('none', 'mp4a.40.2', 'aac'):
            audio = next(o for o in opts if o.convert == 'm4a')
            self.assertEqual((audio.size, audio.kind, audio.format), (2048, 'audio', '1'))
            self.assertIn('下载视频', audio.label)
            self.assertIn(core.fmt_size(2048), audio.label)
            self.assertTrue(all(o.format != '0' for o in opts if o.kind == 'audio'))
        for opts in self.variants('aac', 'solo'):
            self.assertFalse(any(o.convert == 'm4a' for o in opts))
            self.assertTrue(any(o.kind == 'audio' and o.format == '1' for o in opts))

    def test_unavailable(self):
        for opts in self.variants('none'):
            self.assertEqual([o.kind for o in opts], ['video'])
            self.assertIn('无音轨', opts[0].label)
        for opts in self.variants('opus'):
            self.assertFalse(any(o.convert == 'm4a' for o in opts))
            self.assertIn('不支持直接提取 M4A', opts[0].label)
            self.assertTrue(any(o.convert == 'mp3' for o in opts))
        for opts in self.variants(None):
            self.assertIn('确认', next(o for o in opts if o.convert == 'm4a').label)

    @needs_program('ffmpeg')
    def test_reject_unowned_video(self):
        from pathlib import Path
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        source, target = folder / 'temp.mp4', folder / 'track.m4a'
        opt = core.QualityOption('音频', '音频', 'v', 'audio')
        task = core.DownloadTask(core.ParsedVideo('demo', {}, '样本', '网页', 1, '', [opt]), opt, str(folder))
        task._expected_name = str(target)
        manager = core.DownloadManager(core_settings, lambda t: None, lambda *_: None)
        source.write_bytes(b'old')
        task.files.remember(str(source))
        source.unlink()
        for present in (False, True):
            with self.subTest(present=present):
                if present:
                    subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i', 'color=size=160x120:duration=1',
                                    '-f', 'lavfi', '-i', 'sine=duration=1', '-c:v', 'libx264', '-c:a', 'aac', source],
                                   check=True)
                    before = source.read_bytes()
                with self.assertRaisesRegex(RuntimeError, '临时视频已变化'):
                    manager._extract_audio(task, str(source))
                self.assertFalse(target.exists())
                if present:
                    self.assertEqual(source.read_bytes(), before)

    @needs('yt_dlp')
    @needs_program('ffmpeg')
    def test_save(self):
        from pathlib import Path
        from unittest import mock
        from .support import _Server
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        dest = folder / 'saved'
        dest.mkdir()
        neighbor = dest / '样本 [音频].mp4'
        neighbor.write_bytes(b'picture')
        other = dest / '.vd-neighbor'
        other.mkdir()
        (other / 'source.mp4').write_bytes(b'keep')

        def ff(*args):
            return subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-xerror', *args], cwd=folder,
                                  capture_output=True, check=True).stdout
        ff('-f', 'lavfi', '-i', 'color=size=160x120:rate=10:duration=2', '-c:v', 'libx264', 'silent.mp4')
        for codec, name in [('aac', 'good.mp4'), ('libmp3lame', 'other.mp4')]:
            ff('-i', 'silent.mp4', '-f', 'lavfi', '-i', 'sine=duration=2', '-c:v', 'copy', '-c:a', codec, name)
        (folder / 'bad.mp4').write_bytes(b'damaged\0' * 128)

        def serve(h, n):
            body = (folder / sample).read_bytes()
            h.send_response(200)
            h.send_header('Content-Type', 'video/mp4')
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        url = f'http://127.0.0.1:{srv.port}/file.mp4'

        def run(cancel=False, paused=False):
            info = dict(id='s', title='样本', webpage_url=url, extractor='generic', extractor_key='Generic',
                        formats=[dict(format_id='v', url=url, ext='mp4', vcodec='avc1')])
            opt = next(o for o in core.build_options(info) if o.convert == 'm4a')
            v = core.ParsedVideo(url, info, '样本', '网页', 2, '', [opt])
            task = core.DownloadTask(v, opt, str(dest))

            def changed(t):
                if cancel and t.stage == '提取音轨':
                    t._stop = 'cancel'
            core.DownloadManager(core_settings, changed, lambda *_: None)._download(task)
            self.assertEqual(neighbor.read_bytes(), b'picture')
            self.assertEqual((other / 'source.mp4').read_bytes(), b'keep')
            self.assertEqual(paused, any(p not in (other, neighbor) and p.suffix != '.m4a' for p in dest.iterdir()))
            return task
        for sample in ('silent.mp4', 'bad.mp4', 'other.mp4'):
            task = run()
            self.assertEqual(task.status, core.FAILED, task.error)
            self.assertFalse(task.outputs)
        sample = 'good.mp4'
        self.assertEqual(run(True).status, core.CANCELED)
        # 刚取完的那一刻退出软件：做好的留着，再来时盖掉重取。原来报一次「提取失败」
        from app import ffmpeg_runner
        real = ffmpeg_runner.run_ffmpeg

        def quit_now(cmd, should_stop=None, **kw):
            real(cmd, **kw)
            quit_now.task._stop = 'pause'
        extract = core.DownloadManager._extract_audio

        def remember(manager, task, source):
            quit_now.task = task
            return extract(manager, task, source)
        with mock.patch.object(core.DownloadManager, '_extract_audio', remember), mock.patch.object(ffmpeg_runner, 'run_ffmpeg', quit_now):
            task = run(paused=True)
        self.assertEqual((task.status, task._stop), (core.PAUSED, 'pause'))
        task._stop = None
        core.DownloadManager(core_settings, lambda t: None, lambda *_: None)._download(task)
        self.assertEqual((task.status, [p.suffix for p in dest.iterdir() if p not in (other, neighbor)]), (core.DONE, ['.m4a']), task.error)
        os.remove(task.filepath)
        with mock.patch.object(core.DownloadManager, '_publish_audio', side_effect=OSError('写入失败')):
            self.assertEqual(run().status, core.FAILED)
        self.assertFalse(list(dest.glob('*.m4a')))
        from app.history import History
        from app.task_files import output_paths
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        user = dest / '样本 [音频].m4a'
        user.write_bytes(b'mine')
        saved = []
        for _ in range(2):
            task = run()
            self.assertEqual(task.status, core.DONE, task.error)
            out = Path(task.filepath)
            self.assertEqual(out.suffix, '.m4a')
            self.assertEqual([(o['kind'], o['path']) for o in task.outputs], [('audio', str(out))])
            history.add(task)
            self.assertEqual(history.lookup(task.video.info)[0]['filepath'], str(out))
            self.assertEqual([p for p, _ in output_paths(task.outputs, str(neighbor))], [str(out)])
            self.assertNotIn(out, saved)
            saved.append(out)
            raw = subprocess.check_output([os.path.join(os.path.dirname(PROGRAMS['ffmpeg']), exe_name('ffprobe')),
                                           '-v', 'error', '-show_streams', '-of', 'json', out])
            streams = json.loads(raw)['streams']
            self.assertEqual([s['codec_name'] for s in streams], ['aac'])
            self.assertAlmostEqual(float(streams[0]['duration']), 2, delta=.08)
            ff('-i', out, '-f', 'null', '-')
            def packets(path):
                return ff('-i', path, '-map', '0:a:0', '-c', 'copy', '-f', 'hash', '-')
            self.assertEqual(packets(out), packets(sample))
            self.assertEqual(user.read_bytes(), b'mine')
        self.assertEqual(saved[0].read_bytes(), saved[1].read_bytes())
        saved[1].write_bytes(b'new file belonging to someone else')
        self.assertEqual(output_paths(task.outputs, str(neighbor)), [])


class FilenameTest(unittest.TestCase):
    def task(self, kind='video', **info):
        opt = core.QualityOption('1080p', '1080p', 'v', kind)
        info.setdefault('title', '旅行')
        return core.DownloadTask(core.ParsedVideo('u', info, info['title'], 'B站', 3, '', [opt]), opt, _TMP)

    def test_settings_and_upgrade(self):
        from app import config
        with tempfile.TemporaryDirectory(dir=_TMP) as home, mock.patch.object(config, 'CONFIG_PATH', os.path.join(home, 's.json')):
            settings = config.Settings.load()
            self.assertEqual(settings.filename_template, 'title')
            config.write_json(config.CONFIG_PATH, {'save_cover': True})
            self.assertEqual(config.Settings.load().filename_template, 'title_quality')
            for template in (*config.FILENAME_TEMPLATES, 'custom:published,id,author,title,saved,quality'):
                settings.filename_template = template
                settings.save()
                self.assertEqual(config.Settings.load().filename_template, template)
            for bad in ('custom:', 'custom:../x', 'custom:author,author', 'custom:title,', 'custom:%(url)s', ['title']):
                self.assertFalse(config.filename_parts(bad))

    def test_publication_date(self):
        from datetime import datetime
        from app.details import publication_date
        stamp = datetime(2026, 3, 1, 0, 1).timestamp()
        self.assertEqual(publication_date(dict(timestamp=stamp, upload_date='20260228')), '20260301')
        self.assertEqual(publication_date(dict(upload_date='20240229')), '20240229')
        for bad in ('', '20260229', 'abcdefgh', '../files', None, '20260431'):
            self.assertEqual(publication_date(dict(upload_date=bad, timestamp=10 ** 200)), '')

    def name(self, task, template, mode='none'):
        from app.config import Settings
        s = Settings(filename_template=template, subfolder=mode)
        with core.new_ydl(core.base_options(s, core._Logger())) as ydl:
            path = ydl.prepare_filename({**task.video.info, 'ext': 'mp4'}, outtmpl=core.DownloadManager._outtmpl(task, s))
        return os.path.relpath(path, _TMP).replace('\\', '/')

    @needs('yt_dlp')
    def test_episode_name_survives_selection_and_restore(self):
        from dataclasses import asdict
        from app import collection
        from app.task_files import TaskNaming
        col = collection.from_playlist({'entries': [
            {'url': 'a'}, None, {'url': 'c'}, {'url': 'd', 'episode_number': 123},
            {'url': 'e', 'playlist_index': 15}]})
        for entry, label in zip(col['entries'], ('第01集', '第03集', '第123集', '第15集')):
            task = self.task()
            self.assertTrue(collection.apply_selection(task.video.info, entry['numbering']))
            self.assertEqual(self.name(task, 'custom:episode,title'), f'{label}_旅行.mp4')
            task.naming = TaskNaming.restore(asdict(task.naming))
            self.assertEqual(self.name(task, 'title'), f'{label}_旅行.mp4')
        self.assertEqual(TaskNaming.restore(dict(template='title', subfolder='none', published='')).episode, '')
        self.assertNotIn('numbering', collection.from_playlist({'vd_kind': '短剧', 'entries': [{'url': 'a'}]})['entries'][0])

    def test_episode_width_in_long_lists(self):
        from app import collection
        from app.details import file_episode
        season = collection._season_entries([dict(bvid=str(i)) for i in range(105)])
        playlist = collection.from_playlist(dict(entries=[dict(url=str(i)) for i in range(105)]))
        for entries in (season, playlist['entries']):
            labels = [entry['numbering']['episode'] for entry in entries]
            self.assertEqual(labels, sorted(labels))
            self.assertEqual((labels[2], labels[-1]), ('第003集', '第105集'))
        partial = collection.from_playlist(dict(entries=[dict(url='a', playlist_index=3)], playlist_count=105))
        self.assertEqual(partial['entries'][0]['numbering']['episode'], '第003集')
        self.assertEqual(file_episode({}, dict(kind='合集', no=3, episodes=105)), '第003集')
        self.assertEqual(file_episode(dict(playlist_index=3, playlist_count=105)), '第003集')
        self.assertEqual(file_episode(dict(playlist_index=3)), '第03集')
        self.assertEqual(file_episode(dict(vd_episode='第003集 P2', title='第03集 P2 旅行')), '第03集 P2')
        self.assertEqual(file_episode(dict(vd_episode='第003集 P2', title='第03集 P1 旅行')), '第003集 P2')

    @needs('yt_dlp')
    def test_playlet_episode_respects_padding_and_video_id(self):
        from app import collection
        item = dict(url='https://www.douyin.com/video/9', id='9', title='旅行', episode_number=3)
        entry, = collection.from_playlist(dict(vd_kind='短剧', entries=[item], playlist_count=105))['entries']
        self.assertFalse(collection.apply_selection({'id': '8'}, entry['playlet']))
        for template, expected in [('custom:episode', '第003集.mp4'), ('custom:episode,title', '第003集 旅行.mp4')]:
            task = self.task(id='9')
            self.assertTrue(collection.apply_selection(task.video.info, entry['playlet']))
            self.assertEqual(self.name(task, template), expected)

    @needs('yt_dlp')
    def test_collection_part_and_missing_number(self):
        from app import collection
        entries = collection._season_entries([dict(bvid='A'), dict(bvid='B', pages=[{'page': 1}, {'page': 2}])])
        task = self.task()
        task.video.collection = dict(kind='合集', entries=entries, current=2)
        self.assertEqual(self.name(task, 'custom:episode,title,quality'), '第02集 P2_旅行_1080p.mp4')
        for bad in (None, 0, True, -1, 'abc', '4/8'):
            self.assertEqual(self.name(self.task(episode_number=bad), 'custom:episode,title'), '旅行.mp4')
        self.assertEqual(self.name(self.task(episode_number=3, title='第03集 旅行'), 'custom:episode,title'), '第03集 旅行.mp4')
        named = self.task(episode_number=3, playlist_count=105, title='第03集 旅行')
        self.assertEqual(self.name(named, 'custom:episode,title'), '第03集 旅行.mp4')
        self.assertEqual(self.name(self.task(), 'custom:episode'), '旅行.mp4')

    @needs('yt_dlp')
    def test_names(self):
        for template, expected in [('title', '旅行'), ('title_quality', '旅行 [1080p]'), ('title_id', '旅行 [123]'),
                                   ('uploader_title', '小林 - 旅行'), ('custom:author,id,title,quality', '小林_123_旅行_1080p')]:
            self.assertEqual(self.name(self.task(id=123, uploader='小林'), template), expected + '.mp4')
        self.assertEqual(self.name(self.task(), 'custom:published,title,author,id,quality'), '旅行_1080p.mp4')
        self.assertEqual(self.name(self.task(), 'custom:author,id,quality', 'platform_uploader'), 'B站/未知作者/1080p.mp4')
        self.assertEqual(self.name(self.task(channel='小林'), 'custom:author,title', 'platform_uploader'), 'B站/小林/小林_旅行.mp4')
        for kind in ('audio', 'text', 'gallery', 'image'):
            self.assertEqual(self.name(self.task(kind), 'custom:author,id,quality'), '旅行.mp4')
        task = self.task(id='AB12')
        task.section, task.precise = (1, 63), True
        self.assertEqual(self.name(task, 'custom:id'), 'AB12 [片段 0m01s-1m03s 精确].mp4')
        task = self.task(id='AB12', is_live=True)
        task.began = '2026-08-15 14_11_12'
        self.assertEqual(self.name(task, 'custom:id'), 'AB12 2026-08-15 14_11_12.mp4')

    @needs('yt_dlp')
    def test_path_safety_and_length(self):
        task = self.task(title='%(id)s $PATH %PATH%', uploader='..', id='AB12')
        task.video.platform = '..'
        self.assertEqual(self.name(task, 'custom:title', 'platform_uploader'), '其它/未知作者/%(id)s $PATH %PATH%.mp4')
        task = self.task(title='CON', uploader='NUL')
        self.assertEqual(self.name(task, 'title', 'platform_uploader'), 'B站/_NUL/_CON.mp4')
        task = self.task(title='🌸' * 300, uploader='🪷' * 100, id='5' * 100, upload_date='20260203')
        task.section, task.option.tag = (21, 135), '../..\\<bad>|?*:'
        name = self.name(task, 'custom:title,author,id,published,saved,quality')
        self.assertLess(len(name.encode('utf-16-le')) // 2, 188)
        self.assertIn('_20260203_', name)
        self.assertNotRegex(name, r'[/\\<>|?*:]')
        self.assertTrue(name.endswith(' [片段 0m21s-2m15s].mp4'))

    @needs('yt_dlp')
    def test_author_junction(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory(dir=_TMP) as home:
            dest, other = Path(home, '下载'), Path(home, '别处')
            (dest / 'B站').mkdir(parents=True)
            jump = dest / 'B站' / '小林'
            net_drive(jump, other)
            old = self.task(uploader='小林')
            task = core.DownloadTask(old.video, old.option, str(dest))
            with self.assertRaisesRegex(OSError, '保存目录以外'):
                self.name(task, 'custom:title', 'platform_uploader')
            with self.assertRaisesRegex(OSError, '保存位置'):
                task.files.temp(str(jump / '样例.mp4'))
            self.assertEqual(list(other.iterdir()), [])

    @needs('yt_dlp')
    def test_pending_restart(self):
        from dataclasses import replace
        from app import config, task_store
        s = config.Settings(filename_template='custom:published,id,title,saved', subfolder='platform', max_concurrent=0)
        task = self.task(upload_date='20260203', id='AB')
        manager = core.DownloadManager(lambda: s, lambda t: None, lambda *_: None)
        manager.add(task)
        self.assertEqual(task.naming.saved, '')  # 排队时还不算保存日期
        s.filename_template, s.subfolder = 'title', 'none'
        task.video.info.pop('upload_date')
        name = self.name(task, 'title')
        self.assertEqual(name, f'B站/20260203_AB_旅行_{task.naming.saved}.mp4')
        task.naming = replace(task.naming, saved='20261001')
        snapshot = json.loads(json.dumps(task_store._snapshot([task])))
        with mock.patch.object(task_store.config, 'read_json', return_value=snapshot):
            again, = task_store.load()
        manager.restore(again)
        self.assertEqual(self.name(again, 'title'), 'B站/20260203_AB_旅行_20261001.mp4')


@needs('yt_dlp')
@needs_program('ffmpeg')
class SameNameTest(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from .support import _Server
        self.root = Path(tempfile.mkdtemp(dir=_TMP))
        self.dest = self.root / 'saved'
        self.dest.mkdir()
        self.data = {}
        for i, color in enumerate(('red', 'blue'), 1):
            name = f'{i}.mp4'
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-f', 'lavfi', '-i',
                            f'color=c={color}:size=160x120:rate=10:duration=1', '-f', 'lavfi', '-i',
                            f'sine=frequency={i * 440}:duration=1', '-c:v', 'libx264', '-c:a', 'aac', name],
                           cwd=self.root, check=True)
            self.data['/' + name] = (self.root / name).read_bytes()

        self.ranges = []

        def serve(h, n):
            self.ranges.append(h.headers.get('Range'))
            body = self.data[h.path]
            span = re.fullmatch(r'bytes=(\d+)-(\d*)', h.headers.get('Range', ''))
            h.send_response(206 if span else 200)
            if span:
                a, b = int(span[1]), min(int(span[2] or len(body)), len(body) - 1)
                h.send_header('Content-Range', f'bytes {a}-{b}/{len(body)}')
                body = body[a:b + 1]
            h.send_header('ETag', '"test"')
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body)

        self.srv = _Server(serve)
        self.addCleanup(self.srv.close)
        self.settings = core_settings()
        self.manager = core.DownloadManager(lambda: self.settings, lambda t: None, lambda *_: None)

    def task(self, n, title='同名', tag='120p'):
        url = f'http://127.0.0.1:{self.srv.port}/{n}.mp4'
        info = dict(id=str(n), title=title, webpage_url=url, extractor='generic', extractor_key='Generic',
                    formats=[dict(format_id='v', url=url, ext='mp4', vcodec='avc1', acodec='aac')])
        opt = core.QualityOption(tag, tag, 'v', 'video')
        return core.DownloadTask(core.ParsedVideo(url, info, title, '网页', 1, '', [opt]), opt, str(self.dest))

    def verify(self, tasks):
        from pathlib import Path
        from app.history import History
        from app.task_files import output_paths
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        report = [(t.status, Path(t.filepath).name, t.error) for t in tasks], [p for _, p, _ in self.srv.seen]
        self.assertEqual([t.status for t in tasks], [core.DONE] * len(tasks), report)
        self.assertEqual(len({t.filepath for t in tasks}), len(tasks), report)
        for task in tasks:
            source = '/' + task.video.info['id'] + '.mp4'
            self.assertIn(source, report[1])
            self.assertEqual(Path(task.filepath).read_bytes(), self.data[source])
            history.add(task)
            self.assertEqual(history.lookup(task.video.info)[0]['filepath'], task.filepath)
            self.assertEqual(output_paths(task.outputs, ''), [(task.filepath, task.outputs[0]['stamp'])])

    def test_conversion_breaks_halfway(self):
        """转 MP3 转到一半出错（被别的软件结束、盘满了）：重试只再转一次，不用重下，文件夹里只剩成品。以前下过、点了「重新下载」的也一样"""
        from yt_dlp.postprocessor import ffmpeg
        popen, broken = ffmpeg.Popen, []

        class Killed(popen):
            def communicate(self, *args, **kw):         # 写了几秒，还没写完就没了
                if not broken and str(self.args[-1]).endswith('.mp3'):
                    broken.append(self.args[-1])
                    self.kill()
                    self.wait()
                    with open(self.args[-1].removeprefix('file:'), 'wb') as f:
                        f.write(b'half')
                return super().communicate(*args, **kw)
        for again in (False, True):
            with self.subTest(again=again):
                task = self.task(1)
                task.option.kind, task.option.convert, task.overwrite = 'audio', 'mp3', again
                broken.clear()
                with mock.patch.object(ffmpeg, 'Popen', Killed):
                    self.manager._download(task)
                self.assertEqual((task.status, len(broken)), (core.FAILED, 1), task.error)
                sent = self.srv.count
                self.manager._download(task)
                self.assertEqual((task.status, self.srv.count - sent), (core.DONE, 0), task.error)
                self.assertEqual(os.listdir(self.dest), [os.path.basename(task.filepath)])
                self.assertGreater(os.path.getsize(task.filepath), 1000)
                os.remove(task.filepath)

    def test_sequential(self):
        for template in ('title_id', 'title_quality'):
            with self.subTest(template=template):
                self.settings.filename_template = template
                self.srv.seen.clear()
                tasks = [self.task(i) for i in (1, 2)]
                for task in tasks:
                    self.manager._download(task)
                self.verify(tasks)
                if template == 'title_quality':
                    self.assertEqual([os.path.basename(t.filepath) for t in tasks], ['同名 [120p].mp4', '同名 [120p] (2).mp4'])

    def test_generic_same_filename(self):
        """网页直链可能把同名文件都解析成 id=same。卡片、队列、历史都不能串。"""
        from pathlib import Path
        from app.history import History, video_key
        from app.task_files import output_paths

        first, second = self.task(1), self.task(2)
        hist = History(':memory:')
        self.addCleanup(hist.conn.close)
        for i, t in enumerate((first, second), 1):
            path = f'/{i}/same.mp4'
            self.data[path] = self.data[f'/{i}.mp4']
            url = f'http://127.0.0.1:{self.srv.port}{path}'
            t.video.url = t.video.info['webpage_url'] = t.video.info['formats'][0]['url'] = url
            t.video.info['id'] = 'same'
            hist.add_parse('video', video_key(t.video.info), '同名', '网页', '', url)
            self.assertEqual(hist.lookup(t.video.info), [])
            self.manager._download(t)
            self.assertEqual(t.status, core.DONE, t.error)
            hist.add(t)
        self.assertEqual((hist.parse_count(), hist.count()), (2, 2))
        for i, t in enumerate((first, second), 1):
            record, = hist.lookup(t.video.info)
            self.assertEqual(record['filepath'], t.filepath)
            self.assertEqual(Path(t.filepath).read_bytes(), self.data[f'/{i}.mp4'])
            self.assertEqual(output_paths(t.outputs, ''), [(t.filepath, t.outputs[0]['stamp'])])

    def test_title_only_video_original_audio_and_mp3(self):
        """新装只用标题。MP4、提取的 M4A、原始 WebM 和 MP3 同名时，相互不覆盖。"""
        from pathlib import Path
        from app.config import Settings
        self.settings = Settings()
        self.data['/1.webm'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                        '-vn', '-c:a', 'libopus', '-f', 'webm', '-'])
        for ext, codec in [('mp4', 'h264'), ('m4a', 'aac'), ('mp3', 'mp3'), ('webm', 'opus')]:
            for number in (1, 2):
                task = self.task(1)
                info = task.video.info
                if ext == 'webm':
                    info['formats'][0].update(url=task.video.url[:-3] + 'webm', ext='webm', vcodec='none', acodec='opus')
                if ext != 'mp4':
                    task.option = next(o for o in core.build_options(info) if o.kind == 'audio' and o.convert == ('' if ext == 'webm' else ext))
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error)
                path = Path(task.filepath)
                self.assertEqual(path.name, ('同名' if number == 1 else '同名 (2)') + '.' + ext)
                probe = os.path.join(os.path.dirname(PROGRAMS['ffmpeg']), exe_name('ffprobe'))
                streams = json.loads(subprocess.check_output([probe, '-v', 'error', '-show_streams', '-of', 'json', path]))['streams']
                self.assertEqual([s['codec_name'] for s in streams], [codec, 'aac'] if ext == 'mp4' else [codec])
                self.assertEqual((self.dest / '同名.mp4').read_bytes(), self.data['/1.mp4'])
        self.assertEqual((self.dest / '同名.webm').read_bytes(), self.data['/1.webm'])
        self.assertEqual(len(list(self.dest.iterdir())), 8)

    def test_overnight_custom_names(self):
        from datetime import date
        from pathlib import Path
        from app.task_files import TaskNaming
        self.settings.embed_cover = False
        self.data['/1.srt'] = b'1\n00:00:00,000 --> 00:00:00,500\nTest\n'
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                       '-frames:v', '1', '-f', 'mjpeg', '-'])
        root = self.dest / '网页' / '小林'
        root.mkdir(parents=True)
        today = date.today().strftime('%Y%m%d')
        base = f'20240102_{today}_%(id)s $PATH %PATH%'
        old = root / (base + '.zh.srt')
        old.write_bytes(b'user')
        for kind in ('video', 'm4a'):
            task = self.task(1, title='%(id)s $PATH %PATH%')
            task.naming = TaskNaming('custom:published,saved,title', 'platform_uploader', '20240102', '20240102')
            url = task.video.url.rsplit('/', 1)[0]
            task.video.info.update(uploader='小林', thumbnail=url + '/1.jpg', subtitles={'zh': [{'url': url + '/1.srt', 'ext': 'srt'}]})
            if kind == 'm4a':
                task.option = next(o for o in core.build_options(task.video.info) if o.convert == 'm4a')
            else:
                task.save_cover = True
            self.manager._download(task)
            self.assertEqual(task.status, core.DONE, task.error_raw)
            if kind == 'm4a':
                self.assertEqual(Path(task.filepath), root / (base + '.m4a'))
            else:
                for suffix, src in [('.mp4', '.mp4'), ('.jpg', '.jpg'), ('.zh.srt', '.srt')]:
                    self.assertEqual((root / (base + ' (2)' + suffix)).read_bytes(), self.data['/1' + src])
            self.assertEqual(old.read_bytes(), b'user')

    def test_paused_first_finishes_last(self):
        from unittest import mock
        from app import task_store
        self.settings.filename_template = 'title_quality'
        first, second = self.task(1), self.task(2)
        self.manager.on_update = lambda t: setattr(t, '_stop', 'pause') if t.downloaded else None
        self.manager._download(first)
        self.assertEqual(first.status, core.PAUSED)
        path = self.root / 'tasks.json'
        path.write_text(json.dumps(task_store._snapshot([first])), encoding='utf-8')
        self.manager.on_update = lambda t: None
        self.manager._download(second)
        self.verify([second])
        with mock.patch.object(task_store, 'PATH', str(path)):
            resumed, = task_store.load()
        self.manager._download(resumed)
        self.verify([second, resumed])

    def test_playlet_outputs(self):
        from pathlib import Path
        from app import collection
        from app.history import History
        tasks = []
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        for n, episode, label in [(1, 84, '剧' * 90), (2, 85, '剧' * 90), (1, 84, '另一部剧')]:
            item = dict(id=str(n), url=f'https://www.douyin.com/video/{n}', title=label, episode_number=episode)
            entry, = collection.from_playlist(dict(vd_kind='短剧', entries=[item], playlist_count=85))['entries']
            task = self.task(n)
            self.assertTrue(collection.apply_playlet(task.video.info, entry['playlet']))
            task.video.title = task.video.info['title']
            self.manager._download(task)
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertTrue(Path(task.filepath).name.startswith(f'第{episode}集 '))
            self.assertEqual(history.record(history.add(task))['title'], entry['title'])
            tasks.append(task)
        self.verify(tasks)

    def restart(self, *tasks):
        from app import task_store
        from unittest.mock import patch
        with patch.object(task_store, 'PATH', str(self.root / 'restore.json')):
            self.assertEqual(task_store.save(tasks), len(tasks))
            return task_store.load()

    def test_failed_steps(self):
        from pathlib import Path
        from unittest.mock import patch
        for step, target in [('gif', 'app.gif.make'), ('fix', 'app.extractors.fix_mp4_ctts'),
                             ('save', 'app.task_files._move_new')]:
            for restart in (False, True):
                with self.subTest(step=step, restart=restart):
                    task = self.task(1)
                    task.video.info['extractor_key'] = 'Twitter'
                    if step == 'gif':
                        task.option.convert = 'gif'
                    with patch(target, side_effect=OSError('模拟失败 ' + step)):
                        self.manager._download(task)
                    self.assertEqual(task.status, core.FAILED, task.error)
                    self.assertIn(step, task.error_raw)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    hits = self.srv.count
                    if restart:
                        task, = self.restart(task)
                        self.assertEqual(task.status, core.FAILED)
                        self.assertIn(step, task.error_raw)
                        self.assertTrue(Path(task.filepath).is_file())
                    self.manager._download(task)
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(self.srv.count, hits)
                    self.assertEqual(Path(task.filepath).parent, self.dest)
                    self.assertEqual(Path(task.filepath).suffix, '.gif' if step == 'gif' else '.mp4')

    def test_retry_after_another_was_renewed(self):
        """同一张卡片下了两种：一种下完了、最后放进文件夹时盘满了，另一种地址过期、重新解析过。腾出空间点重试，不用再下。
        原来说「来源或选择已变化」，点多少次都一样，下好的一直放在临时文件夹里。2.9.8 存下来的也认；真的换成了别的作品的还是不认"""
        for renewed, saved, again in ((None, '现在', True), ('1', '现在', True), ('1', '2.9.8', True), ('2', '现在', False)):
            with self.subTest(renewed=renewed, saved=saved):
                task = self.task(1, f'盘满 {renewed} {saved}')
                info = task.video.info
                if saved == '2.9.8':
                    info['vd_source_id'] = renewed          # 重新解析过才下完的，那时候的算法把这一项也算进去
                with mock.patch('app.task_files._move_new', side_effect=OSError(28, 'No space left on device')):
                    self.manager._download(task)
                self.assertEqual(task.status, core.FAILED)
                if saved == '2.9.8':
                    task.recovery['source'] = self.manager._source(task, old=True)
                    self.assertNotEqual(task.recovery['source'], self.manager._source(task))
                    task, = self.restart(task)
                elif renewed:
                    task.video.info = {**info, 'vd_source_id': renewed}
                hits = self.srv.count
                self.manager._download(task)
                self.assertEqual((task.status, self.srv.count - hits), (core.DONE if again else core.FAILED, 0), task.error)

    def test_retry_does_not_claim_neighbors(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import task_store
        task = self.task(1)
        task.option.convert = 'gif'
        with patch('app.gif.make', side_effect=OSError('转码失败')):
            self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        user = Path(task.filepath).with_suffix('.temp.mp4')
        user.write_bytes(b'neighbor')
        task, = self.restart(task)
        self.manager.on_update = lambda t: task_store._snapshot([t])
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertTrue(user.exists())
        self.assertEqual(user.read_bytes(), b'neighbor')
        self.assertEqual([o['path'] for o in task.outputs], [task.filepath])

    def test_original_restart(self):
        from unittest.mock import patch
        task = self.task(1, 'restart')
        info = task.video.info
        info['extractor_key'] = 'DouyinShare'
        info['webpage_url'] += '?page'
        info['formats'][0].update(width=3840, height=2160, filesize=520)
        task.option.streams = [('v', 520)]
        task.status = core.FAILED
        task, = self.restart(task)
        self.assertTrue(task.refresh_source)
        self.assertNotIn('url', task.video.info.get('formats', [{}])[0])
        with patch.object(core, 'extract', return_value=info) as again:
            self.manager._reparse(task, task.video.info, core._Logger())
        self.assertEqual(task.video.info['formats'][0]['height'], 2160)
        self.assertEqual(again.call_args.args[0]['vd_want'], {'v': (520, 3840, 2160, 'avc1')})         # 抖音只在作品网页里给的那几档，说了要它、是哪一份，才会再去拿

    def test_original_restart_from_older_version(self):
        """2.9.0 存下的失败抖音任务只有身份字段，没有画质记录。升级后重试不能永远报「没拿到原来的画质」。"""
        from unittest.mock import patch

        def saved(title, keep_formats):
            task = self.task(1, title)
            info = task.video.info
            info['extractor_key'] = 'DouyinShare'
            info['webpage_url'] += '?page'
            info['formats'][0].update(width=3840, height=2160, filesize=520)
            task.option.streams = [('v', 520)]
            task.status = core.FAILED
            task, = self.restart(task)
            self.assertTrue(task.refresh_source)
            if not keep_formats:
                # 2.9.0 的存盘内容：_IDENTITY_KEYS 加 vd_source_id、ext、duration，见 fa17df1 的 task_store._snapshot
                task.video.info.pop('formats')
                self.assertLessEqual(set(task.video.info), {*core._IDENTITY_KEYS, 'vd_source_id', 'ext', 'duration'})
            return task, info

        task, info = saved('legacy', False)
        with patch.object(core, 'extract', return_value=info):
            new = self.manager._reparse(task, task.video.info, core._Logger())
        self.assertIs(task.video.info, new)
        self.assertEqual((new['formats'][0]['height'], new['formats'][0]['url']), (2160, info['formats'][0]['url']))
        # 没有画质记录时，作品和格式编号仍要对得上。
        for change in (dict(id='other'), dict(formats=[dict(info['formats'][0], format_id='720p')]),
                       dict(extractor_key='Generic')):
            task, info = saved('legacy-' + next(iter(change)), False)
            old = task.video.info
            with patch.object(core, 'extract', return_value=dict(info, **change)), \
                    self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, old, core._Logger())
            self.assertIs(task.video.info, old)
        # 有记录的任务照旧严格比对：宽高、大小任何一项变了都不接着下。
        for change in (dict(height=1080), dict(filesize=40)):
            task, info = saved('strict-' + next(iter(change)), True)
            old = task.video.info
            self.assertEqual(old['formats'][0]['height'], 2160)
            with patch.object(core, 'extract', return_value=dict(info, formats=[dict(info['formats'][0], **change)])), \
                    self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, old, core._Logger())
            self.assertIs(task.video.info, old)

    def test_original_needs_a_person(self):
        """4K 下到一半地址过期，重新解析只给了 1080p，别的要人机验证：照实说，任务上才有「去验证」。原来只说「没拿到原来的画质」"""
        from unittest.mock import patch
        from app import human_check
        task = self.task(1, 'gate')
        info = task.video.info
        fmt = dict(format_id=task.option.format, url=info['webpage_url'], width=3840, height=2160, filesize=520)
        info.update(extractor_key='DouyinShare', formats=[fmt])
        task.option.streams = [(task.option.format, 0)]
        for shut, want in ((True, '抖音要求人机验证'), (False, '这次没拿到原来的抖音画质')):
            less = dict(info, vd_source_side=2160, vd_shut=shut, formats=[dict(fmt, format_id='1080p', height=1080, vd_unconfirmed='timeout')])
            with patch.object(core, 'extract', return_value=less), self.assertRaisesRegex(Exception, want) as e:
                self.manager._reparse(task, info, core._Logger())
            self.assertEqual(human_check.asked(core.friendly_error(e.exception)[0], 'https://v.douyin.com/a/'), 'douyin.com' if shut else '')
        self.assertIs(task.video.info, info)

    def test_refresh_original(self):
        from unittest.mock import patch
        task = self.task(1, 'original')
        info = task.video.info
        info['extractor_key'] = 'DouyinShare'
        fid = task.option.format
        task.option.streams = [(fid, 0)]
        fmt = dict(format_id=fid, url=info['webpage_url'], width=3840, height=2160, filesize=520)
        info['formats'] = [fmt]
        for change in (dict(formats=[dict(fmt, filesize=40)]), dict(id='other'), dict(formats=[dict(fmt, height=1080)])):
            with patch.object(core, 'extract', return_value=dict(info, **change)), self.assertRaises(core.yt().DownloadError):
                self.manager._reparse(task, info, core._Logger())
        self.assertEqual(task.video.info['formats'][0]['height'], 2160)

    def test_refresh_forgets_the_kept_one(self):
        """下载时又去问了一次网站：拿到了新地址，或者作品没有了，早先留着的解析结果（parse_cache）都不能再用。断网、要人机验证、用户自己停下的不算，还留着。
        手机上是 offline/parse_cache.py 的 test_work_is_gone"""
        from unittest.mock import patch
        task = self.task(1, 'kept')
        info, told = task.video.info, []
        self.manager.reparsed = told.append

        def stop(*_a, **_k):
            task._stop = 'pause'
            raise ValueError('HTTP Error 404: Not Found')
        for name, answer, gone in (('拿到了新地址', dict(return_value=info), True), ('没有了', dict(side_effect=ValueError('HTTP Error 404: Not Found')), True),
                                   ('人机验证', dict(side_effect=ValueError('抖音要求人机验证（这个网络解析得太频繁了）：过一个小时左右，或者换一个网络再试')), False),
                                   ('断网', dict(side_effect=ValueError('Unable to download webpage: <urlopen error [Errno 11001] getaddrinfo failed>')), False),
                                   ('点了暂停', dict(side_effect=stop), False)):
            told.clear()
            with self.subTest(name), patch.object(core, 'extract', **answer):
                try:
                    self.manager._reparse(task, info, core._Logger())
                except Exception as e:  # noqa: BLE001
                    self.assertNotEqual(name, '拿到了新地址', e)
                self.assertEqual(told, [info['webpage_url']] if gone else [])

    def test_refresh_same_file_other_name(self):
        """原来选的那一份，这次是从另一个播放入口拿到的，名字就不一样（1080p 和原画常常是同一份文件）：照文件认，接得上。名字被别的文件占着也一样；大小差一点的不是同一份。
        手机上是 VideoRestoreTest 里同名的那条"""
        from unittest.mock import patch
        task = self.task(1, 'named')
        info = task.video.info

        def one(fid, height, size, note=None):
            return dict(format_id=fid, url=f'{info["webpage_url"]}{fid}', width=height * 16 // 9, height=height, vcodec='h264', acodec='aac', filesize=size, format_note=note)
        low = one('540p', 576, 50)
        for was, now, where in (('1080p', [one('original', 1080, 300, '原画')], 'original'), ('original', [one('original', 720, 90), one('1080p', 1080, 300)], '1080p'),
                                ('original', [one('1080p', 1080, 300)], '1080p'), ('1080p', [one('original', 1080, 301, '原画')], '')):
            info.update(extractor_key='DouyinShare', formats=[low, one(was, 1080, 300)])
            task.video.info, task.option.streams = info, [(was, 300)]
            with self.subTest(was, where=where), patch.object(core, 'extract', return_value=dict(info, formats=[low, *now])):
                if where:
                    got = self.manager._reparse(task, info, core._Logger())['formats']
                    self.assertEqual({f['format_id']: f['url'] for f in got}, {i: info['webpage_url'] + x for i, x in (('540p', '540p'), (was, where))})
                else:
                    self.assertRaisesRegex(core.yt().DownloadError, '没拿到原来的抖音画质', self.manager._reparse, task, info, core._Logger())

    def test_refresh_changed_music(self):
        """图文的配乐都叫 music，也不说有多大：原来选的是 M4A，这次给的是 MP3，不当成同一份。没关过软件的、失败以后重开的都一样。手机上是 VideoRestoreTest 里同名的那条"""
        from unittest.mock import patch
        m4a, mp3 = (dict(format_id='music', url=f'https://example.invalid/a.{ext}', ext=ext, vcodec='none', acodec=codec) for ext, codec in (('m4a', 'aac'), ('mp3', 'mp3')))
        for again in (False, True):
            for now in (m4a, mp3):
                task = self.task(1, 'music')
                task.video.info.update(extractor_key='DouyinShare', webpage_url='https://www.douyin.com/note/1', formats=[m4a])
                task.option.streams = [('music', 0)]
                if again:
                    task.status = core.FAILED
                    task, = self.restart(task)
                info = task.video.info
                with self.subTest(again=again, now=now['ext']), patch.object(core, 'extract', return_value=dict(info, formats=[dict(now, url=now['url'] + '?new')])):
                    if now is m4a:
                        self.assertEqual([f['url'] for f in self.manager._reparse(task, info, core._Logger())['formats']], [m4a['url'] + '?new'])
                    else:
                        self.assertRaisesRegex(core.yt().DownloadError, '没拿到原来的抖音画质', self.manager._reparse, task, info, core._Logger())

    def test_refresh_one_of_several(self):
        """一个网页、一条推文里有好几个视频，一个一张卡片：地址过期了重新解析，拿到的是一串，从里面找回原来那个。没关过软件的、失败以后重开的都一样。手机上是 VideoRestoreTest 里同名的那条"""
        from unittest.mock import patch
        for again in (False, True):
            task = self.task(2, 'second')
            task.video.info.update(extractor='twitter', extractor_key='Twitter')            # 编号是网站给的
            if again:
                task.status = core.FAILED
                task, = self.restart(task)
            info = task.video.info
            one = lambda n: dict(id=n, title='t', extractor='twitter', extractor_key='Twitter', webpage_url=info['webpage_url'], formats=[dict(format_id='v', url=f'https://example.invalid/{n}', ext='mp4', vcodec='avc1', acodec='aac')])         # noqa: E731
            for given, want in (('123', 'https://example.invalid/2'), ('13', ''), ('122', '')):          # 没有它了、有两个分不清是哪一个的，照实说
                with self.subTest(given, again=again), patch.object(core, 'extract', return_value={'_type': 'playlist', 'id': 'page', 'entries': [one(n) for n in given]}):
                    if want:
                        self.assertEqual([f['url'] for f in self.manager._reparse(task, info, core._Logger())['formats']], [want])
                    else:
                        self.assertRaisesRegex(core.yt().DownloadError, '没有拿到下载地址', self.manager._reparse, task, info, core._Logger())

    def test_named_by_its_place(self):
        """网站没给编号，内核照第几个、照文件名起的（〈网页〉-2、main）：网页改过以后，同一个叫法就是另一个视频、另一种清晰度了，不能接到它上面。
        和原来的地址、长宽都一样的才算，后面的签名每次都变，不管它。失败以后重开的没有原来的地址，也不算。手机上是 VideoRestoreTest 里同名的那条"""
        from unittest.mock import patch
        task = self.task('page-2', 'second')
        page = task.video.info['webpage_url']
        one = lambda name, where, h=1080, fid='v', key='Generic': dict(id=name, title='t', extractor=key.lower(), extractor_key=key, webpage_url=page, formats=[dict(format_id=fid, url=f'https://cdn.example.invalid/{where}', ext='mp4', vcodec='avc1', acodec='aac', width=h * 16 // 9, height=h)])         # noqa: E731
        a, b = one('page-1', 's/a.mp4?t=2'), one('page-2', 's/b.mp4?t=2')
        for name, mine, given, want in (('先后没变', one('page-2', 's/b.mp4?t=1'), (a, b), True), ('换了先后', one('page-2', 's/a.mp4?t=1'), (a, b), False), ('前面多了一个', one('page-2', 's/x.mp4'), (a, b), False),
                                        ('变成了低的', one('page-2', 's/b.mp4?t=1', 1440), (a, b), False), ('文件名一样', one('main', '1/main.mp4?t=1'), (a, one('main', '1/main.mp4?t=2')), True),
                                        ('文件名一样，换了一集', one('main', '1/main.mp4'), (a, one('main', '2/main.mp4')), False), ('没有同一档', one('page-2', 's/b.mp4', fid='w'), (a, b), False), ('别的解析器，换了先后', one('page-2', 's/a.mp4', key='HTML5MediaEmbed'), (a, one('page-2', 's/b.mp4', key='HTML5MediaEmbed')), False),
                                        ('只差 ? 后面的编号，没变', one('page-2', 'play?id=b&Expires=1&sign=1'), (one('page-1', 'play?id=a&Expires=2&sign=2'), one('page-2', 'play?id=b&Expires=2&sign=2')), True),
                                        ('只差 ? 后面的编号，换了先后', one('page-2', 'play?id=a&sign=1'), (one('page-1', 'play?id=b&sign=2'), one('page-2', 'play?id=c&sign=2')), False),
                                        ('过期时间叫 exp，照样认得出', one('page-2', 'play?video_id=b&sig=0&exp=1798400000'), (one('page-1', 'play?video_id=a&sig=1&exp=1798403600'), one('page-2', 'play?video_id=b&sig=1&exp=1798403600')), True),
                                        ('? 后面的换了先后，还是那几样', one('page-2', 'play?id=b&q=1080&sign=1'), (one('page-1', 'play?sign=2&q=1080&id=a'), one('page-2', 'play?sign=2&q=1080&id=b')), True),
                                        ('照作者、从第几秒开始分得出', one('page-2', 'play?author_id=2&start_time=30&wsTime=1'), (one('page-1', 'play?author_id=1&start_time=30&wsTime=2'), one('page-2', 'play?author_id=2&start_time=30&wsTime=2')), True),
                                        ('签名叫 authCode、auth_info', one('page-2', 'play?id=b&authCode=1&auth_info=1'), (one('page-1', 'play?id=a&authCode=2&auth_info=2'), one('page-2', 'play?id=b&authCode=2&auth_info=2')), True),
                                        ('同一个名字写了两遍，换了先后', one('page-2', 'play?part=a&part=b'), (one('page-1', 'play?part=a&part=c'), one('page-2', 'play?part=b&part=a')), False),
                                        ('作者换了', one('page-2', 'play?author_id=2&auth_key=1'), (one('page-1', 'play?author_id=3&auth_key=2'), one('page-2', 'play?author_id=4&auth_key=2')), False),
                                        ('只有签名不一样，分不清', one('page-2', 'play?token=a'), (one('page-1', 'play?token=b'), one('page-2', 'play?token=c')), False),
                                        ('没有原来的地址', dict(one('page-2', 's/b.mp4'), formats=[{**b['formats'][0], 'url': None}]), (a, b), False),
                                        ('网站自己的编号正好这样结尾，换了服务器', one('777_121', 'old/b.mp4', key='VKWallPost'), (one('777_120', 'a.mp4', key='VKWallPost'), one('777_121', 'new/b.mp4', key='VKWallPost')), True),
                                        ('前面不是网页的编号，也是照第几个起的', one('777_2', 'old/b.mp4', key='VKWallPost'), (one('777_1', 'a.mp4', key='VKWallPost'), one('777_2', 'new/b.mp4', key='VKWallPost')), False),
                                        ('有几个没解析成，数字比个数大', one('page-7', 'old/b.mp4', key='Gab'), (one('page-5', 'a.mp4', key='Gab'), one('page-7', 'new/b.mp4', key='Gab')), False)):
            task.video.info = info = mine
            with self.subTest(name), patch.object(core, 'extract', return_value={'_type': 'playlist', 'id': 'page', 'entries': list(given)}):
                if want:
                    self.assertEqual([f['url'] for f in self.manager._reparse(task, info, core._Logger())['formats']], [given[1]['formats'][0]['url']])
                else:
                    self.assertRaisesRegex(core.yt().DownloadError, '没有拿到下载地址', self.manager._reparse, task, info, core._Logger())
        # 有好几档的，看的是选的那一档：别的换过了不要紧，选的换了就不是它了
        low = one('page-2', 's/b_low.mp4?t=1', 360, 'low')['formats'][0]
        for name, other, mine, want in (('没选的那档换了', 's/b_new.mp4', 's/b.mp4', True), ('没选的那档没有了', '', 's/b.mp4', True), ('选的那档换了', 's/b_low.mp4', 's/c.mp4', False)):
            task.video.info = info = one('page-2', 's/b.mp4?t=1')
            info['formats'].append(low)
            now = one('page-2', mine + '?t=2')
            now['formats'] += [dict(low, url=f'https://cdn.example.invalid/{other}')] if other else []
            with self.subTest(name), patch.object(task.option, 'streams', [('v', 0)]), patch.object(core, 'extract', return_value={'_type': 'playlist', 'id': 'page', 'entries': [a, now]}):
                if want:
                    # 换过了的那一档不能悄悄换成别的：留着原来的地址，也许还能用
                    self.assertEqual([f['url'] for f in self.manager._reparse(task, info, core._Logger())['formats']], [now['formats'][0]['url'], *([low['url']] if other else [])])
                else:
                    self.assertRaisesRegex(core.yt().DownloadError, '没有拿到下载地址', self.manager._reparse, task, info, core._Logger())

    def test_refresh_leaves_the_others(self):
        """同一张卡片下两种清晰度，原画的地址过期、重新解析：另一种这次给的是别的文件（编号没变）的话，留着原来那一份。
        不然轮到它的时候，悄悄下成了低的，写的还是原来选的那一种"""
        from unittest.mock import patch
        task = self.task(1, 'two')
        info, fid = task.video.info, task.option.format
        task.option.streams = [(fid, 520)]
        big, low, same = (dict(format_id=i, url=info['webpage_url'] + i, width=w, height=h, filesize=n) for i, w, h, n in (
            (fid, 3840, 2160, 520), ('720p', 1280, 720, 90), ('540p', 1024, 576, 50)))
        info.update(extractor_key='DouyinShare', formats=[same, low, big])
        new = lambda f, **kw: dict(f, url=f['url'] + '?new', **kw)         # noqa: E731
        with patch.object(core, 'extract', return_value=dict(info, formats=[new(same), new(low, width=1024, height=576, filesize=50), new(big)])):
            got = self.manager._reparse(task, info, core._Logger())
        self.assertEqual(sorted((f['format_id'], f['height'], f['url'][-4:]) for f in got['formats']),
                         sorted([('540p', 576, '?new'), ('720p', 720, low['url'][-4:]), (fid, 2160, '?new')]))
        # 这次根本没给的也留着：原来丢了就没有记录可以核对，下一次给的是别的文件也当成对的
        with patch.object(core, 'extract', return_value=dict(info, formats=[new(big)])):
            got = self.manager._reparse(task, info, core._Logger())
        self.assertEqual(sorted((f['format_id'], f['height']) for f in got['formats']), sorted([('540p', 576), ('720p', 720), (fid, 2160)]))
        task.option.streams = [('720p', 90)]
        with patch.object(core, 'extract', return_value=dict(info, formats=[new(low, width=1920, height=1080, filesize=200)])), \
                self.assertRaisesRegex(core.yt().DownloadError, '没拿到原来的抖音画质'):
            self.manager._reparse(task, got, core._Logger())

    def test_not_given_this_time(self):
        """重新解析成了，这次没给选的那一档（一个网页一个视频的、好几个的都一样）：卡片还照原来的，过一会儿点「重试」再问一次。
        原来换成了没有那一档的，以后点多少次都说「所选清晰度已不可用」，一个请求也不发"""
        from pathlib import Path
        from unittest.mock import patch
        for several in (False, True):
            task = self.task(1, f'missing-{several}')
            info, page = task.video.info, 'https://example.invalid/page'
            high = dict(info['formats'][0], width=1920, height=1080)
            low = dict(high, format_id='low', width=1280, height=720, url=f'http://127.0.0.1:{self.srv.port}/2.mp4')
            info.update(id='page-1', webpage_url=page, formats=[low, dict(high, url=high['url'] + '?sign=1')])
            task.option.streams = [('v', 0)]

            def now(*formats, info=info, several=several):
                one = dict(info, formats=[*formats])
                return {'_type': 'playlist', 'id': 'page', 'entries': [one, dict(one, id='page-2', formats=[dict(low, url='https://example.invalid/other')])]} if several else one
            self.data['/1.mp4?sign=2'] = self.data['/1.mp4']
            asked = []

            def refused(_ydl, name, info, *a, _dl=__import__('yt_dlp').YoutubeDL.dl, **kw):          # 原来的地址过期了
                asked.append(info['url'].partition('?')[2])
                if asked[-1] == 'sign=1':
                    raise core.yt().DownloadError('ERROR: unable to download video data: HTTP Error 403: Forbidden')
                return _dl(_ydl, name, info, *a, **kw)
            with self.subTest(several=several), patch.object(__import__('yt_dlp').YoutubeDL, 'dl', refused):
                with patch.object(core, 'extract', return_value=now(low)):
                    self.manager._download(task)
                self.assertEqual((task.status, task.error, [f['format_id'] for f in task.video.info['formats']]), (core.FAILED, core.FORMAT_GONE, ['low', 'v']), task.error_raw)
                with patch.object(core, 'extract', return_value=now(low, dict(high, url=high['url'] + '?sign=2'))):
                    self.manager._download(task)
                self.assertEqual((task.status, asked[-1]), (core.DONE, 'sign=2'), task.error)
                self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])

    def test_two_refreshes_of_one_card(self):
        """同一张卡片的两个任务先后重新解析：先回来的多给了 1080p，卡片上列了出来，用户又挑了它；后回来的那次，同一个入口给的是 720p。1080p 那一行不能换掉。
        原来后回来的接在它出发时的那份后面，排着队的 1080p 悄悄下成了 720p"""
        from unittest.mock import patch
        task = self.task(1, 'late')
        info, fid = task.video.info, task.option.format

        def one(i, side, size):
            return dict(format_id=i, url=f'{info["webpage_url"]}{i}{side}', width=side * 16 // 9, height=side, vcodec='h265', acodec='aac', ext='mp4', filesize=size, quality=side)
        low = one(fid, 576, 50)
        task.option.streams = [(fid, 50)]
        info.update(extractor_key='DouyinShare', formats=[low], vd_source_side=2160)
        for side, size in ((1080, 300), (720, 90)):             # 后一次出发的时候，手里拿的还是最早的那份
            with patch.object(core, 'extract', return_value=dict(info, formats=[low, one('default', side, size)])):
                self.manager._reparse(task, info, core._Logger())
        self.assertEqual([(f['format_id'], f['height']) for f in task.video.info['formats']], [(fid, 576), ('default', 1080)])
        self.assertEqual([o.res for o in task.video.options if o.kind == 'video'], [1080, 576])

    def test_refresh_after_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        for action in ('changed', 'pause', 'cancel', 'same'):
            with self.subTest(action=action):
                task = self.task(1, action)
                task.status = core.FAILED
                task.cloud = True
                task.video.info['webpage_url'] += '?page'
                partial = Path(task.files.temp(str(self.dest / (action + '.mp4'))) + '.part')
                partial.write_bytes(b'owned')
                task.files.remember(str(partial))
                task, = self.restart(task)
                self.assertTrue(task.refresh_source)
                other = self.dest / ('user-' + action)
                other.write_bytes(b'user')
                calls = self.srv.count

                def reparse(*a, **kw):
                    if action in ('cancel', 'pause'):
                        task._stop = action
                        raise OSError('模拟网络中断')
                    return self.task(2 if action == 'changed' else 1).video.info
                with patch.object(core, 'extract', reparse):
                    self.manager._download(task)
                self.assertEqual(other.read_bytes(), b'user')
                if action == 'same':
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    continue
                self.assertEqual(task.status, {'changed': core.FAILED, 'pause': core.PAUSED, 'cancel': core.CANCELED}[action])
                self.assertFalse(task.outputs)
                self.assertEqual(self.srv.count, calls)
                self.assertEqual(partial.exists(), action != 'cancel')
                if action == 'changed':
                    self.assertIn('作品', task.error_raw)

    def test_failed_partial(self):
        from pathlib import Path
        from unittest.mock import patch
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.ranges.clear()
                task = self.task(1)
                self.settings.connections = 1
                import yt_dlp
                def fail(_ydl, name, *args, **kwargs):
                    Path(name + '.part').write_bytes(self.data['/1.mp4'][:1024])
                    raise OSError('模拟半途失败')
                with patch.object(yt_dlp.YoutubeDL, 'dl', fail):
                    self.manager._download(task)
                self.assertEqual(task.status, core.FAILED, task.error)
                self.assertIn('半途', task.error_raw)
                self.assertTrue(list(self.dest.glob('.vd-*/*.part')))
                if restart:
                    task, = self.restart(task)
                    self.assertEqual(task.status, core.FAILED)
                self.manager._download(task)
                self.verify([task])
                self.assertIn('bytes=1024-' + str(len(self.data['/1.mp4']) - 1), self.ranges)

    def test_network_drive_connected_later(self):
        """保存位置是网络盘 Z:，没连上时点了下载、打开过软件：连上以后点重试能下完，下了一半的接着下，取消能清干净。
        连上前后 Windows 说的真实位置不一样，原来每次都从头下完一整份，再报「下载文件位置已变化」"""
        from pathlib import Path
        from unittest.mock import patch
        import yt_dlp
        self.settings.connections = 1

        def half(_ydl, name, *args, **kwargs):
            Path(name + '.part').write_bytes(self.data['/1.mp4'][:1024])
            raise OSError('模拟半途失败')

        def run(task):
            (self.manager.add if task.status == core.QUEUED else self.manager.resume)(task)
            task._settled.wait(20)
            return task.status
        for i, what in enumerate(('没连上时点了下载', '下到一半', '取消')):
            with self.subTest(what):
                self.dest = self.root / f'Z{i}'
                net_drive(self.dest, self.root / f'nas{i}')
                self.ranges.clear()
                task = self.task(1)
                if what == '没连上时点了下载':
                    with unplugged(self.dest):
                        task = self.task(1)
                        self.assertEqual(run(task), core.FAILED)
                else:
                    with patch.object(yt_dlp.YoutubeDL, 'dl', half):
                        self.assertEqual(run(task), core.FAILED)
                    with unplugged(self.dest):
                        task, = self.restart(task)
                    self.manager.restore(task)
                if what == '取消':
                    self.manager.cancel(task)
                    self.assertEqual(os.listdir(self.dest), [])
                    continue
                self.assertEqual(run(task), core.DONE, task.error)
                self.verify([task])
                self.assertEqual(os.listdir(self.dest), [os.path.basename(task.filepath)])      # 只有这一份
                size = len(self.data['/1.mp4'])
                self.assertEqual('bytes=1024-' + str(size - 1) in self.ranges, what == '下到一半', self.ranges)

    @needs('PySide6')
    def test_failed_retry_queue(self):
        from pathlib import Path
        from unittest.mock import patch, Mock
        from app import task_events
        from app.cloud_ui import CloudMixin
        from app.history import History
        source = self.task(2)
        source.cloud, source.cloud_account = True, 'test'
        history = History(':memory:')
        self.addCleanup(history.conn.close)
        sent = []
        host = Mock(history=history)
        host._batch_done = 0
        host._bg = lambda work, *a: work()
        host._task_path = lambda t: t.filepath
        host.cloud_account.return_value = 'test'
        host.cloud_upload_task = lambda task: CloudMixin.cloud_upload_task(host, task)
        host._cloud_add = lambda paths, *_: sent.extend(paths)
        with patch('app.task_files._move_new', side_effect=OSError('已占用')):
            self.manager._download(source)
        source.video.info['formats'][0]['url'] += '?token=DEMO_ONLY'
        task, = self.restart(source)
        self.assertNotIn('DEMO_ONLY', (self.root / 'restore.json').read_text('utf-8'))
        self.assertEqual(task.status, core.FAILED)
        previous = {}
        def update():
            task_events.advance(previous, task, lambda t, old: task_events.on_status_changed(host, t, old, None))
        update()
        self.assertFalse(sent)
        user = self.dest / Path(task.filepath).name
        user.write_bytes(b'old')
        hits = self.srv.count
        self.manager._download(task)
        update()
        update()
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(self.srv.count, hits)
        self.assertEqual(sent, [(task.filepath, task.outputs[0]['stamp'])])
        self.assertEqual(host._batch_done, 1)
        self.assertEqual(len(history.lookup(task.video.info)), 1)
        self.assertEqual(user.read_bytes(), b'old')
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/2.mp4'])

    def test_bad_cover_keeps_video(self):
        """封面坏了（换成了网页、只下到一半、内容和扩展名对不上）：视频照样合并，有画面有声音，不留临时文件夹。
        原来是画面和声音都下完了才报「Preprocessing: Conversion failed!」，留下两个半成品，点开一个有画面没声音"""
        import shutil
        from pathlib import Path
        from .support import _Server
        subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', '-map', '0:v', '-c', 'copy', 'v.mp4', '-map', '0:a', '-c', 'copy', 'a.m4a',
                        *(x for n in ('c.png', 'c.jpg', 'c.gif', 'c.avif') for x in ('-frames:v', '1', n))], cwd=self.root, check=True)
        self.data.update({'/' + n: (self.root / n).read_bytes() for n in ('v.mp4', 'a.m4a')})
        png, jpg, gif, avif = ((self.root / n).read_bytes() for n in ('c.png', 'c.jpg', 'c.gif', 'c.avif'))
        page = b'<!DOCTYPE html><html><body>login</body></html>'

        def serve(h, n):
            body = {'ok.png': png, 'jpeg.png': jpg, 'page.png': page, 'page.jpg': page, 'half.png': png[:200], 'cut.png': png,
                    'avif.png': avif, 'avif.jpg': avif, 'x.avif': avif, 'gif.jpg': gif}[h.path[1:]]
            h.send_response(200)
            h.send_header('Content-Length', str(len(body)))
            h.end_headers()
            h.wfile.write(body[:60] if h.path == '/cut.png' else body)
        covers = _Server(serve)
        self.addCleanup(covers.close)
        logs = []
        self.manager.log = lambda level, msg, *a: logs.append(f'{level} {msg}')
        ffprobe = str(Path(PROGRAMS['ffmpeg']).with_name('ffprobe.exe' if os.name == 'nt' else 'ffprobe'))
        both, only_save, only_embed = (True, True), (True, False), (False, True)        # 保存封面、写进视频
        for name, good, (save, embed) in (('ok.png', True, both), ('ok.png', True, only_save), ('jpeg.png', True, both), ('jpeg.png', True, only_embed),
                                          ('avif.png', True, both), ('avif.jpg', True, both), ('x.avif', True, only_embed), ('gif.jpg', True, only_save),
                                          ('page.png', False, both), ('page.png', False, only_embed), ('page.jpg', False, both), ('page.jpg', False, only_save),
                                          ('half.png', False, both), ('cut.png', False, both), ('', False, both), ('ok.png', False, (False, False))):
            with self.subTest(cover=name, save=save, embed=embed):
                for p in self.dest.iterdir():
                    shutil.rmtree(p) if p.is_dir() else p.unlink()
                logs.clear()
                task = self.task(1)
                url = task.video.url.rsplit('/', 1)[0]
                task.video.info.update(formats=[dict(format_id='v', url=url + '/v.mp4', ext='mp4', vcodec='avc1', acodec='none'),
                                                dict(format_id='a', url=url + '/a.m4a', ext='m4a', vcodec='none', acodec='mp4a')])
                if name:
                    task.video.info['thumbnail'] = f'http://127.0.0.1:{covers.port}/{name}'
                task.option.format, task.save_cover, self.settings.embed_cover = 'v+a', save, embed
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, (task.error, task.error_raw))
                kinds = subprocess.check_output([ffprobe, '-v', 'error', '-show_entries', 'stream=codec_type', '-of', 'csv=p=0', task.filepath], text=True).split()
                self.assertEqual(kinds, ['video', 'audio'] + ['video'] * (good and embed))
                self.assertEqual(sorted(p.suffix or p.name for p in self.dest.iterdir()), ['.jpg', '.mp4'] if good and save else ['.mp4'])
                self.assertEqual('封面' in task.note, bool(name) and save and not good, task.note)
                for p in self.dest.glob('*.jpg'):               # 名字是 .jpg，里面就得是真的 JPG，不然有的看图软件打不开
                    self.assertEqual(core.gallery.sniff_ext(p.read_bytes()[:16]), 'jpg')
                if good or not (save or embed):                 # 没要封面的、封面好好的，日志里不提
                    self.assertFalse([x for x in logs if '封面' in x])
                if name in ('page.png', 'half.png'):        # 日志里要有真正的原因，光有「Conversion failed!」查不了
                    self.assertRegex('\n'.join(logs), 'warning .*封面.*(Invalid PNG signature|Invalid data found|chunk too big)')

    def test_cancel_while_embedding_the_cover(self):
        """正在把封面写进文件、MP3 刚转好时点了取消：算取消，什么都不留下。原来视频照样显示「已完成」，MP3 会留在隐藏的临时文件夹里"""
        from unittest import mock
        from yt_dlp.postprocessor import EmbedThumbnailPP, FFmpegExtractAudioPP
        subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', '-frames:v', '1', 'c.jpg'], cwd=self.root, check=True)
        self.data['/c.jpg'] = (self.root / 'c.jpg').read_bytes()
        for convert, step in (('', EmbedThumbnailPP), ('mp3', EmbedThumbnailPP), ('mp3', FFmpegExtractAudioPP)):
            with self.subTest(convert or 'mp4', step=step.__name__):
                task, reached, real = self.task(1), [], step.run
                if step is EmbedThumbnailPP:
                    task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/c.jpg'
                if convert:
                    task.option.kind, task.option.convert = 'audio', convert

                def run(pp, info):
                    reached.append(info['filepath'])
                    if step is EmbedThumbnailPP:
                        task._stop = 'cancel'
                    try:
                        return real(pp, info)
                    finally:
                        task._stop = 'cancel'
                with mock.patch.object(step, 'run', run):
                    self.manager._download(task)
                self.assertEqual((len(reached), task.status, task.error), (1, core.CANCELED, ''))
                self.assertEqual(list(self.dest.iterdir()), [])

    def test_error_while_embedding_the_cover(self):
        """往 MP4 里写封面写到一半出错（网络盘断了一下，马上又好了）：后半截已经挪乱了，不能显示「已完成」。重试会重新下。
        原来 yt-dlp 只记一行日志，拿这个乱了的让 ffmpeg 再抄一份带封面的，照样算下好了"""
        import mutagen._util
        for args in (['-c', 'copy', '-movflags', '+faststart', 'web.mp4'], ['-frames:v', '1', 'c.jpg']):
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', *args], cwd=self.root, check=True)
        self.data.update({'/1.mp4': (self.root / 'web.mp4').read_bytes(), '/c.jpg': (self.root / 'c.jpg').read_bytes()})
        task = self.task(1)
        task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/c.jpg'

        def half(f, dest, src, count, *_args):
            f.seek(src + count - count // 2)
            tail = f.read(count // 2)
            f.seek(dest + count - count // 2)
            f.write(tail)
            raise OSError(22, 'Invalid argument')

        def content(path):
            return subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-i', str(path), '-map', '0:v:0', '-map', '0:a:0', '-f', 'md5', '-'],
                                  capture_output=True, stdin=subprocess.DEVNULL).stdout
        with mock.patch.object(mutagen._util, 'move_bytes', half):
            self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertIn('写封面写到一半出错', task.error)
        self.manager._download(task)
        self.assertEqual((task.status, task.error), (core.DONE, ''))
        self.assertEqual(os.listdir(self.dest), [os.path.basename(task.filepath)])
        self.assertEqual(content(task.filepath), content(self.root / '1.mp4'))
        # 还没动到文件就写不成的（盘满了、图的格式不认）：文件是好的，照旧换 ffmpeg 写，不算失败
        self.data['/2.mp4'] = self.data['/1.mp4']
        task = self.task(2, '另一个')
        task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/c.jpg'
        with mock.patch('mutagen.mp4.MP4.save', side_effect=OSError(28, 'No space left on device')):
            self.manager._download(task)
        self.assertEqual((task.status, task.error), (core.DONE, ''))
        self.assertEqual(content(task.filepath), content(self.root / '1.mp4'))

    def test_exit_while_embedding_the_cover(self):
        """往 MP4 里写封面，要把后面的数据整个往后挪，大文件在慢的盘上要好几分钟：挪到一半退出软件，重新打开不能当成下好的。
        原来只再写一遍封面就显示「已完成」，存下来的放到后面全是花的"""
        import mutagen._util
        from app import task_store
        for args in (['-c', 'copy', '-movflags', '+faststart', 'web.mp4'], ['-frames:v', '1', 'c.jpg']):
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', *args], cwd=self.root, check=True)
        self.data.update({'/1.mp4': (self.root / 'web.mp4').read_bytes(), '/c.jpg': (self.root / 'c.jpg').read_bytes()})
        task = self.task(1)
        task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/c.jpg'

        class Gone(BaseException):
            """任务刚存好，进程就没了"""

        def half(f, dest, src, count, *_args):
            f.seek(src + count - count // 2)
            tail = f.read(count // 2)
            f.seek(dest + count - count // 2)
            f.write(tail)
            f.flush()
            task_store.save([task])
            raise Gone

        def content(path):
            return subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-i', str(path), '-map', '0:v:0', '-map', '0:a:0', '-f', 'md5', '-'],
                                  capture_output=True, stdin=subprocess.DEVNULL).stdout
        with mock.patch.object(task_store, 'PATH', str(self.root / 'tasks.json')):
            with mock.patch.object(mutagen._util, 'move_bytes', half), self.assertRaises(Gone):
                self.manager._download(task)
            task, = task_store.load()
        self.manager._download(task)
        self.assertEqual((task.status, task.error), (core.DONE, ''))
        self.assertEqual(os.listdir(self.dest), [os.path.basename(task.filepath)])
        self.assertEqual(content(task.filepath), content(self.root / '1.mp4'))

    def test_paused_while_getting_the_cover(self):
        """下到一半的视频点「继续」，要先重下一遍封面：正好这时候又点暂停、退出软件，再继续还是接着下。
        原来留下半张封面，当成临时文件夹被人动过，已经下好的几个 GB 全不要了，还一直占着磁盘"""
        from unittest import mock
        import yt_dlp
        from yt_dlp.postprocessor import FFmpegThumbnailsConvertorPP
        subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', '-frames:v', '1', 'c.png', '-frames:v', '1', 'c.jpg'], cwd=self.root, check=True)
        self.data.update({'/' + n: (self.root / n).read_bytes() for n in ('c.png', 'c.jpg')})
        self.settings.connections = 1

        def half(_ydl, name, *args, **kwargs):
            with open(name + '.part', 'wb') as f:
                f.write(self.data['/1.mp4'][:1024])
            raise OSError('模拟半途失败')

        def broken(source, dest, *args):           # 正在下封面
            dest.write(source.read(100))
            task._stop = stop
            source.read()
            raise yt_dlp.utils.DownloadCancelled()

        def convert(pp, name, ext):                 # 正在转成 JPG
            with open(name.rsplit('.', 1)[0] + '.' + ext, 'wb') as f:
                f.write(b'half')
            task._stop = stop
            raise yt_dlp.utils.DownloadCancelled()
        for cover, owner, name, fake in (('c.jpg', sys.modules[yt_dlp.YoutubeDL.__module__].shutil, 'copyfileobj', broken),
                                         ('c.png', FFmpegThumbnailsConvertorPP, 'convert_thumbnail', convert)):
            for stop in ('pause', 'cancel'):
                with self.subTest(cover, stop=stop):
                    task = self.task(1, title=cover + stop)
                    task.save_cover, task.video.info['thumbnail'] = True, task.video.url.rsplit('/', 1)[0] + '/' + cover
                    with mock.patch.object(yt_dlp.YoutubeDL, 'dl', half):
                        self.manager._download(task)
                    self.assertEqual(task.status, core.FAILED)
                    with mock.patch.object(owner, name, fake):
                        self.manager._download(task)
                    if stop == 'cancel':
                        self.assertEqual((task.status, list(self.dest.glob('.vd-*'))), (core.CANCELED, []))
                        continue
                    self.assertEqual(task.status, core.PAUSED)
                    task, = self.restart(task)
                    self.ranges.clear()
                    self.manager._download(task)
                    self.assertEqual((task.status, task.note), (core.DONE, ''), task.error)
                    self.assertIn('bytes=1024-' + str(len(self.data['/1.mp4']) - 1), self.ranges)
                    self.assertEqual(list(self.dest.glob('.vd-*')), [])

    def test_audio_says_nothing_about_covers(self):
        """「仅音频」是从视频里取的音轨，本来就不下封面：开着「封面」也不能说「封面没有存下来」"""
        task = self.task(1)
        task.video.info['thumbnail'] = 'http://127.0.0.1:9/c.png'
        task.option.kind, task.option.convert, task.save_cover = 'audio', 'm4a', True
        logs = []
        self.manager.log = lambda level, msg, *a: logs.append(msg)
        self.manager._download(task)
        self.assertEqual((task.status, task.note, [x for x in logs if '封面' in x]), (core.DONE, '', []), task.error)
        self.assertEqual([p.suffix for p in self.dest.iterdir()], ['.m4a'])

    def test_locked_cover_leaves_no_folder(self):
        """杀毒软件正好占着坏掉的封面、当时删不掉：收尾时再删一次，不留下「.vd-」文件夹"""
        from unittest import mock
        page = b'<!DOCTYPE html><html></html>'
        self.data['/bad.png'] = page
        task = self.task(1)
        task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/bad.png'
        task.save_cover = True
        remove, locked = os.remove, []

        def busy(path, *a, **k):
            if str(path).endswith('.png') and not locked:
                locked.append(path)
                raise PermissionError(13, 'WinError 32', str(path))
            return remove(path, *a, **k)
        with mock.patch('os.remove', busy):
            self.manager._download(task)
        self.assertEqual((task.status, len(locked)), (core.DONE, 1), task.error)
        self.assertEqual([p.suffix or p.name for p in self.dest.iterdir()], ['.mp4'])

    def test_live_cover_never_deletes_neighbors(self):
        """录直播时文件直接写在用户的文件夹里：旁边同名的图可能是用户自己的，打不开也不能删"""
        from types import SimpleNamespace
        from app.core.manager import _cover_optional
        mine = self.dest / '直播.jpg'
        mine.write_bytes(b'not a picture')
        info = {'thumbnails': [{'url': 'http://x/a.jpg', 'filepath': str(mine)}], '__files_to_move': {}, 'filepath': str(self.dest / '直播.ts')}
        ydl = SimpleNamespace(run_pp=lambda pp, info: info, _write_thumbnails=lambda *a: [], params={'writethumbnail': True})
        lost = _cover_optional(ydl, SimpleNamespace(id=1, save_cover=True), lambda *a: None, False)
        ydl.run_pp(SimpleNamespace(pp_key=lambda: 'ThumbnailsConvertor'), info)
        self.assertEqual((len(lost), mine.read_bytes(), info['thumbnails'][0].get('filepath')), (1, b'not a picture', None))
        # 解析内核能单独更新：以后里面改了名字，封面这层就不管了，视频照样能下
        self.assertEqual(_cover_optional(SimpleNamespace(run_pp=1), None, None, True), [])

    def test_cover_kept_when_only_embedding_fails(self):
        """封面本身是好的、只是没写进视频里：要保存的封面照样留着"""
        from unittest.mock import patch
        from yt_dlp.postprocessor.embedthumbnail import EmbedThumbnailPP
        subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', '-y', '-i', '1.mp4', '-frames:v', '1', 'c.png'], cwd=self.root, check=True)
        self.data['/c.png'] = (self.root / 'c.png').read_bytes()
        task = self.task(1)
        task.video.info['thumbnail'] = task.video.url.rsplit('/', 1)[0] + '/c.png'
        task.save_cover = True

        def fail(pp, info):
            raise OSError('写不进去')
        with patch.object(EmbedThumbnailPP, 'run', fail):
            self.manager._download(task)
        self.assertEqual((task.status, task.note), (core.DONE, ''), task.error)
        self.assertEqual(sorted(p.suffix or p.name for p in self.dest.iterdir()), ['.jpg', '.mp4'])

    def test_failed_neighbors(self):
        from pathlib import Path
        from unittest.mock import patch
        tasks = [self.task(i) for i in (1, 2)]
        with patch('app.task_files._move_new', side_effect=OSError('移出失败')):
            for task in tasks:
                self.manager._download(task)
        a, b = self.restart(*tasks)
        other = self.dest / (Path(a.filepath).parent.name + '-other')
        other.mkdir()
        user = other / Path(a.filepath).name
        user.write_bytes(b'other')
        p = Path(a.filepath)
        p.write_bytes(b'replaced')
        self.manager._download(a)
        self.assertEqual(a.status, core.FAILED)
        self.manager.cancel(a)
        self.assertEqual((p.read_bytes(), user.read_bytes()), (b'replaced', b'other'))
        self.assertEqual(Path(b.filepath).read_bytes(), self.data['/2.mp4'])
        self.manager.restore(b)
        self.assertTrue(self.manager.remove(b))
        self.assertTrue(Path(b.filepath).exists())
        b.video.info['id'] = 'changed'
        self.manager._download(b)
        self.assertEqual(b.status, core.FAILED)
        self.assertTrue(Path(b.filepath).exists())

    def test_competing_and_restart(self):
        import hashlib
        from concurrent.futures import ThreadPoolExecutor
        from pathlib import Path
        from unittest import mock
        from app import task_store
        from app.task_files import signature
        neighbors = [self.dest / name for name in ('同名 [120p].mp4', '同名 [120p].mp4.keep',
                     '同名 [120p].mp4.part', '同名 [120p].zh.srt', '同名 [120p].jpg', '旁边.txt')]
        for p in neighbors:
            p.write_bytes(p.name.encode())

        def snapshot():
            return [(signature(p), hashlib.sha256(p.read_bytes()).hexdigest()) for p in neighbors]
        before = snapshot()
        for titles in [('同名', '同名'), ('剧' * 85 + '1', '剧' * 85 + '2'), ('a:b', 'a：b')]:
            tasks = [self.task(i, title) for i, title in enumerate(titles, 1)]
            tasks[0].overwrite = True
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(self.manager._download, tasks))
            self.verify(tasks)
        first = self.task(1, tag='360p')
        self.manager._download(first)
        self.verify([first])
        neighbors.append(Path(first.filepath))
        self.assertEqual(snapshot()[:-1], before)
        before = snapshot()
        for stop in ('cancel', 'pause'):
            task = self.task(2)
            self.manager.on_update = lambda t: setattr(t, '_stop', stop) if t.downloaded else None
            self.manager._download(task)
            self.assertEqual(task.status, core.CANCELED if stop == 'cancel' else core.PAUSED)
            if stop == 'pause':
                path = self.root / 'tasks.json'
                path.write_text(json.dumps(task_store._snapshot([task])), encoding='utf-8')
                with mock.patch.object(task_store, 'PATH', str(path)):
                    resumed, = task_store.load()
                self.manager.on_update = lambda t: None
                self.manager._download(resumed)
                self.verify([resumed])
            self.assertEqual(snapshot(), before)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_replaced_before_publish(self):
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        changed = []

        def replace(t, _):
            p = Path(t.filepath)
            p.write_bytes(b'user replacement')
            t.files.collect()  # 退出保存进度时，也不能把替换品重新认领
            changed.append(p)

        with patch.object(self.manager, '_download_extras', replace):
            self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertFalse(task.outputs)
        task.files.cleanup()
        self.assertEqual(changed[0].read_bytes(), b'user replacement')

    def test_cancel_danmaku(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import danmaku
        from .render import DanmakuAreaTest
        for stop in ('cancel', 'pause', 'replace'):
            task = self.task(1, title=stop)
            url = task.video.url.rsplit('/', 1)[0]
            task.video.info.update(subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})
            self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
            self.settings.save_danmaku = self.settings.burn_danmaku = True

            def interrupt(*args, **kwargs):
                if stop == 'replace':
                    Path(task.danmaku_xml).write_bytes(b'user')
                task._stop = 'pause' if stop == 'pause' else 'cancel'
                raise InterruptedError()

            with patch.object(danmaku, 'burn', interrupt):
                self.manager._download(task)
            self.assertEqual(task.status, core.PAUSED if stop == 'pause' else core.CANCELED, task.error)
            if stop == 'replace':
                self.assertEqual(Path(task.danmaku_xml).read_bytes(), b'user')
                continue
            if stop == 'cancel':
                self.assertFalse(list(self.dest.glob('.vd-*')))
            task._stop = None
            self.settings.save_danmaku = False
            self.manager._download(task)
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertFalse(task.danmaku_xml)
            self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_cancel_blocked_subtitle_runs_next(self):
        import threading
        import time
        from pathlib import Path
        from .support import _Server
        reached, release, done = (threading.Event() for _ in range(3))
        part = b'1\n00:00:00,000 --> 00:00:00,100\n' + b'x' * 8192

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(part) + 2))
            h.end_headers()
            h.wfile.write(part)
            if n == 2:
                reached.set()
            release.wait(12)
            h.wfile.write(b'\n\n')
        server = _Server(serve)
        self.addCleanup(server.close)
        self.settings.max_concurrent = 2
        self.settings.embed_subs = False
        first, second, last = self.task(1), self.task(2), self.task(1)
        old = self.dest / '同名 [120p].mp4'
        old.write_bytes(b'mine')
        for task in (first, second):
            task.video.info['subtitles'] = {'zh': [{'url': f'http://127.0.0.1:{server.port}/sub.srt', 'ext': 'srt'}]}
        self.manager.on_update = lambda t: done.set() if t is last and t.status == core.DONE else None
        try:
            for task in (first, second, last):
                self.manager.add(task)
            self.assertTrue(reached.wait(6), (first.error, second.error))
            self.assertEqual(last.status, core.QUEUED)
            partial = Path(first.filepath).with_suffix('.zh.srt.part')
            for _ in range(100):
                if partial.exists():
                    break
                time.sleep(0.01)
            self.assertTrue(partial.exists())
            self.manager.cancel(first)
            self.assertTrue(first._settled.wait(2))
            self.assertEqual(first.status, core.CANCELED)
            self.assertTrue(done.wait(4), last.error)
            self.assertEqual(Path(last.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertEqual(Path(second.filepath).read_bytes(), self.data['/2.mp4'])
            self.assertFalse(partial.exists())
        finally:
            release.set()
            for task in (first, second, last):
                task._settled.wait(8)
        self.assertEqual(second.status, core.DONE, second.error)
        self.assertEqual(Path(second.filepath).with_suffix('.zh.srt').read_bytes(), part + b'\n\n')
        self.assertEqual(old.read_bytes(), b'mine')
        self.assertEqual(server.count, 2)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_subtitle_offline_has_limited_retries(self):
        from pathlib import Path
        from unittest.mock import patch
        from .support import _Server
        server = _Server(lambda h, n: h.send_error(503))
        self.addCleanup(server.close)
        task = self.task(1)
        task.video.info['subtitles'] = {'zh': [{'url': f'http://127.0.0.1:{server.port}/sub.srt', 'ext': 'srt'}]}
        with patch.object(core, '_retry_sleep', lambda n: 0):
            self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertIn(server.count, (2, 3))
        self.assertFalse(task.attachments)

    def test_resume_does_not_claim_unrelated_subtitle(self):
        self._resume_with_neighbor('before', '.zh.srt.part')

    def test_resume_preserves_subtitle_added_while_waiting_for_slot(self):
        self._resume_with_neighbor('slot', '.zh.srt.part')

    def test_resume_preserves_subtitle_added_during_playlist_read(self):
        self._resume_with_neighbor('manifest', '.zh.srt')

    def _resume_with_neighbor(self, when, suffix):
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        self.settings.embed_subs = False
        self.data['/sub.srt'] = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'
        url = task.video.url.rsplit('/', 1)[0] + '/sub.srt'
        task.video.info['subtitles'] = {'zh': [{'url': url, 'ext': 'srt'}]}

        def pause(t, _):
            t._stop = 'pause'
            raise core.yt().DownloadCancelled()
        with patch.object(self.manager, '_download_extras', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        neighbor = Path(task.filepath).with_suffix(suffix)

        def place(fn):
            def wrapped(*args, **kwargs):
                value = fn(*args, **kwargs)
                neighbor.write_bytes(b'mine')
                return value
            return wrapped

        task._stop = None
        if when == 'before':
            neighbor.write_bytes(b'mine')
            self.manager._download(task)
        else:
            target, name = (self.manager, '_network_again') if when == 'slot' else (core, 'fix_hls_subs')
            with patch.object(target, name, place(getattr(target, name))):
                self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertTrue(neighbor.exists())
        self.assertEqual(neighbor.read_bytes(), b'mine')
        self.assertFalse(task.attachments)

    def test_stalled_second_subtitle_keeps_video_and_first_subtitle(self):
        import threading
        from pathlib import Path
        from .support import _Server
        release = threading.Event()
        subtitle = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(subtitle)))
            h.end_headers()
            if n == 2:
                release.wait(10)
            h.wfile.write(subtitle)
        server = _Server(serve)
        self.addCleanup(server.close)
        self.settings.embed_subs = False
        self.settings.sub_langs = 'all'
        self.manager._EXTRA_IDLE = 0.8
        task = self.task(1)
        task.video.info['subtitles'] = {lang: [{'url': f'http://127.0.0.1:{server.port}/{lang}.srt', 'ext': 'srt'}]
                                        for lang in ('zh', 'en')}
        try:
            self.manager.add(task)
            self.assertTrue(task._settled.wait(5))
            self.assertEqual(task.status, core.DONE, task.error)
            self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
            self.assertEqual(server.count, 2)
            self.assertEqual(len(task.attachments), 1)
            self.assertEqual(Path(next(iter(task.attachments))).read_bytes(), subtitle)
        finally:
            release.set()
            task._settled.wait(8)

    INLINE = '1\n00:00:00,000 --> 00:00:00,100\n正文内嵌的字幕\n\n'
    REMOTE = b'1\n00:00:00,000 --> 00:00:00,100\ntext\n\n'

    def _inline_subtitle_task(self):
        """zh 的正文就在解析结果里（B 站 CC/AI 字幕），yt-dlp 直接写文件，不经过下载器、没有进度回调。
        en 走下载器，第一次请求只收到响应头就卡住。"""
        import threading
        from .support import _Server
        reached, release = threading.Event(), threading.Event()

        def serve(h, n):
            h.send_response(200)
            h.send_header('Content-Length', str(len(self.REMOTE)))
            h.end_headers()
            if n == 1:
                reached.set()
                release.wait(10)
            h.wfile.write(self.REMOTE)
        server = _Server(serve)
        self.addCleanup(server.close)
        self.addCleanup(release.set)
        self.settings.embed_subs = False
        self.settings.sub_langs = 'all'
        task = self.task(1)
        task.video.info['subtitles'] = {'zh': [{'ext': 'srt', 'data': self.INLINE}],
                                        'en': [{'url': f'http://127.0.0.1:{server.port}/en.srt', 'ext': 'srt'}]}
        return task, reached, release

    def _inline_written(self):
        written = list(self.dest.glob('.vd-*/*.zh.srt'))
        self.assertEqual([p.read_bytes() for p in written], [self.INLINE.encode()])
        return written[0]

    def _delivered(self, task, *suffixes):
        from pathlib import Path
        video = Path(task.filepath)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(video.read_bytes(), self.data['/1.mp4'])
        want = {str(video.with_suffix(s)): self.REMOTE if s in ('.en.srt', '.fr.srt') else self.INLINE.encode() for s in suffixes}
        self.assertEqual({p: Path(p).read_bytes() for p in task.attachments}, want)
        self.assertEqual(sorted(o['path'] for o in task.outputs), sorted([str(video), *want]))
        self.assertEqual(sorted(str(p) for p in self.dest.rglob('*')), sorted([str(video), *want]))

    def test_lyrics_share_song_name(self):
        """歌词和歌曲同名，不带中间的「歌词」：播放器打开歌曲才会自动找到它。文件夹里别人放的同名歌词不动，这一组一起加编号"""
        from pathlib import Path
        lyrics = {core.LYRICS: [{'ext': 'lrc', 'data': self.INLINE}]}
        task = self.task(1)
        task.video.info['subtitles'] = lyrics
        self.manager._download(task)
        self.assertEqual(task.extras, [core.LYRICS])
        self._delivered(task, '.lrc')
        song, theirs = Path(task.filepath), Path(task.filepath).with_suffix('.lrc')
        song.unlink()
        theirs.write_bytes(b'mine')
        again = self.task(1)
        again.video.info['subtitles'] = lyrics
        self.manager._download(again)
        self.assertEqual(Path(again.filepath).name, song.stem + ' (2)' + song.suffix)
        self.assertEqual({p: Path(p).read_text('utf-8') for p in again.attachments}, {str(Path(again.filepath).with_suffix('.lrc')): self.INLINE})
        self.assertEqual(theirs.read_bytes(), b'mine')

    def test_lyrics_after_exit_pause(self):
        """存好歌词、正在下另一种字幕时退出：重开后接着下完，歌词还是和歌曲同名"""
        task, reached, release = self._inline_subtitle_task()
        subs = task.video.info['subtitles']
        task.video.info['subtitles'] = {core.LYRICS: [{'ext': 'lrc', 'data': self.INLINE}], 'fr': subs['en']}
        self.manager.add(task)
        try:
            self.assertTrue(reached.wait(6), task.error)
            self.manager.pause_for_exit()
            self.assertTrue(task._settled.wait(4))
            release.set()
            task, = self.restart(task)
            self.manager._download(task)
        finally:
            release.set()
            task._settled.wait(8)
        self._delivered(task, '.lrc', '.fr.srt')

    def test_cancel_removes_inline_subtitle(self):
        for paused_first in (False, True):
            with self.subTest(paused_first=paused_first):
                task, reached, release = self._inline_subtitle_task()
                self.manager.add(task)
                try:
                    self.assertTrue(reached.wait(6), task.error)
                    self._inline_written()
                    if paused_first:
                        self.manager.pause_for_exit()
                        self.assertTrue(task._settled.wait(4))
                        self.assertEqual(task.status, core.PAUSED)
                        self._inline_written()
                    self.manager.cancel(task)
                    self.assertTrue(task._settled.wait(4))
                finally:
                    release.set()
                    task._settled.wait(8)
                self.assertEqual(task.status, core.CANCELED)
                self.assertEqual([str(p) for p in self.dest.rglob('*')], [])

    def test_exit_pause_keeps_inline_subtitle(self):
        self._exit_pause_inline(restart=False)

    def test_exit_pause_keeps_inline_subtitle_after_restart(self):
        self._exit_pause_inline(restart=True)

    def _exit_pause_inline(self, restart):
        task, reached, release = self._inline_subtitle_task()
        self.manager.add(task)
        try:
            self.assertTrue(reached.wait(6), task.error)
            self._inline_written()
            self.manager.pause_for_exit()
            self.assertTrue(task._settled.wait(4))
            self.assertEqual(task.status, core.PAUSED)
            self._inline_written()
            release.set()
            if restart:
                task, = self.restart(task)
                self.assertEqual(task.status, core.PAUSED)
                self.manager._download(task)
            else:
                self.manager.resume(task)
                self.assertTrue(task._settled.wait(8))
        finally:
            release.set()
            task._settled.wait(8)
        self._delivered(task, '.zh.srt', '.en.srt')

    def test_stalled_subtitle_keeps_inline_subtitle(self):
        self.manager._EXTRA_IDLE = 0.8
        task, reached, release = self._inline_subtitle_task()
        self.manager.add(task)
        try:
            self.assertTrue(task._settled.wait(6))
        finally:
            release.set()
            task._settled.wait(8)
        self._delivered(task, '.zh.srt')

    def test_replaced_inline_subtitle_is_left_alone(self):
        """临时目录里同名但内容不同的字幕是别人放的：不认领、不交付、不删除。"""
        from pathlib import Path
        for action in ('cancel', 'stall'):
            with self.subTest(action=action):
                self.manager._EXTRA_IDLE = 30 if action == 'cancel' else 1.5
                task, reached, release = self._inline_subtitle_task()
                task.video.title = task.video.info['title'] = action
                self.manager.add(task)
                try:
                    self.assertTrue(reached.wait(6), task.error)
                    other = self._inline_written()
                    other.write_bytes(b'mine')
                    if action == 'cancel':
                        self.manager.cancel(task)
                    self.assertTrue(task._settled.wait(6))
                finally:
                    release.set()
                    task._settled.wait(8)
                self.assertEqual(other.read_bytes(), b'mine')
                if action == 'cancel':
                    self.assertEqual(task.status, core.CANCELED)
                    self.assertEqual([str(p) for p in self.dest.rglob('*') if p.is_file()], [str(other)])
                else:
                    self.assertEqual(task.status, core.DONE, task.error)
                    self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
                    self.assertFalse(task.attachments)
                    self.assertEqual([o['path'] for o in task.outputs], [task.filepath])
                other.unlink()
                other.parent.rmdir()

    def test_resume_does_not_claim_unrelated_inline_subtitle(self):
        """暂停期间别人在临时目录放了同名字幕：继续后跳过这条，文件原样保留。"""
        from pathlib import Path
        from unittest.mock import patch
        task = self.task(1)
        self.settings.embed_subs = False
        task.video.info['subtitles'] = {'zh': [{'ext': 'srt', 'data': self.INLINE}]}

        def pause(t, _):
            t._stop = 'pause'
            raise core.yt().DownloadCancelled()
        with patch.object(self.manager, '_download_extras', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        neighbor = Path(task.filepath).with_suffix('.zh.srt')
        neighbor.write_bytes(b'mine')
        task._stop = None
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(Path(task.filepath).read_bytes(), self.data['/1.mp4'])
        self.assertEqual(neighbor.read_bytes(), b'mine')
        self.assertFalse(task.attachments)

    def test_burn_resumes_without_redownload(self):
        from pathlib import Path
        from unittest.mock import patch
        from app import danmaku
        from .render import DanmakuAreaTest
        self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        task = self.task(1)
        task.save_danmaku = True
        url = task.video.url.rsplit('/', 1)[0]
        task.video.info.update(duration=1, subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})

        def pause(*a, **kw):
            task._stop = 'pause'
            raise InterruptedError()
        with patch.object(danmaku, 'burn', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED)
        hits = self.srv.count
        task, = self.restart(task)
        video = Path(task.filepath)
        neighbor = video.with_name(video.stem + core.BURNED_MARK + '.mp4')
        neighbor.write_bytes(b'user')
        os.utime(neighbor, (1000000000, 1000000000))
        self.manager._download(task)
        self.assertEqual(task.status, core.FAILED)
        self.assertEqual(neighbor.read_bytes(), b'user')
        self.assertTrue(video.exists())
        neighbor.rename(self.dest / 'user.mp4')
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(self.srv.count, hits)
        self.assertTrue(task.danmaku_xml)
        self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])
        self.assertEqual(task.filepath, task.burned_path)
        self.assertFalse(list(self.dest.glob('.vd-*')))

    def test_embedded_after_burn_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        from .render import DanmakuAreaTest
        self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.settings.save_subs = self.settings.embed_subs = True
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        self.data['/1.srt'] = b'1\n00:00:00,000 --> 00:00:00,500\nTest\n'
        task = self.task(1)
        task.save_danmaku = task.save_subs = True
        url = task.video.url.rsplit('/', 1)[0]
        task.video.info.update(duration=1, subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}],
                                                     'zh': [{'url': url + '/1.srt', 'ext': 'srt'}]})

        def pause(*a, **kw):
            task._stop = 'pause'
            raise InterruptedError()
        with patch('app.proc_job.run_ffmpeg', pause):
            self.manager._download(task)
        self.assertEqual(task.status, core.PAUSED, task.error_raw)
        self.assertTrue(task.burned_path)
        neighbor = Path(task.filepath).with_suffix('.temp.mp4')
        neighbor.write_bytes(b'neighbor')
        hits = self.srv.count
        task, = self.restart(task)
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error_raw)
        self.assertTrue(task.subs_embedded)
        self.assertEqual(self.srv.count, hits)
        self.assertTrue(neighbor.exists())
        self.assertEqual(neighbor.read_bytes(), b'neighbor')
        self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])

    def test_burned_group_after_restart(self):
        from pathlib import Path
        from unittest.mock import patch
        from .render import DanmakuAreaTest
        self.settings.embed_cover = self.settings.keep_original = False
        self.settings.save_danmaku = self.settings.burn_danmaku = True
        self.settings.filename_template = 'title_quality'
        self.data['/dm.xml'] = DanmakuAreaTest.XML.encode()
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                      '-frames:v', '1', '-f', 'mjpeg', '-'])
        for restart in (False, True):
            with self.subTest(restart=restart):
                title = '重开' if restart else '直接'
                task = self.task(1, title)
                base = title + ' [120p]'
                neighbor = self.dest / (base + '.jpg')
                neighbor.write_bytes(b'user')
                task.save_cover = task.save_danmaku = True
                url = task.video.url.rsplit('/', 1)[0]
                task.video.info.update(thumbnail=url + '/1.jpg', duration=1,
                                       subtitles={'danmaku': [{'url': url + '/dm.xml', 'ext': 'xml'}]})
                if restart:
                    # 只让最后移到下载目录这一步失败，不干扰工作目录内的弹幕、字幕安全改名。
                    from app import task_files
                    move = task_files._move_new

                    def block_publish(src, dst):
                        if Path(dst).parent == self.dest:
                            raise OSError('暂时不能移出')
                        move(src, dst)
                    with patch('app.task_files._move_new', side_effect=block_publish):
                        self.manager._download(task)
                    self.assertEqual(task.status, core.FAILED)
                    self.assertEqual(Path(task.danmaku_xml).stem, Path(task.burned_path).stem)
                    self.assertIn('暂时不能移出', task.error_raw)
                    hits = self.srv.count
                    task, = self.restart(task)
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error_raw)
                if restart:
                    self.assertEqual(self.srv.count, hits)
                video = self.dest / (base + ' (2)' + core.BURNED_MARK + '.mp4')
                cover = self.dest / (base + ' (2).jpg')
                self.assertEqual(Path(task.filepath), video)
                self.assertEqual(Path(task.burned_path), video)
                self.assertEqual({Path(o['path']) for o in task.outputs}, {video, cover})
                self.assertEqual(Path(task.danmaku_xml).stem, video.stem)
                self.assertEqual(Path(task.danmaku_xml).read_bytes(), self.data['/dm.xml'])
                self.assertEqual(cover.read_bytes(), self.data['/1.jpg'])
                self.assertEqual(neighbor.read_bytes(), b'user')

    def test_interrupted_cover(self):
        """封面先下好，视频中途取消或暂停。只清理这次确实写入且没变的封面。"""
        from pathlib import Path
        self.settings.embed_cover = False
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                       '-frames:v', '1', '-f', 'mjpeg', '-'])
        for stop in ('cancel', 'pause', 'replace'):
            task = self.task(1, title=stop)
            task.save_cover = True
            task.video.info.update(thumbnail=task.video.url.rsplit('/', 1)[0] + '/1.jpg')
            changed = []

            def interrupt(t):
                if not t.downloaded or t._stop:
                    return
                t._stop = 'pause' if stop == 'pause' else 'cancel'
                if stop == 'replace':
                    cover, = self.dest.glob('.vd-*/replace*.jpg')
                    cover.write_bytes(b'user replacement')
                    changed.append(cover)

            self.manager.on_update = interrupt
            self.manager._download(task)
            if stop == 'pause':
                self.assertEqual(task.status, core.PAUSED)
                task._stop = None
                self.manager.on_update = lambda t: None
                self.manager._download(task)
                self.assertEqual(task.status, core.DONE, task.error)
                self.assertEqual(Path(task.filepath).with_suffix('.jpg').read_bytes(), self.data['/1.jpg'])
            else:
                self.assertEqual(task.status, core.CANCELED)
            if stop == 'replace':
                self.assertEqual(changed[0].read_bytes(), b'user replacement')
            else:
                self.assertFalse(list(self.dest.glob('.vd-*')), stop)

    @needs('PySide6')
    def test_sidecars_and_backup(self):
        from pathlib import Path
        from app.cloud_ui import CloudMixin
        task = self.task(1)
        url = task.video.url.rsplit('/', 1)[0]
        self.settings.embed_cover = False
        task.save_cover = True
        task.video.info.update(thumbnail=url + '/1.jpg', subtitles={'zh': [{'url': url + '/1.srt', 'ext': 'srt'}]})
        self.data['/1.srt'] = b'1\n00:00:00,000 --> 00:00:00,500\nTest\n'
        self.data['/1.jpg'] = subprocess.check_output([PROGRAMS['ffmpeg'], '-v', 'error', '-i', self.root / '1.mp4',
                                                     '-frames:v', '1', '-f', 'mjpeg', '-'])
        user = self.dest / '同名 [120p].zh.srt'
        user.write_bytes(b'user')
        self.manager._download(task)
        self.assertEqual(task.status, core.DONE, task.error)
        self.assertEqual(user.read_bytes(), b'user')
        sent = {}
        host = types.SimpleNamespace(_task_path=lambda t: t.filepath, _cloud_refresh_task=lambda *_: None,
                                     _cloud_add=lambda paths, *_: sent.update((Path(p), Path(p).read_bytes()) for p, _ in paths))
        CloudMixin.cloud_upload_task(host, task)
        self.assertEqual(sent, {self.dest / ('同名 [120p] (2)' + ext): self.data['/1' + src]
                                for ext, src in [('.mp4', '.mp4'), ('.jpg', '.jpg'), ('.zh.srt', '.srt')]})


class DirectMediaTest(unittest.TestCase):
    def setUp(self):
        from app.core import direct_media
        self.media = direct_media
        self.fmt = dict(format_id='id', url='https://media.example.org/file.mp4', ext='mp4',
                        vcodec='avc1', acodec='mp4a', protocol='https')
        self.opt = core.QualityOption('HD', 'HD', 'id', 'video', streams=[('id', 10)])

    def test_refuse(self):
        for field in ('is_live', 'has_drm', 'cookies', 'manifest_url', 'fragments', 'requires_login',
                      'fragment_base_url', 'requested_fragments', 'is_private'):
            for info in ({field: True, 'formats': [self.fmt]}, {'formats': [dict(self.fmt, **{field: True})]}):
                self.assertFalse(self.media.candidate(info, self.opt), field)
        for change in (dict(acodec='none'), dict(vcodec='none'), dict(protocol='m3u8_native'),
                       dict(http_headers={'Authorization': 'dummy'}), dict(http_headers={'Cookie': 'fake'}),
                       dict(http_headers={'X-Custom': 'required'}), dict(http_headers={'Referer': 'required'})):
            self.assertFalse(self.media.candidate(dict(formats=[dict(self.fmt, **change)]), self.opt))
        for tail in ('index.m3u8', 'master.mpd', '1.ts', 'part.m4s', 'x.mp4?sign=demo', 'x.mp4?expires=1',
                     'auth/private.mp4', 'token/abc.mp4', 'private/123.mp4', 'x.mp4#fragment', 'a%2Fb.mp4',
                     '1e7d06f5f3ae703c4d122a40bef586c1/a.mp4', 'a.mp4\nbad'):
            fmt = dict(self.fmt, url='https://media.example.org/' + tail)
            self.assertFalse(self.media.candidate(dict(formats=[fmt]), self.opt), tail)
        for addr in ('file:///a.mp4', 'http://localhost/a.mp4', 'https://127.0.0.1/a.mp4',
                     'https://person@media.example.org/a.mp4', 'https://cdn.local/a.mp4'):
            self.assertFalse(self.media.candidate(dict(formats=[dict(self.fmt, url=addr)]), self.opt))
        for info in (dict(availability='needs_auth'), dict(http_headers={'Origin': 'site'})):
            self.assertFalse(self.media.candidate(dict(info, formats=[self.fmt]), self.opt))
        self.assertFalse(self.media.candidate(dict(formats=[self.fmt, self.fmt]), self.opt))
        for opt in core.build_options(dict(formats=[self.fmt])):
            if opt.convert:
                self.assertFalse(self.media.candidate(dict(formats=[self.fmt]), opt))
        self.opt.streams.append(('other', 20))
        self.assertFalse(self.media.candidate(dict(formats=[self.fmt]), self.opt))

    @needs_program('ffmpeg')
    def test_public_page_and_selection(self):
        import http.client
        from pathlib import Path
        from unittest.mock import patch
        from .support import _Server
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import parse_results
        folder = Path(tempfile.mkdtemp(dir=_TMP))
        def ff(*args):
            subprocess.run([PROGRAMS['ffmpeg'], '-v', 'error', *args], cwd=folder, check=True)
        ff('-f', 'lavfi', '-i', 'sine=duration=1', '-c:a', 'aac', '-movflags', '+faststart', 'song.m4a')
        for height in (120, 240):
            ff('-f', 'lavfi', '-i', f'color=size=320x{height}:rate=8:duration=1', '-i', 'song.m4a',
               '-c:v', 'libx264', '-c:a', 'copy', '-movflags', '+faststart', f'{height}.mp4')
        ff('-i', '120.mp4', '-c', 'copy', '-an', '-movflags', '+faststart', 'silent.mp4')
        ff('-i', '120.mp4', '-c:v', 'libvpx', '-c:a', 'libopus', 'both.webm')
        ff('-i', 'both.webm', '-c:v', 'copy', '-an', 'silent.webm')
        webm = (folder / 'both.webm').read_bytes()
        (folder / 'init.webm').write_bytes(webm[:webm.index(b'\x1f\x43\xb6\x75')])
        ff('-i', 'song.m4a', '-metadata', 'comment=' + 'a' * 100, '-c:a', 'libmp3lame', 'song.mp3')
        mp3 = (folder / 'song.mp3').read_bytes()
        self.assertEqual(mp3[:3], b'ID3')
        tag_size = 10 + sum(n << (21 - 7 * i) for i, n in enumerate(mp3[6:10]))
        (folder / 'tag.mp3').write_bytes(mp3[:tag_size])
        self.assertGreater(tag_size, 64)
        for name in ('120.mp4', 'song.m4a'):
            data = (folder / name).read_bytes()
            init = data[:data.index(b'mdat') - 4]
            self.assertIn(b'moov', init)
            (folder / ('header' + name[-4:])).write_bytes(init)
        page = b'<video><source src="/120.mp4"><source src="/240.mp4"></video><audio src="/song.m4a"></audio>'
        headers = []
        status = 200
        def serve(h, n):
            name = h.path.lstrip('/')
            headers.append({k.lower() for k in h.headers})
            body = (folder / name).read_bytes() if name and status == 200 else page
            h.send_response(status if name and status < 600 else 200)
            mime = {'m4a': 'audio/mp4', 'mp3': 'audio/mpeg', 'webm': 'video/webm', 'mp4': 'video/mp4'}
            h.send_header('Content-Type', mime.get(name.rsplit('.', 1)[-1], 'text/html'))
            h.send_header('Content-Length', str(len(body)))
            if status == 302:
                h.send_header('Location', '/120.mp4')
            h.end_headers()
            h.wfile.write(body)
        srv = _Server(serve)
        self.addCleanup(srv.close)
        def connection(*a):
            return http.client.HTTPConnection('127.0.0.1', srv.port, timeout=3)
        def fetch(path):
            conn = connection()
            try:
                conn.request('GET', path)
                return conn.getresponse().read()
            finally:
                conn.close()
        names = re.findall(r'src="/([^"]+)"', fetch('/').decode())
        fmts = [dict(self.fmt, format_id=str(i), url='https://media.example.org/' + name,
                     height=(120, 240, 0)[i], ext=name.split('.')[-1], vcodec='none' if i == 2 else 'avc1')
                for i, name in enumerate(names)]
        info = dict(formats=fmts)
        options = [o for o in core.build_options(info) if not o.convert]
        self.assertEqual(len(options), 3)
        key = parse_results.remember((info, options))
        self.addCleanup(parse_results.release_result, key)
        with patch.object(self.media, '_connection', connection):
            for opt in options:
                url = self.media.verify(info, opt)
                name = names[int(opt.format)]
                self.assertTrue(url.endswith('/' + name))
                self.assertEqual(b.direct_media_url(key, parse_results._choice(opt)), url)
                self.assertEqual(fetch('/' + url.rsplit('/', 1)[1]), (folder / name).read_bytes())
            for opt in options:
                chosen = fmts[int(opt.format)]
                url = chosen['url']
                chosen['url'] = 'https://media.example.org/header.' + chosen['ext']
                with self.subTest(kind=chosen['ext']):
                    self.assertFalse(self.media.verify(info, opt))
                chosen['url'] = url
            for ext, names_to_try in [('mp3', ['song.mp3', 'tag.mp3']), ('webm', ['both.webm', 'init.webm', 'silent.webm'])]:
                audio = ext == 'mp3'
                opt = core.QualityOption('test', 'test', 'id', 'audio' if audio else 'video', streams=[('id', 0)])
                for j, name in enumerate(names_to_try):
                    f = dict(self.fmt, url='https://media.example.org/' + name, ext=ext,
                             vcodec='none' if audio else 'vp8', acodec='mp3' if audio else 'opus')
                    with self.subTest(file=name):
                        url = self.media.verify({'formats': [f]}, opt)
                        self.assertEqual(url, '' if j else f['url'])
                        if url:
                            self.assertEqual(fetch('/' + name), (folder / name).read_bytes())
            self.assertFalse(b.direct_media_url('missing', parse_results._choice(options[0])))
            self.assertFalse(b.direct_media_url(key, 'stale'))
            self.assertTrue(all(not h.intersection({'cookie', 'referer', 'authorization', 'origin'}) for h in headers))
            opt = options[0]
            picked = fmts[int(opt.format)]
            picked.pop('acodec')
            self.assertTrue(self.media.verify(info, opt))
            picked['url'] = 'https://media.example.org/silent.mp4'
            self.assertFalse(self.media.verify(info, opt))
            for status in (401, 403, 404, 410, 500, 302, 600):
                self.assertFalse(self.media.verify(info, opt))
            with patch.object(self.media, '_connection', side_effect=TimeoutError):
                self.assertFalse(self.media.verify(info, opt))
