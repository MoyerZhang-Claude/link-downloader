"""电脑版任务的临时文件清单。只有写入时登记的文件才允许取消清理。"""
import contextlib
import os
import re
import stat
import threading
import time
import uuid
from dataclasses import dataclass, replace

from .config import SUBFOLDER_MODES, filename_parts
from .details import file_episode, publication_date, valid_episode


_folder_lock = threading.Lock()         # 建文件夹、收回空文件夹：两个任务用同一层时别一个建一个收
_publish_lock = threading.Lock()


def _move_new(source, dest):
    if os.name == 'nt':
        os.rename(source, dest)  # Windows 不覆盖
    else:
        os.link(source, dest)
        os.unlink(source)


@dataclass(frozen=True)
class TaskNaming:
    """入队就确定规则。首次写入时记住日期，跨日续传仍能找到同一份半成品。"""
    template: str
    subfolder: str
    published: str
    saved: str = ''
    episode: str = ''

    @classmethod
    def capture(cls, task, settings):
        episode = ''
        if 'episode' in filename_parts(settings.filename_template):
            episode = file_episode(task.video.info, task.video.collection)
        return cls(settings.filename_template, settings.subfolder, publication_date(task.video.info), episode=episode)

    @classmethod
    def restore(cls, data):
        plan = cls(**data)
        if (not filename_parts(plan.template) or plan.subfolder not in SUBFOLDER_MODES
                or any(not re.fullmatch(r'(?:[0-9]{8})?', date) for date in (plan.published, plan.saved))):
            raise ValueError
        if plan.episode != '' and not valid_episode(plan.episode):
            raise ValueError
        return plan


def compose_name(template, values):
    """设置示例和成品用同一套拼接规则。没有的段连同分隔符一起省略。"""
    parts = [values[key] for key in filename_parts(template) if values[key]]
    if not parts:
        return values['title']
    if len(parts) == 2 and template in ('title_quality', 'title_id'):
        return f'{parts[0]} [{parts[1]}]'
    return (' - ' if template == 'uploader_title' else '_').join(parts)


def _component(value, limit):
    """沿用 yt-dlp 的非法字符替换，按 Windows 的 UTF-16 长度截断，不能切开表情。"""
    from yt_dlp.utils import sanitize_filename
    raw = str(value or '').strip()[:512]
    text = sanitize_filename(raw).encode('utf-16-le', 'ignore')[:limit * 2].decode('utf-16-le', 'ignore').strip(' .')
    if re.match(r'(?i)^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³]) *(?:\.|$)', text):
        return '_' + text
    return text


def literal_template(path):
    # yt-dlp 先展开环境变量再填模板。%% 与 $ 混用时仍可能展开 %PATH%，
    # 让这两个符号都到填模板时才出现（未定义字段的默认值）。
    return path.replace('%', '%(vd_percent|%)s').replace('$', '%(vd_dollar|$)s')


def _author(task):
    info = task.video.info
    return info.get('uploader') or info.get('channel') or info.get('creator') or task.video.uploader


