"""排队选择、下载、续传与重试。"""
import json
import os
import re
import threading
import time
from contextlib import suppress
import parse_results as results
from parse_results import _choice


# 下到一半停下来的（暂停、流量保护、一直连不上）：临时文件夹 → (在下第几个候选, 跳过了哪几片)。接着下时从这里继续
_halfway = {}


def download(key, index, out_dir, callback, want_subs=True, pick=''):
    """下载这次解析中选定的各条流到 out_dir（需要时再下字幕）。
    pick：图文帖只下这几张（「1,3,7」，第几张从 1 起；空 = 全部）

    callback（Kotlin 对象）需要有：
      on_progress(done_bytes: long, total_bytes: long, speed: long, stage: str)
      is_cancelled() -> bool
    抖音和重启恢复的任务固定所选档位。其他视频失败时优先换同清晰度的下载方式，再降一档。
    返回 JSON：{files, subs, title, tag, index, fallback, ext, nodes, note} 或 {error}
      tag / index：实际下载的格式；fallback：换了格式时，原来选的清晰度；note：要告诉用户的话（「服务器上缺了 2 小段视频…」）
    """
    from app import fastdl, human_check
    from bridge_resume import GONE
    core = bridge._core
    callback = _SafeCallback(callback)
    info, options, index = results.selection(key, index)
    if not info:
        return json.dumps({'error': '所选格式已失效，请重新解析'}, ensure_ascii=False)
    opt = options[index]
    if opt.convert == 'photo_movie' and not info.get('vd_photo_movie'):
        return json.dumps({'error': GONE}, ensure_ascii=False)
    os.makedirs(out_dir, exist_ok=True)
    if info.get('extractor_key') == 'FanqieNovel':
        return _fanqie_download(info, opt, index, out_dir, callback)
    if info.get('extractor_key') in ('Pixiv', 'PixivNovel'):
        return _pixiv_download(key, info, opt, index, out_dir, callback, pick)
    if opt.kind == 'gallery':
        from bridge_history import gallery_record_tag
        chosen = tuple(int(x) for x in str(pick or '').split(',') if x.strip().isdigit()) or None
        try:
            files, numbers = _download_gallery(info, opt, out_dir, callback, chosen, renew=lambda: _refresh_gallery(key, callback))
        except _Cancelled:
            return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            return json.dumps({'error': core.friendly_error(e)[0]}, ensure_ascii=False)
        return json.dumps({**results.file_info(info), 'files': files, 'numbers': numbers, 'gallery': True,
                           'subs': [], 'title': info.get('title') or info.get('id'), 'note': callback.extra_note,
                           'tag': gallery_record_tag(info, opt, numbers, {i for i, path in zip(numbers, files) if path.endswith('.MP.jpg')}),
                           'index': index, 'choice': _choice(opt),
                           'fallback': '', 'nodes': [],
                           'ext': os.path.splitext(files[0])[1].lstrip('.') or 'jpg',
                           'count': len(info.get('vd_gallery') or []),     # 帖子里一共几张
                           'images': len(set(numbers))},
                          ensure_ascii=False)
    cands = [opt] if _fixed_quality(info) else [opt] + _fallback_options(options, opt)
    left = _halfway.pop(out_dir, None)
    i, frag = left if left and _half_done(out_dir) else (0, core.fragfix.FragState())       # 分片下载里哪几片下不下来，见 app/fragfix.py
    renew = frag.can_skip() and frag.waited
    first_error = None          # 换了别的清晰度也都不行时，告诉用户的是最先选的那个为什么不行
    reparsed = 0
    got = -1                    # 一共下到过多少。又下到了新的数据，下面这几个就重新算：
    idle = tries = stuck = since = 0        # 重新解析过几次；连不上、等了几次；其中网络是好的有几次；从什么时候开始的
    speeds = {}                 # 各个下载节点测出来的速度（B站）
    while i < len(cands):
        cand = cands[i]
        try:
            if callback.is_cancelled():
                raise _Cancelled()
            if renew:
                renew = ''
                raise core.yt().DownloadError(frag.waited)          # 上次停下来就是因为它：不拿旧的地址去试，先重新要
            frag.next_round()
            files, nodes = bridge._download_option(info, cand, out_dir, callback, frag, plain=stuck > 1, known=speeds)
        except _Cancelled:
            _halfway[out_dir] = i, frag
            return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
        except fastdl.ChangedPart:
            return json.dumps({'error': '原来的进度无法核实，请确认后重新下载。', 'restart': True}, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            now = time.monotonic()
            if not isinstance(e, fastdl.Starved):
                speeds = {}             # 只是服务器一直不给剩下的数据，就不用再测一遍：每个节点要多用 1 MB 流量
            if callback.top > got:
                idle = 0 if callback.top else idle
                got, tries, stuck, since = callback.top, 0, 0, now
            why, gone = None, False         # 地址过期了，重新解析又没成功：为什么；是不是解析成功了，只是没给原来那一份
            changed = isinstance(e, fastdl.ChangedFile)
            expired = changed or isinstance(e, fastdl.ChangedStream) or _EXPIRED_RE.search(str(e))
            if (expired and not idle and reparsed < (1 if changed else 20)
                    and not (frag.over and tries)):         # 刚才去要新地址没连上，又说缺得太多：不再一遍遍去问
                if not core._sniffed(info):         # 从网页里找到的不去解析（见 _refresh_info）
                    callback.say('下载地址过期，重新解析')
                try:
                    new = bridge._refresh_info(key, cand, callback, True)
                except _Cancelled:
                    _halfway[out_dir] = i, frag
                    return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
                except Exception as x:  # noqa: BLE001
                    why, gone = x, str(x) == GONE
                    if human_check.asked(str(x), info.get('webpage_url')):          # 要用户自己去验证的，反复去问只会拦得更久。马上停下，下好的留着
                        _halfway[out_dir] = i, frag
                        first_error = x
                        break
                else:
                    idle, reparsed = 1, reparsed + 1
                    was, info = info, results.video(key)[0] or info      # 这个清晰度没有了的话，换别的清晰度也要用新地址
                    if new is not None:
                        continue            # 同一个格式用新地址再下：已经下了的部分留着，接着下
                    if info is not was and frag.can_skip():         # 解析成了，只是这次没有选的这一档
                        why, gone = core.yt().DownloadError(GONE), True
            if changed:         # 新地址还是对不上：不要当成断网一直等，也不要换画质、清掉原来的进度
                _halfway[out_dir] = i, frag
                first_error = why or e
                break
            short = frag.can_skip()
            if short and (not gone or frag.waited):
                continue                    # 就差几片一直下不下来：再来一轮，还是不行就跳过它们（和电脑版一样）。这次没给原来那一份的，过一会儿也许能下全：先停一回，点「重试」还是没给再跳
            half = _half_done(out_dir)
            # 换网络时地址失效，重新解析的这一下又没连上：别的清晰度的地址多半也失效了，等网络好了再来
            lost = why is not None and _try_later(why, half)
            if not gone and (lost or frag.offline or not frag.dead and _try_later(e, half)):         # 没给原来那一份的，网是好的，旧地址再试多少次也一样
                # 断网、换了网络（连回 Wi-Fi 时 VPN 往往还没连好）、服务器一时忙不过来：等一会儿接着下，已经下好的不重下。
                # 马上换别的清晰度也一样连不上，还会把已经下好的清掉（2026-12-12 在一加上碰到过：连回 Wi-Fi 后从头下）。
                # 网络是好的、就是这个清晰度的文件给不出来（下一个候选的服务器有回应）：连着几次都这样才换
                e = why if lost else e
                # （重新解析没连上时，已经下了一半的不换：HLS / DASH 问到的只是列表，列表给、分片不给的也有）
                stuck = stuck + 1 if not (lost and half) and _answers(info, cands[min(i + 1, len(cands) - 1)], callback, not lost) else 0
                if stuck < (5 if half else 3):
                    if now - since > bridge._NET_WAIT:
                        _halfway[out_dir] = i, frag         # 已经下好的留着，点「重试」接着下
                        first_error = e
                        break
                    callback.say(f'{core.retry_reason(str(e))}，等一会儿接着下' if 'HTTP Error' in str(e) else '网络没有反应，正在重新连接')
                    end = time.monotonic() + core._retry_sleep(tries)
                    while time.monotonic() < end and not callback.is_cancelled():
                        time.sleep(0.2)
                    tries += 1
                    continue
            elif why is not None and (_half_done(out_dir, 1 << 20) if gone and not (short and frag.few()) and i + 1 < len(cands) else half):
                # 网站不肯再给地址（YouTube 要验证「不是机器人」、登录失效了、这次没给原来那一份）：已经下好的留着，处理好了点「重试」接着下。
                # 没给原来那一份、又才下了一点点的，没有什么好留的：还有低一档的就换（只差几片的不换）
                if short:
                    frag.waited = str(e)
                # 低一档也刚开头就缺第一片或成批缺片，重试时再争取原来的画质。只差几片、已经下了不少、
                # 有分开的音轨（可能已下完一路）的，照旧接着下。
                try_original = (i > 0 and gone and len(cand.streams) == 1 and frag.dead
                                and not frag.few() and not _half_done(out_dir, 1 << 20))
                if not try_original:
                    _halfway[out_dir] = i, frag
                first_error = why
                break
            if half and i + 1 < len(cands) and not _answers(info, cands[i + 1], callback, False):
                _halfway[out_dir] = i, frag         # 下一档也给不出来：换了也是白换，已经下好的留着
                first_error = first_error or why or e
                break
            idle = 1 if why is not None else idle       # 别的清晰度不用再去解析一遍
            first_error = first_error or why or e
            if len(cands) == 1:
                _halfway[out_dir] = i, frag
            i += 1
            if i < len(cands):
                _clear_dir(out_dir)
                callback.restart(f'换成 {cands[i].tag} 重试')
                frag, got, tries, stuck, speeds = core.fragfix.FragState(), -1, 0, 0, {}
            continue
        if info.get('extractor_key') == 'Twitter':
            from app import extractors
            for f in files:
                if f.lower().endswith('.mp4'):
                    extractors.fix_mp4_ctts(f)          # X 的文件有一处格式错误，安卓系统整个文件都不认
        untagged = '' if cand.convert == 'mp3' else _tag_song(files[0], info, cand)
        # 只存声音的不下字幕；歌曲的歌词要（core.LYRICS）
        want = want_subs and (cand.kind == 'video' or core.LYRICS in (info.get('subtitles') or {}))
        subs = bridge._download_subs(info, cand, out_dir, callback, sum(os.path.getsize(f) for f in files)) if want else []
        ext = os.path.splitext(files[0].removesuffix('.part'))[1].lstrip('.') if len(files) == 1 else bridge._merged_ext(info, cand)
        return json.dumps({**results.file_info(info), 'files': files, 'subs': subs, 'title': info.get('title') or info.get('id'),
                           'tag': cand.tag, 'index': options.index(cand), 'choice': _choice(cand),
                           'fallback': opt.tag if cand is not opt else '',
                           'note': '；'.join(filter(None, (frag.note(info.get('duration')), untagged, callback.extra_note))),
                           'ext': ext or 'mp4', 'nodes': nodes, 'extractAudio': cand.convert == 'm4a',
                           'convertMp3': cand.convert == 'mp3', 'cover': bool(bridge._cover_url(info)),
                           'photoMovie': cand.convert == 'photo_movie',
                           **({'gif': cand.limit} if cand.convert == 'gif' else {})}, ensure_ascii=False)
    return json.dumps({'error': core.friendly_error(first_error, info.get('webpage_url'))[0]}, ensure_ascii=False)


def _book_progress(callback, *, fanqie=False):
    def say(done, total, more=''):
        stage = f'已读取 {int(done)}/{total} 章' + (more and f' · {more}')
        if fanqie and more and done in (0, total):
            stage = more
        callback.on_progress(done * 1000, total * 1000, 0, stage)
    return say


def _fanqie_download(info, opt, index, out_dir, callback):
    from app import fanqie
    from bridge_login import _cookie_path
    import tempfile
    tmp = None
    try:
        cache = fanqie.ChapterCache(workspace=out_dir) if info['vd_novel']['kind'] == 'series' else None
        with tempfile.NamedTemporaryFile(mode='wb', suffix=f'.{opt.format}.part', dir=out_dir, delete=False) as file:
            tmp = file.name
            _, note = fanqie.save(bridge._settings(), info, file, opt.format, cache=cache,
                                  cookie_path=_cookie_path(fanqie.DOMAIN), should_stop=callback.is_cancelled,
                                  progress=_book_progress(callback, fanqie=True))
        if callback.is_cancelled():
            raise InterruptedError
        path = tmp.removesuffix('.part')
        os.replace(tmp, path)
        tmp = None
        core = bridge._core
        return json.dumps(dict(results.file_info(info), title=info['title'], tag=opt.tag, label=opt.label,
                               index=index, choice=_choice(opt), fallback='', nodes=[], subs=[], cover=False,
                               novel=core.novel_summary(info), note=note, notice=core.preview_note(info),
                               options=bridge._option_rows(info, core.build_options(info)), ext=opt.format,
                               files=[path]), ensure_ascii=False)
    except InterruptedError:
        return json.dumps(dict(error='已取消', cancelled=True))
    except fanqie.FanqieError as exc:
        return json.dumps(dict(error=str(exc), verifyPage=exc.verify_page), ensure_ascii=False)
    finally:
        if tmp:
            with suppress(OSError):
                os.remove(tmp)


def _pixiv_download(key, info, opt, index, out_dir, callback, pick):
    """会话只在下载时持有，不把身份、正文或带权限的链接交给任务快照。"""
    from app import pixiv, pixiv_novel
    from bridge_login import pixiv_revision, pixiv_result
    import tempfile
    tmp = None
    revision = pixiv_revision()

    def stopped():
        return callback.is_cancelled() or pixiv_revision() != revision

    try:
        if stopped():
            raise _Cancelled()
        with pixiv.PixivClient(bridge._settings(), should_stop=stopped) as client:
            if stopped():
                raise _Cancelled()
            if not client.uid or client.uid != info.get('vd_pixiv_uid'):
                raise pixiv.PixivLoginRequired('Pixiv 登录账号已更换，请重新解析作品')
            result = dict(results.file_info(info), title=info.get('title') or info['id'], tag=opt.tag, index=index,
                          choice=_choice(opt), fallback='', nodes=[], subs=[], cover=False)
            if opt.kind == 'text' and info.get('vd_novel'):
                with tempfile.NamedTemporaryFile(mode='wb', suffix=f'.{opt.format}.part', dir=out_dir, delete=False) as file:
                    tmp = file.name
                    skipped, note = pixiv_novel.save(client, info, file, opt.format, should_stop=stopped, progress=_book_progress(callback))
                    if not file.tell():
                        raise pixiv.PixivError('Pixiv 没有返回小说正文，请重新解析')
                    core = bridge._core
                    # 和解析时看到的可能差几章：文件名、卡片和记录都按这一次实际存下的写
                    fresh = core.novel_saved(info, skipped)
                    options = core.build_options(fresh)
                    if fresh is not info:
                        results.refresh(key, fresh, options)
                    now = next(o for o in options if o.format == opt.format)
                    result.update(tag=now.tag, label=now.label, novel=core.novel_summary(fresh), note=note,
                                  notice=core.preview_note(fresh), options=bridge._option_rows(fresh, options), ext=opt.format)
                if callback.is_cancelled():
                    raise _Cancelled()
            elif opt.kind == 'gallery' and info.get('vd_gallery'):
                from bridge_history import pixiv_gallery_tag
                count = len(info['vd_gallery'])
                chosen = tuple(int(x) for x in str(pick).split(',')) if pick else None
                if chosen and (len(set(chosen)) != len(chosen) or any(not 1 <= i <= count for i in chosen)):
                    raise pixiv.PixivError('勾选的页码有变化，请重新解析作品')
                files, numbers = _download_gallery(info, opt, out_dir, callback, chosen, client.ydl, stopped)
                result.update(files=files, numbers=numbers, gallery=True, pixiv_id=info['id'], count=count,
                              tag=pixiv_gallery_tag(opt.tag, count, numbers), images=len(files), note=callback.extra_note,
                              ext=os.path.splitext(files[0])[1].lstrip('.'))
            else:
                raise pixiv.PixivError('Pixiv 作品格式有变化，请重新解析')
        with pixiv_result(revision):
            if tmp:
                path = tmp.removesuffix('.part')
                os.replace(tmp, path)
                tmp = None
                result['files'] = [path]
            return json.dumps(result, ensure_ascii=False)
    except Exception as exc:  # noqa: BLE001 - 网络或文件错误可能带有临时地址
        if pixiv_revision() != revision or isinstance(exc, pixiv.PixivLoginRequired):
            return json.dumps({'error': 'Pixiv 登录信息已更改，请重新登录或解析', 'login_changed': True}, ensure_ascii=False)
        if callback.is_cancelled() or isinstance(exc, (_Cancelled, InterruptedError)):
            return json.dumps({'error': '已取消', 'cancelled': True}, ensure_ascii=False)
        if isinstance(exc, pixiv.PixivError):
            return json.dumps({'error': str(exc)}, ensure_ascii=False)
        return json.dumps({'error': 'Pixiv 下载失败，请检查网络和可用空间后重试'}, ensure_ascii=False)
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def tag_mp3(key, path):
    """转成 MP3 之后再写歌名和歌词，不去改用于续传的源文件。"""
    from app import song_tags
    info, _ = results.video(key)
    if tags := song_tags.of(info):
        try:
            song_tags.write(path, tags)
        except Exception:  # noqa: BLE001 - 标签失败不影响播放
            return song_tags.FAILED
    return ''


def _tag_song(path, info, opt):
    """歌名、歌词写进歌曲文件（app/song_tags.py）。返回要告诉用户的话
    写过以后文件变了，「下完了」的凭据跟着重记：不然存进手机时出了错，点「重试」会当成文件被人动过，不肯接着用"""
    from app import song_tags
    from bridge_resume import remember_completed
    if not (tags := song_tags.of(info)):
        return ''
    try:
        song_tags.write(path, tags)
        if os.path.lexists(path + '.vdready'):
            os.remove(path + '.vdready')
            fid = opt.streams[0][0]
            remember_completed(path, info, next(f for f in info['formats'] if f.get('format_id') == fid), fid)
    except Exception:  # noqa: BLE001 - 怎么写不了都一样：歌已经下好了，不能因为这个算失败
        return song_tags.FAILED
    return ''


def _fixed_quality(info):
    return info.get('extractor_key') == 'DouyinShare' or info.get('_vd_restored')


class _Cancelled(Exception):
    pass



def _try_later(e, half=True):
    """等一会儿可能就好的：断网、连不上、传到一半断开、服务器一时忙不过来（5xx、429）。服务器明确拒绝的、不支持分段的不算。
    half：已经下了一部分（这时候证书不对，多半是连上了要登录的公共 Wi-Fi）"""
    from app import fastdl
    from yt_dlp.networking.exceptions import CertificateVerifyError, HTTPError, TransportError
    for _ in range(12):         # 从外往里看，第一个说得清的为准：再里面的可能是之前的另一个错（在处理 403 的时候又断网了）
        if e is None or isinstance(e, (fastdl.RangeUnsupported, fastdl.ChangedFile)):
            return False
        code = e.status if isinstance(e, HTTPError) else int((re.search(r'HTTP Error (\d{3})', str(e)) or (0, 0))[1])
        if code:
            return code >= 500 or code == 429
        if isinstance(e, CertificateVerifyError):
            return half
        # yt-dlp 自己重试完了报的错里没有原来的异常，只有一句「Giving up after 10 retries」
        if isinstance(e, (TransportError, fastdl.DownloadFailed, ConnectionError, TimeoutError)) or 'Giving up after' in str(e):
            return True
        inner = getattr(e, 'exc_info', None)        # yt-dlp 的 DownloadError：真正的原因在这里面
        e = e.__cause__ or (inner[1] if isinstance(inner, tuple) and len(inner) > 1 else None) or e.__context__
    return False


def _answers(info, opt, callback, refused=True):
    """网络是不是通的：问一下这个格式的地址，服务器有回应就算；公共 Wi-Fi 的登录网页、服务器出错（5xx，或者只回一句话）不算。
    refused：明确拒绝的（403 之类）算不算有回应"""
    from app import fastdl
    from yt_dlp.networking.exceptions import HTTPError
    core = bridge._core
    f = next((f for f in info.get('formats') or [] if opt.streams and f.get('format_id') == opt.streams[0][0]), {})
    url = f.get('url') or f.get('manifest_url')
    if not url:
        return False
    try:
        with core.new_ydl(dict(core.base_options(bridge._settings(), core._Logger()), socket_timeout=10)) as ydl:
            # 不写 Range：有的服务器看到它就断开，那样的要换成单连接才下得动（plain）
            r = fastdl.connect(core.ydl_opener(ydl), url, _headers(info, f), callback.is_cancelled)
            # 疑似网页登录时还要读正文，这一步也可能一直没响应。
            with fastdl.InterruptibleResponse(r, callback.is_cancelled) as reader:
                return not fastdl.got_page(reader, _is_direct(f))       # 不是直链的，问到的是列表，本来就是文字
    except HTTPError as e:
        return refused and e.status < 500 and e.status != 429
    except Exception:  # noqa: BLE001 - 连不上；点了取消的，回到上面马上就停
        return False


def _half_done(out_dir, over=0):
    """临时文件夹里有没有已经下好的数据，超过 over 字节才算（多连接下载的文件一开始就是完整大小，要看进度文件）"""
    from app import fastdl
    names, size = os.listdir(out_dir) if os.path.isdir(out_dir) else [], 0
    for n in names:
        if n == '.job-owner' or n.endswith('.vdready'):
            continue
        p = os.path.join(out_dir, n)
        if n + '.vdstate' in names:
            size += fastdl.saved_progress(p, p + '.vdstate')[0]
        elif not n.endswith(('.vdstate', '.tmp', '.ytdl')) and os.path.isfile(p):
            size += os.path.getsize(p)
    return size > over


def _on_disk(fid, out_dir):
    """这一路已经下好了多少字节：接着下时，还没连上之前也要照原来的进度显示"""
    from app import fastdl
    names = os.listdir(out_dir) if os.path.isdir(out_dir) else []
    size = 0
    for n in names:
        p = os.path.join(out_dir, n)
        if any(f'.{x}.' in n for x in {str(fid), _safe_fid(fid)}) and not n.endswith(('.vdstate', '.vdready', '.tmp', '.ytdl')):
            size += fastdl.saved_progress(p, p + '.vdstate')[0] if n + '.vdstate' in names else os.path.getsize(p)
    return size


# 下载地址过期（多半是 403 / 404 / 410，也有回 400、401 的，有的网站改成给一个网页）：暂停后隔很久（比如等连上 Wi-Fi）再继续时最常见。超时、续传的位置不对、太频繁的不是
_EXPIRED_RE = re.compile(r'HTTP Error 4(?!08|16|29)\d\d|(?<!certificate has )expired|收到的是一个网页|分片和上次的对不上|缺了太多段视频', re.I)


def _parse_again(old, callback, opt=None):
    """又问了一次网站：早先留着的解析结果（parse_cache）对不上了，不要了"""
    from app import explain, fastdl
    from app.history import video_key
    core = bridge._core
    o = dict(core.base_options(bridge._settings(), core._Logger()), vd_want=core.wanted(old, opt) if opt else {}, vd_reparse_stop=callback.is_cancelled,
             writesubtitles=True)           # 和解析时一样把字幕列表也取回来（不会下载）
    url = old.get('webpage_url') or old.get('original_url')
    try:
        got = fastdl.cancellable(lambda: core.extract(o, url, again=lambda _text: not callback.is_cancelled()), callback.is_cancelled)
    except fastdl.Cancelled:
        raise
    except Exception as e:  # noqa: BLE001
        msg, raw = core.friendly_error(e, url)
        if not explain.passing(explain.Why(msg), raw):
            bridge.drop_parsed([url])
        raise
    bridge.drop_parsed([url])
    return core.yt().YoutubeDL.sanitize_info(core.same_one(got, video_key(old), old, opt), True)


def _refresh_gallery(key, callback):
    """图片的地址过期了：重新解析一次，存回 _infos。返回新的，张数和原来不一样的照样返回，由 core.renewed_files 去说"""
    from app import fastdl
    old, options = results.video(key)
    try:
        new = _parse_again(old, callback)
    except fastdl.Cancelled:
        raise _Cancelled() from None
    if len(new.get('vd_gallery') or ()) == len(old['vd_gallery']):
        new, _ = bridge._phone_options(new)
        with _merging:
            old, options = results.video(key)
            if old:
                _merge(old, new)
                results.refresh(key, new, options)
    return new


_merging = threading.Lock()


def _merge(old, new):
    """重新解析出来的 new 接在原来的 old 后面用。标题、ID 这些不变，文件名才不变，能接着已经下了一半的文件下；界面上列着的各档还照原来的，
    new 里没有的留着旧的：选项还能点，再过期时再解析一次，说不定又有了。返回这次有新地址的是哪几档"""
    core = bridge._core
    if core.is_gallery(old):
        if len(new.get('vd_gallery') or ()) == len(old['vd_gallery']):
            core.keep_lives(old, new)
        else:
            new['vd_gallery'] = old['vd_gallery']       # 图片改过了，这次又只要声音：界面上还是原来那几张
    if old.get('extractor_key') == 'DouyinShare':   # 照文件认：名字一样的不一定还是那一份（配乐都叫 music，这次给的也许是 MP3）
        given = core.renewed_formats(old, new)
    else:                                           # 别的网站，格式 ID 是网站给的，不会变
        given = {f.get('format_id') for f in new['formats']}
    new.update({k: old[k] for k in core._IDENTITY_KEYS if k in old})
    have = {f.get('format_id') for f in new['formats']}
    new['formats'] += [f for f in old.get('formats') or [] if f.get('format_id') not in have]
    return given


def _refresh_info(key, opt, callback, strict=False):
    """下载地址过期：用原网址重新解析，换上新的下载地址（和电脑版 core 的 _reparse 一样），存回 _infos（见 _merge）。
    选项的列表不变，界面上记着的序号照样能用。这个格式在新的解析结果里还在就返回新 info，没有了、解析不了返回 None。
    strict：没解析成时抛出原因（断网，还是网站不给；只能接着下原来那一份的，这次没给也是），点了取消抛 _Cancelled"""
    core = bridge._core
    from app import fastdl
    old = results.video(key)[0]
    if not (old and (old.get('webpage_url') or old.get('original_url'))):
        return None
    try:
        if core._sniffed(old):              # 从网页里找到的：拿网页的地址重新解析，给的是网页上别的视频（和电脑版一样不去解析）
            raise core.yt().DownloadError('下载地址可能已经过期，请重新解析一次再下载')
        new = _parse_again(old, callback, opt)
        if new.get('_type') == 'playlist' or new.get('is_live') or not (new.get('formats') or new.get('url')):         # 直播在手机上录不了
            return None
        new, choices = bridge._phone_options(new)
        if getattr(opt, 'convert', '') == 'photo_movie':
            # 图集也叫 gallery / music。只核对编号会把第一张图和另一篇的声音合在一起。
            if old.get('id') != new.get('id') or not any(o.selection == opt.selection for o in choices):
                return None
        core.same_song(old, new)
        with _merging:
            old, options = results.video(key)       # 等着解析的时候，同一张卡片的别的任务也许先换过了：接在现在这份后面
            if not old:                             # 卡片不要了
                return None
            fixed = _fixed_quality(old) or old.get('vd_single') or new.get('vd_single')
            if fixed:
                from app.history import video_key
                from bridge_resume import GONE, _signature
                new['_vd_restored'] = old.get('_vd_restored', False)
                # 这次的列表里不一定还列着它：看的是作品是不是那一个，那几条流还在不在、变没变
                kept = video_key(new) == video_key(old) and (old.get('extractor_key') == 'DouyinShare' or _signature(new, opt) == _signature(old, opt))
            given = {fid for fid, _ in opt.streams} <= _merge(old, new)
            if fixed and not (given and kept):
                core.need_verify(new)
                raise core.yt().DownloadError(GONE)
            return new if results.refresh(key, new, options) and given else None
    except fastdl.Cancelled:
        if strict:
            raise _Cancelled() from None
        return None
    except Exception:  # noqa: BLE001
        if strict:
            raise
        return None


def _download_gallery(info, opt, out_dir, callback, pick=None, pixiv_ydl=None, should_stop=None, renew=None):
    """图文：几张图同时下到 out_dir（「标题_01.jpg」…，实况视频和它那张图同名；帖子只有一张图时就叫「标题.jpg」）。
    pick：只下这几张（保留原来的序号）。renew()：地址过期了，重新解析一次（_refresh_gallery）。
    扩展名按文件真实格式纠正（core.fetch_file）。返回文件列表；取消抛 _Cancelled，有文件下载失败抛第一个错误。"""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from app.core.gallery import save_parts

    from yt_dlp.utils import sanitize_filename
    core = bridge._core
    should_stop = should_stop or callback.is_cancelled
    compressed = opt.format.endswith('+compressed')
    images, videos, motion = save_parts(opt.format)
    # Pixiv 只允许经过账号、作品、页码校验的原图。要压缩的也先按原来的规则拿到图片。
    use_small = compressed and pixiv_ydl is None
    jobs = core.gallery_files(info, videos or motion, pick, bridge._codec_pref, compressed=use_small)
    if videos and not (images or motion):
        # 只选视频时，静图页直接跳过，不请求图片或配乐。
        jobs = [job for job in jobs if job[4]]
        if not jobs:
            raise ValueError('所选图片没有实况视频，请重新选图或改存图片')
    if not jobs:
        raise RuntimeError('这个图文里没有找到图片')
    if pixiv_ydl is not None:
        from app import pixiv
        jobs = pixiv.checked_pages(pixiv_ydl, info, jobs)
    title = info.get('title') or info.get('id') or 'image'
    short = sanitize_filename(title)[:40].strip(' .') or 'image'
    total = len(info.get('vd_gallery') or []) or len(jobs)
    width = max(2, len(str(total)))
    # 只为平台有压缩版的图片记录原图备选。过期后逐项更新，已下好的仍按各自实际使用的来源处理。
    originals = {}

    def remember_originals(source, todo):
        if not use_small:
            return
        raw = {j[0]: j for j in core.gallery_files(source, False, pick, bridge._codec_pref)}
        for ix in todo:
            number, urls, _, _, live = jobs[ix]
            if not live and raw[number][1][0] != urls[0]:
                originals[ix] = raw[number]
            else:
                originals.pop(ix, None)

    n = len(jobs)
    remember_originals(info, range(n))
    lock = threading.Lock()
    got = {'bytes': 0, 'done': 0, 'last': 0.0}
    results = [None] * n
    t0 = time.monotonic()

    def report(force=False):
        now = time.monotonic()
        if not force and now - got['last'] < 0.3:
            return
        got['last'] = now
        total = got['bytes'] * n // got['done'] if got['done'] else 0      # 按已下好的平均大小估算
        callback.on_progress(got['bytes'], total, got['bytes'] / max(now - t0, 0.5), f'{got["done"]}/{n} 个文件')

    def on_bytes(k):
        with lock:
            got['bytes'] += k
        report()

    with (nullcontext(pixiv_ydl) if pixiv_ydl is not None else core.new_ydl(
            dict(core.base_options(bridge._settings(), core._Logger()), vd_cancel_http=callback.is_cancelled))) as ydl:
        def one(i):
            idx, urls, headers, ext, live = jobs[i]
            if ext not in (core.VIDEO_EXTS if live else core.IMAGE_EXTS):
                ext = 'mp4' if live else 'jpg'
            name = f'{short}.{ext}' if n == 1 and total == 1 else f'{short}_{idx:0{width}d}.{ext}'
            _size, final = core.fetch_file(ydl, urls, headers, os.path.join(out_dir, name), on_bytes, should_stop)
            with lock:
                got['done'] += 1
                results[i] = final
            report(force=True)

        def rest(todo):
            """下这几个。返回没下成的：[(第几个, 为什么)]"""
            left = []
            with ThreadPoolExecutor(max_workers=4) as pool:
                for i, fut in [(i, pool.submit(one, i)) for i in todo]:
                    try:
                        fut.result()
                    except core._Stopped:
                        pass
                    except Exception as e:  # noqa: BLE001 - 一张失败不影响别的，最后报第一个错误
                        left.append((i, e))
            return left

        report(force=True)
        left = rest(range(n))
        if renew and info.get('webpage_url') and not should_stop() and any(_EXPIRED_RE.search(str(e)) for _, e in left):
            callback.say('下载地址过期，重新解析')
            fresh = renew()
            for (i, _), job in zip(left, core.renewed_files(info, fresh, [jobs[i] for i, _ in left], bridge._codec_pref,
                                                          compressed=use_small)):
                jobs[i] = job
            remember_originals(fresh, [i for i, _ in left])
            left = rest([i for i, _ in left])
        if originals and left and not should_stop():
            # 平台的压缩版取不到，改用同页原图在手机上压缩。原图请求不沿用压缩版的请求头。
            retry = [i for i, e in left if i in originals and not isinstance(e, PermissionError)]
            for i in retry:
                jobs[i] = originals.pop(i)
            if retry:
                left = [(i, e) for i, e in left if i not in retry] + rest(retry)
        errors = [e for _, e in left]
    if should_stop() or (not errors and None in results):
        raise _Cancelled()
    if errors:
        raise errors[0]
    local = {j[0] for i, j in enumerate(jobs) if compressed and not j[4] and i not in originals}
    notes = []
    if motion:
        numbers = []
        results = _join_motion(jobs, results, numbers, local, should_stop, keep_image=images, keep_video=videos,
                               remux=getattr(callback, 'remux_motion', None))
        split = sum(job[4] for job in jobs) - sum(path.endswith('.MP.jpg') for path in results)
        if split:
            notes.append(f'{split} 组实况无法安全合成动态照片，已分开保存图片和视频')
    else:
        numbers = [job[0] for job in jobs]
    if local:
        # 合成成功的动态照片必须保持 JPEG + 视频结构。其余静态图片才转成 WebP。
        for i, (path, number) in enumerate(zip(results, numbers)):
            if should_stop():
                raise _Cancelled()
            if number in local and not path.endswith('.MP.jpg') and os.path.splitext(path)[1][1:] in core.IMAGE_EXTS:
                callback.on_progress(got['bytes'], got['bytes'], 0, f'压缩图片 {i + 1}/{len(results)}')
                results[i] = _compact_image(path)
                if results[i] != path:
                    local.discard(number)
                    # 已经完成压缩并检查大小，只留一份任务文件。图集页数多时也不会让缓存翻倍。
                    os.remove(path)
        if local:
            notes.append(f'{len(local)} 张图片保留原图，压缩后没有更小或无法安全转换')
    if notes:
        callback.extra_note = '。'.join(notes)
    if should_stop():
        raise _Cancelled()
    return results, numbers


def _phone_brand():
    """手机品牌：各家相册认的动态照片标记不一样"""
    try:
        from android.os import Build
        return Build.MANUFACTURER or Build.BRAND or ''
    except ImportError:         # 在电脑上跑测试
        return ''


def _encode_image(src, dest, jpeg, compact):
    """安卓的 ImageDecoder 负责处理 EXIF 方向，缩放时直接解码到目标尺寸。"""
    try:
        from java import jclass
        return jclass('com.videodl.app.GalleryImages').encode(src, dest, jpeg, compact)
    except Exception:  # noqa: BLE001 - 旧系统解码器、Java 桥接不可用或桌面离线测试
        return False


def _compact_image(path, *, jpeg=False, compact=True):
    """只替换本次在私有目录里生成的副本。压缩不划算、解不了或写一半失败都用原图。"""
    import tempfile
    ext = 'jpg' if jpeg else 'webp'
    folder = os.path.join(os.path.dirname(path), 'encoded')
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False) as out:
            tmp = out.name
        if not _encode_image(path, tmp, jpeg, compact):
            return path
        with open(tmp, 'rb') as f:
            if bridge._core.sniff_ext(f.read(32)) != ext:
                return path
        if compact and os.path.getsize(tmp) >= os.path.getsize(path):
            return path
        if os.path.islink(folder):
            return path
        os.makedirs(folder, exist_ok=True)
        dest = os.path.join(folder, os.path.splitext(os.path.basename(path))[0] + '.' + ext)
        os.replace(tmp, dest)
        tmp = None
        return dest
    except OSError:       # 手机空间不足等写入问题
        return path
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _as_jpeg(path, compact=False):
    """动态照片只认 JPEG。合成不了时调用方会把原照片与视频分开保存。"""
    if not compact:
        try:
            with open(path, 'rb') as f:
                if f.read(3) == b'\xff\xd8\xff':
                    return path
        except OSError:
            return path
    return _compact_image(path, jpeg=True, compact=compact)


