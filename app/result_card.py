"""解析结果卡片、行状态与弹幕提示。"""
import uuid
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QVBoxLayout
from . import core
from .ui import Card, Spark
from .widgets import cover_url


def will_burn(s, info, option):
    """按现在的设置，这个选项下完以后会不会生成弹幕版"""
    return bool(s.save_danmaku and s.burn_danmaku and option.kind == 'video' and core.has_danmaku(info))


def danmaku_tag(s):
    """解析卡片上「弹幕」标签的字、鼠标放上去的说明。有用户以为只能下弹幕版（#32）：写明会下成什么、在哪改。"""
    if not s.save_danmaku:
        return '有弹幕', '现在下到的是没有弹幕的原视频。想要弹幕：点亮输入框下面的「弹幕」'
    if not s.burn_danmaku:
        return '弹幕', ('下到的是原视频，另外存一份 .danmaku.ass 弹幕文件：PotPlayer、VLC 打开视频时自动显示，可以在播放器里关。\n'
                      '不要弹幕：点一下输入框下面的「弹幕」关掉')
    return '弹幕版', ('会下成弹幕版：弹幕画进视频里，' + ('原视频也会留下。' if s.keep_original else '不另外留原视频。') +
                   '\n不要弹幕：点一下输入框下面的「弹幕」关掉')


def danmaku_chip_tip(s):
    on = ('另外存一份 .danmaku.ass 弹幕文件，PotPlayer、VLC 打开视频时自动显示' if not s.burn_danmaku else
          '下成弹幕版（弹幕画进视频里），原视频也留下' if s.keep_original else '下成弹幕版（弹幕画进视频里），不另外留原视频')
    return f'B站视频的弹幕\n打开：{on}\n关闭：只要原视频，没有弹幕'


class ResultRow:
    def __init__(self, token, url):
        self.token = token
        self.url = url
        self.state = 'parsing'
        self.ks_note = ''            # 只在当前卡片显示补全失败的原因，不写入历史
        self.ks_progress = ''        # 正在自动补全时显示第三方服务名称
        self.run = 0                 # 第几次解析：又重新解析了，前一次的结果就不算数了
        self.begun = 0               # 轮到了、开始解析的是第几次（和 run 不一样 = 还在排队）
        self.held = False            # 先停着，还没解析：点了「暂停解析」，或者上次关掉软件时还没轮到（见 kept_results.py）
        self.again = False           # 重新解析（登录了 B站、再查一次）还排着队就点了「暂停解析」：原来的结果先用着，点「继续解析」接着查
        self.asked = 0               # 是第几个去解析的（所有卡片一起数）：网站要人机验证了，在那以前加进来的都先停着
        self.sent = 0.0              # 什么时候轮到、问出去的：用户在那以后才做完验证、说要接着来，它再回话说要验证就不算数
        self.gate = ''               # 因为哪个网站要人机验证才停住的：用户做完了自己接着来
        self.busy = ''               # 因为哪个网站说太频繁才停住的（「再查一次」没轮到的也记着，它随后要验证了，一起等）。用户自己点「暂停解析」停的，两个都是空的
        self.sid = uuid.uuid4().hex  # 存一份在本机时的编号
        self.title = ''              # 上次解析出来的标题：放得太久、读到的东西清掉了，还看得出是哪一个
        self.cached = 0.0            # 直接用了以前解析这个链接的结果，没有去问网站（parse_cache.py）：那是什么时候解析的
        self.recall = False          # 正在读那一份：马上就有，不算在排队的里面
        self.kept = None             # 存着的是什么样：(选择和状态, 视频, 列表)；None = 还没存
        self.video = None
        self.error = ''
        self.error_raw = ''
        self.card = None
        self.combo = None
        self.cover = None
        self.badge = None
        self.dm_tag = None           # 「弹幕版」标签：改了设置要跟着变
        self.dl_btn = None
        self.spark = None
        self.status_text = ''        # 解析前的准备工作（如「正在准备 YouTube 组件」）
        self.status_label = None
        self.outdated = False        # 报错像是解析内核过期了
        self.why = None              # 为什么没解析成功、怎么办（explain.Why）
        self.extra = None            # 网页嗅探到的资源：解析时要带上的请求头、Cookie、标题（见 sniff_ui.py）
        self.hist = []               # 这个视频下载过的记录（后台查好的，「已下载」标记和「全部下载」用）
        self.pending_render = True   # 卡片内容还在排队等着画（一次加入很多链接时分批画）
        self.picked = None           # 用户在下拉框里手动选的清晰度（格式）：卡片重画后选回去
        self.pick = None             # 图文帖：只下其中几张（第几张的元组）；None = 全部
        self.auto_download = False   # 从选集加入：解析完自动下载
        self.auto_first = False      # 这个链接的第一个视频是不是自动下载的：里面还有别的视频的，跟着它
        self.listed = None           # 现在画着的是哪几个选项：下载时又变了的，要重画（见 _follow）
        self.before = None           # 「再查一次」之前的结果（ParsedVideo）：这次没查成就用回它
        self.from_collection = False
        self.private_pick = False    # 从 Pixiv 私密收藏加入，不记录解析历史，不缓存封面到磁盘
        self.private_account = ''    # 勾选时核实的账号，解析完成后再比对
        self.playlet = None          # 选集提示：短剧的作品编号和标题，或普通合集的集号
        self.collection = None       # 列表卡片（state='list'：B站 主页 / 收藏夹 / 播放列表）：选集窗口的内容

    @property
    def cover_url(self):
        return cover_url(self.video.info) if self.video else ''


class ResultCard(Card):
    """一条解析结果：上半部分随解析状态重建，下半部分是这个视频的下载进度（一直保留）。"""

    def __init__(self):
        super().__init__(radius=16)
        self.v = QVBoxLayout(self)
        self.v.setContentsMargins(14, 14, 16, 14)
        self.v.setSpacing(12)
        self.body = None
        self.tasks = QVBoxLayout()
        self.tasks.setSpacing(10)
        self.v.addLayout(self.tasks)

    def event(self, e):
        result = super().event(e)
        if e.type() in (QEvent.Resize, QEvent.LayoutRequest) and self.body is not None:
            # 滚动区按单行高度分配空间，标签、错误说明或按钮换行后要按实际宽度重新留足高度。
            height = max(0, self.v.totalHeightForWidth(self.width()))
            if self.minimumHeight() != height:
                self.setMinimumHeight(height)
        return result

    def set_body(self, w):
        if self.body is not None:
            self.v.removeWidget(self.body)
            for sp in self.body.findChildren(Spark):
                sp.set_busy(False)
            self.body.deleteLater()
        self.body = w
        self.v.insertWidget(0, w)
