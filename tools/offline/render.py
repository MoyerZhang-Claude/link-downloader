"""弹幕、动图和动态照片。"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock
from testkit import PROGRAMS, needs, needs_program, BRIDGE
from app import core
from . import _TMP


class KsServiceTest(unittest.TestCase):
    def setUp(self):
        from app import ks_service, ks_request, config, secure_store
        self.s, self.r = ks_service, ks_request
        folder = tempfile.TemporaryDirectory(dir=_TMP)
        self.addCleanup(folder.cleanup)
        self.home = folder.name
        for patch in (mock.patch.object(config, 'DATA', self.home),
                      mock.patch.object(secure_store, '_backend', (lambda b: b[::-1], lambda b: b[::-1])),
                      mock.patch('socket.getaddrinfo', side_effect=AssertionError('offline only'))):
            patch.start()
            self.addCleanup(patch.stop)
        self.api = 'https://api.example/parse'
        self.url = 'https://v.kuaishou.com/Post'
        self.card = {'extractor_key': 'KuaishouShare', 'id': '3xtest',
                     'webpage_url': 'https://www.kuaishou.com/short-video/3xtest',
                     'vd_gallery': [{'url': f'https://p.a.yximgs.com/ufile/atlas/a{i}.jpg'} for i in (1, 2)]}
        self.clip = {'image': self.card['vd_gallery'][1]['url'], 'video': 'https://a.wsukwai.com/ksc2/v.mp4'}
        self.ok = json.dumps({'data': {'photoId': '3xtest', 'live_photo': [self.clip]}})

    def auto(self, info=None, url=None, endpoint=None, stopped=None):
        return self.s.automatic(self.card if info is None else info, self.url if url is None else url,
                                self.api if endpoint is None else endpoint, stopped)

    def test_defaults_only_for_new_install_and_clear_persists(self):
        self.assertTrue(self.s.load()[1])
        self.assertEqual(self.s.load()[0], self.s.default_endpoint())
        with mock.patch.object(self.s, '_refresh_route') as refresh, mock.patch.object(self.r, 'query', return_value=self.ok):
            self.assertEqual(self.auto(endpoint=self.s.default_endpoint())[1], 1)
            refresh.assert_called_once()
            self.s.save('', False)
            self.assertEqual(self.s.load(), ('', False))
            self.assertEqual(self.auto(endpoint=self.s.DEFAULT_ENDPOINT)[1], 0)
            self.s.save(self.api, True)
            self.assertEqual(self.auto()[1], 1)
            refresh.assert_called_once()

    def test_endpoint_update_bound_to_provider_and_restart(self):
        new = 'https://api.bugpk.cn/api/v2/ks'
        original = self.s.default_endpoint()
        self.s.save(original, True)
        for invalid in ('http://api.bugpk.cn/p', 'https://api.bugpk.cn.other.example/p',
                        'https://api.example/p', new + '?key=test', 'https://api.bugpk.com:8080/p'):
            with self.assertRaises(ValueError):
                self.s._route({'revision': 2, 'endpoint': invalid, 'schema': 1})
        with mock.patch.object(self.r, 'fetch_route', return_value=json.dumps({'schema': 1, 'revision': 2, 'endpoint': new})) as get:
            self.s._check_route()
            self.s._check_route()
            get.assert_called_once_with()
        self.assertEqual(self.s.load(), (original, True))
        self.s._startup_route.cache_clear()
        self.assertEqual(self.s.load(), (new, True))
        self.s.save(self.api, True)
        with mock.patch.object(self.r, 'fetch_route') as request:
            self.s._check_route()
            request.assert_not_called()
        self.assertEqual(self.s.load(), (self.api, True))
        self.s.save('', False)
        self.s._startup_route.cache_clear()
        self.assertEqual(self.s.load(), ('', False))

    def test_route_fetch_uses_only_the_repository_without_post_identifiers(self):
        payload = json.dumps({'schema': 1, 'revision': 2, 'endpoint': self.s.DEFAULT_ENDPOINT})
        with mock.patch.object(self.r, '_connect') as connect, mock.patch('http.client.HTTPSConnection') as client:
            conn = client.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status, response.length = 200, 0
            response.read.return_value = payload.encode()
            self.assertEqual(self.r.fetch_route(), payload)
            self.assertEqual(connect.call_args.args[:2], ('raw.githubusercontent.com', 443))
            verb, route = conn.request.call_args.args
            self.assertEqual(verb, 'GET')
            self.assertTrue(route.endswith('/services/kuaishou.json'))
            self.assertNotIn('?', route)
            self.assertNotRegex(str(conn.request.call_args), 'Cookie|Authorization|kuaishou.com')
            response.status = 302
            with self.assertRaises(ValueError):
                self.r.fetch_route()
            self.assertEqual(conn.request.call_count, 2)

    def test_bad_route_and_old_revision_leave_last_working_endpoint(self):
        target = self.s._route_file()
        new = 'https://api.bugpk.cn/api/ks'
        with open(target, 'w', encoding='utf8') as f:
            json.dump({'schema': 1, 'revision': 5, 'endpoint': new}, f)
        os.utime(target, (1, 1))
        for value in ('[', '{}', json.dumps({'schema': 1, 'revision': 3, 'endpoint': self.s.DEFAULT_ENDPOINT}),
                      json.dumps({'schema': 1, 'revision': 5, 'endpoint': self.s.DEFAULT_ENDPOINT}),
                      json.dumps({'schema': 1, 'revision': 6, 'endpoint': self.api})):
            with mock.patch.object(self.r, 'fetch_route', return_value=value):
                self.s._check_route()
            self.assertEqual(self.s._cached_route(), (5, new))

    def test_rate_interval_and_waiting_cancellation(self):
        clock = [10.]
        def advance(n):
            clock[0] += n
        host = self.r.PROVIDER_HOSTS[0]
        with mock.patch.object(self.r, '_next_send', 0.), mock.patch.object(self.r.time, 'monotonic', side_effect=lambda: clock[0]), \
             mock.patch.object(self.r.time, 'sleep', side_effect=advance):
            self.r._pace(host, None)
            self.r._pace('other.example', None)
            self.assertEqual(clock[0], 10.)
            self.r._pace(host, None)
            self.assertGreaterEqual(clock[0], 11.)
            with self.assertRaises(self.r._Error):
                self.r._pace(host, lambda: True)

    def test_store_remember_change_revoke(self):
        from app import secure_store
        self.assertEqual(self.s.load(), (self.s.DEFAULT_ENDPOINT, True))
        self.assertEqual(self.s.save(' HTTPS://API.EXAMPLE:443/parse ', False), (self.api, False))
        self.assertEqual(self.s.load(), (self.api, False))
        self.assertEqual(self.s.save(self.api, True), (self.api, True))
        self.assertEqual(self.s.load(), (self.api, True))
        self.assertEqual(len(os.listdir(self.home)), 1)
        path = os.path.join(self.home, os.listdir(self.home)[0])
        with open(path, 'rb') as f:
            stored = f.read()
        self.assertNotIn(b'api.example', stored)
        self.assertNotIn(b'kuaishou.com', stored)
        for value, switch in [('', True), ('http://bad.example', False), (self.api + '?x=1', True),
                              (self.api, 'false'), (self.api, 1), (None, False)]:
            with self.assertRaises(ValueError):
                self.s.save(value, switch)
            self.assertEqual(self.s.load(), (self.api, True))
        with mock.patch.object(secure_store, 'protect', side_effect=OSError('private error')):
            with self.assertRaisesRegex(ValueError, '保存'):
                self.s.save('https://new.example', False)
        self.assertEqual(self.s.load(), (self.api, True))
        for broken in (b'{', secure_store.MAGIC_PLAIN + secure_store.unprotect(stored), b'x' * 50000):
            with open(path, 'wb') as f:
                f.write(broken)
            self.assertEqual(self.s.load(), ('', False))
        self.assertEqual(self.s.save('', False), ('', False))
        self.assertEqual(self.s.load(), ('', False))
        with mock.patch.object(secure_store, 'available', return_value=False), self.assertRaises(ValueError):
            self.s.save(self.api, True)

    def test_no_implicit_permission_or_cross_platform(self):
        with mock.patch.object(self.r, 'query') as request:
            self.assertEqual(self.auto(), (self.card, 0, ''))
            self.s.save(self.api, False)
            self.assertEqual(self.auto(), (self.card, 0, ''))
            self.s.save(self.api, True)
            for url in ('', 'https://other.example/', 'https://v.kuaishou.com.fake.example/123',
                        'https://user:pwd@v.kuaishou.com/Post', 'https://www.kuaishou.com/short-video/notSame',
                        'https://www.kuaishou.com/profile/private'):
                self.assertEqual(self.auto(url=url), (self.card, 0, ''))
            for card in (dict(self.card, extractor_key='Other'), dict(self.card, vd_gallery=[]),
                         dict(self.card, vd_gallery=[{'live': {'url': 'https://example.com/v.mp4'}}])):
                self.assertEqual(self.auto(info=card), (card, 0, ''))
            self.assertEqual(self.auto(endpoint=''), (self.card, 0, ''))
            self.assertEqual(self.auto(stopped=lambda: True), (self.card, 0, ''))
            self.s.save('https://other.example/', True)
            self.assertEqual(self.auto(), (self.card, 0, ''))
            request.assert_not_called()

    def test_automatic_strips_parameters_and_preserves_slots(self):
        self.s.save(self.api, True)
        original = json.dumps(self.card)
        with mock.patch.object(self.r, 'query', return_value=self.ok) as request:
            result, added, text = self.auto(url=self.url + '?x=1#secret')
            self.assertEqual((added, text), (1, ''))
            self.assertEqual(request.call_args.args, (self.api, self.url))
            self.assertNotIn(self.api, json.dumps(result))
            self.assertEqual([bool(p.get('live')) for p in result['vd_gallery']], [False, True])
            self.assertEqual(json.dumps(self.card), original)
            self.assertEqual(self.auto(result), (result, 0, ''))
            request.assert_called_once()
            self.assertEqual(self.auto(url='https://www.kuaishou.com/f/share?from=xx')[1], 1)
            self.assertEqual(request.call_args.args[1], self.card['webpage_url'])

    def test_temporary_failure_retries_once_auto_only(self):
        from app import ks_live
        self.s.save(self.api, True)
        failure = json.dumps({'code': 500, 'msg': 'timed out after 4000 ms secret', 'data': None})
        with mock.patch.object(self.r, 'query', side_effect=[failure, self.ok]) as request:
            with self.assertRaisesRegex(ValueError, '超时'):
                ks_live.supplement(self.card, self.api, self.url)
            request.assert_called_once()
        with mock.patch.object(self.r, 'query', side_effect=[failure, self.ok]) as request:
            self.assertEqual(self.auto()[1], 1)
            self.assertEqual(request.call_count, 2)
        with mock.patch.object(self.r, 'query', return_value=failure) as request:
            result, added, message = self.auto()
            self.assertIs(result, self.card)
            self.assertEqual((added, request.call_count), (0, 2))
            self.assertIn('超时', message)
            self.assertNotRegex(message, 'secret|api.example|https')

    def test_static_and_permanent_errors_do_not_retry(self):
        self.s.save(self.api, True)
        for payload, hint in [({'code': 200, 'data': {'images': ['https://p.a.kwimgs.com/a.jpg']}}, ''),
                              ({'data': {'live_photo': [{'image': self.clip['image'], 'video': None}]}}, ''),
                              ({'code': 403, 'msg': 'secret'}, '拒绝'),
                              ({'code': 500, 'msg': '验证码 secret', 'data': None}, '验证'),
                              ({'data': {'live_photo': [dict(self.clip, video='https://bad.example/v.mp4')]}}, '来源'),
                              ({'data': {'photoId': 'other', 'live_photo': [self.clip]}}, '不符')]:
            with mock.patch.object(self.r, 'query', return_value=json.dumps(payload)) as request:
                result, added, message = self.auto()
                self.assertEqual((result, added), (self.card, 0))
                self.assertNotRegex(message, 'secret|bad.example')
                if hint:
                    self.assertIn(hint, message)
                else:
                    self.assertEqual(message, '')
                request.assert_called_once()

    def test_rate_limit_pauses_automatic(self):
        self.s.save(self.api, True)
        body = json.dumps({'code': 429, 'msg': 'secret test', 'data': None})
        with mock.patch.object(self.r, 'query', return_value=body) as request:
            for _ in range(2):
                self.assertIn('频繁', self.auto()[2])
            request.assert_called_once()
        self.s.save('', False)
        self.s.save(self.api, True)
        with mock.patch.object(self.r, 'query', return_value=self.ok):
            self.assertEqual(self.auto()[1], 1)

    def test_revoked_during_request_and_before_send(self):
        self.s.save(self.api, True)
        def revoked(*a, **kw):
            self.s.save('', False)
            return json.dumps({'code': 500, 'data': None})
        with mock.patch.object(self.r, 'query', side_effect=revoked) as request:
            self.assertEqual(self.auto(), (self.card, 0, ''))
            request.assert_called_once()
        self.s.save(self.api, True)
        with mock.patch.object(self.r, '_connect') as connect:
            def connect_and_stop(*a):
                self.s.save('', False)
                return mock.Mock()
            connect.side_effect = connect_and_stop
            with mock.patch('http.client.HTTPSConnection.request') as send:
                self.assertEqual(self.auto(), (self.card, 0, ''))
                connect.assert_called_once()
                send.assert_not_called()

    def test_explicit_failure_overrides_empty_or_zero_code(self):
        from app import ks_live
        for response in [{'success': False, 'message': 'too many requests'}, {'code': 0, 'success': False, 'msg': '限流'}]:
            with self.assertRaises(self.r.RateLimited):
                ks_live.supplement(self.card, json.dumps(response))
        with self.assertRaisesRegex(ValueError, '验证'):
            ks_live.supplement(self.card, json.dumps({'success': False, 'code': 200, 'msg': '需要验证码'}))
        # 真作品文案里提到了限流时，不能判成接口错误。
        valid = dict(json.loads(self.ok), code=200, msg='限流', success=True)
        self.assertEqual(ks_live.supplement(self.card, json.dumps(valid))[1], 1)

    def test_automatic_private_content_is_excluded(self):
        self.s.save(self.api, True)
        with mock.patch.object(self.r, 'query') as send:
            for extra in ({'availability': 'private'}, {'availability': 'subscriber_only'},
                          {'availability': 'unlisted'}, {'is_private': True}):
                item = dict(self.card, **extra)
                self.assertEqual(self.auto(item), (item, 0, ''))
            send.assert_not_called()

    def test_primary_and_mirrors_must_never_cross_pages(self):
        from app import ks_live
        other = 'https://b.wsukwai.com/ksc2/other.mp4'
        shared = 'https://a.wsukwai.com/ksc2/shared.mp4'
        mirror = 'https://other.wsukwai.com/ksc2/other.mp4?x=2'
        a = dict(self.clip, image=self.card['vd_gallery'][0]['url'], video=other,
                 backup_urls=[self.clip['video'] + '?token=1', shared, mirror])
        b = dict(self.clip, backup_urls=[other, shared])
        payload = json.dumps({'data': {'live_photo': [b, a]}})
        result, count = ks_live.supplement(self.card, payload)
        self.assertEqual(count, 2)
        self.assertEqual(result['vd_gallery'][0]['live']['alt_urls'], [mirror])
        self.assertEqual(result['vd_gallery'][1]['live']['alt_urls'], [])
        self.card['vd_gallery'][0]['live'] = {'url': other, 'alt_urls': [shared]}
        for collision in (other, mirror, shared):
            with self.assertRaisesRegex(ValueError, '重复'):
                ks_live.supplement(self.card, json.dumps({'live_photo': [dict(b, video=collision)]}))
        result, count = ks_live.supplement(self.card, payload)
        self.assertEqual(count, 1)
        self.assertEqual(result['vd_gallery'][1]['live']['alt_urls'], [])
        self.assertEqual(self.card['vd_gallery'][0]['live']['alt_urls'], [shared])

    def test_limit_during_tls_skips_queued_request(self):
        self.s.save(self.api, True)
        def while_connecting(*_):
            with mock.patch.object(self.r, 'query', side_effect=self.r.RateLimited('请求过于频繁')):
                self.assertIn('频繁', self.auto()[2])
            return mock.Mock()
        with mock.patch.object(self.r, '_connect', side_effect=while_connecting), \
                mock.patch('http.client.HTTPSConnection.request') as send:
            self.assertIn('频繁', self.auto()[2])
            send.assert_not_called()

    def test_http_failures_and_cancellation(self):
        import socket
        for status, kind, message in [(502, self.r.TransientError, '502'), (403, ValueError, '403'),
                                      (429, self.r.RateLimited, '频繁'), (404, ValueError, '404')]:
            with mock.patch.object(self.r, '_connect') as connect:
                connect.return_value.makefile.return_value = io.BytesIO(f'HTTP/1.1 {status} secret\r\n\r\n'.encode())
                with self.assertRaisesRegex(kind, message) as error:
                    self.r.query(self.api, self.url)
                self.assertNotIn('secret', str(error.exception))
        for error in (socket.timeout(), ConnectionResetError()):
            with mock.patch.object(self.r, '_connect', side_effect=error), self.assertRaises(self.r.TransientError):
                self.r.query(self.api, self.url)


@needs('yt_dlp')
class GallerySourcesTest(unittest.TestCase):
    def ks(self, data, wrapper=None):
        ie = core.yt().extractors.KuaishouShareIE
        page = 'window.INIT_STATE=' + json.dumps({'a': {**(wrapper or {}), 'photo': {'photoId': '3xtest', **data}}}) + ';'
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', return_value=page):
            return ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)

    def test_ks_partial_supplement_reports_missing_positions(self):
        info = self.ks_card()
        info['vd_gallery'][1]['live'] = {'url': 'https://cdn.example/two.mp4'}
        info['vd_ks_supplemented'] = True
        self.assertIn('第 1、3 张', core.preview_note(info))
        info['vd_gallery'][0]['live'] = {'url': 'https://cdn.example/one.mp4'}
        self.assertIn('第 3 张', core.preview_note(info))
        info['vd_gallery'] += [{'url': f'https://cdn.example/{i}.jpg'} for i in range(15)]
        self.assertLess(len(core.preview_note(info)), 72)
        self.assertIn('16 张', core.preview_note(info))

    def test_ks_preserve_desktop_redirect_media_and_album_order(self):
        ie = core.yt().extractors.KuaishouShareIE
        def state(post):
            return 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': post}}) + ';'
        landing = state({'photoType': 'HORIZONTAL_ATLAS', 'atlas': {
            'list': ['/a.jpg', '/b.jpg'], 'videoList': [None, 'https://v.example/b.mp4']}})
        canonical = state({'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'list': ['/b.webp', '/a.webp']},
                           'photoUrl': 'https://v.example/movie.mp4'})
        for host, expected in (('www.kuaishou.com', [True, False]), ('www.kuaishou.com.other.example', [False, False])):
            stream = io.BytesIO(landing.encode())
            stream.url, stream.status = f'https://{host}/short-video/3xtest?shareToken=secret', 200
            with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ie, '_request_webpage', return_value=stream), \
                    mock.patch.object(ie, '_download_webpage', return_value=canonical):
                info = ydl.extract_info('https://v.kuaishou.com/test', download=False)
            self.assertEqual([i['live'] for i in core.gallery_items(info)], expected)
            self.assertNotIn('secret', info['webpage_url'])
            self.assertIn('作品视频', core.gallery_summary(info))

    def test_ks_desktop_landing_survives_empty_canonical(self):
        ie = core.yt().extractors.KuaishouShareIE
        photo = {'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'list': ['/a.jpg'], 'videoList': ['https://v.example/a.mp4']}}
        landing = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': photo}}) + ';'
        stream = io.BytesIO(landing.encode())
        stream.url, stream.status = 'https://www.kuaishou.com/short-video/3xtest?shareToken=secret', 200
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_request_webpage', return_value=stream), \
                mock.patch.object(ie, '_download_webpage', return_value=''):
            info = ydl.extract_info('https://v.kuaishou.com/test', download=False)
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://v.example/a.mp4'])

    def test_ks_desktop_native_single_clip(self):
        ie = core.yt().extractors.KuaishouShareIE
        photo = {'photoType': 'SINGLE_PICTURE', 'coverUrls': [{'url': 'https://pic.example/a.jpg'}],
                 'atlasLivePhotoInfos': [{'streamManifest': {'repList': [{'url': 'https://v.example/real.mp4'}]}}]}
        page = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': photo}}) + ';'
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', side_effect=[page, '']):
            info = ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://v.example/real.mp4'])

    def test_ks_manifest_before_filtering_photos(self):
        clip = {'isLivePhoto': True, 'streamManifest': {'adaptationSet': [{'representation': [
            {'url': 'https://v.example/three.mp4', 'backupUrl': ['https://cdn.example/three.mp4']}]}]}}
        atlas = {'list': ['/a.jpg', '', '/b.jpg', '/c.jpg'], 'music': '/song.m4a'}
        slots = [None, None, clip, {'isLivePhoto': False, 'streamManifest': clip['streamManifest']}]
        for data, outer in [({'atlas': atlas, 'atlasLivePhotoInfos': slots}, {}),
                            ({'ext_params': {'atlas': atlas, 'atlasLivePhotoInfos': slots}}, {}),
                            ({'atlas': dict(atlas, atlasLivePhotoInfos=slots)}, {}),
                            ({}, {'atlas': atlas, 'atlasLivePhotoInfos': slots})]:
            info = self.ks({'photoType': 'HORIZONTAL_ATLAS', **data}, outer)
            self.assertEqual([i['live'] for i in core.gallery_items(info)], [False, True, False])
            jobs = core.gallery_files(info, pick=(2,))
            self.assertEqual(jobs[-1][1], ['https://v.example/three.mp4', 'https://cdn.example/three.mp4'])
            self.assertEqual(jobs[-1][2]['Referer'], 'https://m.gifshow.com/')

    def test_ks_complete_pair_and_cover_backups_never_cross(self):
        one = {'is_live': True, 'static_url': 'https://pic.example/one.jpg',
               'static_backups': ['https://p.example/one.jpg'], 'live_url': 'https://v.example/one.mp4',
               'backup_urls': ['https://m.example/one.mp4']}
        two = {'static_url': 'https://pic.example/two.jpg', 'is_live': False, 'live_url': 'https://v.example/not-live.mp4'}
        info = self.ks({'atlas': {'list': [one, two]}})
        self.assertEqual([item[1] for item in core.gallery_files(info)], [
            [one['static_url'], *one['static_backups']], [one['live_url'], *one['backup_urls']], [two['static_url']]])
        info = self.ks({'atlas': {'list': [dict(one, live_url='https://p.example/music.m4a')]}})
        self.assertFalse(core.gallery_items(info)[0]['live'])

    def test_ks_native_single_and_cover_mirrors(self):
        post = {'photoType': 'SINGLE_PICTURE', 'cover_urls': [{'url': 'https://p.example/f.jpg'},
            {'url': 'https://backup.example/f.jpg'}], 'ext_params': {'mtype': 6, 'single': {'type': 3, 'music': '/one.m4a'}},
            'isLivePhoto': True, 'streamManifest': {'repList': [{'url': 'https://v.example/live.mp4'}]}}
        info = self.ks(post)
        self.assertEqual(len(info['vd_gallery']), 1)
        self.assertEqual(core.gallery_files(info)[0][1], [v['url'] for v in post['cover_urls']])
        self.assertEqual(core.gallery_files(info)[1][1], ['https://v.example/live.mp4'])
        self.assertNotIn('vd_photo_movie', info)
        still = self.ks(dict(post, isLivePhoto=False))
        self.assertTrue(still['vd_photo_movie'])
        self.assertIn('合成', core.preview_note(still))
        self.assertFalse(core.gallery_items(still)[0]['live'])

    def test_ks_cover_animation_and_music_not_live(self):
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'ext_params': {'mtype': 6, 'atlas': {
            'list': ['/a.gif', '/b.webp'], 'music': '/music.m4a'}},
            'coverMeta': {'mWebpGifUrls': [{'url': 'https://p.example/animated.webp'}]},
            'mainMvUrls': [{'url': 'https://p.example/preview.kvif'}],
            'manifest': {'adaptationSet': [{'contentType': 'audio', 'representation': [
                {'url': 'https://example.org/track.mp4', 'codecs': 'mp4a.40.2'}]}]}})
        self.assertEqual([(j[3], j[-1]) for j in core.gallery_files(info)], [('gif', False), ('webp', False)])
        self.assertFalse(any(o.kind == 'video' for o in core.build_options(info)))
        self.assertNotIn('animated.webp', str(info['vd_gallery']))
        self.assertNotIn(core.gallery.sniff_ext(b'\0\0\0 ftypkvif\0\0\0\0'), core.gallery.VIDEO_EXTS)

    def test_ks_both_sources_different_order(self):
        desktop = {'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'list': ['/b.jpg', '/a.jpg']},
                   'atlasLivePhotoInfos': [{'isLivePhoto': True, 'streamManifest': {
                       'repList': [{'url': 'https://movie.example/b.mp4'}]}}, None]}
        mobile = {'photoId': '3xtest', 'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'list': ['/a.webp', '/b.webp']}}
        stream = io.BytesIO(('window.INIT_STATE=' + json.dumps({'x': {'photo': mobile}}) + ';').encode())
        stream.url, stream.status = 'https://m.gifshow.com/fw/photo/3xtest', 200
        page = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': desktop}}) + ';'
        ie = core.yt().extractors.KuaishouShareIE
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_request_webpage', return_value=stream), \
                mock.patch.object(ie, '_download_webpage', return_value=page):
            info = ydl.extract_info('https://v.kuaishou.com/test', download=False)
        self.assertEqual([v['live'] for v in core.gallery_items(info)], [False, True])
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://movie.example/b.mp4'])

    def test_ks_live_positions(self):
        from app.ks_live import clips
        first = {'streamManifest': {'repList': [{'url': 'https://v.example/a.mp4'}]}}
        last = {'mIsLivePhoto': True, 'mMediaManifest': json.dumps({'highestResolutionRep': {
            'url': 'https://v.example/c.MOV?signature=a%2Fb'}})}
        owner = {'atlasLivePhotoInfos': [first, None, last]}
        self.assertEqual(clips(owner, 3), {
            0: {'url': 'https://v.example/a.mp4', 'alt_urls': [], 'ext': 'mp4'},
            2: {'url': 'https://v.example/c.MOV?signature=a%2Fb', 'alt_urls': [], 'ext': 'mov'}})
        self.assertEqual(clips(owner, 4), {})   # 短表不猜下标
        owner['atlasLivePhotoInfos'] = [dict(last, index=3), dict(first, index=1), dict(last, index=1)]
        self.assertEqual(list(clips(owner, 4)), [3])   # 重复的下标不能取第一项或最后一项
        for bad in [True, 0.0, None, -1, 1, '0']:
            self.assertEqual(clips({'atlasLivePhotoInfos': [dict(first, index=bad)]}, 1), {})

    def test_ks_live_mixed_manifest(self):
        from app.ks_live import clips
        chosen = 'https://v.example/full'
        mirror = 'https://b.example/full.webm'
        manifest = {'adaptationSet': [
            {'contentType': 'audio', 'representation': [{'url': 'https://v.example/full.mp4', 'height': 8192}]},
            {'mimeType': 'video/webm', 'representation': [
                {'url': chosen, 'width': '1080', 'height': 1920, 'backupUrl': [chosen, mirror, mirror],
                 'backupUrls': ['https://b.example/full.mp4', 'https://b.example/t.jpg', 'file:///tmp/x.webm']},
                {'url': 'https://v.example/small.webm', 'width': 640, 'height': 480, 'avgBitrate': 999999},
                {'url': 'https://v.example/cover.jpg', 'width': 4096, 'height': 4096}]}]}
        info = {'isLivePhoto': True, 'streamManifest': json.dumps(manifest)}
        self.assertEqual(clips({'atlasLivePhotoInfos': [info]}, 1),
                         {0: {'url': chosen, 'alt_urls': [mirror], 'ext': 'webm'}})

    def test_ks_live_fallback_tier(self):
        from app.ks_live import clips
        url, mirror = 'https://v.example/full.mp4', 'https://b.example/full.mp4'
        data = {'repList': [{'url': 'https://v.example/small.mp4', 'width': 720}],
                'highestResolutionRep': {'url': url, 'width': 1080, 'backupUrls': [
                    {'url': mirror}, {'url': 'https://b.example/small.mp4', 'width': 720},
                    {'url': 'https://b.example/a.mp4', 'mimeType': 'audio/mp4'}]}}
        owner = {'isLivePhoto': True, 'streamManifest': '{}', 'mMediaManifest': data}
        self.assertEqual(clips(owner, 1), {0: {'url': url, 'alt_urls': [mirror], 'ext': 'mp4'}})

    def test_ks_live_single_requires_flag(self):
        from app.ks_live import clips
        url = 'http://v.example/play?token=abc'
        owner = {'mMediaManifest': {'repList': [{'videoCodec': 'avc', 'url': url}]}}
        self.assertEqual(clips(owner, 1), {})  # 作品级视频不自动视作逐图实况
        owner['mIsLivePhoto'] = True
        expected = {0: {'url': url, 'alt_urls': [], 'ext': 'mp4'}}
        self.assertEqual(clips(owner, 1), expected)
        self.assertEqual(clips(owner, 2), {})
        self.assertEqual(clips({'atlasLivePhotoInfos': [owner]}, 1), expected)
        for no in (False, 0, 'false'):
            self.assertEqual(clips(dict(owner, isLivePhoto=no), 1), {})
            self.assertEqual(clips(dict(owner, atlasLivePhotoInfos=[dict(owner, mIsLivePhoto=no)]), 1), {})
            self.assertEqual(clips({'isLivePhoto': no, 'atlasLivePhotoInfos': [owner]}, 1), {})

    def test_ks_live_rejects_non_video(self):
        from app.ks_live import clips
        apparent = 'https://v.example/full.mp4'
        reps = [{'url': apparent, key: value} for key, value in [
            ('mimeType', 'audio/mp4'), ('type', 'cover'), ('codec', 'mp4a.40.2'), ('contentType', 'image'),
            ('audioCodec', 'aac'), ('role', 'thumbnail'), ('isAudio', True)]]
        reps += [{'url': url} for url in ['https://v.example/music.m4a?name=x.mp4', 'https://v.example/clip',
                 'https://v.example/fake.webp', 'https://v.example/list.m3u8', 'https:///clip.mp4',
                 'file:///tmp/fake.mp4', 'javascript:alert(1)', 'https://[broken/path.mp4']]
        for rep in reps:
            data = {'repList': [rep], 'coverUrl': apparent, 'mWebpGifUrls': [apparent]}
            self.assertEqual(clips({'atlasLivePhotoInfos': [{'streamManifest': data}]}, 1), {}, rep)
        for malformed in ['not json ' + apparent, '[]', None, {'repList': [None, {}, 3]}]:
            self.assertEqual(clips({'atlasLivePhotoInfos': [{'mMediaManifest': malformed}]}, 1), {})

    def ks_card(self, single=False):
        base = {'id': '3xexample', 'vd_ks_photo_id': '01234', 'extractor_key': 'KuaishouShare',
                'webpage_url': 'https://www.kuaishou.com/short-video/3xexample'}
        if single:
            return dict(base, vd_gallery=[{'url': 'https://p.a.yximgs.com/upic/s.jpg'}],
                        vd_still_soundtrack=True, vd_photo_movie=True)
        return dict(base, vd_gallery=[{'url': f'https://p.a.yximgs.com/ufile/atlas/x_{i}.jpg'} for i in range(3)])

    def test_ks_manual_identity_and_kept_order(self):
        from app import ks_live
        first = 'https://v1-plat-fdl.wsukwai.com/ksc2/first.mp4?x=a%2Bb'
        last = 'https://v1-plat-fdl.wsukwai.com/ksc2/last.mp4'
        a, b, c = [{'image': f'https://p.a.kwimgs.com//ufile/atlas/x_{i}.webp'} for i in range(3)]
        data = {'extra': {'aweme_id': '01234'}, 'music': {'url': first},
                'live_photo': [dict(c, video=last), b, dict(a, video=first)]}
        info = self.ks_card()
        original = json.dumps(info)
        result, n = ks_live.supplement(info, json.dumps({'code': 200, 'data': data}))
        self.assertEqual(n, 2)
        self.assertEqual([row['live'] for row in core.gallery_items(result)], [True, False, True])
        self.assertEqual([q[1][0] for q in core.gallery_files(result) if q[-1]], [first, last])
        self.assertEqual(json.dumps(info), original)
        with self.assertRaises(ValueError):
            ks_live.supplement(result, json.dumps(data))
        for changed in (dict(extra={'aweme_id': 'other'}), dict(live_photo=[dict(a, video=first), dict(a, video=last)]),
                        dict(live_photo=[dict(a, video=first), dict(c, video=first)]),
                        dict(live_photo=[{'video': first}, {'video': last}])):
            with self.assertRaises(ValueError):
                ks_live.supplement(info, json.dumps({**data, **changed}))

    def test_ks_manual_single_strict(self):
        from app import ks_live
        info = self.ks_card(True)
        video = 'https://v1-plat-fdl.wsukwai.com/ksc2/demo.mp4'
        payload = {'extra': {'aweme_id': '01234'}, 'live_photo': [{'video': video}]}
        out, count = ks_live.supplement(info, json.dumps(payload))
        self.assertEqual((count, out['vd_gallery'][0]['live']['url']), (1, video))
        self.assertNotIn('vd_photo_movie', out)
        self.assertNotIn('vd_still_soundtrack', out)
        from app import result_store
        self.assertTrue(result_store.slim(out)['vd_ks_supplemented'])
        self.assertTrue(info['vd_photo_movie'])
        for bad in ('', '{', 'not a link', '[]', '{"data":null}', 'x' * (2 << 20) + 'y',
                    json.dumps({'live_photo': [{'video': video}]})):
            with self.assertRaises(ValueError):
                ks_live.supplement(info, bad)
        for bad in (video + '.webp', video + '.m4a', 'http://v1-plat-fdl.wsukwai.com/ksc2/v.mp4',
                    'https://v1-plat-fdl.wsukwai.com.example/ksc2/y.mp4', 'https://127.0.0.1/y.mp4',
                    'https://v1-plat-fdl.wsukwai.com@bad.example/y.mp4', 'https://v1-plat-fdl.wsukwai.com/cover/a.mp4'):
            with self.assertRaises(ValueError):
                ks_live.supplement(info, json.dumps({**payload, 'live_photo': [{'video': bad}]}))

    def test_ks_manual_never_requests_by_default(self):
        from app import ks_live, ks_request
        info = self.ks_card()
        addr = 'https://tool.example/lookup'
        short = 'https://v.kuaishou.com/X1'
        self.assertEqual(ks_live.source_url(info, short + '?from=xx#secret'), short)
        self.assertEqual(ks_live.source_url(info, 'https://not-kuaishou.example/abc'), info['webpage_url'])
        data = {'photoId': '3xexample', 'images': [
            {'static_url': info['vd_gallery'][1]['url'], 'is_live': True,
             'live_url': 'https://v1-plat-fdl.wsukwai.com/ksc2/x.mp4'}]}
        with mock.patch.object(ks_request, 'query', return_value=json.dumps(data)) as ask:
            with self.assertRaises(ValueError):
                ks_live.supplement(info, addr)
            local, _ = ks_live.supplement(info, json.dumps(data))
            ask.assert_not_called()
            remote, _ = ks_live.supplement(info, addr, short)
            self.assertEqual(remote, local)
            self.assertNotIn('tool.example', json.dumps(remote))
            ask.assert_called_once_with(addr, short)

    def test_ks_request_validate_offline(self):
        from app.ks_request import validate
        api, link = 'https://api.example/v1/get', 'https://v.kuaishou.com/Ab_C-1/'
        with mock.patch('socket.getaddrinfo', side_effect=AssertionError('unexpected DNS')):
            self.assertEqual(validate(' HTTPS://API.EXAMPLE:443/v1/get ', link), (api, link))
            self.assertEqual(validate(api, 'https://kuaishou.com/short-video/3xTest/'),
                             (api, 'https://www.kuaishou.com/short-video/3xTest'))
            for bad in ('http://api.example/', 'https://user:secret@api.example/', 'https://@api.example',
                        api + '?', api + '#', api + '?token=secret', api + '#secret', api + '\r\nx: secret',
                        'https://api.example\\@fake.example', 'https://api.example:%34%34%33',
                        'https://api.example:0', 'https://localhost', 'https://api.local', 'https://127.1',
                        'https://[::1]/', 'https://api.example//other', 'https://api.example/%2f%2fhost', None):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    validate(bad, link)
            for bad in (link + '?', link + '#secret', link + '\n', link + 'more', link.replace('https:', 'http:'),
                        link.replace('v.', 'secret@v.'), link.replace('.com/', '.com.fake.example/'),
                        'https://www.kuaishou.com/profile/secret', 'https://v.kuaishou.com/%2e%2e/',
                        'https://v.kuaishou.com:8443/Ab_C-1/', 'https://v.kuaishou.com/', '复制 ' + link, None):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    validate(api, bad)

    def test_ks_request_rejects_mixed_dns_before_connecting(self):
        from app.ks_request import query
        import socket
        good = (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.2.3.4', 443))
        with mock.patch('socket.socket') as connect, mock.patch('socket.getaddrinfo') as resolve:
            for ip in ('127.0.0.1', '10.1.2.3', '100.64.0.1', '169.254.169.254', '224.1.1.1', '0.0.0.0',
                       '::1', 'fd00::1', 'fe80::1', 'ff02::1', '::ffff:127.0.0.1', '64:ff9b::a00:1'):
                family = socket.AF_INET6 if ':' in ip else socket.AF_INET
                resolve.return_value = [good, (family, socket.SOCK_STREAM, 6, '', (ip, 443))]
                with self.subTest(ip=ip), self.assertRaises(ValueError):
                    query('https://api.example/v1/get', 'https://v.kuaishou.com/Ab_C-1/')
            connect.assert_not_called()

    def test_ks_request_pinned_anonymous_https(self):
        from app.ks_request import query
        import socket
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.2.3.4', 443))]
        with mock.patch('socket.getaddrinfo', side_effect=[addresses]) as dns, \
                mock.patch('socket.socket') as sock, mock.patch('ssl.SSLContext.wrap_socket') as wrap, \
                mock.patch.dict(os.environ, {'HTTPS_PROXY': 'http://secret@proxy.example'}):
            tls = wrap.return_value
            tls.makefile.return_value = io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n' + '图'.encode())
            self.assertEqual(query('https://api.example/p', 'https://v.kuaishou.com/Ab_C-1/'), '图')
            dns.assert_called_once()
            sock.return_value.connect.assert_called_once_with(('1.2.3.4', 443))
            self.assertEqual(wrap.call_args.kwargs['server_hostname'], 'api.example')
            sent = b''.join(call.args[0] for call in tls.sendall.call_args_list)
            self.assertIn(b'GET /p?url=https%3A%2F%2Fv.kuaishou.com%2FAb_C-1%2F HTTP/1.1\r\n', sent)
            self.assertIn(b'Host: api.example\r\n', sent)
            self.assertNotRegex(sent.lower(), rb'proxy|authorization|cookie|referer|secret')
            tls.close.assert_called()

    def test_ks_request_tls_verification_and_timeout_before_send(self):
        from app import ks_request
        import socket
        import ssl
        with mock.patch.object(sys, 'getandroidapilevel', return_value=34, create=True), \
                mock.patch('pkgutil.get_data', return_value=b'test roots') as roots, \
                mock.patch('ssl.SSLContext.load_verify_locations') as load:
            context = ks_request._context()
            roots.assert_called_once_with('certifi', 'cacert.pem')
            load.assert_called_once_with(cadata='test roots')
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

        api, link = 'https://api.example/p', 'https://v.kuaishou.com/Test/'
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.2.3.4', 443))]
        with mock.patch('socket.getaddrinfo', return_value=addresses), mock.patch('socket.socket') as sock:
            with mock.patch('app.ks_request.threading.Thread') as worker, \
                    mock.patch('app.ks_request.Future.result', side_effect=TimeoutError):
                with self.assertRaisesRegex(ValueError, '超时'):
                    ks_request.query(api, link)
                worker.call_args.kwargs['target']()  # 等用户已经看到超时提示之后才解析完毕
                sock.assert_not_called()
            with mock.patch('app.ks_request.time') as clock, mock.patch('ssl.SSLContext.wrap_socket') as wrap:
                tls = mock.Mock()

                def delayed(*args, **kwargs):
                    clock.monotonic.return_value += ks_request._TIMEOUT + 1
                    return tls

                clock.monotonic.return_value = 10
                wrap.side_effect = delayed
                with self.assertRaisesRegex(ValueError, '超时'):
                    ks_request.query(api, link)
                tls.sendall.assert_not_called()
                tls.close.assert_called_once()

    def test_ks_request_limits_and_private_errors(self):
        from app.ks_request import query
        import socket
        import ssl
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.2.3.4', 443))]
        with mock.patch('socket.getaddrinfo', return_value=addresses) as dns, \
                mock.patch('socket.socket'), mock.patch('ssl.SSLContext.wrap_socket') as wrap:
            api, link = 'https://api.example/secret', 'https://v.kuaishou.com/secret/'
            limit = 2 * 1024 * 1024
            ok = b'HTTP/1.1 200 OK\r\n'
            for payload in (b'HTTP/1.1 302 Found\r\nLocation: https://api.example/secret\r\n\r\n',
                            b'HTTP/1.1 403 secret\r\n\r\nsecret', ok + b'\r\n\xffsecret',
                            ok + b'Content-Length: 99\r\n\r\nsecret',
                            ok + b'Content-Encoding: gzip\r\n\r\nsecret', ok + b'\r\n' + b'x' * (limit + 1),
                            ok + b'Transfer-Encoding: chunked\r\n\r\n200001\r\n' + b'x' * (limit + 1) + b'\r\n0\r\n\r\n',
                            ok + b'Content-Length: 2097153\r\n\r\nsecret'):
                wrap.return_value.makefile.return_value = io.BytesIO(payload)
                with self.assertRaises(ValueError) as caught:
                    query(api, link)
                self.assertNotRegex(str(caught.exception), 'secret|api.example|kuaishou|https')
            wrap.return_value.makefile.return_value = io.BytesIO(ok + b'\r\n' + b'x' * limit)
            self.assertEqual(len(query(api, link)), limit)
            self.assertEqual(dns.call_count, 9)
            wrap.side_effect = ssl.SSLCertVerificationError('secret')
            for dns_error in (None, socket.gaierror('secret'), TimeoutError('secret')):
                dns.side_effect = dns_error
                with self.assertRaises(ValueError) as caught:
                    query(api, link)
                self.assertNotRegex(str(caught.exception), 'secret|api.example|kuaishou|https')

    def test_two_sources_and_refresh(self):
        def post(host):
            return self.ks({'photoType': 'HORIZONTAL_ATLAS', 'singlePicture': True, 'ext_params': {'atlas': {
                'cdn': [host], 'cdnList': [{'cdn': host}, {'cdn': 'backup.example'}],
                'list': ['/ufile/atlas/u_0.webp', '/ufile/atlas/u_1.webp?token=x', '/other/a.png'],
                'size': [{'w': 888, 'h': 1920}], 'musicCdnList': [{'cdn': 'audio.example'}], 'music': '/track.m4a'}}})
        info = post('p2.a.yximgs.com')
        one = info['vd_gallery'][0]
        self.assertEqual((one['ext'], one['width'], one['height']), ('jpg', 888, 1920))
        self.assertEqual(one['thumb'], 'https://p2.a.yximgs.com/ufile/atlas/u_0.webp')
        jobs = core.gallery_files(info)
        self.assertEqual(jobs[0][1], ['https://' + h + '/ufile/atlas/u_0.' + ext for ext in ('jpg', 'webp')
                                     for h in ('p2.a.yximgs.com', 'backup.example')])
        self.assertTrue(all(u.endswith('.webp?token=x') for u in jobs[1][1]))   # 不猜带签名的地址
        self.assertEqual(jobs[2][3], 'png')
        compressed = core.gallery_files(info, pick=[1], compressed=True)
        self.assertEqual(compressed[0][1], jobs[0][1][2:])
        self.assertEqual(compressed[0][3], 'webp')
        self.assertTrue(core.renewed_files(info, post('p3.a.yximgs.com'), compressed, compressed=True)[0][1][0]
                        .endswith('p3.a.yximgs.com/ufile/atlas/u_0.webp'))
        self.assertEqual(next(f['url'] for f in info['formats'] if f['format_id'] == 'music'), 'https://audio.example/track.m4a')

    def test_share_album_with_two_variants_no_live(self):
        # 分享页有同一图集的 JPG 和 WebP 两组，配乐与实况片段是两回事。
        common = dict(size=[{'w': 1080, 'h': 1440}] * 31, music='/ufile/atlas/demo.m4a')
        small = dict(common, cdn=['small.example'], list=[f'/ufile/atlas/demo_{i}.webp' for i in range(31)])
        original = dict(common, cdnList=[{'cdn': 'images.example'}], list=[f'/ufile/atlas/demo_{i}.jpg' for i in range(31)])
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'caption': '下雪实况', 'singlePicture': True,
                        'mainMvUrls': [], 'ext_params': {'atlas': small}}, {'atlas': original})
        self.assertEqual(core.gallery_summary(info), '31 张图片 · 网页未提供实况视频')
        self.assertIn('静图也无法还原', core.preview_note(info))
        self.assertNotIn('提取实况视频', core.preview_note(info))
        self.assertFalse(core.preview_note(dict(info, vd_photo_movie=True)))
        self.assertFalse(any(o.convert == 'photo_movie' or 'live' in o.format for o in core.build_options(info)))
        for compact in (True, False):
            jobs = core.gallery_files(info, compressed=compact)
            self.assertEqual([j[0] for j in jobs], list(range(1, 32)))
            for i, urls, _, ext, live in jobs:
                self.assertFalse(live)
                self.assertEqual(ext, 'webp' if compact else 'jpg')
                self.assertEqual(urls[0], 'https://' + ('small' if compact else 'images') + f'.example/ufile/atlas/demo_{i-1}.{ext}')

    def test_live_urls_belong_to_their_pages(self):
        atlas = {'cdn': ['pic.example'], 'list': ['/0.jpg', '/1.jpg', '/2.jpg'], 'music': '/music.m4a',
                 'videoCdnList': [{'cdn': 'movie.example'}, {'cdn': 'fallback.example'}],
                 'videoList': ['/first.mp4?x=1', '', {'url': 'https://v.example/third.mov?token=a',
                                                      'backupUrl': ['https://backup.example/third.mov']}]}
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'ext_params': {'atlas': atlas}})
        self.assertEqual(core.gallery_summary(info), '3 张图片 · 2 段实况')
        self.assertIn('只有 2 张', core.preview_note(info))
        self.assertEqual([i['live'] for i in core.gallery_items(info)], [True, False, True])
        self.assertEqual(len([o for o in core.build_options(info) if o.kind == 'gallery']), 13)
        jobs = core.gallery_files(info, pick=(1, 3))
        self.assertEqual([(n, ext, live) for n, _, _, ext, live in jobs], [(1,'jpg',False),(1,'mp4',True),(3,'jpg',False),(3,'mov',True)])
        self.assertEqual(jobs[1][1], ['https://movie.example/first.mp4?x=1', 'https://fallback.example/first.mp4?x=1'])
        self.assertEqual(jobs[3][1], ['https://v.example/third.mov?token=a', 'https://backup.example/third.mov'])
        self.assertEqual(len(core.gallery_files(info, False)), 3)
        self.assertEqual(core.gallery_files(info, compressed=True)[-1], jobs[-1])

    def test_separate_atlas_matches_by_photo_name(self):
        names = ['/ufile/atlas/post_0', '/ufile/atlas/post_1']
        small = {'cdn': ['small.example'], 'list': [n + '.webp' for n in names]}
        large = {'cdn': ['original.example'], 'list': [n + '.jpg' for n in reversed(names)],
                 'livePhotos': [{'videoUrl': 'https://v.example/second.mp4'}, None]}
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'extParams': {'atlas': small}}, {'atlas': large})
        self.assertEqual([i['live'] for i in core.gallery_items(info)], [False, True])
        self.assertTrue(info['vd_gallery'][0]['url'].endswith('post_0.jpg'))
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://v.example/second.mp4'])

    def test_ambiguous_or_fake_video_ignored(self):
        atlas = {'cdn': ['p.example'], 'list': ['/0.jpg', '/1.jpg', '/2.jpg'], 'music': '/m.m4a',
                 'livePhotos': [{'videoUrl': 'https://v.example/unknown.mp4'}],
                 'videoList': ['/thumbnail.jpg', 'https://m.example/track.m4a', 'javascript:alert(1)']}
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'ext_params': {'atlas': atlas}})
        self.assertEqual(core.gallery_summary(info), '3 张图片')
        self.assertFalse(any(job[-1] for job in core.gallery_files(info)))
        atlas['livePhotos'][0]['index'] = 2
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'ext_params': {'atlas': atlas}})
        self.assertEqual([i['live'] for i in core.gallery_items(info)], [False, False, True])

    def test_photo_entry_with_own_video(self):
        item = {'url': 'https://p.example/x.jpg', 'livePhoto': {'videoUrl': 'https://media.example/frame.mp4'}}
        post = {'photoType': 'HORIZONTAL_ATLAS', 'ext_params': {'atlas': {'list': [item], 'music': '/track.m4a'}}}
        info = self.ks(post)
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://media.example/frame.mp4'])
        self.assertNotIn('vd_photo_movie', info)
        single = {'photoType': 'SINGLE_PICTURE', 'coverUrls': [{'url': item['url']}],
                  'ext_params': {'single': {'livePhoto': item['livePhoto'], 'music': '/track.m4a'}}}
        info = self.ks(single)
        self.assertNotIn('vd_photo_movie', info)
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://media.example/frame.mp4'])

    def test_share_url_short_id_maps_to_one_numeric_photo(self):
        # 真分享页与地址栏用不同的编号体系，只有单条明确作品数据时可以关联。
        data = {'photoType': 'HORIZONTAL_ATLAS', 'photoId': '5678901234567890001',
                'ext_params': {'atlas': {'list': ['/ufile/atlas/demo_0.jpg']}}}
        self.assertEqual(self.ks(data)['id'], '3xtest')
        self.assertEqual(self.ks(dict(data, share_info='userId=1&photoId=3xtest'))['id'], '3xtest')
        with self.assertRaisesRegex(core.yt().DownloadError, '未返回视频数据'):
            self.ks(dict(data, share_info='userId=1&photoId=3xother'))
        other = {'photo': dict(data, photoId='5678901234567890002')}
        with self.assertRaisesRegex(core.yt().DownloadError, '未返回视频数据'):
            ie = core.yt().extractors.KuaishouShareIE
            page = 'window.INIT_STATE=' + json.dumps({'a': {'photo': data}, 'b': other}) + ';'
            with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ie, '_download_webpage', return_value=page):
                ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
        with self.assertRaisesRegex(core.yt().DownloadError, '未返回视频数据'):
            self.ks(dict(data, photoId='3xother'))

    def test_ks_desktop_author_belongs_to_requested_photo(self):
        ie = core.yt().extractors.KuaishouShareIE
        client = {'VisionVideoDetailAuthor:else': {'name': '推荐作品'},
                  'VisionVideoDetailAuthor:this': {'name': '本篇'},
                  'VisionVideoDetailPhoto:3xtest': {'photoUrl': 'https://v.example/movie.mp4'}}
        for token in ('3xtest', '3xother'):
            client['$ROOT_QUERY.visionVideoDetail({})'] = {
                'photo': {'id': 'VisionVideoDetailPhoto:' + token},
                'author': {'id': 'VisionVideoDetailAuthor:this'}}
            page = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': client}) + ';'
            with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ie, '_download_webpage', return_value=page):
                info = ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
            self.assertEqual(info.get('uploader'), '本篇' if token == '3xtest' else None)

    def test_only_matching_desktop_photo(self):
        # 推荐区也可能有别人的视频，不能错当成所请求的作品。
        client = {'VisionVideoDetailPhoto:3xother': {'photoUrl': 'https://media.example/wrong.mp4'}}
        desktop = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': client}) + ';'
        mobile = 'window.INIT_STATE=' + json.dumps({'a': {'photo': {'photoId': '3xtest', 'photoType': 'HORIZONTAL_ATLAS'},
                   'atlas': {'list': ['/img.jpg'], 'size': {}, 'livePhotos': [{'videoUrl': 'https://v.example/real.mp4'}]}}}) + ';'
        ie = core.yt().extractors.KuaishouShareIE
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', side_effect=[desktop, mobile]):
            info = ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
        self.assertEqual(core.gallery_files(info)[-1][1], ['https://v.example/real.mp4'])

    def test_redirect_album_keeps_first_response(self):
        # 短链带分享上下文，转到的这一页可能是唯一给出逐张片段的一页。
        short = 'https://v.kuaishou.com/abc'
        target = 'https://v.m.chenzhongtech.com/fw/photo/3xtest?shareToken=private'
        atlas = {'list': ['https://p.example/snow_0.jpg', 'https://p.example/snow_1.jpg'],
                 'videoList': [None, 'https://v.example/snow_1.mp4']}
        data = {'photo': {'photoId': '21', 'share_info': 'photoId=3xtest', 'photoType': 'HORIZONTAL_ATLAS'},
                'atlas': atlas}
        body = ('window.INIT_STATE=' + json.dumps({'x': data}) + ';').encode()
        ie = core.yt().extractors.KuaishouShareIE
        stream = io.BytesIO(body)
        stream.url, stream.status = target, 200
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_request_webpage', return_value=stream), \
                mock.patch.object(ie, '_download_webpage', return_value='') as web:
            info = ydl.extract_info(short, download=False)
        self.assertEqual([x['live'] for x in core.gallery_items(info)], [False, True])
        self.assertFalse(any('gifshow' in c.args[0].url for c in web.call_args_list))
        self.assertNotIn('private', json.dumps(info['vd_gallery']))
        self.assertNotIn('private', info['webpage_url'])

    def test_unknown_redirect_data_is_not_trusted(self):
        ie = core.yt().extractors.KuaishouShareIE
        page = 'window.INIT_STATE=' + json.dumps({'x': {'photo': {'photoId': '3xtest',
                'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'list': ['https://img.example/correct.jpg']}}}}) + ';'
        for domain, pid in [('c.kuaishou.com.bad.example', '3xtest'), ('m.kuaishou.com', 'bad')]:
            body = page.replace('3xtest', pid).replace('correct.jpg', 'wrong.jpg').encode()
            stream = io.BytesIO(body)
            stream.url, stream.status = f'https://{domain}/fw/photo/3xtest', 200
            with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                    mock.patch.object(ie, '_request_webpage', return_value=stream), \
                    mock.patch.object(ie, '_download_webpage', return_value=page):
                info = ydl.extract_info('https://v.kuaishou.com/abc', download=False)
            self.assertEqual(info['vd_gallery'][0]['url'], 'https://img.example/correct.jpg')

    def test_atlas_has_its_own_full_video(self):
        whole = 'https://media.example/whole.mp4'
        data = {'caption': '动态图文', 'photoType': 'HORIZONTAL_ATLAS', 'duration': 3800,
                'atlas': {'list': ['/a.jpg', '/b.jpg'], 'music': '/a.m4a'},
                'mainMvUrls': [{'url': whole}]}
        info = self.ks(data)
        self.assertEqual(len(core.gallery_files(info)), 2)
        self.assertFalse(any(x['live'] for x in core.gallery_items(info)))
        self.assertNotIn('vd_photo_movie', info)
        self.assertEqual(info['duration'], 3.8)
        self.assertIn('作品视频', core.gallery_summary(info))
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        with mock.patch.object(b, '_core', core):
            _, phone = b._phone_options(info)
        for options in (phone, core.build_options(info)):
            movie, = [o for o in options if o.kind == 'video']
            self.assertIn('作品视频', movie.label)
            self.assertEqual(movie.format, 'main')
            self.assertFalse(movie.convert)
            self.assertEqual([o.format for o in options if o.kind == 'gallery'], ['gallery', 'gallery+compressed'])
            self.assertTrue(any(o.format == 'music' for o in options))
        self.assertFalse(any(o.kind == 'video' for o in core.build_options(self.ks(
            dict(data, mainMvUrls=[{'url': 'https://img.example/a.jpg'}])))))

    def test_desktop_video_does_not_hide_album(self):
        post = {'photoId': '3xtest', 'photoType': 'HORIZONTAL_ATLAS', 'photoUrl': 'https://cdn.example/a.mp4'}
        desktop = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': post}}) + ';'
        mobile = 'window.INIT_STATE=' + json.dumps({'a': {'photo': {'photoId': '3xtest', 'photoType': 'HORIZONTAL_ATLAS'},
                   'atlas': {'list': ['/first.jpg', '/second.jpg'], 'livePhotos': [{'videoUrl': 'https://v.example/real.mp4'}, None]}}}) + ';'
        ie = core.yt().extractors.KuaishouShareIE
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', side_effect=[desktop, mobile]):
            info = ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
        self.assertEqual([x['live'] for x in core.gallery_items(info)], [True, False])
        self.assertTrue({'photoUrl', 'gallery+live', 'gallery'}.issubset({o.format for o in core.build_options(info)}))

    def test_partial_landing_page_does_not_discard_mobile_resources(self):
        ie = core.yt().extractors.KuaishouShareIE
        short = 'https://v.kuaishou.com/test'
        def page(**data):
            return 'window.INIT_STATE=' + json.dumps({'x': {'photo': {'photoId': '3xtest', **data}}}) + ';'
        stream = io.BytesIO(page(photoType='HORIZONTAL_ATLAS', mainMvUrls=[]).encode())
        stream.url, stream.status = 'https://m.gifshow.com/fw/photo/3xtest', 200
        mobile = page(atlas={'list': ['/a.jpg'], 'videoList': ['https://v.example/real.mp4']})
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_request_webpage', return_value=stream), \
                mock.patch.object(ie, '_download_webpage', side_effect=['', mobile]):
            info = ydl.extract_info(short, download=False)
        self.assertTrue(core.gallery_items(info)[0]['live'])

    def test_desktop_movie_survives_empty_mobile(self):
        post = {'photoType': 'HORIZONTAL_ATLAS', 'caption': '动态壁纸', 'photoUrl': 'https://cdn.example/wall.mp4'}
        desktop = 'window.__APOLLO_STATE__=' + json.dumps({'defaultClient': {'VisionVideoDetailPhoto:3xtest': post}}) + ';'
        ie = core.yt().extractors.KuaishouShareIE
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage', side_effect=[desktop, '']):
            info = ydl.extract_info('https://www.kuaishou.com/short-video/3xtest', download=False)
        self.assertEqual(info['title'], '动态壁纸')
        self.assertEqual(info['url'], post['photoUrl'])

    def test_duplicate_image_path_does_not_duplicate_a_clip(self):
        first = {'list': ['/a.webp', '/a.webp', '/b.webp']}
        second = {'list': ['/a.jpg', '/b.jpg'], 'videoList': ['https://v.example/one.mp4', 'https://v.example/two.mp4']}
        info = self.ks({'atlas': first}, {'atlas': second})
        self.assertEqual([item['live'] for item in core.gallery_items(info)], [False, False, True])

    def test_all_three_album_sources_and_relative_paths(self):
        small = {'cdn': ['p.example'], 'list': ['ufile/atlas/abc_0.webp', 'ufile/atlas/abc_1.webp']}
        video = {'cdn': ['p.example'], 'list': ['/ufile/atlas/abc_1.webp', '/ufile/atlas/abc_0.webp'],
                 'videoCdn': 'movie.example', 'livePhotos': [{'videoUrl': 'clips/snow.mp4?x=y'}, None]}
        big = {'cdn': ['big.example'], 'list': ['/ufile/atlas/abc_0.jpg','/ufile/atlas/abc_1.jpg']}
        post = {'photoType': 'HORIZONTAL_ATLAS', 'atlas': video, 'ext_params': {'atlas': small}}
        for value in (post, dict(post, ext_params=json.dumps({'atlas': json.dumps(small)}))):
            info = self.ks(value, {'atlas': big})
            self.assertEqual(core.gallery_files(info)[0][1][0], 'https://big.example/ufile/atlas/abc_0.jpg')
            self.assertEqual(core.gallery_files(info, compressed=True)[0][1][0], 'https://p.example/ufile/atlas/abc_0.webp')
            self.assertEqual([i['live'] for i in core.gallery_items(info)], [False, True])
            self.assertEqual(core.gallery_files(info)[-1][1], ['https://movie.example/clips/snow.mp4?x=y'])

    def test_live_refresh_other_paths_never_cross(self):
        posts = [self.ks({'photoType': 'HORIZONTAL_ATLAS', 'atlas': {'cdn': ['cdn.example'], 'list': [f'/{n}.jpg' for n in names],
                         'videoList': [f'/{n}.mp4' for n in names]}}) for names in ['ab','ba']]
        self.assertTrue(core.gallery_files(posts[0])[1][-1])
        with self.assertRaisesRegex(core.yt().DownloadError, '重新解析'):
            core.renewed_files(*posts, [core.gallery_files(posts[0])[1]])

    def test_fast_gallery_refresh_requires_same_live_pairs(self):
        def album(first='a_0', last='a_1', identifier='post', clip=True):
            return {'id': identifier, 'extractor_key': 'KuaishouShare', 'vd_gallery': [
                {'url': 'https://p1.a.yximgs.com/ufile/atlas/' + name + '.jpg',
                 **({'live': {'url': 'https://a.example/a.mp4'}} if clip and i == 0 else {})}
                for i, name in enumerate((first, last))]}
        old = album()
        missing = album(clip=False)
        core.keep_lives(old, missing)
        self.assertEqual(core.gallery_files(missing), core.gallery_files(old))
        for changed in (album('a_1', 'a_0'), album(identifier='different')):
            with self.assertRaisesRegex(core.yt().DownloadError, '重新解析'):
                core.keep_lives(old, changed)
            with self.assertRaisesRegex(core.yt().DownloadError, '重新解析'):
                core.renewed_files(old, changed, core.gallery_files(old))
        missing['vd_gallery'][0]['live'] = {'alt_urls': ['https://a.example/missing.mp4']}
        self.assertEqual(core.gallery_summary(missing), '2 张图片')
        self.assertFalse(any('live' in o.format for o in core.build_options(missing)))

    def test_atlas_absolute_and_presigned(self):
        cdn = 'https://p1.a.yximgs.com/ufile/atlas/'
        paths = [cdn + 'z_0.webp', '//p1.a.yximgs.com/ufile/atlas/z_1.webp?signature=keep',
                 'https://other.example/ufile/atlas/z_2.webp', '/ufile/atlas/y_3.webp']
        info = self.ks({'photoType': 'HORIZONTAL_ATLAS', 'extParams': {'atlas': {'cdn': 'p1.a.yximgs.com', 'list': paths}}})
        self.assertEqual([j[1] for j in core.gallery_files(info)],
                         [[cdn + 'z_0.jpg', paths[0]], ['https:' + paths[1]], [paths[2]], [cdn + 'y_3.jpg', cdn + 'y_3.webp']])

    def test_xhs_source_and_display(self):
        ie = core.yt().extractors.XiaoHongShuNoteIE
        nid = 'abcd' * 6
        shown = 'https://sns-webpic-qc.xhscdn.com/1/2/file!nd'
        link = 'https://www.xiaohongshu.com/explore/' + nid
        img = {'urlDefault': shown, 'urlPre': 'https://preview.example/file', 'width': 1296, 'height': 2304}
        page = 'window.__INITIAL_STATE__=' + json.dumps({'note': {'noteDetailMap': {nid: {'note': {
            'type': 'normal', 'title': '风景', 'imageList': [img]}}}}}) + ';'
        with core.new_ydl({'quiet': True, 'logger': core._Logger()}) as ydl, \
                mock.patch.object(ie, '_download_webpage_handle', return_value=(page, types.SimpleNamespace(url=link))):
            info = ydl.extract_info(link, download=False)
        self.assertEqual(core.gallery_files(info)[0][1][0], 'https://sns-img-bd.xhscdn.com/file')
        self.assertEqual(core.gallery_files(info, compressed=True)[0][1], [shown])
        self.assertEqual(core.gallery_items(info)[0]['thumb'], img['urlPre'])
        self.assertNotIn('JPG', core.build_options(info)[0].label)  # 原文件也可能是 HEIC 或 PNG

    def test_single(self):
        photo = {'photoType': 'SINGLE_PICTURE', 'coverUrls': [{'url': 'https://p.example/post.jpg'},
                                                             {'url': 'https://b.example/post.jpg'}],
                 'music': {'url': 'https://audio.example/whole.m4a', 'duration': 120},
                 'ext_params': {'w': 827, 'h': 840, 'single': {
                     'music': '/clip.m4a', 'musicCdnList': [{'cdn': 'a.example'}, {'cdn': 'b.example'}]}}}
        info = self.ks(photo)
        self.assertEqual(core.gallery_files(info)[0][1], [i['url'] for i in photo['coverUrls']])
        opts = core.build_options(info)
        self.assertEqual((opts[0].kind, opts[0].convert, opts[0].streams), ('video', 'photo_movie', [('gallery', 0), ('music', 0)]))
        self.assertEqual([o.format for o in opts if o.kind == 'gallery'], ['gallery', 'gallery+compressed'])
        self.assertIn('audio', {o.kind for o in opts})
        self.assertNotEqual(info.get('duration'), 120)
        self.assertEqual(next(f['url'] for f in info['formats'] if f['format_id'] == 'music'), 'https://a.example/clip.m4a')
        photo['ext_params']['single'] = {}
        self.assertEqual([o.kind for o in core.build_options(self.ks(photo))], ['gallery', 'gallery'])
        photo['mainMvUrls'] = [{'url': 'https://p.example/v.mp4'}]
        self.assertEqual(self.ks(photo)['formats'][0]['url'], 'https://p.example/v.mp4')

    def movie(self):
        return self.ks({'photoType': 'SINGLE_PICTURE', 'coverUrls': [{'url': 'https://p.example/img.jpg'}],
                        'ext_params': {'single': {'music': 'https://a.example/clip.m4a'}}})

    def test_phone_movie(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        with mock.patch.object(b, '_core', core), tempfile.TemporaryDirectory(dir=_TMP) as temp:
            info, options = b._phone_options(self.movie())
            self.assertEqual([o.convert for o in options if o.kind == 'video'], ['photo_movie'])
            key = b.results.remember((info, options))
            self.addCleanup(b.release_result, key)
            cb = mock.Mock()
            cb.is_cancelled.return_value = False
            with mock.patch.object(b, '_download_option', return_value=(['still.jpg', 'sound.m4a'], [])) as run:
                result = json.loads(b.download(key, b.results._choice(options[0]), temp, cb, False))
            self.assertEqual(run.call_args.args[1].streams, [('gallery', 0), ('music', 0)])
            self.assertEqual((result['photoMovie'], result['files'], result['ext']), (True, ['still.jpg', 'sound.m4a'], 'mp4'))

    def test_refresh_cannot_mix_album_with_movie(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        import bridge_download
        with mock.patch.object(b, '_core', core):
            info, options = b._phone_options(self.movie())
            key = b.results.remember((info, options))
            self.addCleanup(b.release_result, key)
            for changed in (dict(vd_photo_movie=False), dict(id='3xother'), dict(vd_gallery=info['vd_gallery'] * 2)):
                with mock.patch.object(bridge_download, '_parse_again', return_value={**info, **changed}):
                    self.assertIsNone(b._refresh_info(key, options[0], mock.Mock()))
                    self.assertIs(b.results.video(key)[0], info)

    @needs_program('ffmpeg')
    def test_windows_movie(self):
        from .support import core_settings
        from pathlib import Path
        from app import task_store
        info = self.movie()
        opt = core.build_options(info)[0]
        self.assertTrue(task_store.slim_info(info, opt)['vd_photo_movie'])
        ff = PROGRAMS['ffmpeg']
        def ffmpeg(*args):
            subprocess.run([ff, '-v', 'error', '-nostdin', '-xerror', *args], check=True)
        with tempfile.TemporaryDirectory(dir=_TMP) as folder:
            audio, still = Path(folder, 'tone.m4a'), Path(folder, 'photo.jpg')
            ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=330:duration=2.45', '-c:a', 'aac', audio)
            ffmpeg('-f', 'lavfi', '-i', 'testsrc=size=317x471', '-frames:v', '1', '-update', '1', still)
            manager = core.DownloadManager(core_settings, lambda t: None, lambda *_: None)
            dest = Path(folder, 'out')
            dest.mkdir()
            def go(mode):
                task = core.DownloadTask(core.ParsedVideo(info['webpage_url'], info, '静图', '快手', 0, '', [opt]), opt, str(dest))
                def fetch(ydl, urls, headers, path, on_bytes, should_stop):
                    src = still if urls[0].endswith('.jpg') else audio
                    if mode == 'cancel' and src == audio:
                        task._stop = 'cancel'
                        raise core._Stopped()
                    Path(path).write_bytes(src.read_bytes() if mode != 'bad' or src == still else b'no sound')
                    on_bytes(os.path.getsize(path))
                    return os.path.getsize(path), path
                with mock.patch.object(core, 'fetch_file', fetch), mock.patch('app.core.manager.ffmpeg_executable', return_value=ff):
                    manager.add(task)
                    self.assertTrue(task._settled.wait(12))
                return task
            task = go('ok')
            self.assertEqual(task.status, core.DONE, task.error)
            before = Path(task.filepath).read_bytes()
            streams = json.loads(subprocess.check_output([os.path.join(os.path.dirname(ff), 'ffprobe' + os.path.splitext(ff)[1]), '-v', 'error', '-show_streams', '-of', 'json', task.filepath]))['streams']
            self.assertEqual([f['codec_name'] for f in streams], ['h264', 'aac'])
            for f in streams:
                self.assertAlmostEqual(float(f['duration']), 2.45, delta=.15)
            ffmpeg('-i', task.filepath, '-f', 'null', '-')
            self.assertEqual(go('cancel').status, core.CANCELED)
            self.assertEqual(go('bad').status, core.FAILED)
            self.assertEqual(list(dest.iterdir()), [Path(task.filepath)])
            self.assertNotEqual(go('ok').filepath, task.filepath)
            self.assertEqual(Path(task.filepath).read_bytes(), before)

    def test_no_fake_single_from_album_cover(self):
        with self.assertRaisesRegex(core.yt().DownloadError, '没有找到图片'):
            self.ks({'photoType': 'HORIZONTAL_ATLAS', 'singlePicture': True, 'coverUrls': [{'url': 'https://e.example/x.jpg'}]})

    def test_live_pick(self):
        ex = core.yt().extractors
        first = ex.DouyinShareIE()._image({'url_list': ['https://e.example/x.webp', 'https://e.example/a.jpg'],
                                          'download_url_list': ['https://e.example/full.jpg'],
                                          'video': {'play_addr': {'url_list': ['https://e.example/live.mp4']}}})
        post = ex.gallery_info({'id': '1', 'title': '画报'}, [first, {'url': 'https://e.example/b.png'}])
        self.assertEqual(core.gallery_files(post)[0][1][0], 'https://e.example/full.jpg')
        from app.core import gallery
        opts = core.build_options(post)
        self.assertEqual(len({o.format for o in opts}), 13)
        self.assertEqual({gallery.save_parts(o.format) for o in opts},
                         {(bool(i & 1), bool(i & 2), bool(i & 4)) for i in range(1, 8)})
        self.assertEqual(gallery.save_label('gallery+live+motion+compressed'), '图片 + 视频 + 动态照片')
        self.assertEqual(gallery.save_label('gallery+video'), '视频')
        jobs = core.gallery_files(post, True, (1,), compressed=True)
        self.assertEqual([(j[1][0], j[4]) for j in jobs], [('https://e.example/x.webp', False), ('https://e.example/live.mp4', True)])
        with core.new_ydl({'quiet': True}) as ydl:
            for key in ('Pixiv', 'Other'):
                paths, target = core.gallery_paths(ydl, {**post, 'extractor_key': key, '_vd_compressed': True}, post['title'],
                                                   os.path.join(_TMP, '%(title)s.%(ext)s'), jobs)
                self.assertTrue(target.endswith(' [压缩图]'))
                self.assertEqual(os.path.splitext(paths[0])[0], os.path.splitext(paths[1])[0])

    def test_tiktok_prefers_source(self):
        img = {'imageURL': {'urlList': ['https://e.example/show.webp']},
               'downloadURL': {'urlList': ['https://e.example/original.jpeg']}}
        first, = core.yt().extractors._tiktok_images({'imagePost': {'images': [img]}})
        self.assertEqual(first['url'], 'https://e.example/original.jpeg')


@needs('yt_dlp')
class XGifTest(unittest.TestCase):
    """X 的动图（2-10）：默认存成 GIF；普通视频不能出现任何 GIF 选项；修好让安卓不认文件的那处错误"""

    @staticmethod
    def tweet(url):
        return {'id': '1', 'title': '标题', 'extractor_key': 'Twitter', 'formats': [{'format_id': 'http', 'url': url, 'ext': 'mp4', 'protocol': 'https'}],
                'thumbnails': [{'id': 'small', 'width': 100, 'height': 80}, {'id': 'orig', 'width': 498, 'height': 280}]}

    class _IE:
        asked = []

        def _request_webpage(self, req, *_a, **_k):
            self.asked.append((req.method, req.url))
            return type('R', (), {'headers': {'Content-Length': '34790'}})()

    def test_only_gifs_are_marked(self):
        from app import extractors
        gif = self.tweet('https://video.twimg.com/tweet_video/AbC.mp4')
        video = self.tweet('https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/720x1280/x.mp4')
        photos = {'id': '1', 'vd_gallery': [{}], 'formats': [{'url': 'https://pbs.twimg.com/media/x.jpg', 'ext': 'jpg'}]}
        r = extractors._mark_tweet_gifs(self._IE(), {'_type': 'playlist', 'entries': iter([gif, video, photos])}, '1')
        self.assertEqual([bool(e.get('vd_gif')) for e in r['entries']], [True, False, False])
        self.assertEqual(self._IE.asked, [('HEAD', 'https://video.twimg.com/tweet_video/AbC.mp4')])     # 只有动图多问一次大小
        o = core.build_options(gif)
        self.assertEqual([(x.kind, x.convert, x.limit) for x in o], [('image', 'gif', 1_000_000), ('image', 'gif', 0), ('video', '', 0)])
        self.assertIn('498×280 · 34 KB', o[2].label)
        self.assertEqual(core.short_summary(gif, o), 'GIF 动图')
        o = core.build_options(video)
        self.assertFalse([x.label for x in o if 'GIF' in x.label or x.convert == 'gif'])

    @staticmethod
    def _media(kind, mid):
        """推文接口里的一个媒体：动图是 animated_gif，只有一条 tweet_video 的 MP4；视频是 video"""
        folder = 'tweet_video' if kind == 'animated_gif' else 'ext_tw_video/1/pu/vid/avc1/720x1280'
        return {'type': kind, 'id_str': mid, 'media_url_https': f'https://pbs.twimg.com/tweet_video_thumb/{mid}.jpg',
                'original_info': {'width': 420, 'height': 420}, 'sizes': {'small': {'w': 100, 'h': 100}},
                'video_info': {'variants': [{'bitrate': 0, 'content_type': 'video/mp4', 'url': f'https://video.twimg.com/{folder}/{mid}.mp4'}]}}

    def _extract(self, media, url, quoted=None):
        """用真的 TwitterIE 和补丁解析，接口换成给定的推文数据，不联网"""
        import yt_dlp
        from yt_dlp.extractor.twitter import TwitterIE
        from app import extractors
        extractors._patch_twitter()
        status = {'full_text': '动图 https://t.co/abc', 'user': {'name': '甲', 'screen_name': 'jia'}, 'extended_entities': {'media': media}}
        if quoted:
            status['quoted_status'] = {'extended_entities': {'media': quoted}}
        ie = TwitterIE(yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True, 'noplaylist': True}))
        ie._call_graphql_api = lambda *_a, **_k: {}
        ie._graphql_to_legacy = lambda _raw, _twid: status
        ie._request_webpage = lambda *_a, **_k: type('R', (), {'headers': {'Content-Length': '34790'}})()
        return ie._real_extract(url)

    def test_share_link_that_points_at_a_gif(self):
        """X 手机端分享动图，链接结尾是「/video/1?…」。yt-dlp 只认真正的视频，报 Media #1 is not a video"""
        from yt_dlp.utils import ExtractorError
        gif, video = self._media, lambda mid: self._media('video', mid)
        base = 'https://x.com/jia/status/2000000000000000001'
        plain = self._extract([gif('animated_gif', '11')], base)
        r = self._extract([gif('animated_gif', '11')], base + '/video/1?a=jpq&s=19')
        self.assertEqual((r.get('_type'), r['id'], r.get('vd_gif'), [f['url'] for f in r['formats']]),
                         (None, '11', True, ['https://video.twimg.com/tweet_video/11.mp4']))
        self.assertEqual({k: r[k] for k in ('id', 'title', 'display_id', 'vd_gif')}, {k: plain[k] for k in ('id', 'title', 'display_id', 'vd_gif')})
        self.assertEqual(r['formats'][0].get('filesize'), 34790)
        # 一条推文几个动图：链接指的是第几个就给第几个，和视频一样；不带编号的还是整条都给
        many = [gif('animated_gif', str(n)) for n in (11, 12, 13)]
        r = self._extract(many, base + '/video/2?s=19')
        self.assertEqual((r.get('_type'), r['id'], r.get('vd_gif'), r['title']), (None, '12', True, '甲 - 动图 #2'))
        whole = self._extract(many, base)
        self.assertEqual((whole['_type'], [e['id'] for e in whole['entries']]), ('playlist', ['11', '12', '13']))
        # 图片排在前面时，编号按全部媒体数：第 2 个是动图
        photo = {'type': 'photo', 'id_str': '9', 'media_url_https': 'https://pbs.twimg.com/media/9.jpg'}
        r = self._extract([photo, gif('animated_gif', '11')], base + '/video/2')
        self.assertEqual((r.get('_type'), r['id'], r.get('vd_gif')), (None, '11', True))
        # 本条没有媒体、动图在引用的推文里
        r = self._extract([], base + '/video/1', quoted=[gif('animated_gif', '21')])
        self.assertEqual((r['id'], r.get('vd_gif')), ('21', True))
        # 用户名正好叫 video 也不认错
        r = self._extract([gif('animated_gif', '11')], 'https://x.com/video/status/2000000000000000001/video/1')
        self.assertEqual((r['id'], r.get('vd_gif')), ('11', True))
        # 原来就对的不变：指向真视频的只给那一个；编号超出的、指向图片的照旧报错
        mixed = [video('31'), gif('animated_gif', '32')]
        r = self._extract(mixed, base + '/video/1')
        self.assertEqual((r.get('_type'), r['id'], bool(r.get('vd_gif'))), (None, '31', False))
        r = self._extract(mixed, base + '/video/2')
        self.assertEqual((r.get('_type'), r['id'], r.get('vd_gif')), (None, '32', True))
        with self.assertRaisesRegex(ExtractorError, 'Video #5 is unavailable'):
            self._extract(many, base + '/video/5')
        with self.assertRaisesRegex(ExtractorError, 'Media #1 is not a video'):
            self._extract([photo, video('31')], base + '/video/1')

    def test_phone_options(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        from app import extractors
        gif = extractors._mark_tweet_gifs(self._IE(), self.tweet('https://video.twimg.com/tweet_video/AbC.mp4'), '1')
        saved, b._core = b._core, core
        try:
            self.assertEqual([o.convert for o in b._phone_options(gif)[1]], ['gif', 'gif', ''])
        finally:
            b._core = saved

    @needs_program('ffmpeg')
    def test_fix_ctts(self):
        from app import extractors
        ff = PROGRAMS['ffmpeg']
        path = os.path.join(_TMP, 'x.mp4')
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=size=160x120:rate=10:duration=2', '-pix_fmt', 'yuv420p',
                        '-c:v', 'libx264', '-bf', '2', path], check=True)
        with open(path, 'rb') as f:
            good = f.read()
        i = good.index(b'ctts') + 4
        self.assertEqual(good[i:i + 4], b'\0\0\0\0')
        self.assertEqual(extractors.fix_mp4_ctts(path), 0)          # 没毛病的文件不动
        with open(path, 'wb') as f:
            f.write(good[:i] + b'\0\0\0\1' + good[i + 4:])
        self.assertEqual(extractors.fix_mp4_ctts(path), 1)
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), good)                         # 改回来以后和原来一个字节都不差
        neg = good[:i] + b'\0\0\0\1' + good[i + 4:i + 12] + b'\xff\xff\xff\xf6' + good[i + 16:]     # 有负的偏移：必须是版本 1
        with open(path, 'wb') as f:
            f.write(neg)
        extractors.fix_mp4_ctts(path)
        with open(path, 'rb') as f:
            self.assertEqual(f.read()[i:i + 4], b'\1\0\0\0')
        with open(path, 'wb') as f:                                  # 不是 MP4：不动、不报错
            f.write(b'<html>not found</html>')
        self.assertEqual(extractors.fix_mp4_ctts(path), 0)

    @needs_program('ffmpeg')
    def test_make_gif(self):
        from app import gif, proc_job, task_files
        ff = PROGRAMS['ffmpeg']
        src, dst = os.path.join(_TMP, 'g.mp4'), os.path.join(_TMP, 'g.gif')
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'mandelbrot=size=320x240:rate=24', '-t', '2', '-pix_fmt', 'yuv420p', src],
                       check=True)
        w, h, size, text = gif.make(ff, src, dst, 0)
        self.assertEqual((w, h, size, text), (320, 240, os.path.getsize(dst), ''))
        self.assertGreater(size, 1_000_000)
        w, h, small, text = gif.make(ff, src, dst, 300_000, original=task_files.signature(dst))
        self.assertLessEqual(small, 300_000)
        self.assertEqual(small, os.path.getsize(dst))
        self.assertIn(f'从 320×240 缩小到 {w}×{h}', text)
        self.assertIn('ChatGPT', text)
        self.assertEqual(gif.note(498, 280, 10, 480, 270, 10), '')   # 没差多少就不提醒
        with self.assertRaises(InterruptedError):                    # 中途点取消：马上停（用一条自己不会结束的命令来试）
            proc_job.run_ffmpeg([ff, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=size=320x240:rate=24', '-f', 'null', '-'], _TMP, lambda: True)


@needs('yt_dlp')
class BiliOpusTest(unittest.TestCase):
    """B站 图文（动态里的图片、专栏）：yt-dlp 只认动态里的视频，图文报 No valid video URL found"""

    @staticmethod
    def _page(top=(), body=(), title='标题', words='第一段', *, extra=(), web_title='网页标题', opus_id=''):
        pic = lambda u, live='': {'url': u, 'width': 1984, 'height': 1184, 'size': 2318.8, 'live_url': live}
        paragraphs = [{'para_type': 1, 'text': {'nodes': [{'type': 'TEXT_NODE_TYPE_WORD', 'word': {'words': words}}]}, 'pic': None}]
        paragraphs += [{'para_type': 2, 'text': None, 'pic': {'pics': [pic(*([u] if isinstance(u, str) else u))], 'style': 2}} for u in body]
        paragraphs.extend(extra)
        modules = [{'module_type': 'MODULE_TYPE_TOP', 'module_top': {'display': {'type': 1, 'album': {'pics': [pic(u) for u in top]}, 'video': None}}},
                   {'module_type': 'MODULE_TYPE_TITLE', 'module_title': {'text': title} if title else None},
                   {'module_type': 'MODULE_TYPE_AUTHOR', 'module_author': {'name': '甲', 'mid': 123, 'pub_ts': '1716177905'}},
                   {'module_type': 'MODULE_TYPE_CONTENT', 'module_content': {'paragraphs': paragraphs}},
                   {'module_type': 'MODULE_TYPE_STAT', 'module_stat': {'like': {'count': 364}, 'comment': {'count': 6}}}]
        state = {'detail': {'id_str': opus_id, 'basic': {'title': f'{web_title} - 哔哩哔哩'}, 'modules': modules}}
        return '<html><script>window.__INITIAL_STATE__=' + json.dumps(state, ensure_ascii=False) + ';(function(){})();</script></html>'

    def _extract(self, url, webpage, landed=None, video=None):
        """用真的解析器，网页换成给定的内容，不联网。返回（结果，问过哪个网页）"""
        import yt_dlp
        from yt_dlp.utils import ExtractorError
        from app import extractors
        asked = []

        def fetch(page, *_a, **_k):
            asked.append(page)
            return webpage, type('R', (), {'url': landed or page})()

        class Dynamic:
            def extract(self, u):
                asked.append(u)
                if video is None:
                    raise ExtractorError('No valid video URL found', expected=True)
                return video

        ydl = yt_dlp.YoutubeDL({'quiet': True, 'no_warnings': True}, auto_init=False)
        ydl.get_info_extractor = lambda key: Dynamic()
        ie = extractors.BilibiliOpusIE(ydl)
        ie._download_webpage_handle = fetch
        return ie._real_extract(url), asked

    def test_article_with_pictures(self):
        a, b, c = ('https://i0.hdslb.com/bfs/article/%s.png' % x for x in 'abc')
        # 顶上的大图是正文头两张再出现一次，地址写法还不一样（http、带缩小参数）：只算一张，按正文的先后
        page = self._page(top=[a, 'http://i0.hdslb.com/bfs/article/b.png@1192w.webp'], body=[a, b, (c, '//i0.hdslb.com/bfs/live/c.mp4')])
        r, asked = self._extract('https://m.bilibili.com/opus/900000000000000004?spm_id_from=333', page)
        self.assertEqual(asked, ['https://www.bilibili.com/opus/900000000000000004'])
        self.assertEqual([i['url'] for i in r['vd_gallery']], [a, b, c])
        self.assertEqual([(i['ext'], i['width'], i['height'], i['thumb']) for i in r['vd_gallery'][:1]], [('png', 1984, 1184, a + '@480w.webp')])
        self.assertEqual([i.get('live') for i in r['vd_gallery']], [None, None, {'url': 'https://i0.hdslb.com/bfs/live/c.mp4', 'ext': 'mp4'}])
        self.assertEqual(r['vd_gallery'][0]['http_headers']['Referer'], 'https://www.bilibili.com/')
        self.assertEqual((r['id'], r['title'], r['uploader'], r['uploader_id'], r['timestamp'], r['like_count'], r['description'], r['webpage_url']),
                         ('900000000000000004', '标题', '甲', '123', 1716177905, 364, '第一段', 'https://www.bilibili.com/opus/900000000000000004'))
        self.assertEqual([(o.kind, o.label) for o in core.build_options(r)][:1], [('gallery', '全部 3 张图片 + 1 段实况视频 · 原图 · PNG')])
        self.assertEqual(core.platform_name({'extractor_key': 'BilibiliOpus'}), 'B站')

    def test_other_addresses(self):
        from app import extractors
        a = 'https://i0.hdslb.com/bfs/new_dyn/a.jpg'
        # 动态里直接发的图：只有顶上那一组，没有标题，用正文当标题
        r, asked = self._extract('https://t.bilibili.com/900000000000000004', self._page(top=[a], title='', words='今天\n 的图'))
        self.assertEqual((asked, [i['url'] for i in r['vd_gallery']], r['title']),
                         (['https://www.bilibili.com/opus/900000000000000004'], [a], '网页标题'))
        # 旧的专栏地址：网页会跳到 opus，编号从跳到的地址里取
        r, asked = self._extract('https://www.bilibili.com/read/cv30000003?from=x', self._page(body=[a]),
                                 landed='https://www.bilibili.com/opus/900000000000000004')
        self.assertEqual((asked, r['id'], r['webpage_url']), (['https://www.bilibili.com/read/cv30000003/'], '900000000000000004',
                                                              'https://www.bilibili.com/opus/900000000000000004'))
        suitable = extractors.BilibiliOpusIE.suitable
        self.assertTrue(all(suitable(u) for u in ('https://www.bilibili.com/opus/1', 'https://bilibili.com/opus/1', 'https://m.bilibili.com/dynamic/1',
                                                   'https://www.bilibili.com/read/mobile/1', 'https://www.bilibili.com/read/mobile?id=1')))
        self.assertFalse(any(suitable(u) for u in ('https://www.bilibili.com/video/BV1GJ411x7h7', 'https://space.bilibili.com/1/dynamic',
                                                    'https://live.bilibili.com/1', 'https://www.bilibili.com/read/home')))

    def test_full_text_from_the_post_instead_of_its_preview(self):
        # 主页只给几句话和一张封面，选中后读原帖。保留空行、提及、链接原文和图片顺序。
        extra = [{'text': {'nodes': []}},
                 {'heading': {'nodes': [{'word': {'words': '详情'}}]}},
                 {'text': {'nodes': [{'rich': {'text': '@乙 ', 'orig_text': ''}},
                                     {'rich': {'text': '网页链接', 'orig_text': 'https://example.com/news'}}]}},
                 {'list': {'items': [{'nodes': [{'word': {'words': '公式'}}, {'formula': {'latex_content': 'a+b'}}]},
                                     {'nodes': [{'word': {'words': '示例'}}]}]}},
                 {'code': {'content': 'a = 1\nb = 2'}}]
        page = self._page(top=['https://i0.hdslb.com/bfs/a.jpg'], body=['https://i0.hdslb.com/bfs/b.jpg'],
                          title='', web_title='甲的动态', extra=extra, opus_id='231')
        r, _ = self._extract('https://www.bilibili.com/opus/231', page)
        self.assertEqual(r['description'], '第一段\n\n详情\n@乙 https://example.com/news\n公式a+b\n示例\na = 1\nb = 2')
        self.assertTrue(r['title'].startswith('第一段 详情'))
        self.assertEqual(len(r['vd_gallery']), 2)
        self.assertEqual([j[0] for j in core.gallery_files(r, pick=[2])], [2])

    def test_wrong_post_is_not_downloaded(self):
        from yt_dlp.utils import ExtractorError
        with self.assertRaisesRegex(ExtractorError, '图文编号'):
            self._extract('https://www.bilibili.com/opus/231',
                          self._page(top=['https://i0.hdslb.com/bfs/a.jpg'], opus_id='232'))

    def test_posts_without_pictures(self):
        from yt_dlp.utils import ExtractorError
        shell = '<html><title>动态-哔哩哔哩</title></html>'          # 带视频的动态：这个网页里没有数据
        video = {'_type': 'url', 'url': 'https://www.bilibili.com/video/BV1TAmBYVEJr'}
        r, asked = self._extract('https://www.bilibili.com/opus/900000000000000002', shell, video=video)
        self.assertEqual((r, asked[1:]), (video, ['https://t.bilibili.com/900000000000000002']))       # 交回内核原来的解析器
        for url, page in (('https://t.bilibili.com/900000000000000002', shell),
                          ('https://www.bilibili.com/opus/900000000000000002', self._page()),            # 纯文字
                          ('https://www.bilibili.com/read/cv1', shell)):
            with self.assertRaises(ExtractorError) as e:
                self._extract(url, page)
            self.assertIn('没有找到图片或视频', str(e.exception))


class DanmakuAreaTest(unittest.TestCase):
    """弹幕显示范围（#37）：滚动、顶部弹幕不超出选的范围，底部弹幕从最下面往上排、行数一样多；两端用同一套规则"""
    # 滚动 1、底部 4、顶部 5、逆向 6：每种在同一时刻来一大堆，都能把轨道占满
    XML = '<i>' + ''.join(f'<d p="{mode * 20}.0,{mode},25,16777215,0,0,0,0">弹幕{mode}-{i}</d>' for mode in (1, 4, 5, 6) for i in range(60)) + '</i>'

    @staticmethod
    def boxes(ass):
        """ASS 里每条弹幕：(种类, 上边, 下边)"""
        for m in re.finditer(r'\\(?:move\((-?)\d+,(\d+),|an(8|2)\\pos\(\d+,(\d+)\))', ass):
            y = int(m[2] or m[4])
            kind = {'8': 'top', '2': 'bottom'}.get(m[3]) or ('rscroll' if m[1] else 'scroll')
            yield (kind, y - 46, y) if kind == 'bottom' else (kind, y, y + 46)

    @staticmethod
    def rows(h, area):
        """每种弹幕有几行。默认的 3/4 只管滚动弹幕，顶部、底部的不限（2.8.0 和更早就是这样）；选得更小才一起限制"""
        n = int(h * area / 100 // 52)
        fixed = n if area < 75 else h // 52
        return {'scroll': n, 'rscroll': n, 'top': fixed, 'bottom': fixed}

    def test_rows_stay_inside(self):
        from app import danmaku
        from app.config import DANMAKU_AREAS
        items = danmaku.parse_xml(self.XML)
        for w, h in ((1920, 1080), (1080, 1920)):
            for area in DANMAKU_AREAS:
                with self.subTest(size=(w, h), area=area):
                    ass = danmaku.to_ass(items, w, h, area=area)
                    seen = {}
                    for kind, top, bottom in self.boxes(ass):
                        seen.setdefault(kind, []).append((top, bottom))
                    self.assertEqual({k: len(set(v)) for k, v in seen.items()}, self.rows(h, area))     # 范围里都用上了
                    limit = h * area / 100
                    self.assertLessEqual(max(b for k in ('scroll', 'rscroll') for _, b in seen[k]), limit)
                    if area != 75:
                        self.assertLessEqual(max(b for _, b in seen['top']), limit)
                        self.assertGreaterEqual(min(t for t, _ in seen['bottom']), h - limit)
                    self.assertEqual(max(b for _, b in seen['bottom']), h)          # 底部弹幕还贴着最下面

    def test_default_is_three_quarters(self):
        from app import danmaku
        items = danmaku.parse_xml(self.XML)
        self.assertEqual(danmaku.to_ass(items), danmaku.to_ass(items, area=75))
        self.assertNotEqual(danmaku.to_ass(items), danmaku.to_ass(items, area=50))

    def test_phone_layout_same_rows(self):
        from app import danmaku
        for area in (10, 50, 75, 100):
            lay = danmaku.layout(self.XML, 1280, 720, area)
            rows = {}
            for _, kind, _, _, _, row, _ in lay['items']:
                rows.setdefault(kind, set()).add(row)
            want = self.rows(1080, area)
            self.assertEqual(rows, {i: set(range(want[k])) for i, k in enumerate(('scroll', 'rscroll', 'top', 'bottom'))})
        small = danmaku.layout(self.XML, 1920, 1080, 1)['items']
        self.assertEqual({row for *_, row, _ in small}, {0})           # 再小也留一行

    def test_file_and_setting(self):
        from app import config, core, danmaku
        folder = tempfile.mkdtemp(dir=_TMP)
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(folder, 'settings.json')
        self.addCleanup(setattr, config, 'CONFIG_PATH', path)
        self.assertEqual(config.Settings.load().danmaku_area, danmaku.AREA)
        for saved, want in ((10, 10), (100, 100), (33, 75), ('半屏', 75), (None, 75)):
            with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump({'danmaku_area': saved}, f, ensure_ascii=False)
            self.assertEqual(config.Settings.load().danmaku_area, want)

        # 下载的时候真的按设置来
        base = os.path.join(folder, '片')

        class Ydl:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def process_ie_result(self, info, download):
                with open(base + '.danmaku.xml', 'w', encoding='utf-8') as f:
                    f.write(DanmakuAreaTest.XML)
        s = config.Settings(save_danmaku=True, burn_danmaku=False, save_subs=False, danmaku_area=25)
        dl = core.DownloadManager(lambda: s, lambda t: None, lambda *a: None)
        info = {'subtitles': {'danmaku': [{}]}, 'formats': [{'format_id': '80', 'width': 1920, 'height': 1080}]}
        from app.task_files import TaskFiles
        task = types.SimpleNamespace(id=1, video=types.SimpleNamespace(info=info), filepath=base + '.mp4', section=None, files=TaskFiles(folder),
                                     save_subs=False, save_danmaku=True, danmaku_xml='', extras=[], attachments={}, recovery={}, stage='', status='', _stop=None,
                                     option=types.SimpleNamespace(kind='video', format='80', streams=[('80', '')]))
        with mock.patch.object(core, 'new_ydl', lambda opts: Ydl()), mock.patch.object(core, 'fix_hls_subs', lambda y, i, *a: i):
            core.DownloadManager._download_extras(dl, task, None)
        self.assertEqual(task.attachments, {base + '.danmaku.ass': 'danmaku'})
        with open(base + '.danmaku.ass', encoding='utf-8-sig') as f:
            self.assertLessEqual(max(b for k, _, b in self.boxes(f.read()) if k != 'bottom'), 270)

        # 手机版也是
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        base = os.path.join(folder, 'dm')
        option = core.QualityOption('1080p', '1080p', '80', 'video', res=1080, streams=[('80', 0)])
        with mock.patch.object(b, '_core', core), mock.patch.dict(b._infos, {'dm': (info, [option])}), mock.patch.object(core, 'new_ydl', lambda opts: Ydl()):
            r = json.loads(b.danmaku_prepare('dm', 0, folder, area=25))
        with open(r['layout'], encoding='utf-8') as f:
            self.assertEqual({row for *_, row, _ in json.load(f)['items']}, set(range(5)))


@needs('PySide6')
class DanmakuHintTest(unittest.TestCase):
    """B站 默认下成弹幕版、不留原视频：要写明会下成什么、在哪改（#32：有人以为只能下弹幕版）"""
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from app.config import Settings
        self.s = Settings()
        self.changed = []
        self.win = types.SimpleNamespace(settings=self.s, setting_changed=self.changed.append, notify=lambda *_: None,
                                         _on_task_updated=lambda _t: None)

    @staticmethod
    def task(**k):
        return types.SimpleNamespace(**{'hint': '', 'extras': [], 'attachments': {}, 'filepath': 'a.mp4',
                                        'burned_path': '', 'subs_embedded': False, **k})

    def test_first_subtitle_hint_names_the_actual_saved_format(self):
        import shiboken6
        from app.task_views import TaskHint
        from PySide6.QtWidgets import QLabel
        for ext, absent in (('vtt', 'srt'), ('srt', 'vtt')):
            task = self.task(hint='subs', attachments={f'a.zh.{ext}': 'subtitle', 'a.jpg': 'cover', 'a.lrc': 'subtitle'})
            hint = TaskHint(self.win, task)
            self.addCleanup(shiboken6.delete, hint)
            text = hint.findChild(QLabel).text()
            self.assertIn('.' + ext, text)
            for other in (absent, 'jpg', 'lrc'):
                self.assertNotIn('.' + other, text)

    def test_tag(self):
        from app import gui
        info, video = {'subtitles': {'danmaku': [1]}}, types.SimpleNamespace(kind='video')
        for keep, burn, save, text, tip in ((False, True, True, '弹幕版', '不另外留原视频'), (True, True, True, '弹幕版', '原视频也会留下'),
                                            (True, False, True, '弹幕', '.danmaku.ass'), (True, True, False, '有弹幕', '没有弹幕的原视频')):
            with self.subTest(keep=keep, burn=burn, save=save):
                self.s.keep_original, self.s.burn_danmaku, self.s.save_danmaku = keep, burn, save
                self.assertEqual(gui.danmaku_tag(self.s)[0], text)
                self.assertIn(tip, gui.danmaku_tag(self.s)[1])
                self.assertEqual(gui.will_burn(self.s, info, video), text == '弹幕版')
        self.s.save_danmaku = True
        self.assertFalse(gui.will_burn(self.s, {'subtitles': {}}, video))
        self.assertFalse(gui.will_burn(self.s, info, types.SimpleNamespace(kind='audio')))

    def test_off_by_default_for_new_users_only(self):
        """新安装的默认下没有弹幕的原视频；老用户（设置存过）不变，不能升级以后突然换了一种"""
        from app import config
        path = config.CONFIG_PATH
        config.CONFIG_PATH = os.path.join(tempfile.mkdtemp(dir=_TMP), 'settings.json')
        self.addCleanup(setattr, config, 'CONFIG_PATH', path)
        self.assertFalse(config.Settings.load().save_danmaku)
        for old in (True, False):
            with open(config.CONFIG_PATH, 'w', encoding='utf-8') as f:
                json.dump({'save_danmaku': old}, f)
            self.assertIs(config.Settings.load().save_danmaku, old)

    def test_said_once(self):
        from app import gui
        burned = dict(extras=['zh-Hans', 'danmaku', 'burned'], filepath='a [弹幕版].mp4', burned_path='a [弹幕版].mp4')
        said = []
        for k in (dict(extras=['歌词']), dict(extras=['danmaku', 'burned'], burned_path='a [弹幕版].mp4'), burned, burned, burned):
            t = self.task(**k)
            gui.MainWindow._first_time_hint(self.win, t)
            said.append(t.hint)
        self.assertEqual(said, ['', '', 'burned', 'subs', ''])      # 原视频也留着的不用说；一次只说一件
        self.assertEqual(self.changed, ['burn_hint_shown', 'sub_hint_shown'])

    def test_hint_actions_fit_narrow_download_card(self):
        import shiboken6
        from app import gui
        from PySide6.QtCore import Qt
        for kind in ('subs', 'burned'):
            with self.subTest(kind=kind):
                hint = gui.TaskHint(self.win, self.task(hint=kind))
                hint.setAttribute(Qt.WA_DontShowOnScreen)
                hint.setStyleSheet('QPushButton { font-size: 22px; padding: 6px; }')
                hint.resize(390, 440)
                hint.show()
                self.addCleanup(shiboken6.delete, hint)
                self.app.processEvents()
                self.assertLessEqual(hint.minimumSizeHint().width(), 390)
                for i, b in enumerate(hint.buttons):
                    self.assertTrue(hint.rect().contains(b.geometry()))
                    self.assertGreaterEqual(b.width(), b.sizeHint().width())
                    self.assertFalse(any(b.geometry().intersects(prev.geometry()) for prev in hint.buttons[:i]))

    def test_buttons(self):
        import shiboken6

        from app import gui
        for i, key, value in ((0, 'save_danmaku', False), (1, 'keep_original', True), (2, '', None)):
            with self.subTest(button=i):
                self.changed.clear()
                t = self.task(hint='burned')
                hint = gui.TaskHint(self.win, t)
                self.addCleanup(shiboken6.delete, hint)
                hint.buttons[i].click()
                self.assertEqual(t.hint, '')
                self.assertEqual(self.changed, [key] if key else [])
                if key:
                    self.assertIs(getattr(self.s, key), value)


class MotionExtractTest(unittest.TestCase):
    """用本地生成的素材拆出真实视频，不能把普通图片或只有音频的文件当作实况。"""

    @staticmethod
    def box(tag, data):
        return (len(data) + 8).to_bytes(4) + tag + data

    def clip(self, brand=b'isom', kind=b'vide'):
        handler = self.box(b'hdlr', bytes(8) + kind + bytes(12))
        track = self.box(b'trak', self.box(b'mdia', handler))
        return self.box(b'ftyp', brand + bytes(4) + brand) + self.box(b'mdat', b'y' * 151) + self.box(b'moov', track)

    def setUp(self):
        from pathlib import Path
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=_TMP)))
        self.source = self.root / 'picked'
        self.jpeg = b'\xff\xd8\xff\xe0\0\x06JFIF\xff\xda\x00\x02aa\xff\xd9'

    def read(self, data, want, ext='mp4'):
        from app import motion_video
        self.source.write_bytes(data)
        out = io.BytesIO()
        self.assertEqual(motion_video.extract(self.source, out), ext)
        self.assertEqual(out.getvalue(), want)
        self.assertEqual(self.source.read_bytes(), data)

    def rejected(self, data):
        from app import motion_video
        self.source.write_bytes(data)
        with self.assertRaises(ValueError):
            motion_video.extract(self.source, io.BytesIO())
        self.assertEqual(self.source.read_bytes(), data)

    def test_vivo_motion_photo(self):
        """#103 的单文件样本。相册从文件末尾按 XMP 长度回找 MP4，尾盒也是视频的一部分。"""
        import xml.etree.ElementTree as ET
        from app import motion_photo

        jpg, mp4 = self.root / 'cover.jpg', self.root / 'clip.mp4'
        jpg.write_bytes(self.jpeg)
        clip = self.clip()
        mp4.write_bytes(clip)
        for brand in ('vivo', ' iQOO '):
            with self.subTest(brand=brand):
                motion_photo.join(jpg, mp4, self.source, at_us=23456, style=motion_photo.style_for(brand))
                data = self.source.read_bytes()
                start = data.index(b'<x:xmpmeta')
                xml = ET.fromstring(data[start:data.index(b'</x:xmpmeta>') + len(b'</x:xmpmeta>')])
                attrs = xml.find('.//{*}Description').attrib
                vivo = '{http://ns.vivo.com/photos/1.0/camera/}'
                self.assertEqual([attrs.get(vivo + key) for key in ('VMotionPhotoVersion', 'VMotionPhotoSource', 'VMediaKitVersion')],
                                 ['1', '1', '1.0.0.9'])
                self.assertEqual(attrs['{http://ns.google.com/photos/1.0/camera/}MotionPhotoPresentationTimestampUs'], '23456')
                primary, video = xml.findall('.//{http://ns.google.com/photos/1.0/container/}Item')
                item = '{http://ns.google.com/photos/1.0/container/item/}'
                self.assertNotIn(item + 'Length', primary.attrib)
                length = int(video.attrib[item + 'Length'])
                self.assertEqual(length, len(clip) + 92)
                self.assertEqual(data[-length:-92], clip)
                self.assertEqual(data[-92:-68], (92).to_bytes(4, 'big') + b'uuidvivoMediaExtInfo')
                self.assertIn(b'cameralbum!', data[-92:])
                self.assertIn(b'ASCII\0\0\0multi-frame: 1;', data[:-length])
                self.assertIn(b'module: photo;', data[:-length])
                self.assertNotIn(b'OpCamera', data)
                self.assertNotIn(b'MicroVideo', data)
                self.read(data, data[-length:])

    def test_vivo_exif_privacy(self):
        """原文件不改。合成时只带入方向，时间、GPS 目录和原有的备注都不应带过去。"""
        import struct
        from app import motion_photo

        def ifd(*entries):
            return struct.pack('<H', len(entries)) + b''.join(struct.pack('<HHII', *e) for e in entries) + bytes(4)

        # TIFF 头 8 字节，主目录 54 字节，EXIF 和 GPS 子目录各 18 字节。
        date, note = b'2010:10:10 10:10:10\0', b'ASCII\0\0\0private note'
        exif = (b'Exif\0\0II*\0\x08\0\0\0'
                + ifd((0x0112, 3, 1, 6), (0x0132, 2, len(date), 98), (0x8769, 4, 1, 62), (0x8825, 4, 1, 80))
                + ifd((0x9286, 7, len(note), 98 + len(date))) + ifd((1, 2, 2, ord('N'))) + date + note)
        jpg, mp4 = self.root / 'cover.jpg', self.root / 'clip.mp4'
        original = self.jpeg[:2] + motion_photo._segment(0xe1, exif) + self.jpeg[2:]
        jpg.write_bytes(original)
        mp4.write_bytes(self.clip())
        motion_photo.join(jpg, mp4, self.source, style='vivo')
        self.assertEqual(jpg.read_bytes(), original)
        self.assertEqual(mp4.read_bytes(), self.clip())
        segs, _ = motion_photo._segments(self.source.read_bytes())
        result, = (b for m, b in segs if m == 0xe1 and b.startswith(b'Exif'))
        self.assertEqual(motion_photo._orientation(result), 6)
        self.assertNotIn(date, result)
        self.assertNotIn(note, result)
        self.assertNotIn(b'\x25\x88', result)
        self.assertTrue(result.endswith(b'ASCII\0\0\0multi-frame: 1;\nispap:1;\nmodule: photo;'))

    def test_vivo_existing_box_and_open_ended_mdat(self):
        from app import motion_photo

        jpg, mp4 = self.root / 'cover.jpg', self.root / 'clip.mp4'
        jpg.write_bytes(self.jpeg)
        # 已有厂商尾盒的片段不能再次追加。长度为 0 的末盒一直延伸到文件结尾，不能直接在后面再接盒子。
        tagged = self.clip() + self.box(b'uuid', b'vivoMediaExtInfo' + b'custom')
        mp4.write_bytes(tagged)
        motion_photo.join(jpg, mp4, self.source, style='vivo')
        data = self.source.read_bytes()
        self.assertEqual(data.count(b'vivoMediaExtInfo'), 1)
        self.assertIn(b'VCamera:VMotionPhotoVersion', data)
        self.assertTrue(data.endswith(tagged))
        extended = self.clip() + bytes(4) + b'mdatframes'
        mp4.write_bytes(extended)
        motion_photo.join(jpg, mp4, self.source, style='vivo')
        data = self.source.read_bytes()
        self.assertTrue(data.endswith(extended))
        self.assertIn(b'GCamera:MotionPhoto="1"', data)
        self.assertNotIn(b'VCamera', data)
        self.assertNotIn(b'vivoMediaExtInfo', data)

    def test_jpeg_and_phone_trailers(self):
        clip = self.clip()
        for filler in (0, 65536 - len(self.jpeg) - 6, 1024 * 1024 - len(self.jpeg) - 5):
            self.read(self.jpeg[:-2] + bytes(filler) + self.jpeg[-2:] + clip, clip)
        self.read(self.jpeg + b'MotionPhoto_Data' + clip + b'SEFH' + bytes(24) + b'SEFT', clip)
        self.read(self.jpeg + clip + b'v3_f0'.ljust(20) + b'0:0'.ljust(20)
                  + f'LIVE_{len(clip) + 20}'.encode().ljust(20), clip)

    def test_ks_live_download_rejects_audio_only_mp4_and_kvif(self):
        ydl = mock.Mock()
        replies = [io.BytesIO(body) for body in (self.clip(kind=b'soun'), self.clip(b'kvif'), self.clip())]
        for reply in replies:
            reply.headers = {'Content-Type': 'video/mp4'}
        ydl.urlopen.side_effect = replies
        out = self.root / 'page.mp4'
        urls = [f'https://v.example/{n}.mp4' for n in range(3)]
        core.fetch_file(ydl, urls, {'Referer': 'https://m.gifshow.com/'}, str(out))
        self.assertEqual(ydl.urlopen.call_count, 3)
        self.assertEqual(out.read_bytes(), self.clip())

    def test_live_heic(self):
        image = self.box(b'ftyp', b'heic' + bytes(4) + b'mif1') + self.box(b'mdat', b'cover')
        clip = self.clip()
        self.read(image + self.box(b'mpvd', clip), clip)
        self.rejected(image)
        self.rejected(image + self.box(b'mpvd', self.clip(kind=b'soun')))

    def test_archive_only_one_video(self):
        import zipfile

        def pack(*items):
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr('photo.HEIC', b'cover')
                for name in items:
                    z.writestr(name, self.clip(b'qt  '))
            return stream.getvalue()
        self.read(pack('photo.MOV'), self.clip(b'qt  '), 'mov')
        self.rejected(pack('file.MOV', 'extra.mp4'))
        self.rejected(pack())
        damaged = bytearray(pack('file.MOV'))
        pos = damaged.index(b'file.MOV') + len(b'file.MOV')
        damaged[pos] |= 6  # 无效的 deflate 头
        self.rejected(damaged)
        oversized = bytearray(pack('file.MOV'))
        oversized[-10:-6] = (2 << 20).to_bytes(4, 'little')
        with mock.patch.object(zipfile, 'ZipFile', side_effect=AssertionError('不应加载超大的目录')):
            self.rejected(oversized)
        self.rejected(pack('foo.mov')[:-4])
        self.assertEqual(list(self.root.iterdir()), [self.source])

    def test_bogus_video(self):
        for data in (self.jpeg, self.clip(), self.jpeg + self.clip(kind=b'soun'), self.jpeg + self.clip()[:-1],
                     b'not jpg' + self.clip(), b'GIF89a', self.jpeg + b'\0\0\0\x18ftypisom' + bytes(700)):
            with self.subTest(size=len(data)):
                self.rejected(data)

    @needs_program('ffmpeg')
    def test_mov_to_motion_photo(self):
        from app import gallery_compress, motion_video
        jpg, mov, dest = (self.root / name for name in ('in.jpg', 'in.mov', 'photo.MP.jpg'))
        ff = PROGRAMS['ffmpeg']
        subprocess.run([ff, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=80x60:rate=8:duration=1',
                        '-frames:v', '1', jpg, '-c:v', 'libx264', mov], check=True, timeout=12)
        original = mov.read_bytes()
        self.assertEqual(core.sniff_ext(original), 'mov')
        gallery_compress.join_photo(str(jpg), str(mov), str(dest), str(self.root), lambda: False)
        self.assertEqual(mov.read_bytes(), original)
        out = io.BytesIO()
        self.assertEqual(motion_video.extract(dest, out), 'mp4')
        self.assertEqual(core.sniff_ext(out.getvalue()), 'mp4')
        subprocess.run([ff, '-v', 'error', '-xerror', '-i', 'pipe:0', '-f', 'null', '-'],
                       input=out.getvalue(), check=True, timeout=12)
        self.assertEqual(set(self.root.iterdir()), {jpg, mov, dest})

    @needs_program('ffmpeg')
    def test_phone_roundtrip(self):
        from app import motion_photo
        jpg, video = self.root / 'in.jpg', self.root / 'in.mp4'
        ff = PROGRAMS['ffmpeg']
        for path, flags in ((jpg, ['-vframes', '1']), (video, ['-an', '-c:v', 'libx264'])):
            subprocess.run([ff, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=80x60:rate=8:duration=1',
                            *flags, path], check=True, timeout=12)
        for brand in ('google', 'xiaomi', 'huawei', 'oplus', 'vivo'):
            with self.subTest(brand=brand):
                src = self.root / (brand + '.jpg')
                motion_photo.join(str(jpg), str(video), str(src), style=brand)
                data = src.read_bytes()
                expected = data[data.index(b'ftyp')-4:] if brand in ('oplus', 'vivo') else video.read_bytes()
                self.read(data, expected)
                subprocess.run([ff, '-v', 'error', '-xerror', '-i', 'pipe:0', '-f', 'null', '-'],
                               input=expected, check=True, timeout=12)


