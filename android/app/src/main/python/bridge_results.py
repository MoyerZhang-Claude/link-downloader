"""解析结果留一份在手机上：划掉后台、重启手机以后还能接着用，不用从头解析。存什么、怎么存见 app/result_store.py；
哪张卡片要存、排在第几个由 Kotlin 定（KeptResults.kt）。
同一个链接再解析，直接用上次读到的，见 app/parse_cache.py。"""
import json
import parse_results as results


def kept_ids(details=False):
    """[[上次摆着的], [上次就没摆出来的]]，都是从上到下的编号。界面打开时叫一次：上次用是很久以前了，就只留标题和链接"""
    bridge._kept.back()
    cards = {}
    last, older = bridge._kept.ids(cards)
    gone = bridge._kept.expire(last + older, bridge._keep_parsed or 0)
    bridge._kept.touch()                # 打开看过了也算用到
    if details:
        return json.dumps([[[sid, *cards[sid]] for sid in ids if sid not in gone] for ids in (last, older)])
    return json.dumps([[sid for sid in ids if sid not in gone] for ids in (last, older)])


def keep_order(ids, rest):
    """返回存上了没有。没存上的 Kotlin 过一会儿再叫一次，keep_result 也一样"""
    return bridge._kept.arrange(json.loads(ids), json.loads(rest))


def keep_result(sid, head, whole, key='', sheet=''):
    """存一张卡片。head：Kotlin 记的（链接、解析成没有、怎么选的）。whole：解析出来的东西也变了，不只是改了选择；
    sheet：列表卡片在选集里已经读到的那些（别的来源翻出来的在 pages 里，没有私密收藏）"""
    from app import pixiv_lists
    from app.result_store import clean, has_password, public, slim
    head, body = json.loads(head), None
    if has_password(head['url']) or 'pixiv.net' in head['url'].lower() and pixiv_lists.is_private_tab(
            (pixiv_lists.match(head['url']) or {}).get('tab')):
        return True         # 网址里带着账号密码、私密收藏：不存
    if has_password(head.get('stop', {}).get('page', '')):
        head['stop']['page'] = ''       # 停住它的是上面那样的另一张卡片：去验证时另外找一页
    done = True
    if whole:
        body = {}
        try:
            info, col = results.video(key)[0], results.collection(key)
            if info and not bridge._core._sniffed(info):        # 从网页里找到的只留链接：地址带着签名，过期了也没法重新解析
                body = {'info': slim(info), 'col': clean(public(col))}
            elif sheet and (mine := public({**(col or {}), **json.loads(sheet)})):
                body = {'col': clean(mine), 'more': bool(col)}
        except Exception as e:  # noqa: BLE001 - 存不成整份的，至少把链接留下。正好别的地方在改它的，过一会儿再存
            print(f'这张卡片只留下了链接：{type(e).__name__}')
            done = not isinstance(e, RuntimeError)
        if not body and head['state'] != 'error':
            head['state'] = 'wait'
    return bridge._kept.put(sid, head, body) and done


def kept_open(sid):
    """读出一张 → {head, result?}，没有这一张是空的。result 和 parse() 给的一样，用完照样归还；
    没解析成的、读不出来的没有 result，卡片上只有链接"""
    one = bridge._kept.one(sid)
    if not one:
        return ''
    head, body = one
    out = {'head': head}
    if body:
        try:
            out['result'] = _card(head, body)
        except Exception as e:  # noqa: BLE001 - 换了版本，以前存的对不上：当成还没解析
            print(f'存着的解析结果用不了，要重新解析：{type(e).__name__}')
    return json.dumps(out, ensure_ascii=False)


@results.publishing
def _card(head, body):
    from app.result_store import open_list
    col = open_list(body.get('col'))
    if 'info' not in body:
        pages = {'pages': col.pop('pages')} if col.get('pages') else {}        # 换来源以前已经翻出来的，只有界面要用
        return {'playlist': {**(bridge._list_sheet(col) if body['more'] else col), **pages}}
    info, options = bridge._phone_options(body['info'])
    if not options or bridge._core.needs_hdr(info, options, bridge._show_hdr):      # 关掉了「显示 HDR」：一种能下的都没有了，或者只剩声音
        raise ValueError
    return bridge._video_card(results.remember((info, options), col), info, options, head['url'], col, head.get('locked') or '')


def kept_drop_pixiv():
    """换了 Pixiv 账号：存着的也去掉，返回去掉了哪几张。没解析成的留着，登录好了可以重试；从选集里勾的、说好自动下载的不留，不能转到另一个账号下"""
    from app.login_check import key_of
    return json.dumps(bridge._kept.drop(
        lambda head: key_of(head['url']) == 'pixiv.net' and (head.get('state') != 'error' or bool(head.get('listed')) or 'auto' in head)))


def kept_leave():
    """软件切到后台了：记下最近一次用到是什么时候，下次打开就知道过了多久。到时间的解析结果顺便清掉"""
    bridge._kept.touch()
    bridge._parsed.sweep()


# ---------------------------------------------------------------- 同一个链接再解析（X-204）

def recall(url, probe=True, fresh=False, playlet=''):
    """以前解析过、结果还留着的（plan_batch 说有）：直接拿来用，不问网站。给的和 parse() 一样，用完照样归还，另外带着 cached：是什么时候解析的。
    空的：正好到时间清掉了、登录变了、不是选集里勾的那一集、读不出来，要照常去解析"""
    try:
        got = _recalled(url, probe, fresh, playlet)
    except Exception as e:  # noqa: BLE001 - 换了版本、存着的对不上：当成没有
        print(f'上次的解析结果用不了，重新解析：{type(e).__name__}')
        got = None
    return json.dumps(got, ensure_ascii=False) if got else ''


@results.publishing
def _recalled(url, probe, fresh, playlet):
    from app import collection
    kept = bridge._parsed.get(url, probe, fresh)
    videos = []
    for info, locked in kept.videos if kept else ():
        if playlet and not collection.apply_selection(info, json.loads(playlet)):
            return None
        info, options = bridge._phone_options(info)         # 清晰度按现在的设置重新列
        if options and not bridge._core.needs_hdr(info, options, bridge._show_hdr):
            videos.append({**bridge._shown(info, options, url, collection.kept(kept.col, kept.at, url), locked), 'cached': kept.at})
    if not videos:
        return None
    return videos[0] if len(kept.videos) == 1 else {'videos': videos, 'cached': kept.at}


def drop_parsed(urls):
    """作品没有了或下载时发现地址过期，不再复用这些链接。"""
    if bridge._parsed is not None:
        bridge._parsed.drop(*urls)
        bridge._parsed.sweep()


def forget_parsed(site=''):
    """这个网站看得到的不一样了（B站 开通了大会员、到期了）：以前解析的不再拿来用。空的是全部（设置里点了「清空」）"""
    if site:
        bridge._parsed.forget(site)
    else:
        bridge._parsed.clear(False)
    bridge._parsed.sweep()


import android_bridge as bridge  # noqa: E402
