"""解析、列表与卡片结果。"""
import json
import re
import time
import parse_results as results


def _col_summary(col):
    if not col:
        return None
    entries = col.get('entries')
    from app import collection
    return {'kind': col['kind'], 'title': col.get('title') or '', 'current': col.get('current', -1),
            'count': len(entries) if entries is not None else -1,
            'pos': collection.position(col)}


def needs_queue(url):
    return bool(bridge._core.needs_queue(url))


def plan_batch(urls, reuse='[]'):
    """一起加进来的链接（JSON 数组），各自排在哪个网站的队里、那一队有几个、是哪个网站的（app/pacing.py）、有没有留着的 → [[队, 几个, 网站, 留着的], …]，不用排的队是空的。
    reuse：哪几个可以直接用以前留着的结果（X-204）：[[第几个, 要不要所属的合集, 是不是解析完就下载], …]，别的都去网站重新读。
    留着的：0 没有；1 有；2 有，视频地址也没过期（recall 的 fresh）：马上就要下载的、要排队慢慢问的，不然下载时各自去重新解析，中间没有间隔。
    有留着的不用排队，别的照剩下几个来算；它自己写的是整批一起算的，正好读不出来时照着去排"""
    from app import pacing
    urls = json.loads(urls)

    def plan(some):
        return dict(zip(some, pacing.plan([urls[i] for i in some], bridge._parse_gap)))
    lines, kept = plan(range(len(urls))), {}
    for i, probe, auto in json.loads(reuse):
        fresh = bool(auto or lines[i][0])
        if bridge._parsed.has(urls[i], probe, fresh):
            kept[i] = 2 if fresh else 1
    lines.update(plan([i for i in lines if i not in kept]))
    return json.dumps([[*lines[i], pacing.site(u), kept.get(i, 0)] for i, u in enumerate(urls)])


def turn(url, site, many, busy):
    """队里轮到这个链接了：还要等几秒，0 = 现在就开始。busy：这一队里正在解析的有几个"""
    from app import pacing
    return float(pacing.turn(url, site, many, bridge._parse_gap, busy))


def try_now(urls):
    """用户自己点了再试这几个（JSON 数组）：里面有抖音的，前面碰到人机验证歇着的就不接着歇"""
    bridge._core.try_now(json.loads(urls))


def moved():
    """换了网络：在原来那个网络上要人机验证、歇着的都不算数了"""
    bridge._core.moved()


def at_hand(urls):
    """网站正要人机验证，这几个（JSON 数组）里哪些照样解析得出来 → JSON 数组"""
    return json.dumps([u for u in json.loads(urls) if bridge._core.at_hand(u)])


