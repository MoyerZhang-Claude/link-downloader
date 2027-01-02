"""清晰度选项"""
import re
from dataclasses import dataclass, field
from .. import core, douyin_source


@dataclass
class QualityOption:
    label: str             # 下拉框显示
    tag: str               # 写入文件名，如 1080p60
    format: str            # yt-dlp 格式选择器
    kind: str              # video / audio / image / text
    res: int = 0           # 短边像素，用于排序和「全部设为」
    size: int = 0          # 预估字节数
    streams: list = field(default_factory=list)   # [(format_id, 预估大小)]
    convert: str = ''      # 下载后转换成：mp3 / flac / m4a（音频）、gif（X 的动图）、photo_movie（快手配乐照片）
    limit: int = 0         # 存成 GIF 时压到多少字节以内，0 = 不压
    variant: str = ''      # 网站明确标注的 source / preview，不改真实分辨率和格式编号
    original: bool = False  # 网站已确认的原画
    premium: bool = False   # 网站单列的高码率版，不等于作者上传的原件

    @property
    def preview(self):
        return self.variant == 'preview'

    @property
    def video_order(self):
        return _video_order(self.res, self.variant)

    @property
    def selection(self):
        # 同一个下载源可以保存成视频、原音轨和 MP3，重画卡片时也要区分。
        return (self.format, self.kind, self.convert, self.limit) if self.convert else self.format


def _video_order(res, variant):
    # Iwara 无尺寸的原画在数字档前，预览在所有正片后。已知尺寸按像素排，同档原画优先。
    return (-1 if variant == 'preview' else int(variant == 'source' and not res), res, variant == 'source')


def pick_by_preference(options, cap=0, save_data=False):
    """按分辨率上限和画质偏好选视频。返回菜单下标，和安卓 pickByRes 一致。"""
    if not options or options[0].kind != 'video':
        return 0
    videos = [i for i, o in enumerate(options) if o.kind == 'video' and not o.preview]
    if not videos:
        return 0
    first = options[videos[0]]
    if not cap and not first.res:    # 无尺寸的 Source、直播的最高档
        return videos[0]
    fit = [i for i in videos if options[i].res > 0 and (not cap or options[i].res <= cap)]
    if not fit:
        # 没有符合的档位，沿用最低一档里最普通的那一行，不能选成预览片。
        known = [i for i in videos if options[i].res > 0]
        return min(reversed(known), key=lambda i: options[i].res) if known else videos[-1 if cap else 0]
    # 先定分辨率，省流不降档。同类的先后顺序已经按编码、帧率等设置排好了。
    res = max(options[i].res for i in fit)
    tier = [i for i in fit if options[i].res == res]
    return next((i for i in tier if (options[i].original or options[i].premium) == (not save_data)), tier[0])


_STD_RES = (144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320)
_CODEC_FAMILY = (('avc', 'h264'), ('h264', 'h264'), ('hvc', 'h265'), ('hev', 'h265'), ('h265', 'h265'),
                 ('vp09', 'vp9'), ('vp9', 'vp9'), ('vp8', 'vp8'), ('av01', 'av1'), ('av1', 'av1'))
_CODEC_LABEL = {'h264': 'H.264', 'h265': 'H.265', 'vp9': 'VP9', 'vp8': 'VP8', 'av1': 'AV1'}
_CODEC_RANK = {
    'compat': {'h264': 0, None: 0, 'vp9': 1, 'vp8': 2, 'h265': 2, 'av1': 3},
    'quality': {'av1': 0, 'vp9': 1, 'h265': 1, 'h264': 2, None: 2, 'vp8': 3},
}
# 指定编码：这个清晰度有这种编码就选它，没有的按兼容优先的顺序选
_CODEC_RANK.update({fam: {**_CODEC_RANK['compat'], fam: -1} for fam in ('h264', 'h265', 'av1', 'vp9')})
CODEC_PREFS = ('best', *_CODEC_RANK)      # best 画质优先：不看编码，同一清晰度选码率最高的


def codec_family(vcodec):
    v = (vcodec or '').lower()
    for prefix, fam in _CODEC_FAMILY:
        if v.startswith(prefix):
            return fam
    return None


_HINT_VCODEC = {'H.265': 'hvc1', 'H.264': 'avc1', 'AV1': 'av01', 'VP9': 'vp09'}


def _apply_sniff_hint(info, extra):
    """网页嗅探时从播放列表 / 初始化段读到的编码和分辨率：yt-dlp 自己看不出来时（只有一个没写分辨率的格式）补上。"""
    formats = _listed(info)
    if len(formats) != 1:
        return
    f = formats[0]
    if extra.get('height') and not (f.get('height') or f.get('width')):
        f['height'] = int(extra['height'])
    codec = _HINT_VCODEC.get(extra.get('codec') or '')
    if codec and f.get('vcodec') in (None, '', 'unknown'):
        f['vcodec'] = codec


def short_side(f):
    w, h = f.get('width'), f.get('height')
    s = min(w, h) if w and h else (h or w or 0)
    for std in _STD_RES:
        if abs(s - std) <= std * 0.015:
            return std
    return s


def fmt_size(n):
    if not n:
        return '未知'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024


def _size(f, duration=None):
    s = f.get('filesize') or f.get('filesize_approx')
    if not s and f.get('tbr') and duration:
        s = f['tbr'] * 1000 / 8 * duration
    if not s and duration and _is_audio(f) and not _special_audio(f):
        # HLS 里单独放的声音不写码率：按最常见的 128 kbps 估。不估的话选项里只算了画面（TED 标 30 MB，存下来 43 MB）
        s = 16000 * duration
    return int(s or 0)


