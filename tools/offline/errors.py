"""出错提示、重试和验证。"""
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock
from testkit import needs, BRIDGE
from app import comments, core, help_guide
from .support import _Server, core_settings
from . import _TMP


class FriendlyErrorTest(unittest.TestCase):
    """解析报错 → 卡片上的中文提示"""

    def test_localized_windows_network_error_is_network_hint(self):
        # 中文 Windows 断网 / 代理不通时，系统报错里本身就有中文：不能当成提取器的中文提示原样显示
        raw = ("ERROR: [BiliBili] 1xx411c7mD: Unable to download webpage: ('Unable to connect to proxy', "
               "NewConnectionError(\"HTTPSConnection(host='127.0.0.1', port=9): Failed to establish a new connection: "
               "[WinError 10061] 由于目标计算机积极拒绝，无法连接。\")) (caused by ProxyError('x'))")
        self.assertTrue(core.friendly_error(Exception(raw))[0].startswith('网络连接失败'))
        raw = "ERROR: [youtube] abc: Unable to download API page: [Errno 11001] getaddrinfo 失败"
        self.assertTrue(core.friendly_error(Exception(raw))[0].startswith('网络连接失败'))

    def test_proxy_site_network_error_says_need_proxy(self):
        # 国内要代理的网站连不上：直接说要开代理（1-3）；国内网站照旧说「检查网络」；两种都以「网络连接失败」开头（解析时据此自动重试）
        raw = 'ERROR: [youtube] abc: Unable to download API page: <urlopen error [WinError 10060] timed out>'
        msg = core.friendly_error(Exception(raw), 'https://www.youtube.com/watch?v=abc')[0]
        self.assertEqual(msg, core.NEED_PROXY)
        self.assertTrue(msg.startswith('网络连接失败'))
        self.assertEqual(core.friendly_error(Exception(raw), 'https://m.youtube.com/shorts/x')[0], core.NEED_PROXY)
        raw = 'ERROR: [BiliBili] BV1: Unable to download webpage: <urlopen error timed out>'
        self.assertEqual(core.friendly_error(Exception(raw), 'https://www.bilibili.com/video/BV1xx')[0], core.NETWORK_FAIL)
        self.assertEqual(core.friendly_error(Exception(raw))[0], core.NETWORK_FAIL)        # 不给链接：和以前一样
        # 只是主机名里带了 x.com 字样的国内网站不能误判
        self.assertEqual(core.friendly_error(Exception(raw), 'https://box.com.cn/v')[0], core.NETWORK_FAIL)

    def test_x_sensitive_tweet_hint(self):
        for raw in ('ERROR: [twitter] 123: No video could be found in this tweet',
                    'ERROR: [twitter] 123: NSFW tweet requires authentication. Use --cookies-from-browser',
                    'ERROR: [twitter] 123: Video #1 is unavailable'):
            self.assertEqual(core.friendly_error(Exception(raw), 'https://x.com/a/status/123')[0], core.X_SENSITIVE)
        # X 连不上还是说要代理，不说敏感内容
        raw = 'ERROR: [twitter] 123: Unable to download JSON metadata: <urlopen error [Errno 11001] getaddrinfo failed>'
        self.assertEqual(core.friendly_error(Exception(raw), 'https://twitter.com/a/status/123')[0], core.NEED_PROXY)

    def test_ffmpeg_failure_hints(self):
        """合并、转换失败：说人话，说得出原因的说原因。原来卡片上只有一句英文「Preprocessing: Conversion failed!」"""
        for raw, want in (('Preprocessing: Conversion failed!', '合并 / 转换没有成功'), ('Postprocessing: Conversion failed!', '合并 / 转换没有成功'),
                          ('Postprocessing: Error opening output files: Permission denied', 'ffmpeg.exe 加进信任'),
                          ('Postprocessing: Conversion failed!（No space left on device）', '磁盘空间不足')):
            hint, kept = core.friendly_error(Exception('ERROR: ' + raw))
            self.assertIn(want, hint)
            self.assertEqual(kept, raw)
        # 新版的 ffmpeg 在「_internal-版本」里，更新以后位置会变，要说清是哪一个
        from app.core import errors
        with mock.patch.object(errors, 'ffmpeg_dir', lambda: os.path.join(errors.ROOT, '_internal-9.9', 'ffmpeg')):
            self.assertEqual(errors._ffmpeg(), os.path.join('_internal-9.9', 'ffmpeg', 'ffmpeg.exe'))
        # 别的程序（杀毒软件检查刚写完的文件）只占一会儿的：先等一下再试
        self.assertTrue(core.DownloadManager._LOCKED_RE.search('ERROR: Postprocessing: Conversion failed!（Permission denied）'))
        self.assertFalse(core.DownloadManager._LOCKED_RE.search('ERROR: unable to open for writing: [Errno 13] Permission denied'))

    def test_extractor_chinese_message_is_used(self):
        raw = 'ERROR: [DouyinShare] 7311: 抖音未返回作品数据（可能已删除或设为私密）; please report this issue'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '抖音未返回作品数据（可能已删除或设为私密）')
        raw = 'ERROR: [KuaishouShare] 没有找到视频地址'
        self.assertEqual(core.friendly_error(Exception(raw))[0], '没有找到视频地址')


def _login(state, who='', offline=False):
    """假的登录检查：不联网，直接说这个网站的登录是什么情况"""
    from app import login_check as lc
    return lambda key, settings, saved=False, log=None: lc.Login(key, lc.name_of(key), state, who, offline)