@results.publishing
def parse(url, probe=True, note=None, playlet='', private_pick='', more=False):
    """解析链接，返回 JSON 字符串。note：Kotlin 的 ParseNote，要多等一会儿时在卡片上说一声；它返回 False 表示卡片已经移除了。
    more：后面还有别的要解析（一次加进来很多个；从合集、主页里勾的 probe 是 False，也算）。

    单个视频：{key, title, platform, uploader, duration, thumbnail, options, subs, history, collection?}
    一个链接里有好几个视频（一条推文里的几个视频 / 动图等）：{videos: [单个视频, …]}，和电脑版一样一个视频一张卡片
    播放列表/收藏夹等：{playlist: {kind, title, entries}}（和 videos 可能同时有）
    出错：{error: 出了什么事, body: 怎么办, act: 卡片上给哪个按钮（见 explain.py）, site, dead}
    """
    from app import explain
    core = bridge._core
    cache = None if private_pick else bridge._parsed
    since = cache and cache.begin()

    def keep(videos, col=None):
        """留一份，下次解析同一个链接直接用（哪些不留见 parse_cache.pack）。col 是 False：所属的合集没查成，当成没查过"""
        if cache is not None:
            cache.put(url, videos, col or None, probe and col is not False, since)

    def failed(why, raw):
        if not explain.passing(why, raw):           # 作品没有了、看不了了：以前留着的也不能再用
            bridge.drop_parsed([url])
        return why
    for ours, read in ((private_pick or 'pixiv.net' in url.lower(), lambda: _pixiv_result(url, private_pick, keep)), (True, lambda: _bili_list_result(url))):
        if ours and (value := read()) is not None:          # 自己读的，不经过解析内核
            if value.get('error'):
                value.setdefault('stop', explain.stops(failed(explain.Why(value['error']), '')))
            return json.dumps(value, ensure_ascii=False)
    s = bridge._settings()
    logger = core._Logger()
    opts = core.base_options(s, logger)
    opts['extract_flat'] = 'in_playlist'
    opts.update(writesubtitles=True, vd_more=bool(more or not probe))      # 只取字幕列表，不下载
    again = None if note is None else lambda text: bool(note.show(text))
    try:
        try:
            raw_info = core.extract(opts, url, log=bridge._print, again=again)
        except Exception as e:  # noqa: BLE001
            if not core.worth_retry(*bridge._plain_error(e, url)):
                raise
            print(f'解析时网络出错，再试一次：{str(e)[:160]}')         # 偶发的超时、断连：和电脑版一样自动再试一次
            if again and not again('网络不稳，正在重试'):
                return json.dumps({'error': '已停止'}, ensure_ascii=False)
            time.sleep(1.5)
            raw_info = core.extract(opts, url, log=bridge._print, again=again)
    except Exception as e:  # noqa: BLE001
        msg, raw = bridge._plain_error(e, url)
        why, raw_info = explain.explain(url, core.parse_message(msg, raw), raw, s, bridge._login_saved, bridge._print), None
        if why.act == explain.SNIFF:
            # 没有专门解析器的网站、不让软件直接读的网站：从网页里找视频地址（网页嗅探），找到了就当成这个链接的解析结果
            from app import page_sniff
            try:
                raw_info, drm, title = _sniff_page(url, opts, note) if url.startswith(('http://', 'https://')) else (None, False, '')
            except page_sniff.AudioOnly:
                why = explain.Why(page_sniff.AUDIO_NOTE)
            except InterruptedError:
                return json.dumps({'error': '已停止'}, ensure_ascii=False)
            else:
                if raw_info is None:
                    why = (explain.nothing_found(url, s, bridge._login_saved, bridge._print, drm=drm, title=title) if msg.startswith('暂不支持') or title else
                           explain.explain(url, core.parse_message(msg, raw), raw, s, bridge._login_saved, bridge._print, looked=True))
        if raw_info is None:
            return json.dumps(_failed(failed(why, raw), raw, logger), ensure_ascii=False)
    if raw_info.get('_type') == 'playlist':
        # 注意：sanitize_info(…, True) 会删掉 entries，所以播放列表要在清理前处理
        res = _playlist_result(raw_info, url, s, logger, keep)
    else:
        info = core.yt().YoutubeDL.sanitize_info(raw_info, True)
        given = dict(info)          # 选集里的标题只管这一次，留着的是网站给的原样
        if playlet:
            from app import collection
            if not collection.apply_selection(info, json.loads(playlet)):
                return json.dumps({'error': '作品编号和所选短剧不符，请重新打开短剧选集'}, ensure_ascii=False)
        res = bridge._video_result(info, url, s, logger, probe, done=lambda col: keep([(given, logger.locked_formats)], col))
    if 'error' in res:
        res = _failed(failed(explain.explain(url, res['error'], '', s, bridge._login_saved, bridge._print), ''), '', logger)
    return json.dumps(res, ensure_ascii=False)


def _failed(why, raw, logger):
    """没解析成功。outdated：报错像是解析内核过期了（界面据此马上查一次新内核）；stop：后面排着的要不要先停着（ParseStops.kt）；
    latest_error：查到已经是最新内核时换上的话（不再叫人去更新内核）；log：写进日志，出问题时好查"""
    from app import explain
    core = bridge._core
    return {'error': why.head, 'body': why.body, 'act': why.act, 'site': why.site, 'page': why.page, 'dead': why.dead, 'help': why.help, 'raw': raw[:500],
            'outdated': explain.outdated(why, raw), 'stop': explain.stops(why), 'log': '\n'.join(w[:300] for w in logger.warnings),
            'latest_error': core.OUTDATED_LATEST_TEXT if why.head == core.OUTDATED_TEXT else ''}


