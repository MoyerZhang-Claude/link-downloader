"""下载历史、解析记录与分区。"""
import json
import parse_results as results


# ---------------------------------------------------------------- 下载历史

def pixiv_gallery_tag(tag, count, numbers):
    """只有每一页都交付了才记作整部。部分选页不参与后续整部的去重。"""
    pages = {n for n in numbers if isinstance(n, int) and 1 <= n <= count}
    return tag if len(pages) == count else f'选页 · {len(pages)}/{count} 张'


def history_add(key, index, uri, size, suffix='', outputs=''):
    info, options, index = results.selection(key, index)
    if not info:
        return
    v_title = info.get('title') or info.get('id')
    from app.history import video_key
    count = len(info.get('vd_gallery') or []) if options[index].kind == 'gallery' else 0     # 图文：几张图
    from app import details
    meta = details.collect(info, options[index])
    tag = options[index].tag
    if outputs:
        meta['outputs'] = json.loads(outputs)
    if count and info.get('extractor_key') == 'Pixiv':
        pages = (row.get('number') for row in meta.get('outputs', []) if row.get('role') == 'image')
        tag = pixiv_gallery_tag(tag, count, pages)
    return bridge._history.add_record(video_key(info), v_title, bridge._core.platform_name(info), info.get('uploader') or '',
                        info.get('webpage_url') or '', tag + suffix, uri, int(size or 0), count=count,
                        meta=meta)


def gallery_name(key, name):
    """图文存进手机时用什么名字，标题一样的几篇不混在一起（见 History.own_name）"""
    from app.history import video_key
    info, _ = results.video(key)
    return bridge._history.own_name(video_key(info), name, info.get('title') or info.get('id'))


def history_item(row_id):
    row = bridge._history.record(int(row_id))
    return json.dumps(row if row and row.get('kind') == 'video' else None, ensure_ascii=False)


def output_identity(path):
    from app import gdrive
    identity = gdrive._identity(path)
    if identity and identity[2] > 3 * 16384:
        # 在保存时留下全文摘要。只存头、中、尾不能发现同大小、同时间的局部改写。
        digest = gdrive.file_md5(path)
        if not digest or gdrive._stamp(path) != identity[:4]:
            return ''
        identity.append(digest)
    return json.dumps(identity) if identity else ''


def history_outputs(row_id):
    """只在手动上传一条记录时读成品清单。旧版只认识主文件的 URI。"""
    meta = bridge._history.details([row_id]).get(int(row_id), {})
    return json.dumps(meta.get('outputs'), ensure_ascii=False)


def _details(rec, meta, media=None, where=''):
    """「详细信息」要显示的：{rows: [[名称, 内容, 种类]], texts: 能单独复制的几段 [[叫什么, 内容]]}"""
    from app import details
    return json.dumps({'rows': details.rows(rec, meta, media, where), 'texts': details.record_texts(rec, meta)},
                      ensure_ascii=False)


def history_details(row_id, media_json, where):
    """一条下载记录的（见 _details）。media：手机从文件里读出来的；where：文件在哪（给人看的）"""
    rec = bridge._history.record(row_id)
    if not rec:
        return '{}'
    return _details({**rec, 'filepath': ''}, bridge._history.details([row_id]).get(int(row_id)), json.loads(media_json or '{}'), where)


def parsed_details(key, url):
    """解析好、还没下载的（见 _details）。解析结果已经不在了、要重新解析的，返回空的"""
    from app import details
    info, _ = results.video(key)
    return _details(*details.parsed(info, bridge._core.platform_name(info), url)) if info else '{}'


def history_list(search='', section=-1, limit=500):
    """下载好的视频。section：-1 = 全部，其它 = 某个视频分区的 id"""
    sec = None if int(section) < 0 else int(section)
    return json.dumps(bridge._history.recent(search, limit=int(limit), section=sec, kind='video'), ensure_ascii=False)


# ---------------------------------------------------------------- 分区（和电脑版共用 app/history.py）

def history_targets(mode, kind, section, search):
    sec = None if int(section) < 0 else int(section)
    return json.dumps(bridge._history.targets(mode, kind, sec, search), ensure_ascii=False)


def history_delete_selected(mode, kind, section, search, ids_json):
    sec = None if int(section) < 0 else int(section)
    ids = json.loads(ids_json)
    if not isinstance(ids, list) or any(type(i) is not int for i in ids):
        raise ValueError('记录编号无效')
    return json.dumps(bridge._history.delete_selected(mode, kind, sec, search, ids))


def history_sections():
    """全部分区（视频分区 + 网盘分区），每个带 kind。"""
    return json.dumps(bridge._history.sections(), ensure_ascii=False)


def section_create(name, icon, kind='video'):
    return int(bridge._history.create_section(name, icon, kind or 'video'))


# ---------------------------------------------------------------- 解析记录（历史记录页、网盘分区）

def parse_add(kind, pkey, title, platform, uploader, url, info, count=0, size=0):
    return int(bridge._history.add_parse(kind, pkey, title, platform, uploader, url, info, int(count), int(size)))


def parse_list(search='', kind='', section=-1, limit=500):
    """kind：'' = 全部，'video' / 'pan'；section：-1 = 不限，其它 = 某个网盘分区"""
    sec = None if int(section) < 0 else int(section)
    return json.dumps(bridge._history.parses(search, limit=int(limit), kind=kind or None, section=sec), ensure_ascii=False)


def parse_counts():
    h = bridge._history
    return json.dumps({'all': h.parse_count(), 'video': h.parse_count(kind='video'), 'pan': h.parse_count(kind='pan'),
                       'downloads': h.count(kind='video')})


def parse_rename(row_id, title):
    bridge._history.rename_parse(int(row_id), title)


def parse_move(row_id, section_id):
    sid = int(section_id)
    bridge._history.move_parses([int(row_id)], None if sid < 0 else sid)


def parse_delete(row_id):
    bridge._history.delete_parse(int(row_id))


def parse_clear(kind=''):
    bridge._history.clear_parses(kind or None)


def section_update(section_id, name, icon):
    bridge._history.update_section(int(section_id), name or None, icon or None)


def section_hidden(section_id, hidden):
    """从侧边栏移除 / 放回一个分区（内置分区不能删，可以不显示）"""
    bridge._history.set_section_hidden(int(section_id), bool(hidden))


def section_delete(section_id):
    return bool(bridge._history.delete_section(int(section_id)))


def history_move(row_id, section_id):
    """section_id < 0 = 移出分区"""
    sid = int(section_id)
    bridge._history.move([int(row_id)], None if sid < 0 else sid)


def history_rename(row_id, title):
    bridge._history.rename(int(row_id), title)


def history_delete(row_id):
    bridge._history.delete(int(row_id))


def history_clear():
    bridge._history.clear()


# 定义完成后再取共享入口，单独导入本模块也不会拿到一半的定义。
import android_bridge as bridge  # noqa: E402