class ExplainTest(unittest.TestCase):
    """解析失败时：说清楚出了什么事、怎么办，给对的按钮；登录还有没有效要先问过再说"""
    IG = ('https://www.instagram.com/p/C0/', '[Instagram] C0: Check if this post is accessible in your browser without being logged-in. Use --cookies')

    @staticmethod
    def why(url, raw, state='none', who='', offline=False, phone=False):
        from app import explain
        msg, raw = core.friendly_error(Exception(raw), url)
        with mock.patch.object(explain, 'PHONE', phone):
            return explain.explain(url, core.parse_message(msg, raw), raw, None, check=_login(state, who, offline))

    def test_login_states(self):
        from app import explain as e
        for state, act, words in (('none', e.LOGIN, ('还没有在本软件里登录 Instagram', '浏览器、App 里登录过不算')), ('bad', e.AGAIN, ('它不认保存的登录了',)),
                                  ('saved', e.AGAIN, ('没法确认',)), ('ok', '', ('登录是有效的（@abc）', '不用重新登录'))):
            with self.subTest(state=state):
                w = self.why(*self.IG, state, '@abc' if state == 'ok' else '')
                self.assertEqual((w.act, w.site), (act, 'instagram.com'))
                for word in words:
                    self.assertIn(word, w.body)
        self.assertIn('没连上', self.why(*self.IG, 'saved', offline=True).body)

    def test_tweet_without_video(self):
        """X 只说「推文里没有视频」：可能是要登录的敏感内容，也可能本来就没有。登录着的别再叫人去登录"""
        from app import explain as e
        args = 'https://x.com/a/status/1', '[twitter] 1: No video could be found in this tweet'
        w = self.why(*args)
        self.assertEqual((w.head, w.act), ('这条推文里没有找到视频', e.LOGIN))
        self.assertIn('敏感内容', w.body)
        w = self.why(*args, 'ok', '@abc')
        self.assertEqual((w.head, w.act), ('这条推文里没有找到视频', ''))
        self.assertIn('显示可能含有敏感内容的媒体', w.body)
        self.assertEqual(self.why(*args, 'bad').head, 'X 的登录已经失效')

    def test_wrong_page(self):
        """复制的是首页、个人主页：说清楚要复制哪种链接，不去网页里瞎找，也不叫人重试"""
        from app import explain as e
        for url, kind in (('https://x.com/', 'home'), ('https://x.com/home', 'home'), ('https://twitter.com/elonmusk', 'user'), ('https://x.com/elonmusk/media', 'user'),
                          ('https://x.com/a/status/1', ''), ('https://x.com/i/status/1', ''), ('https://x.com/i/broadcasts/1abc', ''), ('https://www.douyin.com/', 'home'),
                          ('https://www.douyin.com/?recommend=1', 'home'), ('https://www.douyin.com/jingxuan?modal_id=123', ''), ('https://www.douyin.com/user/MS4?modal_id=7', ''),
                          ('https://www.douyin.com/user/MS4', ''), ('https://www.douyin.com/video/1', ''), ('https://v.douyin.com/abc/', ''),
                          ('https://www.instagram.com/instagram/', 'user'), ('https://www.instagram.com/p/C0/', ''), ('https://www.instagram.com/reel/C0/', ''),
                          ('https://www.xiaohongshu.com/explore', 'home'), ('https://www.xiaohongshu.com/explore/65f0', ''), ('https://www.bilibili.com/', 'home'),
                          ('https://space.bilibili.com/1', ''), ('https://www.bilibili.com/video/BV1', ''), ('https://weibo.com/u/1', 'user'), ('https://weibo.com/tv/show/1', ''),
                          ('https://www.youtube.com/', 'home'), ('https://www.youtube.com/@MrBeast', ''), ('https://www.tiktok.com/@tiktok', ''), ('https://abc.com/', '')):
            self.assertEqual(e.page_kind(url), kind, url)
        w = self.why('https://x.com/elonmusk', 'Unsupported URL: https://x.com/elonmusk')
        self.assertTrue(w.dead)
        self.assertIn('/status/', w.body)
        self.assertEqual(self.why('https://abc.com/v/1', 'Unsupported URL: https://abc.com/v/1').act, e.SNIFF)       # 别的网站照旧去网页里找
        self.assertTrue(self.why('https://www.instagram.com/instagram/', '[instagram:user] instagram: Unable to extract data; please report this issue on').dead)

    def test_dead_share_link(self):
        """分享短链失效了，网站转到自己的首页：直说打不开。以前说「暂不支持」，再去首页上把随便一个推荐的当成结果"""
        from app import explain as e
        for url, raw in (('https://vm.tiktok.com/ZM1/', 'Unsupported URL: https://www.tiktok.com/?_r=1'), ('https://www.tiktok.com/t/ZM1/', 'Unsupported URL: https://www.tiktok.com/'),
                         ('https://www.reddit.com/r/videos/s/abc', 'Unsupported URL: https://www.reddit.com/r/videos/'), ('https://b23.tv/abc', '[bilibili:share] ' + e.DEAD_SHARE),
                         *((u, 'Unsupported URL: https://www.tiktok.com/') for u in ('https://vt.tiktok.com/ZS1/', 'https://lite.tiktok.com/t/ZM1/', 'https://m.tiktok.com/v/1.html')),
                         *((f'https://www.reddit.com/{p}', 'Unsupported URL: https://www.reddit.com/') for p in ('u/a/s/abc', 'user/a/s/abc', 'video/abc', 'r/a/s/abc')),
                         ('https://reddit.com/r/a/s/abc', 'Unsupported URL: https://www.reddit.com/r/a/'), ('https://www.reddit.com/u/a/s/abc', 'Unsupported URL: https://www.reddit.com/user/a/')):
            w = self.why(url, raw)
            self.assertEqual((w.head, w.act, w.dead), ('这条分享链接打不开', '', True), url)
            self.assertIn('重新复制', w.body)
        # 原地不动的，可能是要登录、要验证；不是分享短链的，首页上也可能真有视频
        for url, to in (('https://www.instagram.com/share/reel/abc', 'https://www.instagram.com/share/reel/abc/'), ('https://www.reddit.com/r/a/s/abc', 'https://www.reddit.com/r/a/s/abc'),
                        ('https://www.reddit.com/r/ab/s/abc', 'https://www.reddit.com/r/a/'), ('https://abc.com/v/1', 'https://abc.com/')):
            self.assertEqual(self.why(url, f'Unsupported URL: {to}').act, e.SNIFF, url)
        for page in ('login', 'suspended'):
            w = self.why('https://www.instagram.com/share/reel/abc', f'Unsupported URL: https://www.instagram.com/accounts/{page}/?next=x')
            self.assertEqual((w.act, w.site), (e.LOGIN, 'instagram.com'), page)
        # 转到个人主页的，和直接粘贴主页一样：不给「重试」「从网页里找视频」
        home = e.wrong_page('https://www.kuaishou.com/profile/3x')
        self.assertEqual(self.why('https://v.kuaishou.com/abc', f'[kuaishou:share] {home.head}：{home.body}'), home)

    def test_bilibili_refuses(self):
        """B站 限制访问：多半是代理节点用的人太多，关掉代理就好。别的网站不这么说"""
        raw = '[BiliBili] 1xx: Unable to download webpage: HTTP Error 412: Precondition Failed'
        for url, phone, word in (('https://b23.tv/abc', False, '开着代理的话，先关掉再试'), ('https://www.bilibili.com/video/BV1', True, '开着 VPN 的话，先关掉再试')):
            self.assertIn(word, self.why(url, raw, phone=phone).body)
        self.assertNotIn('关掉', self.why('https://abc.com/v/1', raw).body)

    def test_bilibili_gives_nothing(self):
        """番剧、课程下架了，B站 明说「没有」，内核没有认出来，报的错像是网站改版了：说清楚，也不叫人去更新内核。
        整季的只看得出网页里没有数据，真改版了也是这句话：有新内核还是让人试试"""
        from app import explain as e
        oops = 'An extractor error has occurred. (caused by KeyError({})); please report this issue on'
        for url, raw, old in (('https://b23.tv/ep101', '101: ' + oops.format("'result'"), False), ('https://www.bilibili.com/cheese/play/ep101', '101: ' + oops.format("'data'"), False),
                              ('https://www.bilibili.com/bangumi/play/ss5', '[BiliBiliBangumiSeason] 5: Unable to extract info; please report this issue on', True),
                              ('https://www.bilibili.com/bangumi/media/md7', '[BiliBiliBangumiMedia] 7: Unable to extract initial_state; please report this issue on', True)):
            w = self.why(url, raw)
            self.assertEqual((w.head, w.act, w.dead, e.outdated(w, raw)), (e.NOT_GIVEN, '', False, old), url)
            self.assertIn('重试', w.body)
        for url, raw in (('https://abc.com/v/1', '1: ' + oops.format("'result'")), ('https://www.bilibili.com/video/BV1xx411c7mD', '1: ' + oops.format("'videoData'"))):         # 别的网站、网页真的变了：照旧
            w = self.why(url, raw)
            self.assertNotEqual(w.head, e.NOT_GIVEN)
            self.assertTrue(e.outdated(w, raw))
        self.assertFalse(e.outdated(e.Why('x', dead=True), raw))

    def test_wrong_page_is_not_parsed(self):
        """X 的个人主页里有时带着视频，通用解析器会随便抓一个出来，看着像解析成功：首页、个人主页不去解析，马上说复制错了。
        有专门解析器的（微博主页、YouTube 首页、B站 空间）照旧"""
        from app import config
        opts = core.base_options(config.Settings(), core._Logger())

        def offline(self, url, *a, **k):
            raise RuntimeError('联网了')
        with mock.patch.object(core.yt().YoutubeDL, 'extract_info', offline), mock.patch.object(core, 'folder_cookies', lambda: []):
            for url in ('https://x.com/NASA', 'https://x.com/', 'https://twitter.com/elonmusk/media', 'https://www.douyin.com/',
                        'https://www.kuaishou.com/profile/3x', 'https://www.xiaohongshu.com/explore', 'https://www.xiaohongshu.com/user/profile/65f0', 'https://www.bilibili.com/'):
                with self.assertRaisesRegex(Exception, 'Unsupported URL') as got:
                    core.extract(opts, url)
                self.assertTrue(self.why(url, str(got.exception)).dead, url)
            for url in ('https://x.com/a/status/1', 'https://weibo.com/u/2066652961', 'https://www.youtube.com/', 'https://space.bilibili.com/1', 'https://abc.com/',
                        'https://www.douyin.com/user/MS4'):
                with self.assertRaisesRegex(RuntimeError, '联网了'):
                    core.extract(opts, url)

    def test_hopeless_ones_say_so(self):
        for url, raw in (('https://www.iqiyi.com/v_1.html', "[iqiyi] Can't find any video; please report this issue on"),
                         ('https://open.spotify.com/track/4', '[DRM] The requested site is known to use DRM protection. It will NOT be supported.'),
                         ('https://abc.com/v/1', '[Abc] 1: This video is DRM protected')):
            w = self.why(url, raw)
            self.assertTrue(w.dead and not w.act and '不是软件坏了' in w.body, url)

    def test_every_failure_is_chinese(self):
        """没有现成说法的英文报错：也要有中文的一句话和「怎么办」，原话放在后面"""
        from app import explain as e
        for raw, head, act in (('[Foo] 1: Something odd happened', '没有解析出来', e.MAYBE), ("'NoneType' object is not subscriptable", '没有解析出来', e.MAYBE),
                               ('[twitch:vod] 1: Video 1 does not exist', '这个视频看不了', e.MAYBE), ('[Abc] 1: Unable to download webpage: HTTP Error 403: Forbidden', '网站不让访问（403）', e.MAYBE),
                               ('[x] 1: HTTP Error 404: Not Found', '没有找到这个页面（404）', ''), ('[x] 1: HTTP Error 429: Too Many Requests', '请求太频繁，网站暂时不让访问（429）', ''),
                               ('[x] 1: Unable to download JSON metadata: HTTP Error 412: Precondition Failed', '解析得太频繁，被网站拦下了（412）', ''),
                               ('[x] 1: Unable to download webpage: HTTP Error 503: Service Unavailable', '网站的服务器出错了', ''),
                               ('[x] 1: Unable to download webpage: HTTP Error 400: Bad Request', '网站不让访问', e.MAYBE)):
            w = self.why('https://abc.com/v/1', raw)
            self.assertEqual((w.head, w.act), (head, act), raw)
            self.assertTrue(w.body.endswith('。'), w.body)
            self.assertEqual(self.why('https://abc.com/v/1', raw, 'ok').act, '', raw)          # 登录着的不再提登录
            if act:
                w = self.why('https://abc.com/v/1', raw, 'bad')
                self.assertEqual((w.act, '登录也已经失效了' in w.body), (e.AGAIN, True), raw)
        self.assertIn('Something odd happened', self.why('https://abc.com/v/1', '[Foo] 1: Something odd happened').body)
        self.assertEqual(self.why('https://www.tiktok.com/@a/video/1', '[TikTok] 1: Your IP address is blocked from accessing this post').head, '网站不让当前的网络看这个视频')
        # 自己的提取器说的话已经很具体了：照原样，不换成笼统的
        self.assertEqual(self.why('https://www.douyin.com/video/1', '[DouyinShare] 1: 抖音未返回作品数据（可能已删除或设为私密）').head, '抖音未返回作品数据（可能已删除或设为私密）')

    def test_refused_is_not_offline(self):
        """yt-dlp 说「Unable to download …: HTTP Error 401」：服务器回了话，不是网络连接失败"""
        from app import explain as e
        raw = '[twitch:vod] 1: Unable to download JSON metadata: HTTP Error 401: Unauthorized (caused by <HTTPError 401: Unauthorized>)'
        w = self.why('https://www.twitch.tv/videos/1', raw)
        self.assertEqual((w.head, w.act, w.site), ('要登录 Twitch 才能看', e.LOGIN, 'twitch.tv'))
        self.assertTrue(core.worth_retry(*core.friendly_error(Exception('[x] 1: HTTP Error 503: Service Unavailable'))))
        self.assertTrue(core.worth_retry(*core.friendly_error(Exception('[x] 1: timed out'), 'https://x.com/a/status/1')))
        for text in (raw, '[x] 1: HTTP Error 404: Not Found', '[x] 1: No video could be found'):
            self.assertFalse(core.worth_retry(*core.friendly_error(Exception(text))), text)

    def test_unknown_site_refuses_us(self):
        """不认识的网站回 403：不直接报失败，先像浏览器那样打开网页找视频；找不到再说。弹出来的是人机验证就直说"""
        from app import explain as e
        url = 'https://abc.com/videos/1'
        for raw in ('[generic] Got HTTP Error 403 caused by Cloudflare anti-bot challenge; try again with  --extractor-args "generic:impersonate"',
                    '[generic] 1: Unable to download webpage: HTTP Error 503: Service Unavailable (caused by <HTTPError 503: Service Unavailable>)'):
            self.assertEqual(self.why(url, raw).act, e.SNIFF, raw)
        self.assertNotEqual(self.why(url, '[generic] 1: Unable to download webpage: HTTP Error 404: Not Found').act, e.SNIFF)
        self.assertNotEqual(self.why('https://www.tiktok.com/@a/video/1', '[TikTok] 1: HTTP Error 403: Forbidden').act, e.SNIFF)      # 有专门解析器的：不是这个问题
        msg, raw = core.friendly_error(Exception('[generic] 1: HTTP Error 403: Forbidden'), url)
        self.assertIn('登录这个网站', msg)
        self.assertEqual(core.friendly_error(Exception(raw), 'https://qishui.douyin.com/s/abc/')[0], '网站不让访问：过一会儿再重试')      # 汽水音乐没有登录的地方
        for phone in (False, True):
            with mock.patch.object(e, 'PHONE', phone):
                w = e.explain(url, msg, raw, None, check=_login('none'), looked=True)
                self.assertEqual((w.head, w.act, w.site, '电脑版' in w.body), ('网站不让访问（403）', e.MAYBE, 'abc.com', phone))
                for title in ('百度安全验证', '请稍候…', '請稍候...', 'Just a moment...', 'Attention Required! | Cloudflare', 'Verify you are human', 'Checking your browser'):
                    g = e.nothing_found(url, None, check=_login('none'), title=title)
                    self.assertEqual((g.head, g.act), ('这个网站要先做人机验证', e.MAYBE), title)
                    self.assertIn(title, g.body)
                for title in ('', '海边日落 免费视频', 'Are We There Yet? (2005)', '验证胶囊'):
                    self.assertEqual(e.nothing_found(url, None, check=_login('none'), title=title).head, '这个网页里没有找到视频', title)
        self.assertEqual(g.help, help_guide.FAIL)

    def test_secure_covers(self):
        """B站的封面地址改成 https（没加密的在有的网络里会被换成网页）；合集里的每一集也改；别的网站不动"""
        info = {'thumbnail': 'http://i0.hdslb.com/a.png', 'thumbnails': [{'url': 'http://i1.hdslb.com/b.jpg'}, {'id': '1'}],
                'entries': [{'thumbnail': 'http://archive.biliimg.hdslb.com/c.png'}, None, {'thumbnail': 'http://example.com/hdslb.com/d.png'}]}
        self.assertIs(core.secure_covers(info), info)
        self.assertEqual((info['thumbnail'], info['thumbnails'][0]['url']), ('https://i0.hdslb.com/a.png', 'https://i1.hdslb.com/b.jpg'))
        self.assertEqual([e and e['thumbnail'] for e in info['entries']],
                         ['https://archive.biliimg.hdslb.com/c.png', None, 'http://example.com/hdslb.com/d.png'])
        self.assertEqual(core.secure_covers({'id': 'a'}), {'id': 'a'})
        # 解析的时候真的会走这一步
        got = {'id': '1', 'title': 't', 'thumbnail': 'http://i0.hdslb.com/a.png'}
        with mock.patch.object(core.yt().YoutubeDL, 'extract_info', lambda *_a, **_k: dict(got)), mock.patch.object(core, 'folder_cookies', lambda: []):
            self.assertEqual(core.extract({'quiet': True}, 'https://www.bilibili.com/video/BV1')['thumbnail'], 'https://i0.hdslb.com/a.png')

    def test_channel_page(self):
        """YouTube 频道主页：视频、Shorts 各是一个列表，拆成一层才能在选集窗口里列出来（以前报「无法展开播放列表」）"""
        url = lambda i: {'_type': 'url', 'url': f'https://www.youtube.com/watch?v={i}', 'title': str(i)}
        info = {'_type': 'playlist', 'title': '频道', 'entries': [{'_type': 'playlist', 'entries': [url(1), url(2)]}, None, {'_type': 'playlist', 'entries': [url(3)]}, url(4)]}
        self.assertEqual([e['title'] for e in core.one_list(info)['entries']], ['1', '2', '3', '4'])
        self.assertEqual(len(core.collection.from_playlist(info)['entries']), 4)
        plain = {'_type': 'playlist', 'entries': [url(1)]}
        self.assertIs(core.one_list(plain), plain)
        self.assertEqual(core.one_list({'id': 'a'}), {'id': 'a'})
        one = {'extractor_key': 'HTML5MediaEmbed', 'title': '新闻标题 (1)'}              # 网页里只有一个视频
        self.assertEqual((core.one_list(one)['title'], core.platform_name(one)), ('新闻标题', '网页'))
        two = {'_type': 'playlist', 'extractor_key': 'Generic', 'entries': [dict(one, title='a (1)'), dict(one, title='a (2)')]}
        self.assertEqual([e['title'] for e in core.one_list(two)['entries']], ['a (1)', 'a (2)'])

    def test_network(self):
        from app import explain as e
        raw = '[youtube] a: Unable to download API page: timed out'
        w = self.why('https://www.youtube.com/watch?v=a', raw)
        self.assertEqual((w.head, w.act), ('连不上 YouTube', e.PROXY))
        w = self.why('https://www.youtube.com/watch?v=a', raw, phone=True)
        self.assertEqual(w.act, '')
        self.assertNotIn('代理', w.body)
        self.assertEqual(self.why('https://www.bilibili.com/video/BV1', '[BiliBili] 1: timed out').head, '网络连接失败')

    def test_phone_has_its_own_buttons(self):
        from app import explain as e
        yt = 'https://www.youtube.com/watch?v=a'
        self.assertEqual(self.why(yt, '[youtube] a: Sign in to confirm your age', phone=True).act, e.IMPORT)          # 谷歌不让在 App 里登录
        self.assertEqual(self.why(yt, "[youtube] a: Sign in to confirm you're not a bot", phone=True).act, e.IMPORT)
        self.assertEqual(self.why(yt, "[youtube] a: Sign in to confirm you're not a bot", 'ok').act, '')                # 登录着还被拦：换节点
        bili = 'https://www.bilibili.com/video/BV1', '[BiliBili] 1: This video is for premium members only'
        self.assertIn('扫码登录 B站', self.why(*bili).body)
        self.assertNotIn('扫码登录 B站', self.why(*bili, phone=True).body)
        for url, raw in (bili, self.IG, (yt, raw := '[youtube] a: timed out'), ('https://abc.com/v/1', '[x] HTTP Error 403: Forbidden')):
            for state in ('none', 'ok', 'bad', 'saved'):
                text = self.why(url, raw, state, phone=True).text
                for word in ('网络与登录', '系统代理', '代理设置', '代理插件', '内置浏览器'):
                    self.assertNotIn(word, text)

    def test_nothing_found_in_page(self):
        from app import explain as e
        f = lambda url, state, **k: e.nothing_found(url, None, check=_login(state), **k)
        self.assertEqual((f('https://abc.com/v/1', 'none').act, f('https://abc.com/v/1', 'bad').act, f('https://abc.com/v/1', 'ok').act), (e.MAYBE, e.AGAIN, ''))
        self.assertNotIn('登录', f('https://abc.com/v/1', 'ok').body)
        self.assertTrue(f('https://abc.com/v/1', 'none', drm=True).dead and f('https://v.qq.com/x/1', 'none').dead)
        self.assertIn('首页', f('https://abc.com/', 'none').head)