def _pixiv_result(url, private_pick='', keep=None):
    """已识别的 Pixiv 链接只走登录会话。列表、作品、小说沿用各自的解析结果生命周期。keep：见 parse"""
    from app import pixiv, pixiv_lists
    from bridge_login import pixiv_revision, pixiv_result, private_ticket
    revision = pixiv_revision()
    settings = bridge._settings()
    try:
        author = not private_pick and pixiv_lists.match(url)
        if author:
            col = pixiv_lists.collection(author, settings)
            with pixiv_result(revision):
                if not col.get('private'):
                    _list_record(col, url)
                return {'playlist': _list_sheet(col)}
        match = pixiv.match(url)
        if not match:
            if private_pick:
                return {'error': '私密收藏的作品链接无效，请重新打开收藏'}
            return None
        with pixiv.PixivClient(settings) as client:
            if private_pick and private_ticket(client.uid) != private_pick:
                raise pixiv.PixivLoginRequired('Pixiv 登录账号已更换，请重新打开自己的收藏')
            info = pixiv.resolve(client, match)
        with pixiv_result(revision):
            if private_pick and private_ticket(info.get('vd_pixiv_uid')) != private_pick:
                raise pixiv.PixivLoginRequired('Pixiv 登录账号已更换，请重新打开自己的收藏')
            result = _video_result(info, url, settings, bridge._core._Logger(), probe=False, private=bool(private_pick), done=keep and (lambda _col: keep([(info, '')])))
        return result
    except pixiv.PixivLoginRequired:
        if private_pick:
            return {'error': 'Pixiv 登录账号已变化，请重新打开自己的收藏', 'login_changed': True}
        return {'error': '请先登录 Pixiv 后再解析', 'act': 'login', 'site': 'pixiv.net'}
    except pixiv.PixivError as exc:
        return {'error': str(exc)}
    except Exception:  # noqa: BLE001 - 不在 Android 日志中留下请求、登录或收藏信息
        return {'error': '无法读取 Pixiv，请检查网络后重试'}


def _bili_error(e):
    """bili_lists 的报错是按电脑版写的（「左下角头像菜单里扫码登录」）：换成手机版的入口"""
    return str(e).replace('左下角头像菜单里', '在「设置」页顶部')


def _bili_list_result(url):
    """B站 UP 主主页 / 收藏夹 / 合集 / 系列 / 稍后再看（同电脑版 core.Parser._bili_list）：自己读列表，
    返回 {playlist: …}（带 sources / source / key，选集面板里可以切换来源）或 {error}；不是这类链接返回 None"""
    if 'bilibili.com' not in url and 'b23.tv' not in url and 'bili2233.cn' not in url:
        return None
    from app import bili_lists
    proxy = bridge._settings().proxy
    m = bili_lists.match(url)
    if m is None and bili_lists.is_short(url):
        try:
            m = bili_lists.match(bili_lists.resolve_short(url, proxy))
        except Exception:  # noqa: BLE001 - 短链跳转失败：交给 yt-dlp 照常解析
            m = None
    if m is None:
        return None
    try:
        col = bili_lists.collection(m, proxy)
    except Exception as e:  # noqa: BLE001
        return {'error': f'读取 B站 列表失败：{_bili_error(e)}'}
    if not col.get('entries') and len(col.get('sources') or []) <= 1:
        return {'error': '这个列表是空的（或者全是音频 / 课程，不是视频）'}
    _list_record(col, url)
    return {'playlist': _list_sheet(col)}


