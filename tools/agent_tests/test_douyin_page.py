"""合成作品、伪造跳转、跨站请求和两个窗口组件的离线自测。不读取日常资料。"""
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from link_agent import douyin_page as page, page_process as process
from link_agent.entry import parse_timeout
from link_agent.inspect import Inspector
from link_agent.local_login import parse_rows
from link_agent.proxy import Route
from link_agent.runtime import Problem, Runtime
from link_agent.site_reader import Reader

from .fixture import isolated_env
from .test_local_login import TOKEN, YOUTUBE
from .test_site_session import Transport

WORK = '1234567890123456789'
SHORT = 'https://v.douyin.com/TestSample/'
LANDING = f'https://www.iesdouyin.com/share/video/{WORK}/'
WEB = f'https://www.douyin.com/video/{WORK}'
DETAIL = f'https://www.douyin.com/aweme/v1/web/aweme/detail/?aweme_id={WORK}'
MEDIA = 'https://media.example.org/sample.mp4'
DETAIL_ITEM = dict(aweme_id=WORK, video={'play_addr': {'url_list': [MEDIA]}})


def event(url=WEB, resource='Document', rid='1', **extra):
    return dict(requestId=rid, request=dict(url=url, method='GET'), resourceType=resource, **extra)


class Channel:
    def __init__(self, events, bodies=()):
        self.events = list(events)
        self.bodies = list(bodies)
        self.sent = []

    def requests(self, url):
        while self.events:
            yield self.events.pop(0)

    def call(self, method, **params):
        assert method == 'Fetch.getResponseBody'
        return dict(body=base64.b64encode(self.bodies.pop(0).encode()).decode(), base64Encoded=True)

    def send(self, method, **params):
        self.sent.append((method, params))