def _aes_cbc(data, key, iv):
    """解密分片视频（HLS 的 AES-128），给 app/fragfix.py 用。yt-dlp 自带的是纯 Python：红米上一秒 60 KB，3 MB 要 50 秒。
    用系统自带的；不对的密钥、不完整的分片报的错和电脑版（Cryptodome）一样"""
    if len(data) % 16:
        raise ValueError('Data must be padded to 16 byte boundary in CBC mode')
    if len(key) not in (16, 24, 32):
        raise ValueError(f'Incorrect AES key length ({len(key)} bytes)')
    if len(iv) != 16:
        raise ValueError('Incorrect IV length (it must be 16 bytes long)')
    from java import jclass
    cipher = jclass('javax.crypto.Cipher').getInstance('AES/CBC/NoPadding')
    cipher.init(2, jclass('javax.crypto.spec.SecretKeySpec')(bytes(key), 'AES'),         # 2：解密
                jclass('javax.crypto.spec.IvParameterSpec')(bytes(iv)))
    step = 1 << 20              # 一次交 1 MB：整片一起交的话，几百 MB 的分片在 Java 那边又要占两份内存
    return b''.join(bytes(cipher.update(bytes(data[i:i + step]))) for i in range(0, len(data), step))


# 写相册标记要读取整张 JPEG，OPPO 等还可能要改写视频目录。一次只合成一组。
# 限制照片本身的文件大小，视频由 motion_photo 分块追加。
_motion_lock = threading.Lock()
_jpeg_limit = 32 << 20