def _list_record(col, url):
    """列表（B站 主页 / 收藏夹 / 播放列表）也记一条解析记录（同电脑版）：历史记录里点一下就能重新打开"""
    from app import collection
    info = ' · '.join(x for x in (collection.kind_label(col), collection.summary(col)) if x)
    try:
        bridge._history.add_parse('video', col.get('pkey') or f'list:{url}', col.get('title') or url, col.get('platform') or '',
                           col.get('uploader') or '', url, info, len(col.get('entries') or []))
    except Exception:  # noqa: BLE001 - 记不上历史不影响解析
        pass


def _list_sheet(col):
    """B站 列表 → 选集面板的内容；列表本身留在 _cols 里（切换来源时用）"""
    # 关闭面板后不保留私密收藏。切回该来源时重新验证当前使用者，再读取新的一页。
    key = results.remember(col=dict(col, entries=[], posts=None) if col.get('private') else col)
    from app import collection
    from app.result_store import secret
    return {'key': key, 'kind': col['kind'], 'title': col.get('title') or '', 'current': -1,
            'posts': _phone_posts(col),
            'platform': col.get('platform') or '', 'uploader': col.get('uploader') or '',
            'label': collection.kind_label(col), 'summary': collection.summary(col),
            'entries': col.get('entries') or [], 'source': col.get('source') or '',
            'sources': [{'key': x['key'], 'label': x.get('label') or x.get('title') or '', 'count': x.get('count') or 0, 'secret': secret(x)}
                        for x in col.get('sources') or []]}


def _phone_posts(col):
    """stop：没读到的原因是网站嫌太频繁的话，后面排着的要不要先停着（EpisodeSheet.orBlocked）"""
    from app import explain
    state = col.get('posts')
    return dict(state, note=_bili_error(state['note']), stop=explain.stops(explain.Why(state['note']))) if state and state.get('note') else state


def _pixiv_list_error(exc):
    from app import pixiv
    return json.dumps({'error': str(exc) if isinstance(exc, pixiv.PixivError) else '读取 Pixiv 列表失败，请重试',
                       'login_changed': isinstance(exc, pixiv.PixivLoginRequired)}, ensure_ascii=False)


def pixiv_verify_private(key, source):
    """选集可以开很久。提交时按原始来源重新验明本人，不能依赖上次翻页时的登录状态。"""
    from app import pixiv_lists
    from bridge_login import pixiv_revision, pixiv_result, private_ticket
    col = results.collection(key) or {}
    src = next((s for s in col.get('sources', []) if s['key'] == source), None) if col.get('platform') == 'Pixiv' else None
    try:
        revision = pixiv_revision()
        uid = pixiv_lists.verify_private(src, bridge._settings())
        with pixiv_result(revision):
            return json.dumps({'ticket': private_ticket(uid, verified=True)})
    except Exception as exc:  # noqa: BLE001
        return _pixiv_list_error(exc)


def collection_switch(key, source):
    """换来源。图文和视频投稿都只读首页，各自返回继续读取的位置。"""
    col = results.collection(key)
    if not col:
        return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
    from app import bili_lists
    try:
        snapshot = dict(col, sources=[dict(src) for src in col['sources']])
        if col.get('platform') == 'Pixiv':
            from app import pixiv_lists
            from bridge_login import pixiv_revision, pixiv_result
            if not any(src['key'] == source for src in snapshot['sources']):
                return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
            revision = pixiv_revision()
            entries = pixiv_lists.switch(snapshot, source, bridge._settings())
            with pixiv_result(revision):
                return json.dumps({'entries': entries, 'source': source, 'posts': _phone_posts(snapshot)}, ensure_ascii=False)
        entries = bili_lists.switch(snapshot, source, bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        if col.get('platform') == 'Pixiv':
            return _pixiv_list_error(e)
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'entries': entries, 'source': source, 'posts': _phone_posts(snapshot)}, ensure_ascii=False)