class BotCheckTest(unittest.TestCase):
    """YouTube 把当前网络当成机器人是碰运气的：自动再试两次，卡片上说一声；别的错、真的不行的不多试"""
    BOT = 'ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies for the authentication.'
    URL = 'https://www.youtube.com/watch?v=x'

    def setUp(self):
        self.now, self.said = 1000.0, []            # 假的钟：等的时候不用真的等

        def sleep(sec):
            self.now += sec
        for p in (mock.patch.object(core, '_bot_blocks', [0, 0.0]), mock.patch.object(core.time, 'sleep', sleep), mock.patch.object(core.time, 'monotonic', lambda: self.now)):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def once(texts):
        """等的时候每半秒说一次同样的话：接连重复的只算一次"""
        return [t for i, t in enumerate(texts) if not i or t != texts[i - 1]]

    @staticmethod
    def results(*results):
        """依次给出 results 里的一个，字符串 = 报这个错。返回 (函数, 还没用掉的)"""
        left = list(results)

        def run(*_a):
            r = left.pop(0)
            if isinstance(r, str):
                raise RuntimeError(r)
            return r
        return run, left

    def go(self, *results, again=None):
        """返回 (结果, 一共试了几次)"""
        run, left = self.results(*results)
        try:
            got = core.past_bot_check(run, again or self.said.append)
        except RuntimeError as e:
            got = str(e)
        return got, len(results) - len(left)

    def test_tries_again(self):
        for results, want, waited in (([1], (1, 1), 0), ([self.BOT, 1], (1, 2), 2), ([self.BOT, self.BOT, 1], (1, 3), 6),
                                      ([self.BOT] * 4, (self.BOT, 3), 6)):
            t = self.now
            self.assertEqual((self.go(*results), self.now - t), (want, waited))
        self.assertEqual(self.once(self.said), ['YouTube 拦了一下，自动再试（2/3）…', 'YouTube 拦了一下，自动再试（3/3）…'] * 2)

    def test_only_this_error(self):
        for other in ('[youtube] x: Video unavailable', '[youtube] x: Sign in to confirm your age', 'timed out',
                      "[youtube] x: This content isn't available, try again later. The current session has been rate-limited by YouTube for up to an hour"):
            self.assertEqual(self.go(other, 1), (other, 1))
        self.assertEqual(self.go(self.BOT, '[youtube] x: Private video', 1), ('[youtube] x: Private video', 2))
        self.assertEqual(self.go(self.BOT, 1, again=lambda _t: False), (self.BOT, 1))           # 卡片移除了
        t = self.now
        self.assertEqual(self.go(self.BOT, 1, again=lambda _t: self.now < t + 1), (self.BOT, 1))         # 等到一半才移除的，也不再去试

    def test_hopeless(self):
        """接连被拦 8 次：后面的只试一次；歇一会儿（去换节点了）或者成功过一次，又照常多试"""
        for want in (3, 3, 2, 1, 1):
            self.assertEqual(self.go(*[self.BOT] * 4)[1], want)
        core._bot_blocks[1] -= core._BOT_FORGET
        self.assertEqual(self.go(self.BOT, 1), (1, 2))
        self.assertEqual(core._bot_blocks[0], 0)

    def parse(self, *results, logged_in=False, wanted=None):
        """返回 (解析成功没有, 失败的话, 卡片上说过什么, 重新读了几次 Cookie)"""
        run, _left = self.results(*results)
        ok, bad, said, fresh = [], [], [], []
        parser = core.Parser(core_settings, lambda *a: None)
        with mock.patch.object(core, '_extract', run), mock.patch.object(core, 'ensure_js_runtime'), \
                mock.patch.object(core, 'site_logged_in', lambda _u: logged_in), \
                mock.patch.object(core, 'site_cookies_fresh', lambda _u, _l=None, force=False: fresh.append(1) if force else None), \
                mock.patch.object(parser, '_make', lambda *a: types.SimpleNamespace(options=[1], info={})):
            parser.submit(self.URL, lambda *_a: ok.append(1), lambda _u, why, _raw: bad.append(why), probe=False,
                          on_status=lambda _u, text: said.append(text), wanted=wanted)
            parser.pool.shutdown()
        return bool(ok), bad, self.once(said), len(fresh)

    @needs('yt_dlp')
    def test_parser(self):
        info = {'id': 'x', 'title': 'x', 'extractor_key': 'Youtube'}
        said = ['YouTube 拦了一下，自动再试（2/3）…', 'YouTube 拦了一下，自动再试（3/3）…']
        self.assertEqual(self.parse(self.BOT, info), (True, [], said[:1], 0))
        self.assertEqual(self.parse(self.BOT, info, logged_in=True), (True, [], said[:1], 1))                  # 登录过的先换上新的 Cookie
        with mock.patch.object(core.explain.login_check, 'check', _login('none')), \
                mock.patch.object(core.explain, 'explain', lambda _u, msg, raw, *_a: (msg, raw)):
            ok, bad, texts, fresh = self.parse(self.BOT, self.BOT, self.BOT, info, logged_in=True)
        self.assertEqual((ok, len(bad), texts, fresh), (False, 1, said, 1))                                     # 一共就试三次，不会又从头来一遍
        core._bot_blocks[0] = 0
        seen = []

        def wanted():
            seen.append(1)
            return len(seen) == 1
        self.assertEqual(self.parse(self.BOT, info, wanted=wanted, logged_in=True), (False, [], [], 0))         # 卡片被移除了：什么都不再做

    @needs('yt_dlp')
    def test_download(self):
        """下载地址过期、重新解析时也会碰到：进度条那一行说一声；这时点了暂停就是「已暂停」，不是「失败」"""
        info = {'id': 'x', 'title': 'x', 'webpage_url': self.URL, 'extractor_key': 'Youtube', 'duration': 9,
                'formats': [{'format_id': '1', 'url': 'http://127.0.0.1:9/v', 'ext': 'mp4', 'protocol': 'https', 'vcodec': 'avc1', 'acodec': 'mp4a', 'height': 360}]}

        class Ydl:
            __enter__, __exit__ = lambda me: me, lambda me, *_a: False
            prepare_filename = staticmethod(lambda _i: os.path.join(_TMP, 'bot.mp4'))
            rounds = [core.yt().DownloadError('HTTP Error 403: Forbidden')]

            def process_ie_result(self, *_a, **_k):
                if self.rounds:
                    raise self.rounds.pop()
                return {'filepath': os.path.join(_TMP, 'bot.mp4')}

        for pause, want in ((False, (core.DONE, 2)), (True, (core.PAUSED, 1))):
            Ydl.rounds = [core.yt().DownloadError('HTTP Error 403: Forbidden')]
            opts = core.build_options(info)
            task = core.DownloadTask(core.ParsedVideo(url=self.URL, info=info, title='x', platform='YouTube', duration=9, uploader='', options=opts), opts[0], _TMP)
            said, tries = [], []

            def update(t):
                if t.retry and t.retry not in said:
                    said.append(t.retry)
                    t._stop = 'pause' if pause else None

            def extract(*_a):
                tries.append(1)
                if len(tries) == 1:
                    raise RuntimeError(self.BOT)
                return dict(info)
            m = core.DownloadManager(core_settings, update, lambda *a: None)
            with mock.patch.object(core, 'new_ydl', lambda *_a: Ydl()), mock.patch.object(core, '_extract', extract), mock.patch.object(core, 'ensure_js_runtime'), \
                    mock.patch.object(core, 'site_cookies_fresh'), mock.patch.object(core, 'pick_fast_urls', lambda *_a: []):
                m._download(task)
            self.assertEqual((task.status, len(tries)), want)
            self.assertEqual(said, ['YouTube 拦了一下，自动再试（2/3）…'])

    @needs('yt_dlp')
    def test_phone(self):
        """手机版：卡片上说一声，卡片移除了就不试了；下载地址过期、重新解析时点了取消也不试了"""
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        info = {'id': 'x', 'title': 'x', 'webpage_url': self.URL, 'formats': [{'format_id': '1'}]}
        for keep, want in ((True, ({'ok': 1}, 0)), (False, ('拦住了', 1))):
            run, left = self.results(self.BOT, info)
            said = []
            note = types.SimpleNamespace(show=lambda text, keep=keep: said.append(text) or keep)
            with mock.patch.object(b, '_core', core), mock.patch.object(b, '_plain_error', core.friendly_error), mock.patch.object(b, '_print'), \
                    mock.patch.object(core, '_extract', run), mock.patch.object(b, '_video_result', lambda *_a: {'ok': 1}), \
                    mock.patch.object(core.explain, 'explain', lambda *_a, **_k: core.explain.Why('拦住了')):
                r = json.loads(b.parse(self.URL, True, note))
            self.assertEqual((r.get('error', r), len(left), self.once(said)), (*want, ['YouTube 拦了一下，自动再试（2/3）…']))
        opt = types.SimpleNamespace(streams=[('1', 0)])
        for cancelled in (False, True):
            run, left = self.results(self.BOT, info)
            with mock.patch.object(b, '_core', core), mock.patch.object(core, '_extract', run), mock.patch.object(b, '_phone_options', lambda i: (i, [])), \
                    mock.patch.dict(b._infos, {'k': (info, [])}):
                new = b._refresh_info('k', opt, types.SimpleNamespace(is_cancelled=lambda c=cancelled: c))
            self.assertEqual((bool(new), len(left)), (not cancelled, int(cancelled)))
        # 偶发的断连也自动再试一次：同样说一声，卡片移除了就不试
        for keep, want in ((True, ('网络连接失败', 0)), (False, ('已停止', 1))):
            run, left = self.results('[x] 1: timed out', '[x] 1: timed out')
            said = []
            note = types.SimpleNamespace(show=lambda text, keep=keep: said.append(text) or keep)
            with mock.patch.object(b, '_core', core), mock.patch.object(b, '_plain_error', core.friendly_error), mock.patch.object(b, '_print'), \
                    mock.patch.object(core, '_extract', run):
                r = json.loads(b.parse('https://v.douyin.com/Abc/', True, note))
            self.assertEqual((r['error'], len(left), said), (*want, ['网络不稳，正在重试']))

    @needs('yt_dlp')
    def test_comments(self):
        """抓评论也要先打开视频那一页：一样会碰到"""
        data = {'id': 'x', 'title': '视频', 'comment_count': 1,
                'comments': [{'id': 'c', 'author_id': 'a', 'author': '@a', 'text': '好', 'parent': 'root', 'like_count': 1, 'timestamp': 1}]}
        run, left = self.results(self.BOT, data)
        got = []

        class Ydl:
            __enter__, __exit__ = lambda me: me, lambda me, *_a: False
            extract_info = staticmethod(lambda *_a, **_k: run())
        with mock.patch.object(core, 'new_ydl', lambda opts: got.append(opts.pop('logger')) or Ydl()), mock.patch.object(core, 'ensure_js_runtime'):
            r = comments.Fetcher(comments.Options(), settings=core_settings())._yt_dlp(self.URL, 'x')
        self.assertEqual((r.comments[0]['text'], left, len(got)), ('好', [], 2))

    def test_words(self):
        from app import explain as e
        why = ExplainTest.why
        for raw, tried in ((self.BOT, True),
                           ("[youtube] x: Video unavailable. This content isn't available, try again later. The current session has been rate-limited by YouTube for up to an hour.", False),
                           ('[youtube] x: Video unavailable. YouTube is requiring a captcha challenge before playback', False)):
            for state, act in (('none', e.LOGIN), ('bad', e.AGAIN), ('ok', '')):
                w = why(self.URL, raw, state)
                self.assertEqual((w.head, w.act, '自动多试了几次' in w.body, w.help), ('YouTube 拦住了当前的网络', act, tried, help_guide.YT_BOT), raw)
                self.assertIn('换一个节点', w.body)