class DesktopPage(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='网页 隔离 ')))
        self.runtime = Runtime(self.base/'state', self.base/'files', ())
        self.inspector = Inspector(self.runtime)
        self.wire = Transport()
        self.inspector.net.connection = self.wire.connection

    def test_only_official_short_hop_gets_login_and_query_not_kept(self):
        self.wire.queue(302, [f'Location: {LANDING}?tracked=sample-secret'])
        raw = YOUTUBE.replace(b'youtube', b'douyin').replace(b'SAPISID', b'sessionid')
        with Reader(self.inspector, '抖音') as reader:
            reader.session.authorize(self.inspector.net, parse_rows(raw, '抖音'))
            target = page.resolve(reader, SHORT + '?share=example')
            self.assertEqual(target, (WORK, LANDING))
            self.assertEqual(len(self.wire.sent), 1)
            self.assertIn(TOKEN, self.wire.sent[0]['Cookie'])
            self.assertEqual(page.resolve(reader, WEB + '?share=example'), (WORK, WEB))
            self.assertEqual(page.resolve(reader, f'https://www.douyin.com/?modal_id={WORK}'), (WORK, WEB))
            self.assertIsNone(page.resolve(reader, 'https://www.douyin.com.example.org/video/123'))
            self.assertIsNone(page.resolve(reader, SHORT+'another'))
            self.assertIsNone(page.resolve(reader, WEB.replace('https:', 'http:')))
            self.assertEqual(len(self.wire.sent), 1)
        self.assertEqual(parse_timeout(SHORT), 75)

    def test_unknown_or_private_redirect_is_never_followed(self):
        for url in (WEB.replace('.com', '.com.example.org'), 'http://127.0.0.1/video/123',
                    'https://localhost/video/123', 'https://www.douyin.com/auth', LANDING.replace('https:', 'http:')):
            self.wire.queue(302, ['Location: ' + url])
            with Reader(self.inspector, '抖音') as reader, self.assertRaises(Problem):
                page.resolve(reader, SHORT)
        self.assertEqual(len(self.wire.sent), 5)

    def test_exact_work_get_only_and_no_third_party_scripts(self):
        script = 'https://lf-douyin-pc-web.douyinstatic.com/loader.js'
        kind = lambda url, resource, **kw: page.request_kind(dict(url=url, method='GET', **kw), resource, WORK)
        self.assertEqual(kind(WEB, 'Document'), 'page')
        self.assertEqual(kind(DETAIL, 'XHR'), 'detail')
        self.assertEqual(kind(DETAIL, 'Fetch'), 'detail')
        self.assertEqual(kind(script, 'Script'), 'script')
        for url, resource in [(WEB+'1', 'Document'), (WEB, 'Script'), (WEB, 'Image'), (SHORT, 'Document'),
                              (WEB.replace('.com', '.com:81'), 'Document'), (WEB.replace('https:', 'http:'), 'Document'),
                              (WEB.replace('www.', 'other@www.'), 'Document'), (WEB.replace('www.', 'www.\\'), 'Document'),
                              (DETAIL+'&aweme_id='+WORK, 'XHR'), (DETAIL+'2', 'Fetch'), (DETAIL, 'Document'),
                              (DETAIL.replace('detail', 'account'), 'XHR'), (script+'.js', 'XHR'),
                              (script.replace('.com', '.com.invalid'), 'Script'), ('http://127.0.0.1', 'Document')]:
            self.assertIsNone(kind(url, resource), url)
        self.assertIsNone(kind(WEB, 'Document', hasPostData=True))
        self.assertIsNone(page.request_kind(dict(url=DETAIL, method='POST'), 'XHR', WORK))
        self.assertIsNone(kind(WEB, 'Document', postData='sensitive'))

    def test_gallery_chunks_ignore_other_items_and_keep_order(self):
        item = dict(awemeId=WORK, images=[
            {'urlList': ['https://media.example.org/a.webp', 'https://media.example.org/a.jpg']},
            {'urlList': ['//media.example.org/b.jpg']},
            {'urlList': ['https://media.example.org/a.jpg']}])
        text = json.dumps([dict(item, awemeId='other'), dict(awemeId=WORK, aweme=None), item])
        html = ''.join('self.__pace_f.push(' + json.dumps([1, piece]) + ');'
                       for piece in [text[:130], text[130:-4], text[-4:]])
        self.assertIsNone(page.from_page(html, 'wrong'))
        info = page.from_page(html, WORK)
        self.assertEqual([d['url'] for d in info['vd_gallery']],
                         [f'https://media.example.org/{n}.jpg' for n in 'aba'])
        self.assertEqual(info['formats'], [])
        broken = dict(item, images=[item['images'][0], {}, item['images'][1]])
        with self.assertRaises(Problem):
            page.media(broken, WORK)
        with self.assertRaises(Problem):
            page.media(dict(item, awemeType=68, images=[], video=DETAIL_ITEM['video']), WORK)

    def test_multiple_encodings_and_no_playback_url_reconstruction(self):
        urls = [MEDIA, MEDIA+'?backup=2', 'file:///unsafe']
        obj = dict(aweme_id=WORK, desc='自制 #风景\n第二行', author=dict(nickname='sample-secret'), video=dict(
            play_addr=dict(url_list=urls), origin_cover=dict(url_list=['https://media.example.org/1.jpg']),
            bit_rate=[{'play_addr': dict(url_list=urls)}, {'play_addr': dict(url_list=[MEDIA+'?second=1'])},
                      {'play_addr': dict(url_list=[MEDIA+'?secret=1']), 'is_encrypted': True}]))
        out = page.media(obj, WORK)
        self.assertEqual(len(out['formats']), 2)
        self.assertEqual(out['formats'][0]['url_candidates'], [urls[1]])
        self.assertFalse(any(s in str(out) for s in ('secret', 'file:', 'snssdk.com')))
        self.assertEqual((out['thumbnail'], out['title']), ('https://media.example.org/1.jpg', '自制 #风景 第二行'))
        self.assertEqual(page.media(dict(obj, desc=None), WORK)['title'], f'抖音_{WORK}')
        # 真网页有二十来档，一半是没有声音的：最多看 16 档，先把它们去掉，不然后面的轮不到
        rates = [{'format': k, 'play_addr': dict(url_list=[f'{MEDIA}?n={i}-{k}'])} for i in range(14) for k in ('mp4', 'dash')]
        got = [f['url'] for f in page.media(dict(aweme_id=WORK, video=dict(bit_rate=rates)), WORK)['formats']]
        self.assertEqual(got, [f'{MEDIA}?n={i}-mp4' for i in range(14)])
        # H.266 也去掉。网页自己给的播放入口排在直接的地址前面，后者过几个小时就不能用了
        entry = f'https://www.douyin.com/aweme/v1/play/?video_id={WORK}'
        rates = [{'is_bytevc1': 2, 'play_addr': dict(url_list=[MEDIA+'?h266'])}, {'is_bytevc1': 1, 'play_addr': dict(url_list=[MEDIA, entry])}, 'x']
        got = page.media(dict(aweme_id=WORK, video=dict(bit_rate=rates)), WORK)['formats']
        self.assertEqual([(f['url'], f['url_candidates']) for f in got], [(entry, [MEDIA])])

    def test_page_never_substitutes_recommendations_or_protected_media(self):
        for obj, code in [(dict(DETAIL_ITEM, aweme_id='123'), 'mismatch'),
                          (dict(DETAIL_ITEM, status=dict(is_private=True)), 'access'),
                          (dict(DETAIL_ITEM, video=dict(is_drm=True)), 'protected'),
                          (dict(DETAIL_ITEM, video=dict(uri='sample-secret')), 'site')]:
            with self.assertRaises(Problem) as raised:
                page.from_detail(json.dumps(dict(status_code=0, aweme_detail=obj)), WORK)
            self.assertEqual(raised.exception.code, code)
            self.assertNotIn('sample-secret', str(raised.exception))
        with self.assertRaisesRegex(Problem, '本人验证'):
            page.from_detail(json.dumps(dict(status_code=1, status_msg='请先登录 sample-secret')), WORK)

    def test_browser_allows_one_matching_detail_and_denies_other_traffic(self):
        events = [event(), event(responseStatusCode=200), event('https://example.org/xyz', 'Script', '2'),
                  event(DETAIL+'9', 'XHR', '3'), event(DETAIL, 'Fetch', '4'), event(DETAIL, 'Fetch', '5'),
                  event(DETAIL, 'Fetch', '4', responseStatusCode=200)]
        channel = Channel(events, ['<html>作品</html>', json.dumps(dict(status_code=0, aweme_detail=DETAIL_ITEM))])
        result = page.navigate(channel, WORK, WEB)
        self.assertEqual(result['id'], WORK)
        self.assertEqual([p['requestId'] for m, p in channel.sent if m == 'Fetch.failRequest'], ['2', '3', '5'])
        self.assertEqual([p['requestId'] for m, p in channel.sent if m == 'Fetch.continueRequest'], ['1', '4'])
        for code in (401, 403, 429):
            wire = Channel([event(), event(responseStatusCode=code), event()])
            with self.assertRaises(Problem) as raised:
                page.navigate(wire, WORK, WEB)
            self.assertIn(str(code), str(raised.exception))
            self.assertEqual(len(wire.events), 1)
        wire = Channel([event(), event(responseStatusCode=200), event()], ['<title>安全验证</title>sample-secret'])
        with self.assertRaises(Problem) as caught:
            page.navigate(wire, WORK, WEB)
        self.assertEqual(caught.exception.code, 'browser_check')
        self.assertNotIn('sample-secret', str(caught.exception))
        self.assertEqual(len(wire.events), 1)

    def test_browser_shell_stops_before_replays_but_not_other_sites(self):
        self.wire.queue(302, ['Location: ' + LANDING])
        self.wire.queue(200, ['Content-Type: text/html'],
                        b'<html><script>/* sample-secret challenge location.reload */</script></html>')
        with mock.patch.object(process, 'installed', return_value=None), self.assertRaises(Problem) as raised:
            self.inspector.inspect(SHORT + '\nhttps://v.douyin.com/OtherSample/')
        self.assertEqual(raised.exception.code, 'batch')
        self.assertIn('浏览器加载检查', str(raised.exception))
        self.assertIn('未再请求', str(raised.exception))
        self.assertNotIn('sample-secret', str(raised.exception))
        self.assertEqual(len(self.wire.sent), 2)
        with mock.patch.object(self.inspector, 'link', side_effect=[Problem('browser_check', page.DENIED),
                                                                  [dict(title='other')]]) as link:
            out = self.inspector.inspect(SHORT + '\nhttps://v.douyin.com/OtherSample/\nhttps://example.org/a')
        self.assertEqual(link.call_count, 2)
        self.assertEqual([e['code'] for e in out['link_errors']], ['browser_check', 'skipped'])
        self.assertEqual(out['items'][0]['link_index'], 3)

    def test_public_dns_is_pinned_and_default_is_deny(self):
        with mock.patch('socket.getaddrinfo', return_value=[(0, 0, 0, '', ('93.184.216.34', 443))]):
            flags = process.destinations({'www.douyin.com'}, Route(None))
            self.assertIn('MAP www.douyin.com 93.184.216.34', flags[0])
            self.assertIn('MAP * ~NOTFOUND', flags[0])
            self.assertTrue(flags[-1].endswith('<-loopback>;https://www.douyin.com:443'))
        for host in ['127.0.0.1', '192.168.1.100', '169.254.169.254', '::1', '::ffff:10.0.0.1']:
            with mock.patch('socket.getaddrinfo', return_value=[(0, 0, 0, '', ('93.184.216.34', 443)),
                                                               (0, 0, 0, '', (host, 443))]), self.assertRaises(Problem):
                process.destinations({'www.douyin.com'}, Route(None))

    def test_private_pipe_offline_and_cleanup(self):
        exe = process.installed()
        if not exe:
            self.skipTest('未安装可用的 Chrome 或 Edge')
        env = isolated_env(self.base)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch('socket.getaddrinfo', return_value=[
                (0, 0, 0, '', ('93.184.216.34', 443))]):
            self.runtime.prepare()
            with process.open_page(self.runtime, exe, {'test.invalid'}) as channel:
                request = next(channel.requests('https://sample.invalid/test'))
                self.assertEqual(request['resourceType'], 'Document')
                channel.send('Fetch.failRequest', requestId=request['requestId'], errorReason='BlockedByClient')
                self.assertFalse(list(self.runtime.home.rglob('DevToolsActivePort')))
                self.assertNotIn('sample.invalid', str(channel.process.args))
            self.assertIsNotNone(channel.process.poll())
            self.assertFalse(channel.pump.is_alive())
            self.assertFalse(list(self.runtime.home.rglob('public-page-*')))