def collection_more(key, source, cursor, urls):
    """只返回增量。切换或停止前的请求即使晚到，也不能改写选集或推进页码。"""
    from app import bili_lists, collection
    col = results.collection(key) or {}
    if col.get('platform') == 'Pixiv':
        from app import pixiv_lists
        from bridge_login import pixiv_revision, pixiv_result
        src = next((x for x in col.get('sources', []) if x['key'] == source), None)
        if not src:
            return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
        try:
            revision = pixiv_revision()
            entries, state = pixiv_lists.post_page(src, json.loads(cursor), set(urls.splitlines()), bridge._settings())
            with pixiv_result(revision):
                return json.dumps({'entries': entries, 'posts': state}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return _pixiv_list_error(exc)
    src = next((s for s in col.get('sources', []) if s['key'] == source and s.get('kind') in (*bili_lists.POST_KINDS, '作者作品')), None)
    if not src:
        return json.dumps({'error': '列表已过期，请重新解析'}, ensure_ascii=False)
    try:
        entries, state = collection.post_page(src, json.loads(cursor), set(urls.splitlines()), proxy=bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'entries': entries, 'posts': state}, ensure_ascii=False)


@results.publishing
def bili_favorites():
    """「我的 B站 收藏夹」：自己的全部收藏夹（含私密）、收藏的合集、稍后再看。返回 {playlist} 或 {error}"""
    from app import bili_lists
    try:
        col = bili_lists.my_collection(bridge._settings().proxy)
    except Exception as e:  # noqa: BLE001
        return json.dumps({'error': _bili_error(e)}, ensure_ascii=False)
    return json.dumps({'playlist': _list_sheet(col)}, ensure_ascii=False)


def _is_full_video(e):
    """播放列表里的这一项已经是完整的视频（带着格式，或者本身就是视频文件地址）：直接当成解析结果，不用再解析一次。
    和电脑版 core.Parser 的判断一样：一条推文里的多个视频 / 动图、抖音图集等是这样；YouTube 播放列表、频道里只有地址"""
    return bool(e.get('formats') or (e.get('url') and e.get('_type', 'video') == 'video'))


def _playlist_result(raw_info, url, s, logger, keep=None):
    """yt-dlp 给的是一组视频时：完整的视频直接变成解析结果 {videos: […]}（以前这种会弹出一个点了也解析不出来的选集），
    只有地址的那些才弹选集 {playlist: …}。keep：见 parse。还要弹选集的不留，每次都重新读"""
    from app import collection
    entries, count = collection.playlist_items(raw_info)
    full = [e for e in entries if _is_full_video(e)]
    refs = [e for e in entries if not _is_full_video(e)]
    full = [bridge._core.yt().YoutubeDL.sanitize_info(e, True) for e in full]
    if keep and full and not refs:
        keep([(info, logger.locked_formats) for info in full])
    videos, first_error = [], None
    for info in full:
        r = bridge._video_result(info, url, s, logger, probe=False)
        if 'error' in r:
            first_error = first_error or r
        else:
            videos.append(r)
    col = collection.from_playlist(dict(raw_info, entries=refs), original_count=count) if refs else None
    if col:
        col['platform'] = bridge._core.platform_name(raw_info)
        _list_record(col, url)
        if col.get('posts'):
            return {'playlist': _list_sheet(col)}
        col['label'], col['summary'] = collection.kind_label(col), collection.summary(col)
    out = {}
    if videos:
        out['videos'] = videos
    if col:
        out['playlist'] = col
    return out or first_error or {'error': '播放列表是空的'}


def _video_result(info, url, s, logger, probe=True, private=False, done=None):
    """一个视频（已经 sanitize 过的 info）→ 交给界面的解析结果（dict），并记一条解析记录。done(所属的合集)：都查好了，交给界面以前叫一次"""
    core = bridge._core
    if info.get('is_live'):         # 手机上的 FFmpeg 不联网、只会换封装：直播录不了
        return {'error': '正在直播的在手机上录不了：等直播结束、有了回放再下载，或者用电脑版录（边播边录，存成 MP4）'}
    info, options = bridge._phone_options(info)
    if core.needs_hdr(info, options, bridge._show_hdr):
        return {'error': '这个视频只有 HDR / 杜比视界版本：在「下载选项」里打开「显示 HDR / 杜比视界版本」后可以下载'}
    if not options:
        return {'error': '这个视频的格式手机版暂时处理不了'}
    col = None
    if probe:
        from app import collection
        col = collection.probe(info, url, lambda u: core.Parser._flat(u, s))
    if done:
        done(col)
    return _shown(info, options, url, col or None, logger.locked_formats, private)