def _is_video(f):
    if f.get('format_note') == 'storyboard' or f.get('ext') == 'mhtml' or f.get('protocol') == 'mhtml':
        return False
    vc = f.get('vcodec')
    if vc == 'none':
        return False
    return vc is not None or bool(f.get('height') or f.get('width')) or f.get('ext') in ('mp4', 'webm', 'flv', 'mkv', 'mov')


def _watermarked(f):
    return bool(re.search(r'(?:^|,\s*)(?:watermark(?:ed)?|带水印版?)$', f.get('format_note') or '', re.I))


def _has_audio(f):
    return f.get('acodec') != 'none'


def _is_audio(f):
    """单独的一条声音。HLS 把声音单独放时（EXT-X-MEDIA:TYPE=AUDIO），播放列表里常常不写编码，yt-dlp 给的 acodec 是空的：
    也要算，不然视频和声音分开的网站下下来没有声音"""
    return f.get('vcodec') == 'none' and f.get('acodec') != 'none' and f.get('ext') not in ('mhtml', 'jpg', 'jpeg', 'png', 'webp')


def _special_audio(f):
    return (f.get('acodec') or '').lower().startswith(('flac', 'alac', 'ec-3', 'ac-3', 'eac3'))


def _audio_name(f, info=None):
    """音轨的编码名：AAC / Opus / FLAC 无损 / 杜比全景声 …"""
    a = (f.get('acodec') or '').lower()
    if a.startswith('flac'):
        return 'FLAC 无损'
    if a.startswith('alac'):
        return 'ALAC 无损'
    if a.startswith(('ec-3', 'eac3')):
        # B站的杜比音轨是杜比全景声（Dolby Atmos，E-AC-3 JOC）
        bili = ((info or {}).get('extractor_key') or '').startswith('BiliBili')
        return '杜比全景声' if bili or 'atmos' in (f.get('format_note') or '').lower() else '杜比数字+'
    if a.startswith('ac-3'):
        return '杜比数字'
    for prefix, name in (('mp4a', 'AAC'), ('aac', 'AAC'), ('opus', 'Opus'), ('vorbis', 'Vorbis'), ('mp3', 'MP3')):
        if a.startswith(prefix):
            return name
    return (f.get('ext') or '音频').upper() if a else '原始音轨'


def _rate(f):
    """码率 kbps（总码率，没有就用视频 / 音频码率）"""
    return f.get('tbr') or f.get('vbr') or f.get('abr') or 0


def fmt_rate(kbps):
    if not kbps:
        return ''
    return f'{kbps / 1000:.1f} Mbps' if kbps >= 1000 else f'{kbps:.0f} kbps'


def _proto_rank(f):
    p = f.get('protocol') or ''
    if p in ('https', 'http'):
        return 0
    if 'dash' in p:
        return 1
    if 'm3u8' in p:
        return 2
    return 3


def _fair_rate(f, duration=None):
    """同一清晰度的几种格式比码率用：列表里没写码率的按文件大小算；HLS / DASH 写的码率带着余量（HLS 的还含音频），
    同一个版本会比直链的高一点，打九折再比。不知道时是 0。"""
    rate = f.get('tbr') or f.get('vbr') or 0
    if not rate and duration and f.get('filesize'):
        rate = f['filesize'] * 8 / duration / 1000
    return rate * (0.9 if _proto_rank(f) else 1)


def pick_format(formats, codec_pref, duration=None):
    """同一个清晰度有几种格式时选哪个"""
    if codec_pref == 'best' and all(_fair_rate(f, duration) for f in formats):
        # 画质优先只看码率：不看编码，也不看协议（YouTube 的「高码率版」只有 HLS，先看协议会被普通版盖掉）
        return max(formats, key=lambda f: (_fair_rate(f, duration), -_proto_rank(f)))
    rank = {} if codec_pref == 'best' else _CODEC_RANK.get(codec_pref, _CODEC_RANK['compat'])
    return min(formats, key=lambda f: (rank.get(codec_family(f.get('vcodec')), 3), _proto_rank(f),
                                       -(f.get('tbr') or 0), -_size(f, duration)))


HDR_ONLY_MSG = '这个视频只有 HDR / 杜比视界版本：打开输入框下方的「HDR」开关（或 设置 → 下载 里的「显示 HDR / 杜比视界版本」）后可以下载'


def _listed(info):
    """各档。只有一个地址、没有分档的，就是它自己"""
    return info.get('formats') or ([info] if info.get('url') else [])


def hdr_only(info):
    """视频只有 HDR 版本（没有普通 SDR 画面）"""
    vids = [f for f in _listed(info) if _is_video(f)]
    return bool(vids) and all((f.get('dynamic_range') or 'SDR').upper() != 'SDR' for f in vids)


def needs_hdr(info, options, show):
    """「显示 HDR」关着（show），视频又只有 HDR 的：列出来的只剩声音，要先说清楚"""
    return not show and not any(o.kind == 'video' for o in options) and hdr_only(info)


def relist(video, settings):
    """卡片上的清晰度照现在的设置、现在的 info 重新列一遍。关掉了「显示 HDR」、视频又只有 HDR 的，照旧列着：不能只剩下声音那几行"""
    options = build_options(video.info, settings.codec_preference, hdr=settings.show_hdr)
    if options != video.options and not needs_hdr(video.info, options, settings.show_hdr):
        video.options = options