class DownloadRetryTest(unittest.TestCase):
    """下载断了不要立刻连试 10 次就放弃（电脑刚睡醒、网络还没连上时一两秒就试完了）：重试之间要等一会儿"""

    def test_sleep_grows_and_is_capped(self):
        self.assertEqual([core._retry_sleep(n) for n in range(7)], [1, 2, 4, 8, 10, 10, 10])

    @needs('yt_dlp')
    def test_broken_download_sleeps_then_resumes(self):
        data = os.urandom(200_000)

        def handle(h, n):
            rng = h.headers.get('Range')
            start = int(rng.split('=')[1].split('-')[0]) if rng else 0
            h.send_response(206 if start else 200)
            if start:
                h.send_header('Content-Range', f'bytes {start}-{len(data) - 1}/{len(data)}')
            h.send_header('Content-Length', str(len(data) - start))
            h.send_header('Accept-Ranges', 'bytes')
            h.end_headers()
            h.wfile.write(data[start:start + 80_000] if n == 1 else data[start:])   # 第一次只给一部分就断开
        srv = _Server(handle)
        slept = []
        out = tempfile.mkdtemp(dir=_TMP)
        try:
            class S:
                proxy, cookie_mode, cookie_browser, cookie_file = '', 'none', '', ''
            opts = core.base_options(S(), core._Logger())
            real = opts['retry_sleep_functions']['http']
            opts['retry_sleep_functions'] = {'http': lambda n: (slept.append(n), real(n) * 0.05)[1]}
            opts.update(outtmpl={'default': os.path.join(out, '%(id)s.%(ext)s')}, noprogress=True)
            with core.new_ydl(opts) as ydl:
                ydl.process_ie_result({'id': 'f', 'title': 'f', 'ext': 'bin', 'extractor': 'test', 'extractor_key': 'Test',
                                       'webpage_url': 'http://x', 'url': f'http://127.0.0.1:{srv.port}/f.bin'}, download=True)
            with open(os.path.join(out, 'f.bin'), 'rb') as f:
                self.assertEqual(f.read(), data)
            self.assertTrue(slept, '断线后没有按设置等待再重试')
        finally:
            srv.close()