def _shown(info, options, url, col, locked, private=False):
    """登记好这一个视频，记一条解析记录，返回卡片上要的东西"""
    core = bridge._core
    from app.history import video_key
    key = results.remember((info, options), col)
    try:
        dur = int(round(info.get('duration') or 0))
        length = (f'{dur // 3600}:{dur // 60 % 60:02d}:{dur % 60:02d}' if dur >= 3600 else f'{dur // 60:02d}:{dur % 60:02d}') \
            if dur else ''
        if not private:
            bridge._history.add_parse('video', video_key(info), info.get('title') or url, core.platform_name(info),
                               info.get('uploader') or info.get('channel') or '', info.get('webpage_url') or url,
                               core.short_summary(info, options, length))
    except Exception:  # noqa: BLE001 - 记不上历史不影响解析
        pass
    return _video_card(key, info, options, url, col, locked, private)


def _video_card(key, info, options, url, col, locked, private=False):
    """解析好的一个视频 → 卡片上要的东西。存着的读回来也用它，所以这里不联网、不记历史"""
    core = bridge._core
    from app import explain, pixiv_novel
    from app.history import video_key
    human, autos = ([], []) if core.is_novel(info) else core.pick_subtitles(info, 'zh_orig')
    subs = [core.sub_name(x) for x in human] + [core.sub_name(x, True) for x in autos]
    hist = []
    try:
        hist = [{'id': h['id'], 'quality': h['quality'], 'uri': h['filepath'], 'ts': h['ts']}
                for h in bridge._history.lookup(info, options)]
    except Exception:  # noqa: BLE001
        pass
    series = pixiv_novel.series_url(info)
    images = core.gallery_items(info) if core.is_gallery(info) else []
    notice = explain.offer(core.preview_note(info))
    return {
        **({'series_url': series} if series else {}),
        'key': key, 'video_key': video_key(info),
        'url': info.get('webpage_url') or url,
        'title': info.get('title') or info.get('id') or url,
        'platform': core.platform_name(info),
        'uploader': info.get('uploader') or info.get('channel') or '',
        'duration': info.get('duration') or 0,
        'thumbnail': '' if private else _cover_url(info),
        'locked': locked,
        'notice': notice, 'unseen': core.unseen(info), 'gate': core.gate(info),
        'subs': subs,
        'danmaku': core.has_danmaku(info),
        'comment_count': info.get('comment_count') or 0,
        'history': hist,
        'collection': _col_summary(col),
        'gallery': core.gallery_summary(info) if core.is_gallery(info) else '',      # 图文帖：「17 张图片」
        'novel': core.novel_summary(info) if core.is_novel(info) else '',
        # 图文帖的每张图：[第几张, 小图地址, 有没有实况, 原图地址]（卡片上的小缩略图、选图片的网格）
        'images': [[it['i'], it['thumb'], it['live'], it['url']] for it in images],
        'options': bridge._option_rows(info, options),
    }


@results.publishing
def complete_ks_live(key, original_url, text, confirmed=False):
    """只补这一张卡片。接口地址第一次只校验，展示两条地址后用户确认才查询。"""
    from app import ks_live
    info = results.video(key)[0]
    if not info or info.get('extractor_key') != 'KuaishouShare' or not info.get('vd_gallery'):
        return json.dumps({'error': '这张快手卡片已失效，请重新解析作品'})
    raw = text.strip().lstrip('\ufeff')
    share = ''
    try:
        if raw.lower().startswith('https://'):
            from app import ks_request
            raw, share = ks_request.validate(raw, ks_live.source_url(info, original_url))
            if not confirmed:
                return json.dumps({'endpoint': raw, 'share_url': share})
        new, added = ks_live.supplement(info, raw, share)
    except ValueError as exc:
        return json.dumps({'error': str(exc)})
    return _ks_card(key, original_url, new, added)