def _res_name(res):
    return '8K' if res >= 4320 else '4K' if res >= 2160 else '2K' if res >= 1440 else f'{res}P'


GALLERY_TAG = '图文'


def is_gallery(info):
    """图文帖（见 extractors.gallery_info）"""
    return bool((info or {}).get('vd_gallery'))


def is_novel(info):
    return (info or {}).get('extractor_key') in ('PixivNovel', 'FanqieNovel') and bool(info.get('vd_novel'))


def _locked_chapters(novel):
    """系列里当前账号看不了的有几章（作者没有公开的，下载时跳过）"""
    return novel.get('total', novel['count']) - novel['count']


def novel_tag(novel, ext='txt'):
    """「TXT · 4 章」「EPUB · 4 章」。有看不了的写明一共几章：放出新的一章、又收起一章旧的，能看的还是这么多，不能当成下载过"""
    if novel['kind'] != 'series':
        return ext.upper()
    total = f'（共 {novel["total"]} 章）' if _locked_chapters(novel) else ''
    return f'{ext.upper()} · {novel["count"]} 章{total}'


def novel_saved(info, skipped):
    """下载时是按那一刻能看的下的，和解析时看到的可能差几章。skipped：实际跳过了哪几章。
    返回章数改对了的信息，没有变化就原样返回"""
    book = info['vd_novel']
    total = book.get('total', book['count'])
    count = total - len(skipped)
    return info if count == book['count'] else {**info, 'vd_novel': {**book, 'count': count, 'total': total}}


def novel_summary(info):
    novel = info['vd_novel']
    if info['extractor_key'] == 'FanqieNovel':
        if novel['kind'] == 'series':
            if _locked_chapters(novel):
                return f'试读 {novel["count"]} 章，共 {novel["total"]} 章'
            return f'整本 · {novel["count"]} 章'
        return '小说 · 单章'
    if novel['kind'] == 'series':
        state = '已完结' if novel.get('is_concluded') else '连载中'
        part = f'能看 {novel["count"]} 章，共 {novel["total"]} 章' if _locked_chapters(novel) else f'{novel["count"]} 章'
        return f'小说系列 · {part} · {state}'
    return '小说 · 单章' if novel.get('series_id') else '小说 · 单篇'


def gallery_summary(info):
    """卡片 / 解析记录上的一句话：「17 张图片」「4 张图片 · 2 段实况」"""
    imgs = (info or {}).get('vd_gallery') or []
    if (info or {}).get('vd_photo_movie'):
        return '单张图片 · 可合成配乐视频'
    lives = sum(1 for i in imgs if (i.get('live') or {}).get('url'))
    summary = f'{len(imgs)} 张图片' + (f' · {lives} 段实况' if lives else '')
    if _album_video(info):
        return summary + ' · 另有作品视频'
    if (not lives and imgs and info.get('extractor_key') == 'KuaishouShare'
            and re.search(r'实况|动图|动态图文|动态壁纸|live\s*photo', info.get('title') or '', re.I)):
        return f'{len(imgs)} 张图片 · 网页未提供实况视频'
    return summary


def _album_video(info):
    return bool(info and info.get('extractor_key') == 'KuaishouShare' and any(
        f.get('format_id') != 'gallery' and _is_video(f) for f in info.get('formats') or []))


def short_summary(info, options, length=''):
    """卡片 / 解析记录上的一句话：「12:34 · 最高 1080P」「17 张图片」「GIF 动图」。length：时长文字"""
    if is_novel(info):
        return novel_summary(info)
    if is_gallery(info):
        return gallery_summary(info)
    if (info or {}).get('vd_gif'):
        return 'GIF 动图'
    best = next((o.tag for o in options if o.kind == 'video'), '')
    if any(f.get('vd_unconfirmed') for f in (info or {}).get('formats') or ()):         # 后来才知道作者传的更清楚：和菜单里一样，不说它是原画
        best = best.removeprefix('原画')
    if (info or {}).get('is_live'):
        length = '正在直播'
    return ' · '.join(x for x in (length, f'最高 {best}' if best else '') if x)


def unseen(info):
    """抖音的原片比列出来的清楚，这次却没有查成：为什么（verify 要人机验证，timeout 一时没拿到）。再查一次可能就有了。别的是空的"""
    why = next((f['vd_unconfirmed'] for f in (info or {}).get('formats') or [] if f.get('vd_unconfirmed')), '')
    return why if isinstance(why, str) else ''


def gate(info):
    """更高的清晰度没查到，是因为要人机验证：拦人的是哪个网页"""
    return next((f['vd_gate'] for f in (info or {}).get('formats') or [] if f.get('vd_gate')), '')


def mark_unseen(info, why, page='', side=0):
    """「再查一次」还是没查到，原来的结果留着：为什么没查到，照这一次说的。要人机验证的（page 是哪个网页）旁边才有「去验证」；做完了验证、这次只是一时没拿到的，不再叫人去验证。
    side：作者传的有多清楚。原来不知道，这次知道了、比列着的都清楚的，也写上"""
    top = max((f.get('quality') or 0 for f in info.get('formats') or []), default=0)
    if not info.get('vd_source_side') and 0 < top < (side or 0):
        info['vd_source_side'] = side
        for f in info['formats']:
            if (f.get('quality') or 0) == top:
                f['vd_unconfirmed'] = why
    for f in info.get('formats') or []:
        if isinstance(f.get('vd_unconfirmed'), str):
            f.update(vd_unconfirmed=why, vd_gate=page)