def extract_motion_video(source, destination):
    """两个路径都来自本轮专属的应用缓存目录。只写新建的文件，不改动所选照片。"""
    from app import motion_video
    created = False
    try:
        with open(destination, 'xb') as target:
            created = True
            ext = motion_video.extract(source, target)
        if ext not in ('mp4', 'mov') or not os.path.getsize(destination):
            raise ValueError('没有提取到可用的实况视频')
        created = False
        return json.dumps({'ext': ext})
    except ValueError as e:
        return json.dumps({'error': str(e) or '没有找到实况视频'}, ensure_ascii=False)
    except (OSError, MemoryError):
        return json.dumps({'error': '读取实况照片或写入视频失败，请检查手机剩余空间'}, ensure_ascii=False)
    finally:
        if created:
            with suppress(OSError):
                os.remove(destination)


def _join_motion(jobs, files, numbers=None, compact=None, stopped=None, *, keep_image=False, keep_video=False, remux=None):
    """实况图的照片和视频合成动态照片（motion_photo.py）。实在合不成的还是两个文件，都留着"""
    from app import motion_photo
    photo, out = {}, []
    for job, path in zip(jobs, files):
        if stopped and stopped():
            raise _Cancelled()
        if not job[4]:
            photo[job[0]] = len(out)
        elif job[0] in photo:
            k = photo[job[0]]
            source = jpg = out[k]
            dest = os.path.splitext(source)[0] + motion_photo.SUFFIX
            try:
                with _motion_lock:
                    if stopped and stopped():
                        raise _Cancelled()
                    jpg = bridge._as_jpeg(source, compact=True) if compact and job[0] in compact else bridge._as_jpeg(source)
                    if stopped and stopped():
                        raise _Cancelled()
                    if os.path.getsize(jpg) > _jpeg_limit:
                        raise ValueError('照片文件过大')
                    with motion_photo.mp4_source(path, remux) as mp4:
                        motion_photo.join(jpg, mp4, dest, style=motion_photo.style_for(_phone_brand()), stopped=stopped)
            except InterruptedError:
                raise _Cancelled() from None
            except (ValueError, OSError, MemoryError):
                pass  # 继续保留各自的原文件，调用方按分开的组数说明
            else:
                if compact and jpg != source and not keep_image:
                    compact.discard(job[0])
                # 同一页只取一次图和视频；合成成功才按勾选项舍弃源文件。
                group = []
                for p, keep in ((source, keep_image), (path, keep_video)):
                    if keep:
                        group.append(p)
                    else:
                        with suppress(OSError):
                            os.remove(p)
                out[k:k + 1] = group + [dest]
                if numbers is not None:
                    numbers[k:k + 1] = [job[0]] * (len(group) + 1)
                continue
            finally:
                if jpg != source:
                    with suppress(OSError):
                        os.remove(jpg)
        out.append(path)
        if numbers is not None:
            numbers.append(job[0])
    return out