def ks_settings(endpoint=None, auto=False):
    """不传地址时只读。保存和清除都由用户单独确认，和登录、历史、卡片分开。"""
    from app import ks_service
    try:
        address, enabled = ks_service.load() if endpoint is None else ks_service.save(endpoint, auto)
    except ValueError as exc:
        return json.dumps({'error': str(exc)})
    return json.dumps({'endpoint': address, 'auto': enabled, 'defaultEndpoint': ks_service.default_endpoint()})


@results.publishing
def auto_ks_live(key, original_url, endpoint, stop):
    """只允许首页主动提交的那一批使用，不挂到共用的 parse、recall 或下载刷新逻辑。"""
    from app import ks_service
    info = results.video(key)[0]
    if (not endpoint or not info or info.get('extractor_key') != 'KuaishouShare' or info.get('vd_ks_supplemented')
            or not any(not (img.get('live') or {}).get('url') for img in info.get('vd_gallery') or ())
            or stop.stopped()):
        return '{}'
    new, added, note = ks_service.automatic(info, original_url, endpoint, stopped=stop.stopped)
    if stop.stopped():
        return '{}'
    return _ks_card(key, original_url, new, added) if added else json.dumps({'note': note})


def _ks_card(key, original_url, new, added):
    # 新 key 不影响已排队或正在下载的旧任务。清晰度适配会给格式字典打标记。
    if new.get('formats'):
        new['formats'] = [dict(f) for f in new['formats']]
    new, options = bridge._phone_options(new)
    col = results.collection(key)
    updated = results.remember((new, options), col)
    card = bridge._video_card(updated, new, options, original_url, col, '')
    return json.dumps(dict(card, added=added), ensure_ascii=False)


def _sniff_page(url, opts, note=None):
    """网页嗅探：先读网页源码，几秒就好；没有的话在后台打开网页播放一下，看播放器去请求哪些地址（见 page_sniff）。
    找到视频地址后带着这个网页的 Referer 再解析一次。
    返回 (解析结果, 是不是加了密的, 网页的标题)；找不到时解析结果是 None，网页打不开时标题是空的。"""
    from app import page_sniff
    title, locked, audio = '', False, False

    def stopped():
        return note is not None and not note.show('正在从网页里找视频…')

    def dynamic():
        if not bridge._page_watch:
            return '', [], False
        if note is None:
            return page_sniff.from_browser(bridge._page_watch(url), url, bridge._print)
        data = bridge._page_watch(url, note)
        return page_sniff.from_browser(data, url, bridge._print, stopped=stopped)

    for look in (lambda: (*page_sniff.sniff_static(url, log=bridge._print, stopped=stopped), False), dynamic):
        if stopped():
            raise InterruptedError
        try:
            name, found, drm = look()
        except Exception as e:  # noqa: BLE001 - 网页打不开、不让读
            print(f'网页嗅探：{type(e).__name__}')
            continue
        if stopped():
            raise InterruptedError
        info = bridge._first_video(found, name or title, opts)
        if info is not None:
            return info, False, name
        title = name or title
        locked = locked or drm or any(r.protected for r in found)
        audio = audio or page_sniff.audio_only(found)
    if audio and not locked:
        raise page_sniff.AudioOnly(page_sniff.AUDIO_NOTE)
    return None, locked, title