def need_verify(info):
    """重新解析出来的没有原来那一档，是因为抖音要人机验证：照实说，任务上才有「去验证」。别说成画质没有了"""
    if info.get('vd_shut'):
        core.yt().extractors._douyin_pace.captcha()


def which_file(f):
    """是哪一份文件：长宽、编码、大小都一样的就是同一份。有一样没说的，名字、声音的编码也要一样（图文的配乐都叫 music，这次给的也许是 MP3，上次是 M4A）"""
    got = tuple(f.get(k) for k in ('width', 'height', 'vcodec', 'filesize'))
    return got if all(got) else (*got, f.get('format_id'), f.get('acodec'))


def called(f, fid):
    """f 照原来的编号 fid 来叫：是不是原画、几帧、是不是 HDR，抖音的编号里都写着（见 douyin_detail.named）"""
    fast = re.match(r'\d+p(\d+)-', fid)
    return {**f, 'format_id': fid, 'format_note': '原画' if fid == 'original' else None, 'dynamic_range': 'HDR10' if fid.endswith('-hdr') else 'SDR',
            'fps': f.get('fps') or fast and int(fast[1])}


def wanted(info, opt):
    """重新解析的时候说清楚原来选的是哪几档：{编号: 哪一份文件（大小、长宽、编码；有一样不知道的是 None）}。抖音只在作品网页里给的，说了要它才会去拿"""
    fmts = {f.get('format_id'): f for f in (info or {}).get('formats') or ()}
    files = {fid: tuple(fmts.get(fid, {}).get(k) for k in ('filesize', 'width', 'height', 'vcodec')) for fid, _ in opt.streams}
    return {fid: file if all(file) else None for fid, file in files.items()}


_UNSURE = 'vd_unconfirmed', 'vd_all_there_is', 'vd_gate'        # 「原画未确认」「抖音只给到这档」，为什么，去哪里验证


def renewed_formats(old, new):
    """抖音的地址过期、重新解析以后，new 里的各档改成：原来列着的照旧（叫什么、是不是原画、HDR），同一份文件用这次的地址；多出来的接在后面。返回这次有地址的是哪几档。
    照文件认，不照名字：1080p 和原画常常是同一份，这次从哪个播放入口拿到的，就叫哪个。
    这次没给的、名字没变给的却是别的文件的，留着原来的：同一张卡片的别的任务轮到时自己再核对，不能悄悄下成另一种。
    失败以后重开过的，存盘时连地址都去掉了，只记着叫什么、哪一份：别的用这次的"""
    was, fresh = old.get('formats') or [], {which_file(f): f for f in new.get('formats') or []}
    files, names = {*map(which_file, was)}, {f.get('format_id') for f in was}
    more = [f for k, f in fresh.items() if k not in files and f.get('format_id') not in names]

    def row(f):
        now = fresh.get(which_file(f), f)
        if not f.get('url'):            # 2.9.8 存下的失败任务连几帧、是不是 HDR 都没记，编号里有
            now = called(now, f['format_id'])
        return {**now, **{k: f.get(k) for k in ('format_id', 'format_note', 'dynamic_range') if k in f or f.get('url')}, 'fps': f.get('fps') or now.get('fps')}

    def says(formats):          # 最清楚的一档有多清楚；那几行怎么说的
        top = max((f.get('quality') or 0 for f in formats), default=0)
        return top, next(({k: f[k] for k in _UNSURE if f.get(k)} for f in formats if (f.get('quality') or 0) == top), {})
    rows = [row(f) for f in was if which_file(f) in fresh or f.get('url')] + more
    # 一样清楚的几行只能有一种说法。以前没查全的，照这次说的：查全了就不再写没查到，做完验证的不再叫人去验证。以前查全了的，这次没查全也不算
    (best, _), (had, said), (top, now) = says(rows), says(was), says(new.get('formats') or [])
    side = new['vd_source_side'] = new.get('vd_source_side') or old.get('vd_source_side') or (top if top > best else 0)       # 「作者传的是 4K，这次没查到」：这次没写的，照原来的说
    if top > best:          # 这次更清楚的那份和原来的一档重名，没有列：再查一次就看得到
        said = {'vd_unconfirmed': 'timeout'}
    elif best > had or now and side > best and not said.get('vd_all_there_is') and (said or not old.get('vd_source_side')):
        said = now              # 原来没说作者传的有多清楚，谈不上查全了。这次给的比原来的还低，也照这次说的：为什么没有更清楚的，是一样的原因
    new['formats'] = [{**{k: v for k, v in f.items() if k not in _UNSURE}, **(said if (f.get('quality') or 0) == best else {})} for f in rows]        # 这次多了更清楚的，下面的就不再写「原画未确认」
    return {f.get('format_id') for f in (*(f for f in was if which_file(f) in fresh), *more)}


def best_res(options):
    return max((o.res for o in options if o.kind == 'video' and o.res), default=0)


def got_less(old, new, hdr=True):
    """重新解析还是没查全的，给的是不是比原来少：最高的低了；或者一样高，原来有的 60 帧、HDR、原画那一行没了。多了 60 帧的不算少。
    hdr：设置里还列不列 HDR 的。关掉以后，原来的 HDR 那几行不算"""
    best = best_res(new)
    have = {tag for o in new for tag in (o.tag, re.sub(r'(?<=p)\d+', '', o.tag))}
    return any(o.kind == 'video' and (hdr or 'HDR' not in o.tag) and (o.res > best or o.res == best and o.tag not in have) for o in old)