def _stem(task, plan, live_start=''):
    from . import clip
    info = task.video.info
    work = _component(info.get('id'), 40)
    # 直播标题的时间只到分钟，自己加到秒。Pixiv 选页的「1/3 张」只用于显示，目录仍与整部共用。
    title = (task.live and info.get('vd_title')) or info.get('title') or (task.video.title if task.video.title != task.video.url else '')
    keys = filename_parts(plan.template)
    title = _component(title, 100 if len(keys) == 1 else 80) or work or '作品'
    tag = task.option.tag
    if task.option.kind == 'gallery' and task.compressed_gallery:
        tag = ''  # gallery_paths 已为各个命名预设加上「 [压缩图]」
    elif plan.template != 'title_quality' and (task.option.kind != 'video' or tag in ('默认', '动图')):
        tag = ''  # 旧预设保留 [图文]、[TXT · 3 章] 等原有格式
    values = dict(title=title, author=_component(_author(task), 30), id=work, published=plan.published,
                  saved=plan.saved, quality=_component(tag, 30), episode=plan.episode)
    if 'title' in keys and (title == plan.episode or title.startswith(plan.episode + ' ')):
        values['episode'] = ''
    suffix = ''
    if live_start:
        if plan.template.startswith('custom:'):
            suffix = ' ' + live_start
        else:
            values['title'] += ' ' + live_start
    if task.section:
        suffix += f' [片段 {clip.label(task.section)}' + (' 精确]' if task.precise else ']')
    # 给片段、重名编号、弹幕版、字幕语言和临时扩展名留空间，优先缩短标题，保留末尾的 ID 和日期。
    stem = compose_name(plan.template, values)
    used = len((stem + suffix).encode('utf-16-le')) // 2
    if used > 170 and 'title' in keys:
        values['title'] = _component(title, max(8, len(title.encode('utf-16-le')) // 2 - (used - 170)))
        stem = compose_name(plan.template, values)
    return stem + suffix


def final_stem(task, fallback):
    """成品移出临时目录时才确定保存日期。按字段重新组合，不能误改发布日期或标题里的数字。"""
    plan = task.naming
    if plan and 'saved' in filename_parts(plan.template) and plan.saved != (today := time.strftime('%Y%m%d')):
        return _stem(task, replace(plan, saved=today))
    return fallback


def output_template(task, s, now_name):
    """输出文件名模板。只让 yt-dlp 填实际扩展名，不把站点提供的内容当成模板。"""
    plan = task.naming or TaskNaming.capture(task, s)
    if not plan.saved:
        task.naming = plan = replace(plan, saved=time.strftime('%Y%m%d'))
    stem = _stem(task, plan, (task.began or now_name()) if task.live else '')
    path = task.out_dir
    if plan.subfolder in ('platform', 'platform_uploader'):
        path = os.path.join(path, _component(task.video.platform, 40) or '其它')
    if plan.subfolder == 'platform_uploader':
        path = os.path.join(path, _component(_author(task), 40) or '未知作者')
    if plan.subfolder != 'none' and not task.files._inside(path):
        raise OSError('自动分出的文件夹指向了保存目录以外，请更换保存位置')
    return literal_template(os.path.join(path, stem)) + '.%(ext)s'


def signature(path, directory=False):
    try:
        s = os.lstat(path)
        if not (stat.S_ISDIR if directory else stat.S_ISREG)(s.st_mode) or not s.st_ino:
            return None
        return [s.st_dev, s.st_ino] + ([] if directory else [s.st_size, s.st_mtime_ns])
    except (OSError, ValueError):
        return None


def output_paths(outputs, fallback):
    """旧记录只认明确的单文件，新记录按清单核对。目录不能当成文件清单。"""
    if outputs is None:
        stamp = signature(fallback) if fallback else None
        return [(fallback, stamp)] if stamp else []
    return [(f['path'], f['stamp']) for f in outputs if isinstance(f, dict) and f.get('stamp')
            and isinstance(f.get('path'), str) and signature(f['path']) == f['stamp']]


def batch_file_count(tasks):
    """文件变动、丢失或没有可用清单时，仍然统计本来应传的文件。"""
    return sum(max(1, len(t.get('outputs') or [])) for t in tasks if t.get('status') == 'completed')


def batch_paths(tasks):
    """引擎只交回选中的成品，文件编号同 queue.OutputFile。"""
    for task in tasks:
        base = task.get('filePath')
        if task.get('status') != 'completed' or not base:
            continue
        if 'outputs' not in task:
            yield from output_paths(None, base)
            continue
        for f in task.get('outputs') or []:
            rel = f.get('relative', '')
            path = os.path.join(base, rel) if rel else base
            if rel and (os.path.splitdrive(rel)[0] or os.path.isabs(rel) or '..' in rel.replace('\\', '/').split('/')
                        or os.path.realpath(path) != os.path.join(os.path.realpath(base), rel)):
                continue
            stamp = signature(path)
            if not stamp:
                continue
            # GetFileInformationByHandle 返回 32 位卷序列号，Python 的 st_dev 可能是 64 位。
            volume = stamp[0] & 0xffffffff if os.name == 'nt' else stamp[0]
            if f.get('id') == f'{volume:x}:{stamp[1]:x}' and stamp[2:] == [f.get('size'), f.get('modified')]:
                yield path, stamp


def _real(path):
    try:
        return os.path.realpath(path)
    except OSError:             # 盘在，但是打不开（没联网的 NAS、没解锁的盘）：先照写的记着，打得开了再算
        return os.path.abspath(path)


def away(folder):
    """盘没插、没解锁，网络盘没连上，进不去。只是文件夹被删了的不算：里面的也一起没了"""
    while not os.path.lexists(folder) and os.path.dirname(folder) != folder:
        folder = os.path.dirname(folder)
    return not os.path.isdir(folder)


class Torn(Exception):
    """成品在原来的文件里改，改到一半出错了：不能当成下好的"""

    def __init__(self):
        super().__init__('写封面写到一半出错了，存下来的后半截放不了：保存位置可能断开过一下。连好以后再重试，会重新下载')


class TaskFiles:
    def __init__(self, root):
        self.root = _real(root)
        self._lock = threading.RLock()
        self._dirs = {}
        self._files = {}
        self._subdirs = {}
        self._sealed = set()
        self._streams = set()
        self._live = set()
        self._active = set()
        self._made = set()          # 为了存文件新建的文件夹：取消以后空着的话收回
        self._lent = set()          # 归了别的任务的文件
        self._cut = {}              # 下到一半盘不见了、来不及登记的：{「.vd-」文件夹: 里面哪几个名字是自己的}
        self._editing = ''          # 正在原地改的成品，见 editing
        self._kept = None           # 移动硬盘没插、网络盘没连上时打开的软件：登记的先原样留着

    def _inside(self, path):
        try:        # 网络盘最上面那一层（\\nas\共享名）末尾没有反斜杠，D:\ 这样的有：都加上再比。commonpath 碰到前一种会报错
            root, real = (os.path.normcase(p).rstrip(os.sep) + os.sep for p in (self.root, os.path.realpath(path)))
        except (ValueError, OSError):
            return False
        return real.startswith(root)

    def _back(self):
        """盘插回来了：真实位置再算一次（网络盘连上前后不是一个写法），把留着的登记核对一遍再用"""
        if os.path.isdir(self.root):
            self.root = _real(self.root)
            if self._kept:
                data, self._kept = self._kept, None
                self.restore(data)

    def open(self):
        """开始下之前先调这个，后面读写登记的才都是接回来以后的。保存位置打不开就抛 OSError"""
        os.makedirs(self.root, exist_ok=True)       # 不拿锁：断了的网络盘要等很久才回话，界面存盘也要用这把锁
        with self._lock:
            self._back()

    def makedirs(self, folder, leaf=''):
        """建文件夹（和里面的 leaf），记下哪几层是新建的。保存位置本身不算"""
        with self._lock, _folder_lock:
            self.open()
            if not self._inside(folder):
                raise OSError('下载文件夹的位置发生了变化，请检查保存位置')
            new, at = [], os.path.abspath(folder)
            while not os.path.lexists(at) and self._inside(at) and os.path.realpath(at) != self.root:
                new.append(at)
                at = os.path.dirname(at)
            os.makedirs(folder, exist_ok=True)
            self._made.update(new)
            if leaf:
                os.mkdir(leaf)

    def output(self, path, kind, index=0, existing=False):
        stamp = signature(path) if path and self._inside(path) else None
        if stamp and (not existing or self._files.get(path) == stamp):
            return dict(path=path, kind=kind, index=index, ext=os.path.splitext(path)[1][1:].lower(), stamp=stamp)

    def temp(self, target):
        """yt-dlp 的 temp 和最终输出分开。同名的另一个任务不会复用这些分片。"""
        parent, name = os.path.split(os.path.abspath(target))
        with self._lock:
            self._back()
            for folder, (original, identity) in self._dirs.items():
                if not identity or original != target or signature(folder, True) != identity:
                    continue
                # 暂停期间被换过文件、有人放进同名文件，整组都不接管。
                if folder in self._active or all(
                        self._files.get(p) and self._files[p] == signature(p)
                        for p in (os.path.join(folder, x) for x in os.listdir(folder))
                        if not re.search(r'\.old-[0-9a-f]{32}$', p)):  # 网站换了文件，旧的半截不接着用
                    self._active.add(folder)
                    self.stream(os.path.join(folder, name))
                    return os.path.join(folder, name)
            folder = os.path.join(parent, '.vd-' + uuid.uuid4().hex[:16])
            self.makedirs(parent, folder)
            self._active.add(folder)
            self._dirs[folder] = [target, signature(folder, True)]
            path = os.path.join(folder, name)
            self.stream(path)
            return path

    def stream(self, path):
        with self._lock:
            self._streams.add(os.path.abspath(path))

    def watch(self, ydl, task):
        self._active.clear()
        self._sealed.clear()
        if task.live:
            name = task._expected_name
            if name:
                self._live = {p for p in (name, os.path.splitext(name)[0] + '.ts') if not os.path.lexists(p)}
            return
        if not hasattr(ydl, 'get_output_path'):
            return
        output, download = ydl.get_output_path, ydl.dl
        covers = set()

        def path(dir_type='', filename=None):
            dest = output(dir_type, filename)
            # 最终文件也要隔离，否则下载器会先看到旁边的同名成品，直接返回「已下载」。
            return self.temp(dest) if filename and dir_type in ('', 'default', 'temp', 'thumbnail') else dest

        def dl(name, *args, **kwargs):
            self.stream(name)
            info = args[0] if args else kwargs.get('info')
            # 封面早于视频写完。中途取消时没有最终结果，只认下载器此刻交回的文件和签名。
            if ydl.params.get('writethumbnail') and info:
                for thumb in info.get('thumbnails') or ():
                    cover = thumb.get('filepath')
                    if not cover or cover in covers:
                        continue
                    folder = os.path.dirname(cover)
                    if folder in self._active and signature(folder, True) == self._dirs[folder][1]:
                        self.finished(cover, changed=True)
                        covers.add(cover)  # 双流只记一次。暂停恢复后会重新校验目录并重新下载封面。
            part = os.path.abspath(name) + '.part'
            state = part + '.vdstate'
            if os.path.lexists(state) or os.path.lexists(state + '.tmp'):
                from . import fastdl, fastfd
                # 多连接预分配的文件中间还有空洞。只保留本任务的旧进度，普通下载器从头开始。
                with self._lock:
                    for p in (part, state, state + '.tmp'):
                        if os.path.lexists(p) and (p not in self._files or self._files[p] != signature(p)):
                            raise fastdl.DownloadFailed('临时文件已变动，请检查保存目录')
                    if not fastfd.can_resume(info, ydl.params):
                        fastdl.park_partial(part, state)
            return download(name, *args, **kwargs)

        ydl.get_output_path, ydl.dl = path, dl
        return True

    def reopen(self, path, companions):
        # 只重新启用这一个目录，绝不把邻居或途中换入的文件登记为下载所得。
        with self._lock:
            self._back()
            folder = os.path.dirname(path)
            if (folder not in self._dirs or not self._inside(folder)
                    or signature(folder, True) != self._dirs[folder][1]):
                raise OSError('原任务目录已变动，已保留现有文件，请检查保存位置')
            for p in (path, *companions):
                parent = os.path.dirname(p)
                if (not self._files.get(p) or signature(p) != self._files[p] or not self._inside(p)
                        or parent != folder and (os.path.dirname(parent) != folder
                        or not self._subdirs.get(parent) or signature(parent, True) != self._subdirs[parent])):
                    raise OSError('原文件已变动，已保留现有文件，请检查保存位置')
            self._active = {folder}
            self._sealed.update((path, *companions))

    def check(self, path):
        """核对并返回本任务登记的文件签名。被替换的文件不能移动、覆盖、删除或上传。"""
        if not self._active:
            return None
        stamp = self._files.get(path)
        if not stamp or stamp != signature(path) or not self._inside(path):
            raise OSError('下载文件已变化，请重新下载')
        return stamp

    def finished(self, path, *, changed=False):
        """只在下载器刚交还文件，或本程序确实生成了新文件时登记。"""
        if not self._active:
            return
        with self._lock:
            folder = os.path.dirname(path)
            identity = self._dirs[folder][1] if folder in self._active else self._subdirs.get(folder)
            stamp = signature(path)
            if not stamp or not identity or signature(folder, True) != identity or not self._inside(path):
                raise OSError('下载文件位置已变化，请重新下载')
            if not changed and path in self._files and self._files[path] != stamp:
                raise OSError('下载文件已变化，请重新下载')
            self._files[path] = stamp
            self._sealed.add(path)

    def make_data_dir(self, folder):
        if not self._active:
            return
        with self._lock:
            if os.path.dirname(folder) not in self._active or not self._inside(folder):
                raise OSError('弹幕临时目录已变化，请重新下载')
            os.mkdir(folder)
            self._subdirs[folder] = signature(folder, True)

    def publish(self, task, original, rename=''):
        """在同盘一次移出成品。同组视频、字幕、弹幕和封面共用一个空闲名字。rename：成品换成这个名字（不带扩展名）"""
        folder, name = os.path.split(original)
        stem = os.path.splitext(name)[0]
        rename = final_stem(task, rename or stem)
        root = os.path.dirname(folder)
        if folder not in self._active or not self._inside(folder) or signature(folder, True) != self._dirs[folder][1]:
            raise OSError('下载临时目录已变化，请重新下载')
        parts = {}
        for p in (task.filepath, task.burned_path, task.danmaku_xml, *task.attachments):
            if not p or p in parts or not signature(p):
                continue  # 嵌入字幕后已删掉独立字幕
            parent, leaf = os.path.split(p)
            if not leaf.startswith(stem) or parent not in (folder, os.path.join(folder, '弹幕数据')):
                raise OSError('下载文件位置已变化，请重新下载')
            dest = root if parent == folder else os.path.join(root, '弹幕数据')
            if not self._inside(dest):
                raise OSError('保存目录已变化，请重新下载')
            if dest != root:
                os.makedirs(dest, exist_ok=True)
            self.check(p)
            parts[p] = (os.path.join(dest, rename), leaf[len(stem):], self._files[p])
        if task.filepath not in parts:
            raise OSError('没有找到本次下载的成品')
        with _publish_lock:
            for i in range(1, 10001):
                suffix = '' if i == 1 else f' ({i})'
                targets = {p: base + suffix + ext for p, (base, ext, _) in parts.items()}
                if any(os.path.lexists(t) for t in targets.values()):
                    continue
                moved = []
                try:
                    for p, target in targets.items():
                        if signature(p) != parts[p][2]:
                            raise OSError('下载文件已变化，请重新下载')
                        _move_new(p, target)
                        moved.append(p)
                except OSError as e:
                    for p in reversed(moved):
                        if signature(targets[p]) == parts[p][2]:
                            _move_new(targets[p], p)
                    if isinstance(e, FileExistsError):
                        continue
                    raise
                break
            else:
                raise OSError('同名文件太多，请更换下载目录')
        task.filepath = task._expected_name = targets[task.filepath]
        task.burned_path = targets.get(task.burned_path, '')
        task.danmaku_xml = targets.get(task.danmaku_xml, '')
        task.attachments = {targets[p]: k for p, k in task.attachments.items() if p in targets}
        self.cleanup()

    def owns(self, path):
        """这个文件是本任务下的，后来也没有被动过"""
        with self._lock:
            return bool(self._files.get(path)) and self._files[path] == signature(path)

    def release(self, paths):
        """这些文件归别的任务了：以后取消、清理都不碰。不去看盘：这个任务的盘可能正连不上，要等很久"""
        with self._lock:
            self._lent.update(paths)
            for path in paths:
                self._files.pop(path, None)
            if self._kept:      # 留着的也去掉，不然接回来又成了自己的。换成新的一份：后台可能正在把旧的那份写进文件
                self._kept = {**self._kept, 'files': {p: s for p, s in self._kept['files'].items() if p not in self._lent}}

    def has_temp(self):
        """「.vd-」临时文件夹里还留着东西。图文的图直接存在用户的文件夹里，不是临时文件"""
        with self._lock:
            had = self._kept or {'dirs': self._dirs, 'files': self._files, 'cut': self._cut}
            return bool(had.get('cut')) or any(os.path.dirname(path) in had['dirs'] for path in had['files'])

    def remember(self, path):
        with self._lock:
            stamp = signature(path)
            if stamp and self._inside(path) and path not in self._lent:
                self._files[path] = stamp

    def collect(self, last=False):
        """只在下载器交还文件时调用。取消、重开软件都不能重新认领。
        last：下载器停下来了。盘这时候不见了就登记不了，先记下名字，等它回来再清。界面存盘时来问的不算：
        好好暂停的，可能只是正在等网络盘回话"""
        with self._lock:
            for path in self._live:
                self.remember(path)
            for folder, (original, identity) in self._dirs.items():
                if folder not in self._active or not identity:
                    continue
                base, ext = os.path.splitext(os.path.basename(original))
                exact = {base + '.temp' + ext}
                for path in self._streams:
                    if os.path.dirname(path) == folder:
                        name = os.path.basename(path)
                        exact.update(name + x for x in ('', '.part', '.part.vdstate', '.part.vdstate.tmp', '.ytdl', '.ytdl.tmp'))
                now = signature(folder, True)
                if now == identity and os.path.dirname(self._editing) != folder:
                    self._cut.pop(folder, None)
                    self._claim(folder, exact)
                elif now == identity or last and now is None and not os.path.isdir(self.root):
                    self._cut[folder] = sorted(exact | {os.path.basename(self._editing)} - {''})

    @contextlib.contextmanager
    def editing(self, path):
        """往 MP4 里写封面是在原来的文件里改：后面的几个 GB 要整个往后挪，慢的盘要好几分钟，退出软件时等不完。
        挪到一半的放得开头、后面全是花的，不能登记成下好的；记进 _cut，重新打开时清掉重下"""
        self._editing = path and os.path.abspath(path)
        try:
            yield
        except Torn:            # 改到一半出错的也一样：不登记，重试、取消时清掉
            raise
        except BaseException:
            self._editing = ''
            raise
        self._editing = ''

    def _claim(self, folder, exact):
        with contextlib.suppress(OSError):
            for name in os.listdir(folder):
                # 网站换了文件时改名留下的旧半截（fastdl.park_partial）也是这个任务的：续传不用它，下完、取消时一起清
                if name in exact or re.sub(r'-Frag\d+(?:\.part)?$|\.old-[0-9a-f]{32}$', '', name) in exact:
                    path = os.path.join(folder, name)
                    if path not in self._sealed:
                        self.remember(path)

    def _claim_cut(self):
        """盘回来了：来不及登记的认回来，只为了清掉。断开前最后那几下写没写进盘说不准，不能接着用。返回是哪几个成品的"""
        back = set()
        if self._cut and os.path.isdir(self.root):
            for folder, names in self._cut.items():
                if folder in self._dirs and signature(folder, True) == self._dirs[folder][1]:       # 还是当初自己建的那个
                    self._claim(folder, names)
                    back.add(self._dirs[folder][0])
            self._cut.clear()
        return back

    def drop_cut(self):
        """重新下之前：半路断开留下的那一份清掉。别的（能接着下的、下好的）不动"""
        with self._lock:
            for target in self._claim_cut():
                self.cleanup(target)

    def cleanup(self, old=None):
        with self._lock:
            self._back()
            self._claim_cut()
            removed = 0
            for path, stamp in list(self._files.items()):
                folder = os.path.dirname(path)
                if old and self._dirs.get(folder, [None])[0] != old:
                    continue
                if not stamp or not self._inside(path) or signature(path) != stamp:
                    continue
                try:
                    os.remove(path)
                except OSError:
                    continue
                del self._files[path]
                removed += 1
            for folder, identity in list(self._subdirs.items()):
                if old and self._dirs.get(os.path.dirname(folder), [None])[0] != old:
                    continue
                if identity and self._inside(folder) and signature(folder, True) == identity:
                    with contextlib.suppress(OSError):
                        os.rmdir(folder)  # 只收回本任务建立的空目录
                        del self._subdirs[folder]
            for folder, (original, identity) in list(self._dirs.items()):
                if identity and (not old or old == original) and self._inside(folder) and signature(folder, True) == identity:
                    with contextlib.suppress(OSError):
                        os.rmdir(folder)
                        del self._dirs[folder]
            for folder in sorted(self._made, key=len, reverse=True):
                with contextlib.suppress(OSError), _folder_lock:
                    if self._inside(folder):
                        os.rmdir(folder)  # 里面还有东西就删不掉，正好留着
                        self._made.discard(folder)
            return removed

    def dump(self):
        with self._lock:
            return self._kept or {'dirs': self._dirs.copy(), 'files': self._files.copy(), 'subdirs': self._subdirs.copy(),
                                  'made': sorted(self._made), 'cut': self._cut.copy()}

    def restore(self, data):
        if not isinstance(data, dict):
            return
        if not os.path.isdir(self.root) and all(isinstance(data.get(k), dict) for k in ('dirs', 'files', 'subdirs')):
            self._kept = data
            return
        made = data.get('made')
        self._made.update(p for p in (made if isinstance(made, list) else ()) if isinstance(p, str) and self._inside(p)
                          and os.path.realpath(p) != self.root)
        for key in ('dirs', 'files', 'subdirs'):
            entries = data.get(key)
            if not isinstance(entries, dict):
                continue
            for path, value in entries.items():
                if not isinstance(path, str) or not isinstance(value, list) or not self._inside(path):
                    continue
                if key == 'dirs':
                    if (len(value) == 2 and isinstance(value[0], str) and value[1]
                            and re.fullmatch(r'\.vd-[a-f0-9]{16}', os.path.basename(path))
                            and signature(path, True) == value[1]):
                        self._dirs[path] = value
                elif key == 'subdirs':
                    if (os.path.dirname(path) in self._dirs and os.path.basename(path) == '弹幕数据'
                            and signature(path, True) == value):
                        self._subdirs[path] = value
                elif len(value) == 4 and signature(path) == value:
                    self._files[path] = value
        cut = data.get('cut')
        self._cut.update((p, names) for p, names in (cut if isinstance(cut, dict) else {}).items()
                         if p in self._dirs and isinstance(names, list))