def _first_video(found, title, opts):
    """网页里找到的几个地址，第一个真的能解析的。同一个视频有好几个版本时，优先 H.264（手机合并、播放都更稳），其次有清晰度信息的"""
    from app import page_sniff, sniffer
    cands = [r for r in page_sniff.ordered(found) if not r.protected and not r.small]
    cands.sort(key=lambda r: r.codec == 'H.265')
    core = bridge._core
    # 同一路径仅画质不同的单文件可组成一张卡片。仍最多解析三个候选，不混入另一段视频。
    first = source = None
    for res in cands[:3]:
        if first and (res.kind != 'file' or not res.heights or sniffer.media_group(res.url) != source):
            continue
        o = dict(opts, http_headers=dict(res.headers))
        o.pop('extract_flat', None)
        try:
            with core.new_ydl(o) as ydl:
                info = core.tidy_live(core.name_hls_audio(ydl, ydl.sanitize_info(ydl.extract_info(res.url, download=False))), ydl)
        except Exception:  # noqa: BLE001
            continue
        if info.get('_type') == 'playlist':
            continue
        formats = bridge._formats(info)
        info = dict(info, title=title or res.host, id=res.stable_id(), webpage_url=res.page_url,
                    extractor_key='Generic', formats=formats)
        core._apply_sniff_hint(info, {'codec': res.codec, 'height': res.heights[0] if len(res.heights) == 1 else 0})
        if formats and all(f.get('vcodec') == 'none' for f in formats):
            res.mime = 'audio/unknown'
            continue
        if res.kind != 'file' or not res.heights or len(formats) != 1 or formats[0].get('fragments') or info.get('is_live'):
            if not first:
                return info
            continue
        height = res.heights[0]
        if not first:
            first, source = info, sniffer.media_group(res.url)
        elif not any(f.get('height') == height for f in first['formats']):
            first['formats'].append(dict(formats[0], format_id=f'sniff-{height}'))
    return first


def mark_unseen(key, why, page):
    """「再查一次」还是没查到，原来的结果留着：记下这一次说的是为什么（见 core.mark_unseen），返回卡片上换上的那句话。原来的不是没查全清晰度的，返回空的"""
    from app import explain
    core, info = bridge._core, results.video(key)[0]
    if not core.unseen(info):
        return ''
    core.mark_unseen(info, why, page)
    return explain.offer(core.preview_note(info))


def collection_entries(key):
    """选集窗口用：返回 {kind, title, current, entries:[{url,title,duration}]}（频道视频这类会在这时才去获取）。
    没读成的 {error}，网站要人机验证的还有 {site, page}：视频是解析好的，卡片上没有「去验证」"""
    col = results.collection(key)
    if not col:
        return json.dumps({'error': '没有找到这个合集'}, ensure_ascii=False)
    from app import collection, human_check

    def flat(u, quick=False):
        return bridge._core.Parser._flat(u, bridge._settings(), quick)
    if collection.outdated(col):
        collection.renew(col, results.video(key)[0], lambda u: flat(u, True))
    if col.get('entries') is None:
        try:
            collection.load_lazy(col, flat)
        except Exception as e:  # noqa: BLE001
            text = bridge._core.friendly_error(e)[0]
            site = human_check.asked(text, col['lazy'])
            return json.dumps({'error': text, 'site': site, 'page': site and human_check.page(site, col['lazy'])}, ensure_ascii=False)
    return json.dumps({'kind': col['kind'], 'title': col.get('title') or '', 'current': col.get('current', -1),
                       'entries': col['entries'], 'episodes': col.get('episodes') or 0}, ensure_ascii=False)


def _cover_url(info):
    url = info.get('thumbnail') or ''
    if not url:
        thumbs = [t for t in info.get('thumbnails') or [] if t.get('url')]
        url = thumbs[-1]['url'] if thumbs else ''
    if url.startswith('//'):
        url = 'https:' + url
    elif url.startswith('http://'):
        url = 'https://' + url[7:]
    return url


# 磁力链接交给网盘引擎（BT 种子）。它里面常带着没编码的 Tracker / 网页源地址（&tr=http://…），找视频链接前先去掉
_MAGNET_RE = re.compile(r'magnet:\?[^\s"\'<>，。；！？、（）【】《》「」]+', re.I)


def extract_urls(text):
    return json.dumps(bridge._core.extract_urls(_MAGNET_RE.sub(' ', text or '')))


def unwrap_links(text):
    """迅雷链接、只有特征码的磁力先还原成普通链接（见 core.unwrap_links）"""
    return bridge._core.unwrap_links(text)


def no_link_reason(text):
    return bridge._core.no_link_reason(text)


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