def _fallback_options(options, opt, limit=2):
    """备选格式：同类型（视频/音频）；同清晰度的其他下载方式优先，其次比它低的清晰度从高到低。"""
    # 预览可能只是一段短片。正片和预览即使分辨率相同或都未知，也不能互换。
    if opt.preview:
        return []
    # 选了 MP3 的不能悄悄变回原格式。反过来也不能自动换成有损转码。
    options = [o for o in options if not o.preview and (o.convert == 'mp3') == (opt.convert == 'mp3')]
    same = [o for o in options if o is not opt and o.kind == opt.kind and o.res == opt.res]
    lower = sorted((o for o in options if o is not opt and o.kind == opt.kind and 0 < o.res < (opt.res or 1 << 30)),
                   key=lambda o: -o.res)
    seen, out = set(), []
    for o in same + lower:
        if tuple(o.streams) not in seen and tuple(o.streams) != tuple(opt.streams):
            seen.add(tuple(o.streams))
            out.append(o)
    return out[:limit]


def _clear_dir(path):
    import shutil
    for name in os.listdir(path):
        if name == '.job-owner':
            continue
        full = os.path.join(path, name)
        try:
            shutil.rmtree(full) if os.path.isdir(full) else os.remove(full)
        except OSError:
            pass


def _download_option(info, opt, out_dir, callback, frag=None, plain=True, known=None):
    """下载一个格式选项的各条流。返回 (文件列表, 节点列表)；取消抛 _Cancelled，失败抛原始异常。
    frag：分片下载（HLS / DASH）里哪几片下不下来（core.fragfix.FragState）
    plain：多连接一点都下不到时，要不要换 yt-dlp 的单连接（很慢）从头下。只是断网的话不换：等网络好了还用多连接
    known：B站 各个节点测出来的速度，记在里面。画面和声音在同一批节点上，测一遍就行"""
    core = bridge._core
    from app import fastdl
    s = bridge._settings()
    files, nodes = [], []
    streams = opt.streams
    fmts = {f.get('format_id'): f for f in info.get('formats') or []}
    # 没写大小的声音（HLS 里单独放的）先按 128 kbps 估：不然画面下完显示 100%，声音一开始又退回去
    totals = {fid: est or (int(16000 * (info.get('duration') or 0)) if (fmts.get(fid) or {}).get('vcodec') == 'none' else 0)
              for fid, est in streams}
    done = {fid: _on_disk(fid, out_dir) for fid, _ in streams}
    last = [0.0]
    data_at = [0.0]         # 上次收到数据的时间
    known = {} if known is None else known

    def stage_of(fid):
        ids = [f for f, _ in streams]
        idx = ids.index(fid) + 1 if fid in ids else 1
        if opt.convert == 'photo_movie':
            return '下载照片' if idx == 1 else '下载配乐'
        return f'{"视频" if idx == 1 else "音频"} {idx}/{len(streams)}' if len(streams) > 1 else ''

    def hook(d):
        if callback.is_cancelled():
            raise core.yt().DownloadCancelled()
        fid = (d.get('info_dict') or {}).get('format_id')
        if d.get('status') == 'downloading':
            now = time.monotonic()
            if (d.get('downloaded_bytes') or 0) > done.get(fid, 0):
                data_at[0] = now
            done[fid] = d.get('downloaded_bytes') or 0
            totals[fid] = d.get('total_bytes') or d.get('total_bytes_estimate') or totals.get(fid) or 0
            if now - last[0] < 0.3:
                return
            last[0] = now
        elif d.get('status') == 'finished':
            done[fid] = totals[fid] = d.get('total_bytes') or d.get('downloaded_bytes') or done.get(fid, 0)
        else:
            return
        callback.on_progress(sum(done.values()), sum(totals.values()), d.get('speed') or 0, stage_of(fid))

    for fid, _ in streams:
        # 直链（绝大多数网站）：多连接分段 + 测速看门狗；B站 先测速挑官方节点
        f = fmts.get(fid) or {}
        if _is_direct(f):
            def on_prog(d_, t_, sp, fid=fid):
                done[fid] = d_
                if t_:
                    totals[fid] = t_
                callback.on_progress(sum(done.values()), sum(totals.values()), sp, stage_of(fid))
            try:
                path, node = _fast_download(info, f, fid, out_dir, callback, on_prog, known,
                                            lambda text: callback.on_progress(sum(done.values()), sum(totals.values()), 0, text))
                files.append(path)
                nodes.append(node)
                continue
            except fastdl.Cancelled:
                raise _Cancelled() from None
            except Exception as e:  # noqa: BLE001 - 加速下载失败：交给 yt-dlp 再试一次
                part = _fast_path(info, f, fid, out_dir) + '.part'
                if _fixed_quality(info) or isinstance(e, (fastdl.ChangedPart, fastdl.ChangedFile)):
                    raise
                if (_EXPIRED_RE.search(str(e)) and os.path.exists(part + '.vdstate')
                        or (_on_disk(fid, out_dir) or not plain) and _try_later(e, _half_done(out_dir))):
                    raise           # 地址过期、断网、服务器忙：交给 download() 换新地址 / 等一会儿，接着下，不从头下
                # yt-dlp 从头下，也用 .part：留着加速下载的半截文件（已经补成完整大小），它会当成快下完了
                for p in (part, part + '.vdstate', part + '.vdstate.tmp'):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                done[fid] = 0
        if not any(done.values()):
            callback.on_progress(0, 0, 0, '正在连接')
        logger, said = core._Logger(), ['', 0.0]

        def say(text):
            said[1] = time.monotonic()
            callback.on_progress(sum(done.values()), sum(totals.values()), 0, text)

        def waiting():
            # 别的分片还在下的时候不显示（一闪而过）；一直没有数据，每秒说一次就够了
            if said[0] and time.monotonic() - max(data_at[0] + 1, said[1]) > 1:
                say(said[0])

        def on_retry(text, n, total):
            if callback.is_cancelled():         # 一直收不到数据时没有进度回调，暂停 / 取消靠这里停下来
                raise core.yt().DownloadCancelled
            said[:] = f'{core.retry_reason(text)}，正在重试（{n}/{total}）', 0.0
            waiting()
        logger.on_retry = on_retry
        o = core.base_options(s, logger)
        core.rest_until_stopped(o, callback.is_cancelled, waiting)
        o.update({'format': fid, 'outtmpl': {'default': os.path.join(out_dir, f'%(id)s.{fid}.%(ext)s')},
                  'progress_hooks': [hook], 'continuedl': True, 'concurrent_fragment_downloads': min(bridge._connections, 16), 'vd_frag': frag,
                  'vd_cancel_http': callback.is_cancelled, 'vd_on_stall': lambda: say('网络没有反应，正在重新连接')})
        try:
            with core.new_ydl(o) as ydl:
                r = ydl.process_ie_result(dict(info), download=True)
        except (core.yt().DownloadCancelled, fastdl.Cancelled):
            raise _Cancelled() from None
        path = (r.get('requested_downloads') or [{}])[0].get('filepath') or r.get('filepath')
        if not path or not os.path.exists(path):
            raise RuntimeError('下载结束但没有找到文件')
        with open(path, 'rb') as fh:
            page = fastdl.is_reply(fh.read(1024))
        if page:
            os.remove(path)         # yt-dlp 的单连接不看内容，登录网页也当成视频存下来
            raise fastdl.DownloadFailed(fastdl.PAGE_TEXT)
        core.fragfix.strip_id3(path)
        files.append(path)
    return files, nodes