class ProgressTest(unittest.TestCase):
    """HLS / DASH 的总大小是边下边估的，忽大忽小：进度条不往回退；从头重下时照实写"""
    def test_estimate_goes_up_and_down(self):
        task = types.SimpleNamespace(option=types.SimpleNamespace(streams=[('v', 0)], size=0), _stream_progress={}, section=None, live=False,
                                     stage='', progress=0.0, downloaded=0, total=0)

        def at(done, total):
            task._stream_progress['v'] = (done, total)
            core.DownloadManager._recalc(task)
            return round(task.progress, 3), task.downloaded, task.total
        self.assertEqual(at(310, 470), (0.66, 310, 470))
        self.assertEqual(at(330, 508), (0.66, 330, 508))            # 算出来是 0.65：停在原来的地方，大小照实写
        self.assertEqual(at(360, 500), (0.72, 360, 500))
        self.assertEqual(at(500, 500), (1.0, 500, 500))
        self.assertEqual(at(10, 500), (0.02, 10, 500))              # 从头重下


class AndroidHintTest(unittest.TestCase):
    """手机上的报错不能写电脑版才有的位置（「设置 → 网络与登录」「程序目录」……）"""

    def test_places(self):
        sys.path.insert(0, BRIDGE)
        import android_bridge as b
        errors = ['HTTP Error 403: Forbidden', 'Private video. Sign in', 'Private video', 'This video requires login', 'HTTP Error 404',
                  "Sign in to confirm you're not a bot", 'YouTube is requiring a captcha challenge before playback', 'timed out', '[Errno 13] Permission denied', 'Video unavailable',
                  'HTTP Error 429: Too Many Requests', 'No space left on device', 'geo restricted', 'Unsupported URL: x']
        saved = b._core, core.friendly_error
        b._core = core
        try:
            b._use_android_error_hints()
            self.assertIsNot(core.friendly_error, saved[1])
            for e in errors:
                for url in (None, 'https://www.youtube.com/watch?v=x', 'https://x.com/a/status/1', 'https://example.com/a'):
                    msg = core.friendly_error(Exception(e), url)[0]
                    for word in ('网络与登录', '程序目录', '下载文件夹', '代理设置', '代理地址', '内置浏览器'):
                        self.assertNotIn(word, msg, e)
            self.assertIn('设置 → 后台与网站登录 → 网站登录信息', core.friendly_error(Exception('HTTP Error 403: Forbidden'))[0])
        finally:
            b._core, core.friendly_error = saved