def wants_more(info, options, preset):
    """没查到的更高画质，是不是正好是用户要的：设的清晰度比列出来的最高一档还高（preset 是几 P，别的都算要最高的；只要音频的不算）"""
    if not unseen(info) or preset in ('audio', 'mp3'):
        return False
    return not isinstance(preset, int) or not preset or preset > best_res(options)


def preview_note(info):
    """下载前就要说清楚的：要会员的歌，网页只给一段试听；小说系列里有几章看不了；抖音的原片更清楚，这次没查到。别的是空的"""
    images = (info or {}).get('vd_gallery')
    if images and info.get('extractor_key') == 'DouyinShare':
        # 旧卡片的首选地址可能带水印，但下载时还会检查同一张图的备用地址。
        marked = [(n, img) for n, img in enumerate(images, 1)
                  if img.get('url') and not douyin_source.unmarked([img['url'], *(img.get('alt_urls') or [])])]
        if marked:
            pages = '第 ' + '、'.join(str(n) for n, _ in marked) if len(marked) <= 5 else f'有 {len(marked)}'
            motion = any((img.get('live') or {}).get('url') for _, img in marked)
            return f'{pages} 张图片未找到无水印版本' + ('，动态照片封面也可能带水印。' if motion else '。')
    if images and info.get('vd_still_soundtrack') and info.get('vd_photo_movie'):
        return '快手分享页只提供了静图和配乐。「配乐视频」会把它们合成 MP4，画面保持静止。'
    if images and info.get('extractor_key') == 'KuaishouShare' and not info.get('vd_photo_movie'):
        # 标题和作者很长时摘要会被截断，两端都在卡片中单独说明实际可用的片段。
        live = sum(1 for img in images if (img.get('live') or {}).get('url'))
        if live < len(images):
            if info.get('vd_ks_supplemented') and live:
                missing = [str(n) for n, i in enumerate(images, 1) if not (i.get('live') or {}).get('url')]
                pages = '第 ' + '、'.join(missing) if len(missing) <= 5 else f'另有 {len(missing)}'
                extra = '可单独下载整段作品视频。' if _album_video(info) else ''
                return f'快手分享页补全后，{live} 张可保存实况，{pages} 张本次只有图片。' + extra
            why = f'快手分享页的 {len(images)} 张图片中只有 {live} 张提供了实况视频' if live else '快手分享页未提供实况视频'
            if _album_video(info):
                return why + '。可单独下载整段作品视频。'
            if live:
                return why + '。其余图片只能保存为静图。'
            return why + '。即使在快手里能看到动图，保存的静图也无法还原动态内容。'
    if is_novel(info):
        n = _locked_chapters(info['vd_novel'])
        if info['extractor_key'] == 'FanqieNovel':
            return f'其余 {n} 章暂不可读。已开通会员可登录番茄小说后重新解析。' if n else ''
        return f'有 {n} 章当前账号看不了（作者没有公开，或者账号没打开 R-18 显示），下载时跳过' if n else ''
    if why := unseen(info):
        return f'作者传的是 {_res_name(short_side({"height": info.get("vd_source_side")}))}，' + (
            '抖音的网页要人机验证，这次没查到。过一个小时左右，或者换一个网络再查' if why == 'verify' else '抖音这次没有给，可以再查一次')
    text = next((f['vd_preview'] for f in (info or {}).get('formats') or [] if f.get('vd_preview')), '')
    part, _, full = text.removeprefix('试听 ').partition(' / 整首 ')
    return f'这首歌要会员才能听整首，下载下来只有一段试听：{part}（整首 {full}）' if full else ''