class _SafeCallback:
    """Python → Kotlin 的进度回调做类型保护。

    Kotlin 端是 on_progress(Long, Long, Long, String)，Chaquopy 不会把小数自动转成整数；
    yt-dlp 不同下载方式汇报的数值类型不统一（如 HLS 的 total_bytes_estimate 是小数），
    这里统一转成整数。进度回调本身出错也不影响下载，只有「用户取消」会让下载停下。
    """

    def __init__(self, cb):
        self._cb = cb
        self.extra_note = ''
        self.top = 0            # 下到过多少字节
        self._now = (0, 0)

    @staticmethod
    def _int(x):
        try:
            return max(0, int(x or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    def on_progress(self, done, total, speed, stage=''):
        self._now = self._int(done), self._int(total)
        self.top = max(self.top, self._now[0])
        try:
            self._cb.on_progress(*self._now, self._int(speed), str(stage or ''))
        except Exception:  # noqa: BLE001 - 进度显示失败不能拖垮下载
            pass

    def say(self, text):
        """进度不变，只说一句话"""
        self.on_progress(*self._now, 0, text)

    def restart(self, text):
        """换了一个清晰度，从头下"""
        self.top = 0
        self.on_progress(0, 0, 0, text)

    def on_retry(self, text):
        """只下载一段时连不上、正在重试（进度由 Kotlin 那边算，这里只给一句话）"""
        try:
            self._cb.on_retry(str(text))
        except Exception:  # noqa: BLE001
            pass

    def remux_motion(self, src, dest):
        try:
            return self._cb.remux_motion(src, dest)
        except Exception:  # Kotlin 取消或本机 FFmpeg 不可用
            if self.is_cancelled():
                raise _Cancelled() from None
            return False

    def is_cancelled(self):
        try:
            return bool(self._cb.is_cancelled())
        except Exception:  # noqa: BLE001
            return False


def _is_direct(f):
    """单个文件的直链（不是 HLS/DASH 分片），可以用多连接分段下载。"""
    return bool(f.get('url')) and (f.get('protocol') or 'https') in ('http', 'https') and not f.get('fragments')


def _headers(info, f=None):
    h = (f or {}).get('http_headers') or info.get('http_headers') or {}
    return {k: v for k, v in h.items() if k.lower() not in ('cookie', 'range')}


def _safe_fid(fid):
    return re.sub(r'[^\w.-]+', '_', str(fid))


def _fast_path(info, f, fid, out_dir):
    return os.path.join(out_dir, f'{_safe_fid(info.get("id") or "video")}.{_safe_fid(fid)}.{_safe_fid(f.get("ext") or "mp4")}')


def _fast_download(info, f, fid, out_dir, callback, on_prog, known, say):
    """known：各个下载节点的速度（测过的记在里面）；say(话)：还没有数据的时候在卡片上说一声。
    私有队列直接读带凭据的 .part，不要求手机允许硬链接，也不再复制一份大文件。
    兼容旧队列已经改名的文件。没有完成凭据时只能按 .vdstate 核实续传。"""
    from urllib.parse import urlparse

    from app import fastdl
    core = bridge._core
    path = _fast_path(info, f, fid, out_dir)
    bound = os.path.isfile(os.path.join(out_dir, '.job-owner'))
    from bridge_resume import completed, remember_completed, resource
    part = path + '.part'
    if bound and os.path.lexists(part + '.vdready'):
        if (os.path.lexists(path) or os.path.lexists(path + '.vdready') or os.path.lexists(part + '.vdstate')
                or not completed(part, info, f, fid)):
            raise fastdl.ChangedPart()
        size = os.path.getsize(part)
        on_prog(size, size, 0)
        return part, ''
    if os.path.lexists(path):
        if bound and (os.path.lexists(part) or not completed(path, info, f, fid)):
            raise fastdl.ChangedPart()
        size = os.path.getsize(path)
        on_prog(size, size, 0)
        return path, ''
    if bound and os.path.lexists(path + '.vdready'):
        raise fastdl.ChangedPart()
    had, total = fastdl.saved_progress(part, part + '.vdstate')
    if had:
        on_prog(had, total, 0)          # 接着下：还没连上之前，进度也从原来的地方开始显示
    with core.new_ydl(core.base_options(bridge._settings(), core._Logger())) as ydl:
        opener = core.ydl_opener(ydl)
        headers = dict(_headers(info, f), **{'Accept-Encoding': 'identity'})
        urls = f.get('url_candidates') or [f['url']]
        if len(urls) > 1 and not known:
            say('挑选最快的下载节点')
        urls = fastdl.rank_urls(urls, headers, opener, is_cancelled=callback.is_cancelled, known=known)
        if f.get('vd_verified_url'):
            urls = [f['vd_verified_url'], *urls]
        if not known:
            say('正在连接')
        # YouTube 一次要太大一段会被限速：yt-dlp 给的分块大小（http_chunk_size，10MB）就是每次请求最多要多少
        chunk = (f.get('downloader_options') or {}).get('http_chunk_size') or 0
        restored = bool(info.get('_vd_restored'))
        transfer = fastdl.FastDownloader(urls, headers, part, opener, on_progress=on_prog, is_cancelled=callback.is_cancelled,
                              resource=resource(info, fid) if bound else None, bind_part=bound, restored=restored,
                              # 与电脑版一致。开局只用实测首选，出错或卡住时仍可切换备用节点。
                              spread=1,
                              on_verify=lambda: say('正在核对已下载部分，可能额外使用流量'),
                              expected_size=f.get('filesize') if info.get('extractor_key') == 'DouyinShare' else None,
                              connections=bridge._connections, max_request=chunk, state_path=part + '.vdstate', adopt_partial=not (bound or restored),
                              on_stall=lambda: say('网络没有反应，正在重新连接'), media=True,
                              total_hint=f.get('filesize') or f.get('filesize_approx') or 0)
        transfer.run()
    if bound:
        transfer.check_part()
        if os.path.lexists(path) or os.path.lexists(path + '.vdready'):
            raise fastdl.ChangedPart()
        if info.get('extractor_key') == 'Twitter' and path.lower().endswith('.mp4'):
            # 修正容器会改变修改时间，必须在记录完成凭据之前完成。
            from app import extractors
            extractors.fix_mp4_ctts(part)
            transfer.check_part()
        remember_completed(part, info, f, fid, transfer.part_id)
        path = part
    else:
        os.replace(part, path)
    return path, urlparse(urls[0]).hostname or ''


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