@needs('yt_dlp')
class OldTlsTest(unittest.TestCase):
    """只会老式加密的服务器（斗鱼直播的 CDN）：自动换兼容的方式再连，别的错误、别的服务器不受影响"""
    def test_retry(self):
        from yt_dlp.networking.exceptions import RequestError, SSLError
        ydl = core.new_ydl(core.base_options(core_settings(), core._Logger()))
        seen = []

        def send(req):
            old = bool(req.extensions.get('legacy_ssl'))
            seen.append((req.url, old))
            if 'old.test' in req.url and not old:
                raise SSLError('[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] ssl/tls alert handshake failure')
            if 'bad.test' in req.url:
                raise SSLError('certificate verify failed')
            return 'ok'
        ydl._request_director.send = send
        self.addCleanup(core._old_tls.clear)
        self.assertEqual([ydl.urlopen(u) for u in ('https://old.test/1', 'https://old.test/2', 'https://new.test/1')], ['ok'] * 3)
        self.assertEqual(seen, [('https://old.test/1', False), ('https://old.test/1', True), ('https://old.test/2', True),
                                ('https://new.test/1', False)])
        seen.clear()
        self.assertRaises(RequestError, ydl.urlopen, 'https://bad.test/')       # 证书不对的不放宽
        self.assertEqual(seen, [('https://bad.test/', False)])