def gallery_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """图文帖的选项：有实况图时「图片 + 实况视频」排第一（帖子里的东西全要），再是「只要图片」；
    背景音乐是普通的音频格式，照常列在后面。"""
    imgs = info.get('vd_gallery') or []
    n = len(imgs)
    exts = [(i.get('ext') or 'jpg').upper() for i in imgs]
    # 小红书的直出原图没有后缀，实际格式收到文件才知道。混合图集也不把其中一种写成全部。
    ext = exts[0] if exts and len(set(exts)) == 1 and info.get('extractor_key') != 'XiaoHongShuNote' else ''
    big = max(imgs, key=lambda i: (i.get('width') or 0) * (i.get('height') or 0)) if imgs else {}
    dim = f'{big["width"]}×{big["height"]}' if big.get('width') and big.get('height') else ''
    lives = sum(1 for i in imgs if (i.get('live') or {}).get('url'))
    pics = f'全部 {n} 张图片' if n > 1 else '图片'
    opts = []
    rest = [f for f in info.get('formats') or [] if f.get('format_id') != 'gallery']
    if (info.get('vd_photo_movie') and n == 1 and any(f.get('format_id') == 'music' and f.get('url') for f in rest)):
        opts.append(QualityOption(label='配乐视频 · 照片和声音合成 MP4', tag='配乐视频', format='gallery+music',
                                  kind='video', convert='photo_movie', streams=[('gallery', 0), ('music', 0)]))
    if lives:
        opts.append(QualityOption(label=' · '.join(x for x in (f'{pics} + {lives} 段实况视频', '原图', ext) if x),
                                  tag=GALLERY_TAG, format='gallery+live', kind='gallery', streams=[('gallery', 0)]))
    tag = f'原图 · {n} 张' if info.get('extractor_key') == 'Pixiv' else GALLERY_TAG
    opts.append(QualityOption(label=' · '.join(x for x in (pics + ('（不要实况视频）' if lives else ''), '原图', ext,
                                                          (f'最大 {dim}' if n > 1 else dim) if dim else '') if x),
                              tag=tag, format='gallery', kind='gallery', streams=[('gallery', 0)]))
    compact = f'压缩图 · {n} 张' if info.get('extractor_key') == 'Pixiv' else '图文 · 压缩图'
    if lives:
        opts.append(QualityOption(label=f'{pics} + {lives} 段实况视频 · 压缩图', tag=compact,
                                  format='gallery+live+compressed', kind='gallery', streams=[('gallery', 0)]))
    opts.append(QualityOption(label=pics + ('（不要实况视频）' if lives else '') + ' · 压缩图', tag=compact,
                              format='gallery+compressed', kind='gallery', streams=[('gallery', 0)]))
    if lives:
        from .gallery import save_label
        for fmt in ('gallery+motion', 'gallery+video', 'gallery+image+motion', 'gallery+video+motion', 'gallery+live+motion'):
            name = save_label(fmt)
            for suffix, size, prefix in (('', '原图', GALLERY_TAG), ('+compressed', '压缩图', compact)):
                if fmt == 'gallery+video':
                    if suffix:
                        continue
                    label = f'{lives} 段实况视频 · 只要视频'
                elif fmt == 'gallery+motion':
                    label = (f'{pics} · 其中 {lives} 张存成动态照片' if n > 1 else '存成动态照片') + ' · ' + size
                else:
                    label = f'{pics} · 其中 {lives} 张存成动态照片 · {name} · {size}'
                opts.append(QualityOption(label=label, tag=prefix + ' · ' + name, format=fmt + suffix,
                                          kind='gallery', streams=[('gallery', 0)]))
    if rest:
        more = build_options({**info, 'formats': rest, 'vd_gallery': None}, codec_pref, merge_audio, hdr)
        if _album_video(info):
            for option in more:
                if option.kind == 'video':
                    option.label = '作品视频 · ' + option.label
                    opts.append(option)
        opts += [o for o in more if o.kind == 'audio']
    return opts


GIF_LIMIT = 1_000_000      # QQ、微信里太大的 GIF 别人看到的只是静图：默认压到 1 MB 以内


def gif_options(info):
    """X 的动图：X 在上传时就把 GIF 转成了 MP4（原来的 GIF 没有留），下载后再转回 GIF，想要 MP4 的也能直接存"""
    f = (info.get('formats') or [info])[0]
    fid, size, res = f.get('format_id') or 'best', _size(f, info.get('duration')), short_side(f)
    dim = f'{f["width"]}×{f["height"]}' if f.get('width') and f.get('height') else ''
    streams = [(fid, size)]
    return [
        QualityOption(label='GIF 动图 · 压到 1 MB 以内（QQ、微信里能动）', tag='GIF', format=fid, kind='image', res=res,
                      streams=streams, convert='gif', limit=GIF_LIMIT),
        QualityOption(label=' · '.join(x for x in ('GIF 动图', '原尺寸', dim) if x) + '（更清楚，文件大一些）', tag='GIF原尺寸',
                      format=fid, kind='image', res=res, streams=streams, convert='gif'),
        QualityOption(label=' · '.join(x for x in ('MP4 视频', dim, fmt_size(size) if size else '大小未知') if x), tag='动图',
                      format=fid, kind='video', res=res, size=size, streams=streams)]