@needs('PySide6')
class MotionPhotoTest(unittest.TestCase):
    """照片 + 视频合成动态照片：照片还能正常打开，视频一个字节不差地接在后面，各家相册的标记都在"""
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.jpg, self.mp4 = os.path.join(self.dir, 'a.jpg'), os.path.join(self.dir, 'a.mp4')
        from PySide6.QtGui import QImage
        img = QImage(64, 48, QImage.Format_RGB32)
        img.fill(0xff3366cc)
        self.assertTrue(img.save(self.jpg, 'JPG'))
        self.video = b'\0\0\0\x18ftypmp42\0\0\0\0mp42isom' + os.urandom(3000)
        with open(self.mp4, 'wb') as f:
            f.write(self.video)

    @staticmethod
    def read(path):
        with open(path, 'rb') as f:
            return f.read()

    def test_join(self):
        from PySide6.QtGui import QImage

        from app import motion_photo
        dest = os.path.join(self.dir, 'a' + motion_photo.SUFFIX)
        motion_photo.join(self.jpg, self.mp4, dest)
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        photo = data[:-len(self.video)]
        self.assertTrue(photo.endswith(b'\xff\xd9'))
        img = QImage(dest)
        self.assertEqual((img.width(), img.height()), (64, 48))
        self.assertEqual(img.pixel(20, 20), QImage(self.jpg).pixel(20, 20))
        self.assertIn(f'Item:Semantic="MotionPhoto" Item:Length="{len(self.video)}"'.encode(), photo)
        for mark in (b'MicroVideo', b'OpCamera', b'Oplus', b'MPF\0'):       # 别家的标记不能混着写：一加的相册看到小米的就不认了
            self.assertNotIn(mark, photo)
        # 再合一次（原图已经带着这些标记）：不会越叠越多，旋转方向照旧
        turned = os.path.join(self.dir, 'turned.jpg')
        with open(turned, 'wb') as f:
            f.write(b'\xff\xd8' + motion_photo._segment(0xe1, motion_photo._exif(6, 'oplus')) + motion_photo._segment(0xe2, motion_photo._mpf(1))
                    + motion_photo._segment(0xe2, b'ICC_PROFILE\0abc') + self.read(self.jpg)[2:])
        for style in ('google', 'oplus', 'xiaomi', 'huawei', 'vivo'):
            with self.subTest(style=style):
                motion_photo.join(turned, self.mp4, dest, style=style)
                segs, _ = motion_photo._segments(self.read(dest))
                self.assertEqual(motion_photo._orientation(next(b for _, b in segs if b.startswith(b'Exif'))), 6)
                self.assertEqual(sum(b.startswith(b'Exif') for _, b in segs), 1)
                self.assertEqual(sum(b.startswith(b'MPF') for _, b in segs), style == 'oplus')
                self.assertTrue(any(b.startswith(b'ICC_PROFILE') for _, b in segs))

    def test_photo_is_webp(self):
        """网站给的照片是 WebP（或者 JPEG 的地址没连上、用了备用的 WebP）：先转成 JPEG 再合成；转不了才分开存两个文件"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        jobs = [(1, [], {}, 'jpg', False), (1, [], {}, 'mp4', True), (2, [], {}, 'jpg', False)]
        names = ('x_01.webp', 'x_01.mp4', 'x_02.webp')

        def files():
            out = [os.path.join(self.dir, n) for n in names]
            for p, body in zip(out, (b'RIFF\0\0\0\0WEBPVP8 ', self.video, b'RIFF\0\0\0\0WEBPVP8 ')):
                with open(p, 'wb') as f:
                    f.write(body)
            return out

        def convert(path):
            shutil.copy(self.jpg, path + '.jpg')
            return path + '.jpg'
        with mock.patch.object(b, '_as_jpeg', convert):
            got = b._join_motion(jobs, files())
        self.assertEqual([os.path.basename(p) for p in got], ['x_01.MP.jpg', 'x_02.webp'])       # 第 2 张没有实况视频，原样留着
        self.assertTrue(self.read(got[0]).endswith(self.video))
        self.assertEqual(sorted(os.listdir(self.dir)), ['a.jpg', 'a.mp4', 'x_01.MP.jpg', 'x_02.webp'])   # 中间文件没有留下来
        os.remove(got[0])
        with contextlib.redirect_stdout(io.StringIO()):
            got = b._join_motion(jobs, files())             # 电脑上没有系统的解码：和转不了时一样
        self.assertEqual([os.path.basename(p) for p in got], list(names))
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(['a.jpg', 'a.mp4', *names]))

    def mp4_with_moov(self, moov_first=True, turn=False):
        """有目录的 MP4（只有用得到的几个盒子）：返回 (内容, 画面数据)"""
        import struct

        def box(name, *parts):
            body = b''.join(parts)
            return struct.pack('>I4s', len(body) + 8, name) + body
        frames = os.urandom(500)

        def moov(at):
            matrix = (0, 65536, 0, -65536, 0, 0, 0, 0, 1 << 30) if turn else (65536, 0, 0, 0, 65536, 0, 0, 0, 1 << 30)
            tkhd = box(b'tkhd', bytes(40), struct.pack('>9i', *matrix), struct.pack('>II', 1080 << 16, 1920 << 16))
            stco = box(b'stco', bytes(4), struct.pack('>III', 2, at, at + 200))
            return box(b'moov', box(b'trak', tkhd, box(b'mdia', box(b'minf', box(b'stbl', stco)))))
        ftyp = box(b'ftyp', b'mp42\0\0\0\0mp42isom')
        n = len(moov(0)) if moov_first else 0
        data = ftyp + (moov(len(ftyp) + n + 8) if moov_first else b'') + box(b'mdat', frames)
        return data if moov_first else data + moov(len(ftyp) + 8), frames

    def test_oneplus(self):
        """一加 / OPPO：真机（ColorOS 17）确认能动的写法。视频的目录里加了 lpex，画面的位置要跟着改"""
        import struct

        from app import motion_photo
        dest = os.path.join(self.dir, 'op' + motion_photo.SUFFIX)
        for first in (True, False):
            for turn in (False, True):
                with self.subTest(moov_first=first, turn=turn):
                    video, frames = self.mp4_with_moov(first, turn)
                    with open(self.mp4, 'wb') as f:
                        f.write(video)
                    motion_photo.join(self.jpg, self.mp4, dest, style='oplus')
                    data = self.read(dest)
                    at = data.index(b'ftypmp42') - 4
                    photo, got = data[:at], data[at:]
                    self.assertTrue(photo.endswith(b'\xff\xd9'))
                    for mark in (f'Item:Semantic="MotionPhoto" Item:Length="{len(got)}"', f'OpCamera:VideoLength="{len(got)}"',
                                 'OpCamera:MotionPhotoOwner="oplus"', 'OpCamera:OLivePhotoVersion="2"',
                                 'OpCamera:MotionPhotoFeatureFlag="1"', 'Oplus_8388608'):
                        self.assertIn(mark.encode(), photo)
                    self.assertNotIn(b'MicroVideo', photo)
                    mpf = next(b for _, b in motion_photo._segments(photo)[0] if b.startswith(b'MPF'))
                    self.assertEqual(struct.unpack('>I', mpf[-12:-8])[0], len(photo))
                    names = [b[0] for b in motion_photo._boxes(got, 0, len(got))]
                    self.assertEqual(names, [b'ftyp', b'moov', b'mdat'] if first else [b'ftyp', b'mdat', b'moov'])
                    moov = next(b for b in motion_photo._boxes(got, 0, len(got)) if b[0] == b'moov')
                    self.assertEqual([b[0] for b in motion_photo._boxes(got, moov[2], moov[3])], [b'trak', b'lpex'])
                    self.assertIn(b'"videoOrientation":%d,"videoSize":[1080,1920]' % (90 if turn else 0), got)
                    p = got.index(b'stco') + 12
                    a, b = struct.unpack('>II', got[p:p + 8])
                    self.assertEqual((got[a:a + 200], got[b:b + 300]), (frames[:200], frames[200:]))
        # 结构看不懂的视频：只按谷歌规范写（一加的相册也认），视频原样
        with open(self.mp4, 'wb') as f:
            f.write(self.video)
        motion_photo.join(self.jpg, self.mp4, dest, style='oplus')
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        self.assertNotIn(b'OpCamera', data)
        self.assertIn(b'Oplus_8388608', data)

    def test_other_brands(self):
        from app import motion_photo
        dest = os.path.join(self.dir, 'x' + motion_photo.SUFFIX)
        self.assertEqual([motion_photo.style_for(b) for b in ('OnePlus', 'OPPO', 'realme', 'Xiaomi', 'HONOR', 'HUAWEI', 'vivo', 'iQOO', 'Google', '', None)],
                         ['oplus'] * 3 + ['xiaomi', 'huawei', 'huawei', 'vivo', 'vivo'] + ['google'] * 3)
        motion_photo.join(self.jpg, self.mp4, dest, style='xiaomi')
        data = self.read(dest)
        self.assertTrue(data.endswith(self.video))
        self.assertIn(f'GCamera:MicroVideoOffset="{len(self.video)}"'.encode(), data)
        motion_photo.join(self.jpg, self.mp4, dest, style='huawei')
        data = self.read(dest)
        n = len(self.video)
        self.assertEqual(data[-60:], b'v3_f0'.ljust(20) + b'0:0'.ljust(20) + f'LIVE_{n + 20}'.encode().ljust(20))
        self.assertEqual(data[-60 - n:-60], self.video)
        self.assertIn(f'Item:Semantic="MotionPhoto" Item:Length="{n + 60}"'.encode(), data)

    def test_large_video_is_streamed_without_rewriting_frames(self):
        import struct
        from app import motion_photo
        video, _ = self.mp4_with_moov()
        video += struct.pack('>I4s', (2 << 20) + 8, b'free') + bytes(2 << 20)
        with open(self.mp4, 'wb') as f:
            f.write(video)
        dest = os.path.join(self.dir, 'op' + motion_photo.SUFFIX)
        reads = []

        def check(path, mode, **kwargs):
            stream = open(path, mode, **kwargs)
            if path == self.mp4:
                read = stream.read

                def limited(n=-1):
                    self.assertTrue(0 < n <= 1 << 20)
                    reads.append(n)
                    return read(n)
                stream.read = limited
            return stream

        # 在小文件上降低门槛，覆盖 OPPO 大文件走普通动态照片标记的情况。
        with mock.patch.object(motion_photo, '_LPEX_LIMIT', 1 << 20, create=True), \
                mock.patch.object(motion_photo, 'open', check, create=True):
            motion_photo.join(self.jpg, self.mp4, dest, style='oplus')
        data = self.read(dest)
        self.assertGreaterEqual(len(reads), 3)
        self.assertTrue(data.endswith(video))
        self.assertIn(b'Oplus_8388608', data)
        self.assertNotIn(b'OpCamera', data)
        self.assertIn(f'Item:Semantic="MotionPhoto" Item:Length="{len(video)}"'.encode(), data)

    def test_motion_cancel_and_write_error_leave_both_inputs_and_previous_output(self):
        from app import motion_photo
        dest = os.path.join(self.dir, 'existing.jpg')
        with open(dest, 'wb') as f:
            f.write(b'previous')
        jpg = self.read(self.jpg)
        with self.assertRaises(InterruptedError):
            motion_photo.join(self.jpg, self.mp4, dest, stopped=lambda: True)
        with mock.patch.object(motion_photo.os, 'replace', side_effect=OSError('存储空间不足')):
            with self.assertRaises(OSError):
                motion_photo.join(self.jpg, self.mp4, dest)
        self.assertEqual(self.read(dest), b'previous')
        self.assertEqual(self.read(self.jpg), jpg)
        self.assertEqual(self.read(self.mp4), self.video)
        self.assertEqual(sorted(os.listdir(self.dir)), ['a.jpg', 'a.mp4', 'existing.jpg'])

    def test_refuse(self):
        from app import motion_photo
        with self.assertRaises(ValueError):
            motion_photo.join(self.mp4, self.mp4, os.path.join(self.dir, 'x.jpg'))
        with self.assertRaises(ValueError):
            motion_photo.join(self.jpg, self.jpg, os.path.join(self.dir, 'x.jpg'))


class GalleryPickTest(unittest.TestCase):
    """图文帖只下勾选的几张（1-5）：序号不变、单独一张也放进文件夹"""

    def _info(self, n, live=()):
        imgs = [{'url': f'https://img.example.com/{i}.jpg', 'ext': 'jpg', 'thumb': f'https://img.example.com/{i}_s.webp',
                 **({'live': {'url': f'https://v.example.com/{i}.mp4', 'ext': 'mp4'}} if i in live else {})}
                for i in range(1, n + 1)]
        return {'id': 'g1', 'title': '图文标题', 'vd_gallery': imgs, 'extractor_key': 'Test', 'webpage_url': 'https://e/g1'}

    def test_files_follow_pick(self):
        info = self._info(12, live=(3,))
        self.assertEqual([j[0] for j in core.gallery_files(info, True, (2, 3, 11))], [2, 3, 3, 11])
        self.assertEqual([j[0] for j in core.gallery_files(info, False, (2, 3, 11))], [2, 3, 11])
        self.assertEqual(len(core.gallery_files(info, True)), 13)
        items = core.gallery_items(info)
        self.assertEqual(items[2]['i'], 3)
        self.assertTrue(items[2]['live'])
        self.assertEqual(items[0]['thumb'], 'https://img.example.com/1_s.webp')

    def test_label_follows_pick(self):
        """选了 2 张，清晰度框就不能还写「全部 12 张图片」"""
        info = self._info(12, live=(3, 4))
        live, only = (o.label for o in core.gallery_options(info)[:2])
        self.assertEqual(live, '全部 12 张图片 + 2 段实况视频 · 原图 · JPG')
        self.assertEqual(core.picked_label(live, info, None), live)
        self.assertEqual(core.picked_label(live, info, (2, 3)), '所选 2 张图片 + 1 段实况视频 · 原图 · JPG')
        self.assertEqual(core.picked_label(live, info, (1, 2)), '所选 2 张图片（都没有实况视频） · 原图 · JPG')
        self.assertEqual(core.picked_label(only, info, (2, 3)), '所选 2 张图片（不要实况视频） · 原图 · JPG')

    @needs('yt_dlp')
    def test_paths_keep_numbers_and_folder(self):
        info = self._info(12)
        with core.new_ydl({'quiet': True}) as ydl:
            tmpl = os.path.join(_TMP, '%(title)s [%(id)s].%(ext)s')
            jobs = core.gallery_files(info, True, (7,))
            paths, target = core.gallery_paths(ydl, info, info['title'], tmpl, jobs)
            self.assertEqual(os.path.basename(paths[0]), '图文标题_07.jpg')       # 只选一张也放进文件夹、保留序号
            self.assertTrue(os.path.isdir(target) or target.endswith('[g1]'))
            one = self._info(1)
            paths, target = core.gallery_paths(ydl, one, one['title'], tmpl, core.gallery_files(one, True))
            self.assertEqual(paths, [target])                                   # 帖子本来只有一张：一个文件
            self.assertTrue(paths[0].endswith('.jpg'))