class CodeTest(unittest.TestCase):
    @needs('PySide6')
    def test_reply(self):
        from app import pan
        e = pan.Engine()
        for message, code, want in [('换过字', 'session_expired', 'session_expired'),
                                    ('已取消', 'unknown', 'unknown'), ('过期', 'other', 'other'),
                                    ('请先登录', '', 'login_required'), ('代理', '', 'proxy'),
                                    ('解析过期', '', 'session_expired'), ('已取消', '', 'cancelled')]:
            with self.subTest(code=code, message=message):
                seen = []
                e._callbacks[1] = lambda result, err: seen.append(err)
                e._dispatch({'id': 1, 'error': message, 'code': code})
                self.assertEqual(seen, [message])
                self.assertEqual(getattr(seen[0], 'code', None), want)

    @needs('PySide6')
    def test_task_code_wins(self):
        from app import pan
        self.assertTrue(pan.needs_login({'code': 'login_expired'}))
        self.assertTrue(pan.needs_login({'needLogin': True}))
        self.assertFalse(pan.needs_login({'code': 'other', 'needLogin': True}))

    def test_ambiguous_removal(self):
        w = ExplainTest.why('https://www.bilibili.com/video/BV1', 'Video may be deleted or geo-restricted')
        self.assertIn('可能已删除或受地区限制', help_guide.markdown())
        self.assertIn('删除', w.head)
        self.assertIn('地区', w.head)
        self.assertNotIn('删除', ExplainTest.why('https://example.org/v', 'geo-restricted').head)

    def test_unavailable_resource(self):
        for raw in ('Unable to download webpage: [Errno 11] Resource temporarily unavailable', 'Network is unavailable'):
            with self.subTest(raw=raw):
                hint, detail = core.friendly_error(Exception(raw))
                self.assertEqual(hint, core.NETWORK_FAIL)
                self.assertTrue(core.worth_retry(hint, detail))
        self.assertIn('ffmpeg', core.friendly_error(Exception('ffmpeg is not available'))[0])

    def test_album_specific_error_first(self):
        for raw in ('ProxyError', 'HTTP Error 401'):
            for phone in (False, True):
                with self.subTest(raw=raw, phone=phone):
                    album = ExplainTest.why('https://www.tiktok.com/@u/photo/12', raw, phone=phone)
                    video = ExplainTest.why('https://www.tiktok.com/@u/video/12', raw, phone=phone)
                    self.assertEqual(album, video)
                    self.assertFalse(album.dead)

    def test_album(self):
        for phone in (True, False):
            why = ExplainTest.why('https://www.tiktok.com/@u/photo/12?x=1', 'Video unavailable', phone=phone)
            self.assertFalse(why.dead, why)
            self.assertIn('图集', why.head)
        self.assertIn('TikTok 图集', help_guide.markdown())
        for url in ('https://www.tiktok.com/@u/video/12', 'https://nottiktok.com/@u/photo/12'):
            self.assertNotIn('图集', ExplainTest.why(url, 'Video unavailable').head)

    def test_rules(self):
        from app.core import errors
        cases = {
            'full': ('disk is full', 'disk is busy'), 'size': ('File too large', 'File locked'),
            'io': ('[Errno 5]', '[Errno 50]'), 'unsupported': ('Unsupported URL', 'Unsupported file'),
            'format': ('Requested format is not available', 'format mismatch'),
            'offline': ('is offline', 'is online'), 'soon': ('will begin shortly', 'will end shortly'),
            'ended': ('live event has ended', 'live event has begun'),
            'lock': ('[WinError 32]', '[WinError 5]'), 'access': ('[Errno 13]', '[Errno 130]'),
            'blocked': ('Postprocessing: x: Permission denied', 'unable to open for writing: Permission denied'),
            'processing': ('Preprocessing: Conversion failed!', 'Conversion failed!'),
            'bot': ('not a bot', 'not a member'), 'limited': ('rate-limited by YouTube', 'rate-limited'),
            'login': ('sign in', 'sign out'), 'private': ('Private video', 'Public video'),
            'member': ('members-only', 'members'), 'yuanbao': ('腾讯元宝网页', '腾讯视频'),
            'drm': ('DRM protected', 'encrypted'), 'ip': ('IP address is blocked', 'IP address'),
            'cut': ('section cut short: lost', 'section cut short: HTTP Error 503: x'), 'empty': ('nothing in this section', 'section'),
            'partial': ('IncompleteRead', 'Read'), 'missing': ('Video unavailable', 'Video available'),
            'ambiguous': ('may be deleted or geo-restricted', 'geo-restricted'),
            'geo': ('not available in your country', 'not available'),
            'network': ('Unable to download', 'download completed'), 'ffmpeg': ('ffprobe', 'probe'),
            'outdated': ('Unable to extract', 'Unable to download'),
            'structure': ('KeyError', 'OSError'), 'hidden': ('NSFW', 'SFW'),
            '4xx': ('HTTP Error 400', 'HTTP Error 500'), '5xx': ('HTTP Error 503', 'HTTP Error 403'),
            **{str(n): (f'HTTP Error {n}', 'HTTP Error 500') for n in (401, 403, 404, 410, 412, 429)},
        }
        self.assertCountEqual([rule.key for rule in errors.RULES], list(cases))
        for rule in errors.RULES:
            with self.subTest(rule=rule.key):
                yes, no = cases[rule.key]
                self.assertRegex(yes, rule.regex)
                self.assertNotRegex(no, rule.regex)
                self.assertIn(rule, list(errors.matching(yes)))