def build_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """merge_audio：限制哪些音轨可以和视频合并（手机版：MP4 只能配 AAC）；所有音轨仍会列在「仅音频」里。
    hdr=False：不列 HDR / 杜比视界版本（设置里关掉「显示 HDR / 杜比视界版本」）。"""
    if is_novel(info):
        book = info['vd_novel']
        if info['extractor_key'] == 'FanqieNovel':
            scope = f'整本 {book["count"]} 章' if book['kind'] == 'series' else '单章'
            prefix = ''
            if _locked_chapters(book):
                scope, prefix = f'试读 {book["count"]} 章', '试读 '
            return [QualityOption(label=scope + name, tag=prefix + novel_tag(book, ext), format=ext, kind='text')
                    for ext, name in (('txt', ' TXT'), ('epub', ' EPUB（封面、目录、简介）'))]
        scope = '单章' if book.get('series_id') else '单篇'
        if book['kind'] == 'series':
            scope = f'能看的 {book["count"]} 章' if _locked_chapters(book) else '整本'
        return [QualityOption(label=scope + name, tag=novel_tag(book, ext), format=ext, kind='text')
                for ext, name in (('txt', ' TXT'), ('epub', ' EPUB（带插图）'))]
    if info.get('vd_gallery'):
        return gallery_options(info, codec_pref, merge_audio, hdr)
    if info.get('vd_gif'):
        return gif_options(info)
    formats = _listed(info)
    duration = info.get('duration')

    images = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') == 'none'
              and f.get('ext') in ('jpg', 'jpeg', 'png', 'webp')]
    if images:
        f = images[-1]
        return [QualityOption(label=f'图片 · {f["ext"].upper()}', tag='图片', format=f.get('format_id') or 'best',
                              kind='image', streams=[(f.get('format_id'), 0)])]

    audios = [f for f in formats if _is_audio(f)]
    # 无损 / 杜比音轨只作为单独的音频选项，合并视频时用兼容性好的 AAC/Opus
    special_audios = [f for f in audios if _special_audio(f)]
    merge_audios = [f for f in audios if not _special_audio(f)] or audios
    if merge_audio:
        merge_audios = [f for f in merge_audios if merge_audio(f)]

    def audio_key(f):
        is_aac = (f.get('acodec') or '').startswith('mp4a') or f.get('ext') == 'm4a'
        rate = f.get('abr') or f.get('tbr') or 0
        return (-(f.get('language_preference') or 0) if (f.get('language_preference') or 0) > -1 else 99,
                'drc' in (f.get('format_id') or ''),
                0 if (is_aac or codec_pref in ('quality', 'best')) else 1,
                -rate,
                0 if rate else -formats.index(f))           # 没写码率的（HLS 里单独放的声音）：yt-dlp 把好的排在后面
    best_audio = min(merge_audios, key=audio_key) if merge_audios else None

    # B站的清晰度是官方档位（1080P 高码率 / 1080P 60帧 / 4K / HDR / 杜比视界…），同分辨率也要分开列
    tiered = (info.get('extractor_key') or '').startswith('BiliBili') and any(
        isinstance(f.get('quality'), int) and f.get('format') and _is_video(f) for f in formats)
    # Iwara 提供档名而不一定提供分辨率。只认该站的明确编号，不能把其他站的 source 或直播原画抬到 4K 前。
    iwara = not info.get('is_live') and (info.get('extractor_key') or info.get('extractor') or '').lower() == 'iwara'
    youtube = (info.get('extractor_key') or info.get('extractor') or '').lower() == 'youtube'

    combined = []
    groups = {}
    videos = [f for f in formats if _is_video(f) and (hdr or (f.get('dynamic_range') or 'SDR').upper() == 'SDR')]
    clean = [f for f in videos if not _watermarked(f)]
    silent = not any(_has_audio(f) for f in videos)
    if any(not f.get('has_drm') and (silent or _has_audio(f) or best_audio) and not (iwara and f.get('format_id') == 'preview')
           for f in clean):
        videos = clean
    for f in videos:
        res = short_side(f)
        fps = f.get('fps') or 0
        fps_tag = round(fps) if fps and fps > 32 else 0
        # HDR 和普通版本分开列（同分辨率同帧率，不然 HDR 会被合并掉）；B站的 HDR 本来就是单独的档位
        dr = (f.get('dynamic_range') or 'SDR').upper()
        variant = str(f.get('format_id') or '').lower() if iwara else ''
        if variant not in ('source', 'preview'):
            variant = ''
        if _has_audio(f) and not f.get('has_drm') and variant != 'preview':
            combined.append(f)
        # 抖音的「原画」是作者上传的原始文件，常常比同分辨率的网页版大十倍：单独列一行，两种都能选
        note = '原画' if f.get('format_note') == '原画' else ''
        # YouTube 的内核给 Premium 单独加 100 分。这一行也要保留，不能和普通版一起按编码淘汰。
        if youtube and (f.get('source_preference') or 0) >= 90 and 'Premium' in (f.get('format_note') or ''):
            note = '高码率'
        level = fps_tag
        if not res and isinstance(f.get('quality'), int) and f.get('format_note'):
            # 只给档位名、不给分辨率的（B站直播：超清 / 蓝光 / 原画…）：一个档位一行，从高到低
            note, level = f['format_note'], f['quality']
        key = (f.get('quality') or 0, 0, '', '', '') if tiered else (res, level, '' if dr == 'SDR' else dr, note, variant)
        groups.setdefault(key, []).append(f)
    groups = {k: pick_format(fs, codec_pref, duration) for k, fs in groups.items()}

    options = []
    def video_key(item):
        (res, level, dr, note, variant), _ = item
        # 有原画的，同一档里它排最前（默认选的就是第一行）。抖音的原画常常不知道是几帧，不能让压过的 60 帧排到前面
        return _video_order(res, variant), bool(res and note in ('原画', '高码率')), level, bool(dr), note, variant

    for (_, fps_tag, dr, _note, variant), f in sorted(groups.items(), key=video_key, reverse=True):
        fam = codec_family(f.get('vcodec'))
        res = short_side(f)
        note = f.get('format_note') if f.get('format_note') in ('原画',) else ''
        original = (note == '原画' or variant == 'source') and not f.get('vd_unconfirmed')
        premium = (tiered and f.get('quality') == 112) or _note == '高码率'
        if premium and not tiered:
            note = '高码率'
        note_raw = f.get('format_note') or ''
        fid_txt = f.get('format_id') or ''
        if not fid_txt or fid_txt.isdigit() or fid_txt.startswith(('hls', 'dash', 'http')):
            fid_txt = '原画质'           # 看不出分辨率的（如网页嗅探到的单一播放列表）：yt-dlp 给的编号没有意义
        res_txt = f'{res}p{fps_tag or ""}' if res else (
            '带水印版' if _watermarked(f) else (note_raw or fid_txt))
        if variant:
            note = '原画' if variant == 'source' else '预览'
            if not res:
                res_txt, note = note, ''
        if dr:
            res_txt += ' HDR' if dr == 'HDR10' else f' {dr}'      # HDR10 / HLG / DV（杜比视界）
        tag = f'{note} {res_txt}' if note and note != res_txt else res_txt
        if tiered:
            # B站的档位名：「杜比视界」「HDR 真彩」看不出分辨率，补上；高帧率也标出来（如「4K 超高清 120帧」）
            tag = f['format']
            if not any(ch.isdigit() for ch in tag) and res:
                tag += f' {_res_name(res)}'
            fps = f.get('fps') or 0
            if fps > 32 and '帧' not in tag:
                tag += f' {round(fps)}帧'
        fid = f.get('format_id')
        streams = [(fid, _size(f, duration))]
        rate = _rate(f)
        if _has_audio(f) or not best_audio:
            selector = fid
        else:
            selector = f'{fid}+{best_audio["format_id"]}'
            streams.append((best_audio['format_id'], _size(best_audio, duration)))
            rate = rate + _rate(best_audio) if rate else 0
        total = sum(s for _, s in streams)
        if not rate and total and duration:
            rate = total * 8 / duration / 1000
        parts = [tag]
        if f.get('vd_unconfirmed'):             # 后来才知道作者传的更清楚的，那一档就不是原画了：只是不这样写，存下来的叫法照旧
            parts = [res_txt, '抖音只给到这档' if f.get('vd_all_there_is') else '原画未确认']
        if fam:
            parts.append(_CODEC_LABEL.get(fam, fam))
        if rate:
            parts.append(fmt_rate(rate))
        if total or not info.get('is_live'):
            parts.append(fmt_size(total) if total else '大小未知')
        if not _has_audio(f) and not best_audio:
            parts.append('无音轨')
        options.append(QualityOption(label=' · '.join(parts), tag=tag.replace(' ', ''), format=selector,
                                     kind='video', res=res, size=total, streams=streams, variant=variant,
                                     original=original, premium=premium))

    # 仅音频：每条音轨都列出来（编码 · 码率 · 大小），无损 / 杜比放最前；同编码同码率的只留一个
    def audio_label(a, sz, ext=None):
        rate = fmt_rate(a.get('abr') or a.get('tbr'))
        ext = a.get('ext', '').upper() if ext is None else ext
        guess = '' if any(a.get(k) for k in ('filesize', 'filesize_approx', 'tbr')) else '约 '        # 见 _size
        size = guess + fmt_size(sz) if sz else '' if info.get('is_live') else '大小未知'
        name = _audio_name(a, info)
        return ' · '.join(x for x in ('仅音频', a.get('vd_preview'), name, rate, ext if ext != name else '', size) if x)      # 网页里的 .mp3：编码和格式是同一个词

    for a in sorted(special_audios, key=lambda f: -(f.get('tbr') or 0)):
        sz = _size(a, duration)
        lossless = (a.get('acodec') or '').lower().startswith(('flac', 'alac'))
        tag = 'FLAC' if lossless else _audio_name(a, info)
        # 无损音轨下载后转存成 .flac（电脑版用 ffmpeg，不重新编码）
        options.append(QualityOption(label=audio_label(a, sz, 'FLAC' if lossless else None), tag=tag,
                                     format=a['format_id'], kind='audio', size=sz, streams=[(a['format_id'], sz)],
                                     convert='flac' if lossless else ''))
    # 合并视频用的那条（best_audio）排第一；可以和视频合并的音轨受 merge_audio 限制，单独下载不受限
    seen = set()
    plain = [a for a in audios if not _special_audio(f=a)]
    plain.sort(key=lambda f: (f is not best_audio, audio_key(f)))
    for a in plain:
        k = (_audio_name(a, info), round((a.get('abr') or a.get('tbr') or 0) / 8))
        if k in seen:
            continue
        seen.add(k)
        sz = _size(a, duration)
        abr = a.get('abr') or a.get('tbr')
        tag = ('试听' if a.get('vd_preview') else '音频') if a is best_audio else f'{_audio_name(a, info)}{abr:.0f}k' if abr else _audio_name(a, info)
        options.append(QualityOption(label=audio_label(a, sz), tag=tag, format=a['format_id'], kind='audio', size=sz,
                                     streams=[(a['format_id'], sz)]))
    def transfer(f):
        return (not f.get('acodec'), _size(f, duration) or float('inf'))

    if combined and not audios and not info.get('is_live'):
        # 直链经常不标声音编码，下载后按实际轨道检查。优先选明确带 AAC 的、下载量小的版本。
        candidates = [f for f in combined if not f.get('acodec') or
                      f['acodec'].lower().startswith(('aac', 'mp4a.40')) or f['acodec'].lower() == 'mp4a']
        if candidates:
            f = min(candidates, key=transfer)
            sz = _size(f, duration)
            size = ('约 ' if not f.get('filesize') else '') + fmt_size(sz) if sz else '大小未知'
            check = '，下载后确认音轨' if not f.get('acodec') else ''
            options.append(QualityOption(label=f'仅音频 · 提取 M4A · 需下载视频 {size}{check}', tag='音频',
                                         format=f.get('format_id') or 'best', kind='audio', size=sz,
                                         streams=[(f.get('format_id'), sz)], convert='m4a'))
        else:
            for option in options:
                if option.kind == 'video' and '无音轨' not in option.label:
                    option.label += ' · 不支持直接提取 M4A'
    if formats:
        src = best_audio or min(combined, key=transfer, default=None)
        if src is not None:
            sz = _size(src, duration)
            options.append(QualityOption(label=' · '.join(x for x in ('仅音频', src.get('vd_preview'), '转为 MP3') if x),
                                         tag='试听 MP3' if src.get('vd_preview') else 'MP3', format=src.get('format_id') or 'best',
                                         kind='audio', size=sz, streams=[(src.get('format_id'), sz)],
                                         convert='mp3'))
    if not options and (hdr or not hdr_only(info)):         # 关掉了 HDR、又只有 HDR 的，一行也不列（见 needs_hdr）：不能写成「默认」，悄悄下成 HDR
        options.append(QualityOption(label='默认', tag='默认', format='best', kind='video'))
    return options
