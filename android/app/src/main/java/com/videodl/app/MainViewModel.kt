package com.videodl.app

import android.app.Application
import android.content.Context
import android.net.Uri
import android.os.PowerManager
import android.webkit.CookieManager
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshotFlow
import androidx.compose.ui.graphics.asImageBitmap
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicLong

/** 解析内核（yt-dlp）：version 正在用的版本；downloaded 已下载的新版本（重启 App 后生效）；active 这次用的是在线更新的版本 */
data class CoreInfo(val version: String, val bundled: String, val downloaded: String, val active: Boolean)

/** save：图文的存法（图片 + 视频 / 动态照片 / 只要图片），别的选项是空的 */
data class QualityOpt(val label: String, val tag: String, val kind: String, val size: Long, val res: Int, val streams: Int,
                      val save: String = "") {
    /** 卡片上那一行窄，放不下全部：知道大小时不写码率（大小更要紧，展开的列表里都写着） */
    val short get() = if (size > 0) label.split(" · ").filterNot { it.endsWith("bps") }.joinToString(" · ") else label
}
data class HistoryHit(val quality: String, val uri: String, val ts: Double)
data class CollectionInfo(val kind: String, val title: String, val current: Int, val count: Int, val pos: String = "")
/** invalid：B站 收藏夹里已经失效（被删 / 下架）的视频，灰着显示、不能勾 */
/** group：B站 合集里有分P的那一集的标题（这一行是其中一个分P），no：第几集，p：第几P（见 app/collection.py） */
data class Episode(val index: Int, val url: String, val title: String, val duration: Double, val invalid: Boolean = false,
                   val group: String = "", val no: Int = 0, val p: Int = 0)
/** B站 主页 / 我的收藏夹 的一个来源（投稿视频、某个收藏夹、合集…），选集面板顶上可以切换 */
data class EpisodeSource(val key: String, val label: String, val count: Int)
data class HistoryRecord(val id: Long, val title: String, val platform: String, val quality: String, val uri: String,
                         val size: Long, val ts: Double, val url: String, val exists: Boolean,
                         val sectionId: Long = -1, val origTitle: String = "")

/** 分区（和电脑版共用 app/history.py）：icon 是图标名，如 "star"、"brand_bilibili"。
 *  kind：video 视频分区（放下载好的视频）/ pan 网盘分区（放网盘分享的解析记录） */
data class Section(val id: Long, val name: String, val icon: String, val builtin: Boolean, val count: Int, val kind: String = "video",
                   val hidden: Boolean = false)

/** 正在新建（section = null）或编辑的分区；moveIn / moveParse：新建后把这条记录移进去 */
data class SectionEdit(val section: Section?, val moveIn: HistoryRecord?, val kind: String = "video", val moveParse: ParseRecord? = null)

/** 解析记录（历史记录页、网盘分区）：解析过的视频或网盘分享，点一下重新解析。kind：video / pan */
data class ParseRecord(val id: Long, val kind: String, val title: String, val origTitle: String, val platform: String,
                       val url: String, val info: String, val ts: Double, val sectionId: Long)

/** 图文帖里的一张图：第几张（从 1 起）、小图、有没有实况视频、原图 */
data class GalleryImage(val i: Int, val thumb: String, val live: Boolean, val url: String)

/** 解析结果里的一张卡片：视频、网盘分享、Telegram 对话 */
sealed interface ResultCard {
    /** 第几批加进来的：后加的排在上面（见 MainViewModel.cards） */
    val batch: Int
    /** 在列表里的编号，不能重复（重复会闪退） */
    val cardKey: String
}

class VideoItem(val id: Long, val url: String, override val batch: Int) : ResultCard {
    override val cardKey get() = "v$id"
    var state by mutableStateOf("parsing")        // parsing / ok / error
    var waiting by mutableStateOf(false)           // parsing 时：还在排队，没轮到
    var note by mutableStateOf("")                 // parsing 时：为什么要多等一会儿（YouTube 拦了一下，自动再试）
    var title by mutableStateOf(url)
    var platform by mutableStateOf("")
    var uploader by mutableStateOf("")
    var duration by mutableStateOf(0.0)
    var thumbnail by mutableStateOf("")
    var error by mutableStateOf("")
    var locked by mutableStateOf("")
    var options by mutableStateOf(listOf<QualityOpt>())
    var selected by mutableStateOf(0)
    var subs by mutableStateOf(listOf<String>())
    var history by mutableStateOf(listOf<HistoryHit>())
    var collection by mutableStateOf<CollectionInfo?>(null)
    var gallery by mutableStateOf("")              // 图文帖：「17 张图片」（空 = 视频）
    var images by mutableStateOf(listOf<GalleryImage>())    // 图文帖的每张图（小缩略图、选图片）
    var pick by mutableStateOf<Set<Int>?>(null)    // 图文帖：只下这几张（第几张）；null = 全部
    var danmaku by mutableStateOf(false)           // B站 视频有弹幕（可以生成弹幕版）
    var commentCount by mutableStateOf(0)          // B站显示的评论数（可以抓取评论区）
    var outdated by mutableStateOf(false)          // 解析失败，报错像是解析内核过期了
    var errorBody by mutableStateOf("")            // 解析失败：怎么办（error 是一句话说出了什么事）
    /** 解析失败时卡片上多给的按钮（app/explain.py）：login 去登录 / again 重新登录 / maybe 登录这个网站（不一定有用）/ import 怎么导入登录信息 */
    var act by mutableStateOf("")
    var loginSite = ""                             // 要登录哪个网站（主域名）
    var dead by mutableStateOf(false)              // 链接不对、加了密：重试也没用
    var help by mutableStateOf("")                 // 「看详细步骤」打开帮助里的哪一条（标题）
    var latestError = ""                           // 查到已经是最新内核时换上的报错（不再叫人去更新内核）
    var key = ""
    var fromCollection = false
    /** 列表卡片（state = "list"：B站 主页 / 收藏夹 / 播放列表）：选集面板的内容，点「选择视频」再打开 */
    var sheet: JSONObject? = null
    var listLabel by mutableStateOf("")     // 列表的类型：UP 主主页 / 收藏夹 / 合集…
    var listInfo by mutableStateOf("")      // 投稿视频 305 个 · 共 19 个列表
    var clip: Pair<Double, Double>? = null      // 上次「只下一段」填的时间（再打开时还在）
    var autoRes: Int? = null          // 从选集加入且勾了「自动下载」：解析完按这个清晰度下载（0 = 最高）

    /** 图文只选了几张时，清晰度那一行跟着写「所选 2 张图片」（原来是「全部 17 张图片」），实况也只数选中的。
     *  和电脑版 core.picked_label 一致，改这里要一起改 */
    fun pickedLabel(o: QualityOpt, text: String): String {
        val p = pick
        if (p == null || o.kind != "gallery") return text
        val lives = images.count { it.live && it.i in p }
        return text.replace(Regex("^全部 \\d+ 张图片"), "所选 ${p.size} 张图片")
            .replace(Regex(" \\+ \\d+ 段实况视频"), if (lives > 0) " + $lives 段实况视频" else "（都没有实况视频）")
            .replace(Regex(" · 其中 (\\d+) (张存成动态照片.*)")) { m ->
                if (lives > 0) " · 其中 ${minOf(lives, m.groupValues[1].toInt())} ${m.groupValues[2]}" else "（都没有实况视频）"
            }
    }
}

/** 选集窗口的内容。key / sources：B站 主页、收藏夹这类有好几个来源的列表（换来源时 episodes 跟着换） */
class EpisodeSheet(val kind: String, val title: String, val current: Int, episodes: List<Episode>,
                   val key: String = "", val sources: List<EpisodeSource> = emptyList(), source: String = "",
                   val episodeCount: Int = 0) {      // B站 合集一共几集（有分P展开时和 episodes 的个数不一样）
    var episodes by mutableStateOf(episodes)
    var source by mutableStateOf(source)
    var switching by mutableStateOf(false)
}

/** 导入的某个网站的登录信息：ageDays 导入了几天；expires 登录什么时候过期（秒，0 看不出来） */
data class CookieSite(val site: String, val name: String, val count: Int, val ageDays: Int, val expires: Long) {
    val expired get() = expires > 0 && expires * 1000 < System.currentTimeMillis()
}

/** 一个网站的登录还有没有效（问过网站了）。state：ok 有效 / bad 失效 / saved 没法确认 */
data class LoginState(val state: String, val text: String)

data class BiliAccount(val loggedIn: Boolean, val name: String = "", val vipLabel: String = "", val expired: Boolean = false)

class MainViewModel(app: Application) : AndroidViewModel(app) {
    companion object {
        /** 编码偏好里能单独指定的编码（和解析核心 core.py 的 CODEC_PREFS 一致） */
        val CODECS = linkedMapOf("h264" to "H.264", "h265" to "H.265", "av1" to "AV1", "vp9" to "VP9")
        /** 弹幕显示范围：画面高度的百分之几（和电脑版 config.py 的 DANMAKU_AREAS 一致） */
        val DANMAKU_AREAS = linkedMapOf(10 to "10%", 25 to "1/4", 50 to "半屏", 75 to "3/4", 100 to "全屏")
    }

    val items = mutableStateListOf<VideoItem>()
    val tasks get() = DownloadRepo.tasks
    var downloadBadge by mutableStateOf("")
        private set

    private fun observeDownloads() = viewModelScope.launch {
        var pending = emptySet<String>()
        var interrupted = false
        snapshotFlow {
            buildMap {
                for (task in tasks) put("video:${task.id}", if (task.active) "active" else task.status)
                for (task in PanEngine.tasks.values) put("pan:${task.id}", when {
                    task.active || (task.status == "failed" && task.retryAt > 0) -> "active"
                    task.status == "completed" -> "done"
                    else -> task.status
                })
            }
        }.collectLatest { states ->
            val next = states.filterValues { it == "active" || it == "failed" || it == "paused" }
            // 取消或移除未完成的任务时，本轮不显示全部成功。
            if (pending.any { it !in next && states[it] != "done" }) interrupted = true
            val completed = pending.isNotEmpty() && next.isEmpty() && !interrupted
            pending = next.keys
            if (pending.isEmpty()) interrupted = false
            val active = next.values.count { it == "active" }
            downloadBadge = when {
                active > 0 -> active.toString()
                "failed" in next.values -> "failed"
                "paused" in next.values -> "paused"
                completed -> "done"
                else -> ""
            }
            if (completed) {
                delay(3000)
                downloadBadge = ""
            }
        }
    }
    val history = mutableStateListOf<HistoryRecord>()
    var message by mutableStateOf("")
    var ready by mutableStateOf(false)
    var bili by mutableStateOf<BiliAccount?>(null)
    var episodeSheet by mutableStateOf<EpisodeSheet?>(null)
    var loadingEpisodes by mutableStateOf(false)
    var duplicate by mutableStateOf<Pair<VideoItem, HistoryHit>?>(null)
    /** 正在选「只下一段」的视频 */
    var clipItem by mutableStateOf<VideoItem?>(null)
    var wantSubs by mutableStateOf(true)
        private set
    var wantCover by mutableStateOf(false)
        private set
    var wantDanmaku by mutableStateOf(false)
    var danmakuFps by mutableStateOf(60)
        private set
    var danmakuArea by mutableStateOf(75)            // 弹幕显示范围：画面高度的百分之几
        private set
    var danmakuHevc by mutableStateOf(false)         // 弹幕版编码：手机的 H.264 编码器跑不了时允许改用 H.265
        private set
    var danmakuPreferFps by mutableStateOf(false)    // 分辨率和 120 帧不能兼得时：保持 120 帧（降分辨率）
        private set
    /** 正在查看的弹幕版详情（说明 + 诊断信息） */
    var diagText by mutableStateOf<String?>(null)
    /** 后台下载是否已经不受电池优化限制 */
    var bgUnrestricted by mutableStateOf(true)
        private set
    var askBattery by mutableStateOf(false)
    /** 正在预览封面的视频 */
    var coverItem by mutableStateOf<VideoItem?>(null)
    var cookieSites by mutableStateOf(listOf<CookieSite>())
        private set
    var showCookieManager by mutableStateOf(false)
    var showCookieHelp by mutableStateOf(false)
    val loginStates = mutableStateMapOf<String, LoginState>()      // 每个网站的登录还有没有效（打开「网站登录信息」时问一下网站）
    var checkingLogins by mutableStateOf(false)
    var loginNote by mutableStateOf("")        // 「网站登录信息」里最上面的一句话：导入、登录的结果（toast 会被对话框挡住）
    /** 每次提示 +1（同一句话连着出现也能再弹一次） */
    var toastSeq by mutableIntStateOf(0)
        private set
    /** 外观：system 跟随系统 / light / dark */
    var themeMode by mutableStateOf("system")
        private set
    var darkOled by mutableStateOf(false)            // 深色时用纯黑（OLED）
        private set
    var fontScale by mutableStateOf(100)            // 整体字号（%，在系统字号的基础上）
        private set
    var sideFontScale by mutableStateOf(100)        // 侧边栏字号（%，在整体字号的基础上）
        private set
    var fontNames by mutableStateOf(mapOf("latin" to "", "serif" to ""))    // 导入的字体的文件名；空 = 默认
        private set
    /** 首页问候语里的称呼 */
    var nickname by mutableStateOf("")
        private set
    var greeting by mutableStateOf("")
        private set
    private var greetSlot = ""
    /** 用户头像（圆形，圆外透明）；没设置就是 null */
    var avatar by mutableStateOf<androidx.compose.ui.graphics.ImageBitmap?>(null)
        private set
    /** 正在编辑的头像（不为 null 时显示编辑页） */
    var avatarEdit by mutableStateOf<AvatarEdit?>(null)

    // ------------------------------------------------------------ 解析内核 / 软件更新（状态）
    var coreInfo by mutableStateOf<CoreInfo?>(null)
        private set
    var coreBusy by mutableStateOf(false)
        private set
    var coreProgress by mutableStateOf(0f)
        private set
    var coreStatus by mutableStateOf("")
        private set
    var autoCoreUpdate by mutableStateOf(true)
        private set
    var coreChannel by mutableStateOf("stable")                // 内核更新通道：stable 稳定版 / nightly 预览版
        private set
    var coreNew by mutableStateOf("")                          // 解析失败后查到的新内核版本（失败卡片上出现「更新内核后重试」）
        private set
    private var coreCheckedOnFailure = false                   // 解析失败触发的检查：每次启动最多一次
    private var coreUpToDate = false                           // 那次检查查到内核已经是最新的
    /** 显示功能说明（设置 → 个人与外观）：关掉后解释功能的小字不显示 */
    var showTips by mutableStateOf(true)
        private set
    var checkAppUpdate by mutableStateOf(true)
        private set
    var appRelease by mutableStateOf<AppRelease?>(null)        // 查到的新版本
        private set
    var appCheckBusy by mutableStateOf(false)
        private set
    var appCheckStatus by mutableStateOf("")
        private set
    var showAppUpdate by mutableStateOf(false)                 // 新版本窗口（点了首页的提示条才打开）
    var appBannerHidden by mutableStateOf(false)               // 这次打开 App 期间，首页的新版本提示条被关掉了
    /** 编码偏好：compat 兼容优先 / quality 体积优先 / best 画质优先 / 指定编码（CODECS 里的） */
    var codecPref by mutableStateOf("compat")
        private set
    var showHdr by mutableStateOf(true)                        // 列出 HDR / 杜比视界版本
        private set
    var connections by mutableStateOf(8)                       // 直链多连接下载：每个文件的连接数
        private set

    private val prefs = app.getSharedPreferences("settings", Context.MODE_PRIVATE)
    private val ids = AtomicLong(1)
    val cloud = CloudModel(this, app)              // 谷歌云盘备份
    private val parseSlots = Semaphore(3)
    private val slowSlots = Semaphore(2)        // 抖音单独排队：别的网站不用陪着等

    // 新手帮助（文字在 app/help_guide.py）；第一次装好打开时弹 4 页引导，只出现一次
    var help by mutableStateOf<JSONObject?>(null)
    var showTour by mutableStateOf(false)
    var galleryItem by mutableStateOf<VideoItem?>(null)     // 正在选图片的图文帖
    var showQrScanner by mutableStateOf(false)               // 扫二维码界面
    private val freshInstall = prefs.all.isEmpty()

    fun loadHelp() {
        if (help != null) return
        viewModelScope.launch(Dispatchers.IO) {
            val h = runCatching { PyBridge.helpJson() }.getOrNull()
            withContext(Dispatchers.Main) { if (h != null) help = h }
        }
    }

    /** 正在看帮助里的哪一条（从解析失败的卡片点开的），空 = 没有 */
    var helpTitle by mutableStateOf("")

    fun openTour() { loadHelp(); showTour = true }

    fun finishTour() {
        showTour = false
        prefs.edit().putBoolean("tour_done", true).apply()
    }

    init {
        observeDownloads()
        wantSubs = prefs.getBoolean("want_subs", true)
        wantCover = prefs.getBoolean("want_cover", false)
        wantDanmaku = prefs.getBoolean("want_danmaku", false)
        danmakuFps = prefs.getInt("danmaku_fps", 60).let { if (it == 120) 120 else 60 }
        danmakuArea = prefs.getInt("danmaku_area", 75).let { if (it in DANMAKU_AREAS) it else 75 }
        danmakuHevc = prefs.getBoolean("danmaku_hevc", false)
        danmakuPreferFps = prefs.getBoolean("danmaku_prefer_fps", false)
        themeMode = prefs.getString("theme", "system") ?: "system"
        darkOled = prefs.getBoolean("dark_oled", false)
        fontScale = prefs.getInt("font_scale", 100)
        sideFontScale = prefs.getInt("side_font_scale", 100)
        fontNames = mapOf("latin" to (prefs.getString("font_latin_name", "") ?: ""), "serif" to (prefs.getString("font_serif_name", "") ?: ""))
        AppFonts.apply(app)
        nickname = prefs.getString("nickname", "") ?: ""
        codecPref = prefs.getString("codec_pref", null)?.takeIf { it == "quality" || it == "best" || it in CODECS } ?: "compat"
        showHdr = prefs.getBoolean("show_hdr", true)
        connections = prefs.getInt("connections", 8).coerceIn(1, 32)
        autoCoreUpdate = prefs.getBoolean("auto_core_update", true)
        coreChannel = if (prefs.getString("core_channel", "stable") == "nightly") "nightly" else "stable"
        showTips = prefs.getBoolean("show_tips", true)
        checkAppUpdate = prefs.getBoolean("check_app_update", true)
        newGreeting()
        DownloadRepo.attach(app)
        DownloadRepo.wantSubs = wantSubs
        DownloadRepo.wantCover = wantCover
        DownloadRepo.wantDanmaku = wantDanmaku
        DownloadRepo.danmakuFps = danmakuFps
        DownloadRepo.danmakuArea = danmakuArea
        DownloadRepo.danmakuHevc = danmakuHevc
        DownloadRepo.danmakuPreferFps = danmakuPreferFps
        refreshBattery()
        DownloadRepo.onMessage = { toast(it) }
        DownloadRepo.onDone = { task -> onDownloaded(task) }
        // 流量保护：换到移动数据时暂停下载（设置 → 后台与网站登录 →「用移动数据时」）
        NetGuard.changeMode(prefs.getString("metered_mode", "ask").let { if (it == "continue" || it == "wifi") it else "ask" })
        NetGuard.onMessage = { toast(it) }
        NetGuard.attach(app)
        AppUpdate.attach(app)
        AppUpdate.onMessage = { toast(it) }
        AppUpdate.commenting = { commentJob?.running == true }
        appRelease = AppUpdate.release              // 上次下好、还没装的新版本
        viewModelScope.launch(Dispatchers.IO) {
            val a = runCatching { AvatarStore.load(app) }.getOrNull()
            withContext(Dispatchers.Main) { avatar = a }
        }
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.init(getApplication())      // 第一次启动要解压 Python 运行环境，稍慢
            android.util.Log.i("VDStart", "python ready ${android.os.SystemClock.elapsedRealtime() -
                android.os.Process.getStartElapsedRealtime()} ms after process start")
            runCatching { PyBridge.setCodecPref(codecPref) }
            runCatching { PyBridge.setShowHdr(showHdr) }
            runCatching { PyBridge.setConnections(connections) }
            cloud.start()
            withContext(Dispatchers.Main) { ready = true }
            if (freshInstall && !prefs.getBoolean("tour_done", false)) withContext(Dispatchers.Main) { openTour() }
            else if (!prefs.contains("tour_done")) prefs.edit().putBoolean("tour_done", true).apply()   // 从旧版升级：不弹引导
            refreshBili()
            refreshCookies()
            loadHistory()
            refreshCore()
            resumeRetry()
            runCatching { android.util.Log.i("VDStart", "yt-dlp preloaded in ${PyBridge.preload()} s") }   // 第一次解析不用再等加载
            delay(4000)                      // 不和启动时的其他事情抢网络
            if (checkAppUpdate) withContext(Dispatchers.Main) { checkApp(manual = false) }
            if (autoCoreUpdate && onUnmeteredNetwork() &&
                System.currentTimeMillis() - prefs.getLong("core_checked_at", 0) > 20 * 3600_000L) {
                withContext(Dispatchers.Main) { updateCore(manual = false) }
            }
        }
    }

    // ------------------------------------------------------------ 解析内核在线更新
    // 网站改版（尤其 YouTube）导致解析失败时，更新 yt-dlp 通常就能恢复，不用等新的 APK。
    // 新内核下载到 App 私有目录，下次启动 App 时生效（Python 里已经加载的旧版本没法热替换）。

    private fun onUnmeteredNetwork(): Boolean = runCatching {
        val cm = getApplication<Application>().getSystemService(Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager
        cm.activeNetwork != null && !cm.isActiveNetworkMetered
    }.getOrDefault(false)

    private fun coreInfoOf(o: JSONObject) =
        CoreInfo(o.optString("version"), o.optString("bundled"), o.optString("downloaded"), o.optBoolean("active"))

    fun refreshCore() {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val o = runCatching { PyBridge.coreInfo() }.getOrNull() ?: return@launch
            withContext(Dispatchers.Main) { coreInfo = coreInfoOf(o) }
        }
    }

    /** 需要重启 App 才生效：下载了新内核但还在用旧的，或者恢复了内置版本但还在用在线更新的 */
    val corePending get() = coreInfo?.let {
        (it.downloaded.isNotEmpty() && it.downloaded != it.version) || (it.downloaded.isEmpty() && it.active)
    } == true

    fun updateCore(manual: Boolean = true) {
        if (coreBusy) return
        coreBusy = true
        coreProgress = 0f
        if (manual) coreStatus = "正在检查新版本…"
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val r = runCatching {
                PyBridge.coreUpdate(coreChannel) { p ->
                    viewModelScope.launch(Dispatchers.Main) {
                        coreProgress = p
                        if (manual) coreStatus = "正在下载新内核 ${(p * 100).toInt()}%"
                    }
                }
            }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            if (r.optBoolean("ok")) prefs.edit().putLong("core_checked_at", System.currentTimeMillis()).apply()
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                coreBusy = false
                if (info != null) coreInfo = coreInfoOf(info)
                val ok = r.optBoolean("ok")
                val pending = ok && r.optBoolean("pending")
                coreStatus = when {
                    !ok -> if (manual) "更新失败：" + r.optString("error") else ""       // 自动更新失败不打扰
                    pending -> "已下载 ${r.optString("new")}，重启 App 后生效"
                    manual -> "已经是最新版本（${r.optString("new")}）"
                    else -> ""
                }
                if (pending) toast(if (manual) "新内核已下载，重启 App 后生效"
                                   else "解析内核已自动更新到 ${r.optString("new")}，下次打开 App 时生效")
                else if (manual && !ok) toast("内核更新失败")
            }
        }
    }

    fun resetCore() {
        viewModelScope.launch(Dispatchers.IO) {
            runCatching { PyBridge.coreReset() }
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                if (info != null) coreInfo = coreInfoOf(info)
                val restart = coreInfo?.active == true
                coreStatus = if (restart) "已恢复为内置版本，重启 App 后生效" else ""
                toast("已恢复为内置版本" + if (restart) "，重启 App 后生效" else "")
            }
        }
    }

    fun changeCoreChannel(channel: String) {
        coreChannel = channel
        prefs.edit().putString("core_channel", channel).apply()
        toast(if (channel == "nightly") "预览版：每天更新，网站改版后修得最快，偶尔会有新问题" else "稳定版")
    }

    fun changeShowTips(on: Boolean) {
        showTips = on
        prefs.edit().putBoolean("show_tips", on).apply()
    }

    /** 解析失败、报错像是内核过期了：马上查一次有没有新内核（每次启动最多一次） */
    private fun checkCoreOnFailure() {
        if (coreCheckedOnFailure || coreNew.isNotEmpty()) return
        coreCheckedOnFailure = true
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.coreLatest(coreChannel) }.getOrNull() ?: return@launch
            val info = runCatching { PyBridge.coreInfo() }.getOrNull()
            withContext(Dispatchers.Main) {
                if (info != null) coreInfo = coreInfoOf(info)
                if (r.optBoolean("newer") || corePending) coreNew = r.optString("latest")
                else if (r.optBoolean("uptodate")) {
                    // 已经是最新的内核：失败卡片别再说「更新解析内核后才能解析」
                    coreUpToDate = true
                    items.filter { it.state == "error" && it.outdated && it.latestError.isNotEmpty() }
                        .forEach { it.error = it.latestError }
                }
            }
        }
    }

    /**
     * 失败卡片上的「更新内核后重试」：下载新内核 → 记下要重试的链接 → 重启 App（[restart]）→ 启动后自动重新解析。
     * 有下载在进行时不重启（会打断下载），提示一下。
     */
    fun updateCoreAndRetry(restart: () -> Unit) {
        if (coreBusy) return
        if (!canRestart) { toast("有下载正在进行，下载完再更新内核"); return }
        coreBusy = true
        coreProgress = 0f
        toast("正在下载新的解析内核，完成后自动重启并重新解析…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = if (corePending) JSONObject().put("ok", true).put("pending", true) else runCatching {
                PyBridge.coreUpdate(coreChannel) { p -> viewModelScope.launch(Dispatchers.Main) { coreProgress = p } }
            }.getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            withContext(Dispatchers.Main) {
                coreBusy = false
                if (!r.optBoolean("ok") || !r.optBoolean("pending")) {
                    toast(if (r.optBoolean("ok")) "已经是最新的解析内核了" else "内核更新失败：" + r.optString("error"))
                    return@withContext
                }
                val urls = items.filter { it.state == "error" && it.outdated }.map { it.url }
                prefs.edit().putString("retry_urls", org.json.JSONArray(urls).toString()).commit()
                restart()
            }
        }
    }

    /** 更新内核后重启：自动重新解析重启前失败的链接 */
    private suspend fun resumeRetry() {
        val saved = prefs.getString("retry_urls", "") ?: ""
        if (saved.isEmpty()) return
        prefs.edit().remove("retry_urls").apply()
        val urls = runCatching { org.json.JSONArray(saved).let { a -> List(a.length()) { a.getString(it) } } }.getOrDefault(emptyList())
        if (urls.isEmpty()) return
        withContext(Dispatchers.Main) {
            submitUrls(urls, quiet = true)
            toast("解析内核已更新，正在重新解析刚才失败的 ${urls.size} 个链接")
        }
    }

    fun changeAutoCoreUpdate(on: Boolean) {
        autoCoreUpdate = on
        prefs.edit().putBoolean("auto_core_update", on).apply()
    }

    /** 设置「用移动数据时」：ask 暂停并询问 / continue 照常下载 / wifi 只用 Wi-Fi（见 NetGuard） */
    fun chooseMeteredMode(m: String) {
        NetGuard.changeMode(m)
        prefs.edit().putString("metered_mode", m).apply()
    }

    /** 用户点了暂停任务的「继续」：在移动数据下也照下 */
    fun resumeTask(task: DownloadTask) = DownloadRepo.resume(task, byUser = true)

    /** 有下载在进行时不能重启（会中断） */
    val canRestart get() = DownloadRepo.tasks.none { it.active } && !pan.anyActive && !AppUpdate.active

    // ------------------------------------------------------------ 软件新版本（GitHub 发布页）

    fun checkApp(manual: Boolean = true) {
        if (appCheckBusy) return
        appCheckBusy = true
        if (manual) appCheckStatus = "正在检查…"
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val r = runCatching { PyBridge.appCheck(appVersion) }
                .getOrElse { JSONObject().put("ok", false).put("error", it.message ?: "未知错误") }
            withContext(Dispatchers.Main) {
                appCheckBusy = false
                val rel = AppRelease.of(r)
                when {
                    !r.optBoolean("ok") -> if (manual) appCheckStatus = "检查失败：" + r.optString("error")
                    rel == null -> if (manual) appCheckStatus = "已经是最新版本"
                    else -> {
                        AppUpdate.onChecked(rel)
                        appRelease = rel
                        appCheckStatus = "有新版本 ${rel.version}"
                        // 启动时查到的不直接弹窗：首页顶部出现一条小提示，点开才显示更新窗口；手动检查的直接打开
                        if (manual) showAppUpdate = true
                    }
                }
            }
        }
    }

    fun skipAppVersion() {
        appRelease?.let { prefs.edit().putString("skip_app_version", it.version).apply() }
        showAppUpdate = false
        appBannerHidden = true
    }

    /** 更新窗口里点了「下载并安装」「重试」。提示条关掉过的话也重新显示：下好了要从那里装 */
    fun startUpdate(rel: AppRelease) {
        appBannerHidden = false
        AppUpdate.start(rel)
    }

    /** 首页要不要显示「新版本 x.y.z · 查看」的提示条。正在下载、等 Wi-Fi 时一直显示；别的时候可以关掉（这次打开软件不再显示），
     *  还没下载的也可以跳过这个版本 */
    val appBanner: AppRelease? get() = appRelease?.takeIf {
        when (AppUpdate.phaseOf(it)) {
            AppUpdate.Phase.DOWNLOADING, AppUpdate.Phase.HELD -> true
            AppUpdate.Phase.READY, AppUpdate.Phase.FAILED -> !appBannerHidden
            AppUpdate.Phase.IDLE -> !appBannerHidden && prefs.getString("skip_app_version", "") != it.version
        }
    }

    fun changeCheckAppUpdate(on: Boolean) {
        checkAppUpdate = on
        prefs.edit().putBoolean("check_app_update", on).apply()
    }

    override fun onCleared() {
        DownloadRepo.onMessage = null
        DownloadRepo.onDone = null
        AppUpdate.onMessage = null
        AppUpdate.commenting = { false }
        super.onCleared()
    }

    fun toast(text: String) { message = text; toastSeq++ }

    /** 已经弹完了：清掉，不然转屏（界面重建）后又弹一次 */
    fun toastShown(seq: Int) { if (seq == toastSeq) message = "" }

    // ------------------------------------------------------------ 外观 / 问候语

    fun changeTheme(mode: String) {
        themeMode = mode
        prefs.edit().putString("theme", mode).apply()
    }

    // ------------------------------------------------------------ 字号、字体（设置 → 个人与外观）

    fun changeFontScale(v: Int) {
        fontScale = v.coerceIn(80, 160)
        prefs.edit().putInt("font_scale", fontScale).apply()
    }

    fun changeSideFontScale(v: Int) {
        sideFontScale = v.coerceIn(80, 160)
        prefs.edit().putInt("side_font_scale", sideFontScale).apply()
    }

    /** 导入字体文件（.ttf / .otf）：复制到 App 私有目录，检查是有效字体后立即用上 */
    fun importFont(kind: String, uri: Uri) {
        val app = getApplication<Application>()
        viewModelScope.launch(Dispatchers.IO) {
            val name = runCatching {
                app.contentResolver.query(uri, arrayOf(android.provider.OpenableColumns.DISPLAY_NAME), null, null, null)
                    ?.use { if (it.moveToFirst()) it.getString(0) else null }
            }.getOrNull() ?: "自选字体"
            val tmp = java.io.File(app.cacheDir, "font_import")
            val ok = runCatching {
                app.contentResolver.openInputStream(uri)!!.use { input -> tmp.outputStream().use { input.copyTo(it) } }
                AppFonts.fromFile(tmp) != null
            }.getOrDefault(false)
            if (ok) tmp.copyTo(AppFonts.file(app, kind), overwrite = true)
            tmp.delete()
            withContext(Dispatchers.Main) {
                if (!ok) { toast("这不是可用的字体文件（请选 .ttf 或 .otf）"); return@withContext }
                prefs.edit().putString("font_${kind}_name", name).apply()
                fontNames = fontNames + (kind to name)
                AppFonts.apply(app)
                toast("已换成「$name」")
            }
        }
    }

    fun resetFont(kind: String) {
        val app = getApplication<Application>()
        AppFonts.file(app, kind).delete()
        prefs.edit().remove("font_${kind}_name").apply()
        fontNames = fontNames + (kind to "")
        AppFonts.apply(app)
        toast("已恢复默认字体")
    }

    /** 深色时用纯黑（OLED） */
    fun changeOled(on: Boolean) {
        darkOled = on
        prefs.edit().putBoolean("dark_oled", on).apply()
    }

    fun changeNickname(name: String) {
        nickname = name.trim().take(20)
        prefs.edit().putString("nickname", nickname).apply()
        newGreeting()
    }

    // ------------------------------------------------------------ 头像

    /** 从相册选好的图片 → 打开编辑页框选 */
    fun openAvatarImage(uri: Uri) {
        viewModelScope.launch(Dispatchers.IO) {
            val bmp = AvatarStore.decode(getApplication(), uri)
            withContext(Dispatchers.Main) {
                if (bmp == null) toast("打不开这张图片") else avatarEdit = AvatarEdit(bmp, null, true)
            }
        }
    }

    /** 用上次的原图重新调整位置 */
    fun adjustAvatar() {
        viewModelScope.launch(Dispatchers.IO) {
            val e = AvatarStore.loadSaved(getApplication())
            withContext(Dispatchers.Main) { if (e == null) toast("找不到原图，请重新选择图片") else avatarEdit = e }
        }
    }

    fun saveAvatar(result: android.graphics.Bitmap, state: CropState, source: android.graphics.Bitmap?) {
        avatarEdit = null
        avatar = result.asImageBitmap()
        viewModelScope.launch(Dispatchers.IO) {
            val ok = runCatching { AvatarStore.save(getApplication(), result, state, source) }
                .onFailure { android.util.Log.w("videodl", "保存头像失败", it) }.isSuccess
            withContext(Dispatchers.Main) { toast(if (ok) "头像已更新" else "保存头像失败") }
        }
    }

    fun removeAvatar() {
        avatar = null
        viewModelScope.launch(Dispatchers.IO) { AvatarStore.remove(getApplication()) }
        toast("已移除头像")
    }

    private fun newGreeting() {
        greetSlot = Greetings.slot()
        greeting = Greetings.pick(nickname)
    }

    /** 回到首页或切回本 App 时：时段变了（下午 → 晚上、过了零点）就换一句问候语 */
    fun refreshGreeting(force: Boolean = false) {
        if (force || greetSlot != Greetings.slot()) newGreeting()
    }

    val appVersion: String by lazy {
        runCatching { getApplication<Application>().packageManager.getPackageInfo(getApplication<Application>().packageName, 0).versionName }
            .getOrNull() ?: "?"
    }

    fun toggleSubs(on: Boolean) {
        wantSubs = on
        DownloadRepo.wantSubs = on
        prefs.edit().putBoolean("want_subs", on).apply()
    }

    fun toggleCover(on: Boolean) {
        wantCover = on
        DownloadRepo.wantCover = on
        prefs.edit().putBoolean("want_cover", on).apply()
    }

    // ------------------------------------------------------------ 保存位置（设置 → 下载）

    var saveLocation by mutableStateOf(prefs.getString("save_location", "download") ?: "download")
    var saveTreeLabel by mutableStateOf("")      // 自己选的文件夹（给用户看）；空 = 没选或者授权没了
    var saveHide by mutableStateOf(prefs.getBoolean("save_hide", false))

    /** 进设置页、回到 App 时刷新：自选文件夹被删了 / 授权没了的话，界面上提示重新选（下载会先存到默认位置） */
    fun refreshSaveLocation() {
        val app = getApplication<Application>()
        saveLocation = Storage.location(app)
        val s = prefs.getString("save_tree", "").orEmpty()
        saveTreeLabel = if (s.isNotEmpty() && Storage.tree(app) != null) Storage.treeLabel(Uri.parse(s)) else ""
    }

    fun chooseSaveLocation(loc: String) {
        prefs.edit().putString("save_location", loc).apply()
        refreshSaveLocation()
        toast("以后下载的视频存到「${Storage.describe(getApplication())}」")
    }

    fun onSaveTreePicked(uri: Uri) {
        val app = getApplication<Application>()
        val ok = runCatching { Storage.chooseTree(app, uri) }.onFailure { android.util.Log.w("videodl", "选文件夹失败", it) }.isSuccess
        refreshSaveLocation()
        toast(if (ok && saveTreeLabel.isNotEmpty()) "以后下载的视频、图片、字幕存到「$saveTreeLabel」"
              else "没能使用这个文件夹，换一个试试（「下载」「Movies」「DCIM」等文件夹里新建一个都可以）")
    }

    fun toggleSaveHide(on: Boolean) {
        saveHide = on
        prefs.edit().putBoolean("save_hide", on).apply()
        viewModelScope.launch(Dispatchers.IO) { Storage.applyHide(getApplication()) }
    }

    fun toggleShowHdr(on: Boolean) {
        showHdr = on
        prefs.edit().putBoolean("show_hdr", on).apply()
        viewModelScope.launch(Dispatchers.IO) { awaitReady(); runCatching { PyBridge.setShowHdr(on) } }
        toast(if (on) "之后解析的视频会列出 HDR / 杜比视界版本" else "之后解析的视频只列出普通（SDR）版本")
    }

    fun chooseConnections(n: Int) {
        connections = n.coerceIn(1, 32)
        prefs.edit().putInt("connections", connections).apply()
        viewModelScope.launch(Dispatchers.IO) { awaitReady(); runCatching { PyBridge.setConnections(connections) } }
    }

    fun chooseCodecPref(pref: String) {
        codecPref = pref
        prefs.edit().putString("codec_pref", pref).apply()
        viewModelScope.launch(Dispatchers.IO) { awaitReady(); runCatching { PyBridge.setCodecPref(pref) } }
        toast(when (pref) {
            "quality" -> "体积优先：之后解析的视频优先选 AV1 / H.265，同画质文件更小"
            "best" -> "画质优先：之后解析的视频同一清晰度选码率最高的"
            in CODECS -> "之后解析的视频优先选 ${CODECS[pref]}"
            else -> "兼容优先：之后解析的视频优先选 H.264，任何播放器都能放"
        })
    }

    fun chooseDanmakuFps(fps: Int) {
        danmakuFps = fps
        DownloadRepo.danmakuFps = fps
        prefs.edit().putInt("danmaku_fps", fps).apply()
        toast(if (fps == 120) "弹幕 120 帧：高刷屏上更顺滑，文件更大、生成更久" else "弹幕 60 帧")
    }

    fun chooseDanmakuArea(area: Int) {
        danmakuArea = area
        DownloadRepo.danmakuArea = area
        prefs.edit().putInt("danmaku_area", area).apply()
        toast("弹幕显示范围改成 ${DANMAKU_AREAS[area]}，以后生成的弹幕版按这个来")
    }

    fun chooseDanmakuHevc(on: Boolean) {
        danmakuHevc = on
        DownloadRepo.danmakuHevc = on
        prefs.edit().putBoolean("danmaku_hevc", on).apply()
        toast(if (on) "弹幕版：手机的 H.264 编码器跑不了时改用 H.265" else "弹幕版只用 H.264，任何设备都能放")
    }

    fun chooseDanmakuPreferFps(on: Boolean) {
        danmakuPreferFps = on
        DownloadRepo.danmakuPreferFps = on
        prefs.edit().putBoolean("danmaku_prefer_fps", on).apply()
        toast(if (on) "手机编不了原分辨率的 120 帧时：保持 120 帧，降低分辨率" else "手机编不了原分辨率的 120 帧时：保持分辨率，降为 60 帧")
    }

    private val danmakuHints = HashMap<String, String>()

    /**
     * 选了 120 帧弹幕、清晰度又很高时，提前说这台手机会怎么处理（不要等生成完才说）。
     * 手机的 H.264 编码器普遍只到 4K 60 帧。没有要提醒的返回空。要查编码器的能力，别在界面线程里调用。
     */
    fun danmakuHint(item: VideoItem): String {
        if (!wantDanmaku || !item.danmaku || danmakuFps <= 60) return ""
        val o = item.options.getOrNull(item.selected) ?: return ""
        if (o.kind != "video" || o.res < 1440) return ""
        val key = "${o.res}/$danmakuFps/$danmakuHevc/$danmakuPreferFps"
        return synchronized(danmakuHints) {
            danmakuHints.getOrPut(key) {
                runCatching {
                    val w = o.res * 16 / 9 / 2 * 2          // 按横屏 16:9 估计
                    val plan = DanmakuGl.plan(w, o.res, danmakuFps, danmakuHevc, danmakuPreferFps)
                    plan?.note ?: "这台手机的编码器编不了 ${DanmakuGl.resLabel(o.res)} 的高帧率，弹幕会按视频原帧率生成"
                }.getOrDefault("")
            }
        }
    }

    fun toggleDanmaku(on: Boolean) {
        wantDanmaku = on
        DownloadRepo.wantDanmaku = on
        prefs.edit().putBoolean("want_danmaku", on).apply()
        toast(if (on) "B站视频将只下载弹幕版（下载完会在手机上生成，需要等一会儿）" else "将只下载原视频")
    }

    // ------------------------------------------------------------ 后台不限速

    fun refreshBattery() {
        val pm = getApplication<Application>().getSystemService(Context.POWER_SERVICE) as PowerManager
        bgUnrestricted = pm.isIgnoringBatteryOptimizations(getApplication<Application>().packageName)
    }

    /** 第一次下载时提醒一次：允许后台运行，锁屏后才不会被系统限速 */
    fun maybeAskBattery() {
        refreshBattery()
        if (!bgUnrestricted && !prefs.getBoolean("asked_battery", false)) {
            prefs.edit().putBoolean("asked_battery", true).apply()
            askBattery = true
        }
    }

    // ------------------------------------------------------------ 网站登录信息（导入的 cookies）

    fun refreshCookies() {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val st = runCatching { PyBridge.cookiesStatus() }.getOrNull() ?: return@launch
            withContext(Dispatchers.Main) { cookieSites = parseCookies(st) }
        }
    }

    /** 带着保存的登录信息问一下每个网站认不认：只看「保存过」的话，早就失效了也看不出来。force：10 分钟内问过的也再问一次 */
    fun checkLogins(force: Boolean = false) {
        if (checkingLogins) return
        checkingLogins = true
        if (force) loginStates.clear()
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val r = runCatching { PyBridge.loginsCheck(force) }
                .onFailure { android.util.Log.w("videodl", "检查网站登录失败", it) }.getOrNull()
            withContext(Dispatchers.Main) {
                r?.keys()?.forEach { k -> r.getJSONObject(k).let { loginStates[k] = LoginState(it.optString("state"), it.optString("text")) } }
                checkingLogins = false
            }
        }
    }

    private fun parseCookies(st: JSONObject): List<CookieSite> {
        val arr = st.optJSONArray("sites") ?: return emptyList()
        return List(arr.length()) { i ->
            arr.getJSONObject(i).let {
                CookieSite(it.getString("site"), it.optString("name"), it.optInt("count"), it.optInt("age_days"),
                    it.optLong("expires"))
            }
        }
    }

    /** 导入用户选的 cookies 文件（文件选择器或「分享到本应用」），任意网站都行 */
    fun importCookies(uri: Uri) {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val tmp = java.io.File(getApplication<Application>().cacheDir, "import_cookies.txt")
            val r = runCatching {
                getApplication<Application>().contentResolver.openInputStream(uri)!!.use { input ->
                    tmp.outputStream().use { input.copyTo(it) }
                }
                PyBridge.cookiesImport(tmp.absolutePath)
            }.getOrElse {
                android.util.Log.w("videodl", "导入 cookies 读取失败", it)
                JSONObject().put("error", "读取文件失败：${it.message}")
            }
            tmp.delete()          // 临时副本立刻删除
            withContext(Dispatchers.Main) {
                showCookieManager = true        // 结果、每个网站的登录有没有效都写在这里
                if (r.has("error")) {
                    android.util.Log.w("videodl", "导入 cookies 失败：${r.getString("error")}")
                    loginNote = r.getString("error")
                    return@withContext
                }
                cookieSites = parseCookies(r)
                val names = r.optJSONArray("imported")?.let { a -> List(a.length()) { a.getString(it) } }.orEmpty()
                retryAfterLogin("已导入 ${if (names.size > 3) "${names.size} 个网站" else names.joinToString("、")} 的登录信息")
                checkLogins(force = true)
            }
        }
    }

    fun clearCookies(site: CookieSite) {
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.cookiesClear(site.site) }.getOrNull()
            withContext(Dispatchers.Main) {
                r?.let { cookieSites = parseCookies(it) }
                // App 里网页登录留下的登录状态也清掉（下次登录从头来）
                CookieManager.getInstance().removeAllCookies(null)
                CookieManager.getInstance().flush()
                toast("已清除 ${site.name} 的登录信息")
            }
        }
    }

    /** 在 App 里网页登录好了。said：登录成功没有（SiteLoginActivity 问过网站了） */
    fun onSiteLoggedIn(said: String) {
        refreshCookies()
        loginStates.clear()
        if (showCookieManager) checkLogins()
        retryAfterLogin(said)
    }

    /** 登录 / 导入好了：之前失败的链接（多半就是因为没登录）自动重新解析 */
    private fun retryAfterLogin(said: String) {
        val failed = items.filter { it.state == "error" && !it.dead }
        failed.forEach { parse(it) }
        val text = said + if (failed.isNotEmpty()) "，正在重新解析 ${failed.size} 个失败的链接" else ""
        if (showCookieManager) loginNote = text else toast(text)
    }

    /** 别的 App 分享过来一个文本文件：是 cookies 就导入，否则当作文字提取链接。 */
    fun handleSharedFile(uri: Uri) {
        viewModelScope.launch(Dispatchers.IO) {
            val head = runCatching {
                getApplication<Application>().contentResolver.openInputStream(uri)!!.use { input ->
                    val buf = ByteArray(256 * 1024)
                    val n = input.read(buf).coerceAtLeast(0)
                    String(buf, 0, n)
                }
            }.getOrElse {
                android.util.Log.w("videodl", "读取分享的文件失败：$uri", it)
                ""
            }
            withContext(Dispatchers.Main) {
                // Netscape cookies 格式：每行 7 列，用 Tab 分隔，第一列是域名
                val isCookies = "Netscape HTTP Cookie" in head || head.lineSequence().count {
                    val cols = it.removePrefix("#HttpOnly_").split('\t')
                    cols.size == 7 && '.' in cols[0]
                } >= 2
                // 种子文件（bencode：d…4:infod…）：交给网盘引擎的 BT
                val isTorrent = head.startsWith("d") && "4:infod" in head
                when {
                    isCookies -> importCookies(uri)
                    isTorrent -> openTorrentFile(uri)
                    head.isNotBlank() -> submit(head)
                    else -> toast("无法读取分享的文件")
                }
            }
        }
    }

    // ------------------------------------------------------------ 二维码（网盘分享海报、截图）

    /** 识别相册里一张图片的二维码（扫码界面「从相册选图片」、相册里「分享 → 识别二维码」） */
    fun scanQrImage(uri: Uri) {
        toast("正在识别图片里的二维码…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { QrCodes.fromUri(getApplication(), uri) }
            withContext(Dispatchers.Main) {
                r.onSuccess { onQrTexts(it) }.onFailure {
                    android.util.Log.w("videodl", "识别二维码失败", it)
                    toast("打不开这张图片，换一张试试")
                }
            }
        }
    }

    /** 认出来的二维码：是链接就照常解析（解析时会提示「开始解析 N 个链接」），不是就说明一下 */
    fun onQrTexts(texts: List<String>) {
        val (links, msg) = QrCodes.explain(texts)
        if (links.isNotEmpty()) submit(links) else toast(msg)
    }

    /** 打开种子文件（.torrent）：复制到 App 缓存目录，把路径交给网盘引擎（引擎认「一整行是种子文件路径」） */
    fun openTorrentFile(uri: Uri) {
        viewModelScope.launch(Dispatchers.IO) {
            val app = getApplication<Application>()
            val dir = java.io.File(app.cacheDir, "torrents").apply { mkdirs() }
            val name = runCatching {
                app.contentResolver.query(uri, arrayOf(android.provider.OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
                    if (it.moveToFirst()) it.getString(0) else null
                }
            }.getOrNull()?.substringBeforeLast('.')?.let { Storage.safeName(it, 60) } ?: "torrent"
            val file = java.io.File(dir, "$name-${System.currentTimeMillis() % 100000}.torrent")
            val ok = runCatching {
                app.contentResolver.openInputStream(uri)!!.use { input ->
                    file.outputStream().use { out -> input.copyTo(out) }
                }
                file.length() in 1..(32L shl 20)
            }.getOrDefault(false)
            withContext(Dispatchers.Main) {
                if (ok) submit(file.path) else { file.delete(); toast("没能读取这个种子文件") }
            }
        }
    }

    // ------------------------------------------------------------ 封面

    fun saveCoverNow(item: VideoItem) {
        if (item.key.isEmpty()) return
        viewModelScope.launch(Dispatchers.IO) {
            val work = java.io.File(getApplication<Application>().cacheDir, "cover_${item.id}")
            val ok = DownloadRepo.saveCover(item, Storage.safeName(item.title), work)
            work.deleteRecursively()
            withContext(Dispatchers.Main) {
                toast(if (ok) "✓ 封面已保存到" + Storage.describePictures(getApplication()).let { if (it.startsWith("相册")) it else "「$it」" }
                      else "保存封面失败，请稍后重试")
            }
        }
    }

    private suspend fun awaitReady() { while (!ready) delay(100) }

    // ------------------------------------------------------------ B站登录

    fun refreshBili() {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val r = runCatching { PyBridge.biliStatus() }.getOrNull() ?: JSONObject()
            val acc = BiliAccount(r.optBoolean("logged_in"), r.optString("name"), r.optString("vip_label"),
                r.optBoolean("expired"))
            withContext(Dispatchers.Main) { bili = acc }
        }
    }

    /** 启动时没连上 B站（只知道已登录、拿不到名字）：回到前台时再查一次，不用等下次重开 App。 */
    fun refreshBiliIfOffline() {
        val b = bili ?: return
        if (ready && b.loggedIn && b.name.isEmpty()) refreshBili()
    }

    /** 登录成功后：刷新状态，并重新解析列表里的 B站视频（解锁大会员画质）。 */
    fun onBiliLoggedIn() {
        refreshBili()
        val biliItems = items.filter { it.platform.startsWith("B站") || "bilibili.com" in it.url || "b23.tv" in it.url }
        biliItems.forEach { parse(it) }
        toast("✓ B站登录成功" + if (biliItems.isNotEmpty()) "，已重新解析 ${biliItems.size} 个 B站视频" else "")
    }

    fun logoutBili() {
        viewModelScope.launch(Dispatchers.IO) {
            runCatching { PyBridge.biliLogout() }
            withContext(Dispatchers.Main) {
                CookieManager.getInstance().removeAllCookies(null)     // 网页登录页里的登录也一起清掉
                CookieManager.getInstance().flush()
                bili = BiliAccount(false)
                toast("已退出 B站登录")
            }
        }
    }

    // ------------------------------------------------------------ 解析

    /** 从输入框 / 分享过来的文字里提取链接并解析：网盘分享交给网盘引擎，Telegram 频道交给 Telegram 部分（同一个引擎），
     *  其余的交给视频解析。 */
    fun submit(raw: String) {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val text = PyBridge.unwrapLinks(raw)
            val urls0 = PyBridge.extractUrls(text)
            val urls = urls0.filter { !PanModel.isPanUrl(it) && !TgModel.isTgUrl(it) }
            val hasPan = PanModel.hasPanLink(text)
            val hasTg = TgModel.hasTgLink(text)
            if (hasPan || hasTg) {
                // 刚打开 App（尤其是刚更新完第一次打开）时引擎可能还在启动：最多等 20 秒
                var waited = 0
                while (!PanEngine.alive && PanEngine.error.isEmpty() && waited++ < 200) delay(100)
            }
            val shares = if (hasPan) PanEngine.detect(text) else emptyList()
            // 引擎还没起来时也先放一张卡片（打不开会显示「重试」），不要把分享过来的链接丢掉
            val tgLinks = if (hasTg) tg.detect(text).ifEmpty { tg.fallbackLinks(urls0) } else emptyList()
            val noLink = if (urls.isEmpty() && shares.isEmpty()) PyBridge.noLinkReason(text).ifEmpty { "没有识别到链接" } else ""
            withContext(Dispatchers.Main) {
                if (urls.isEmpty() && shares.isEmpty() && tgLinks.isEmpty()) {
                    toast(if (hasPan || hasTg) PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" } else noLink)
                    return@withContext
                }
                homeRequest = true
                if (fresh) {        // 新的一批：清掉之前的解析结果（下载不受影响）
                    items.clear()
                    pan.clear()
                    tg.clear()
                    fresh = false
                }
                val batch = ++batchNo          // 一次粘贴的算同一批
                val nv = if (urls.isNotEmpty()) submitUrls(urls, quiet = true, batch = batch) else 0
                val np = pan.addShares(shares, batch) + tg.addLinks(tgLinks, batch)
                val total = urls.size + shares.size + tgLinks.size
                showBatch(batch) { c ->
                    when (c) {
                        is VideoItem -> c.url in urls
                        is PanShare -> shares.any { PanModel.linkKey(it) == c.key }
                        is TgShare -> tgLinks.any { TgModel.linkKey(it) == c.key }
                    }
                }
                toast(if (nv + np == 0) "这些链接已经在列表里了"
                      else "开始解析 ${nv + np} 个链接" + if (total > nv + np) "（${total - nv - np} 个已在列表中）" else "")
            }
        }
    }

    private var batchNo = 0

    /** 解析结果从上到下：后加的一批在最上面（和电脑版一样），同一批里先 Telegram、再网盘、再视频。
     *  三种各自的列表都是新的在前，所以按批次稳定排序就行 */
    val cards: List<ResultCard> get() = (tg.shares + pan.shares + items).sortedByDescending { it.batch }

    /** 解析结果要滚到哪张卡片，滚完由界面清掉。只在用户加链接时设一次：一次加很多个、登录后自动重新解析时页面不会乱跳 */
    var reveal by mutableStateOf<ResultCard?>(null)

    /** 让界面滚到刚加进来的第一张卡片；一张都没加（都已经在列表里）时滚到已经有的那张 */
    private fun showBatch(batch: Int, already: (ResultCard) -> Boolean) {
        val all = cards
        reveal = all.firstOrNull { it.batch == batch } ?: all.firstOrNull(already)
    }

    /** 返回开始解析的个数：新加的，加上以前没解析成功、这次又粘贴的 */
    fun submitUrls(urls: List<String>, fromCollection: Boolean = false, autoRes: Int? = null, quiet: Boolean = false,
                   batch: Int = ++batchNo): Int {
        if (fresh && urls.isNotEmpty()) {       // 新的一批：清掉之前的解析结果（下载不受影响）
            items.clear()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val known = items.map { it.url }.toSet()
        val fresh = urls.filter { it !in known }
        // 上次没解析成功的又粘贴一次（登录好了、开了代理再分享过来）：重新解析，不是只说一句「已经在列表里了」
        val asked = urls.toSet()
        val again = items.filter { it.url in asked && it.state == "error" }
        again.forEach { it.autoRes = autoRes; parse(it) }
        // 新解析的放在最上面；一次加入多个时保持原来的先后顺序
        fresh.forEachIndexed { i, url ->
            VideoItem(ids.getAndIncrement(), url, batch).also {
                it.fromCollection = fromCollection
                it.autoRes = autoRes
                items.add(i, it)
                parse(it)
            }
        }
        showBatch(batch) { it is VideoItem && it.url in asked }
        val n = fresh.size + again.size
        if (!quiet) toast(when {
            n == 0 -> "这些链接已经在列表里了"
            autoRes != null -> "已加入 $n 个视频，解析完自动下载"
            else -> "开始解析 $n 个链接"
        })
        return n
    }

    fun parse(item: VideoItem) {
        item.state = "parsing"
        item.error = ""
        item.errorBody = ""
        item.outdated = false
        item.act = ""
        item.dead = false
        item.note = ""
        viewModelScope.launch(Dispatchers.IO) {
            val slow = runCatching { PyBridge.needsQueue(item.url) }.getOrDefault(false)
            item.waiting = slow
            val r: JSONObject = (if (slow) slowSlots else parseSlots).withPermit {
                if (item !in items) return@launch           // 排队时卡片已经被移除了
                item.waiting = false
                runCatching { PyBridge.parse(item.url, !item.fromCollection) { item.note = it; item in items } }
                    .getOrElse { JSONObject().put("error", it.message ?: "解析出错") }
            }
            withContext(Dispatchers.Main) { applyParse(item, r) }
        }
    }

    /** 没解析成功的卡片（视频、网盘、Telegram）有几张 */
    val failedCount get() = items.count { it.state == "error" && !it.dead } + pan.shares.count { it.state == "error" } +
        tg.shares.count { it.state == "error" }

    /** 没解析成功的全部重新解析一遍（忘了开 VPN、断网、被网站限制时，不用一张张点） */
    fun retryFailed() {
        items.filter { it.state == "error" && !it.dead }.forEach { parse(it) }
        pan.shares.filter { it.state == "error" }.forEach { pan.open(it) }
        tg.shares.filter { it.state == "error" }.forEach { tg.open(it) }
    }

    private fun applyParse(item: VideoItem, r: JSONObject) {
        if (r.has("videos")) {
            // 一个链接里有好几个视频（一条推文里的几个视频 / 动图等）：和电脑版一样，第一个填进这张卡片，
            // 其余的各一张卡片接在它后面。已经在列表里的（比如这张卡片之后又重新解析）不重复加
            val others = items.filter { it !== item }.map { it.key }.toSet()
            val arr = r.getJSONArray("videos")
            val results = List(arr.length()) { arr.getJSONObject(it) }.filter { it.optString("key") !in others }
            val autoRes = item.autoRes
            if (results.isEmpty()) {
                items.remove(item)
                toast("这些视频已经在列表里了")
            } else {
                applyParse(item, results[0])
                var at = items.indexOf(item)
                // 解析期间这张卡片被移除了：其余的也不加
                if (at >= 0) for (extra in results.drop(1)) {
                    val v = VideoItem(ids.getAndIncrement(), item.url, item.batch).also {
                        it.fromCollection = item.fromCollection
                        it.autoRes = autoRes
                    }
                    items.add(++at, v)
                    applyParse(v, extra)
                }
                if (results.size > 1 && at >= 0) toast("这个链接里有 ${results.size} 个视频")
            }
            // 同时还有只给了地址、要再解析的（很少见）：照旧弹出选集
            r.optJSONObject("playlist")?.let { episodeSheet = sheetOf(it) }
            return
        }
        if (r.has("playlist")) {
            // 粘贴的是 B站 主页 / 收藏夹 / 播放列表：卡片留着当「列表卡片」（点「选择视频」随时再打开选集），
            // 先弹出选集。Python 那边记了一条解析记录（历史记录里点一下就能重新打开）
            val p = r.getJSONObject("playlist")
            item.sheet = p
            item.title = p.optString("title").ifEmpty { item.url }
            item.platform = p.optString("platform")
            item.uploader = p.optString("uploader").takeIf { it != item.title } ?: ""
            item.listLabel = p.optString("label").ifEmpty { p.optString("kind", "播放列表") }
            item.listInfo = p.optString("summary")
            item.state = "list"
            episodeSheet = sheetOf(p)
            afterParseRecorded()
            return
        }
        if (r.has("error")) {
            // 卡片上是给用户看的说法，网站原来的报错写进日志（只在手机本地），出问题时好查
            android.util.Log.w("videodl", "解析失败：${r.optString("raw").ifEmpty { r.optString("error") }}\n${r.optString("log")}")
            item.outdated = r.optBoolean("outdated")
            item.act = r.optString("act")
            item.loginSite = r.optString("site")
            item.dead = r.optBoolean("dead")
            item.errorBody = r.optString("body")
            item.help = r.optString("help")
            item.latestError = r.optString("latest_error")
            item.error = if (coreUpToDate && coreNew.isEmpty() && item.latestError.isNotEmpty()) item.latestError
                         else r.getString("error")
            item.state = "error"
            if (item.outdated) checkCoreOnFailure()
            return
        }
        item.key = r.getString("key")
        item.title = r.getString("title")
        item.platform = r.optString("platform")
        item.uploader = r.optString("uploader")
        item.duration = r.optDouble("duration", 0.0)
        item.thumbnail = r.optString("thumbnail")
        item.locked = r.optString("locked")
        val arr = r.getJSONArray("options")
        item.options = List(arr.length()) {
            val o = arr.getJSONObject(it)
            QualityOpt(o.getString("label"), o.getString("tag"), o.getString("kind"), o.optLong("size"),
                o.optInt("res"), o.optInt("streams", 1), o.optString("save"))
        }
        item.danmaku = r.optBoolean("danmaku")
        item.gallery = r.optString("gallery")
        item.images = r.optJSONArray("images")?.let { a ->
            List(a.length()) { a.getJSONArray(it).let { g -> GalleryImage(g.getInt(0), g.getString(1), g.getBoolean(2), g.getString(3)) } }
        } ?: emptyList()
        item.pick = null
        item.commentCount = r.optInt("comment_count")
        item.subs = r.optJSONArray("subs")?.let { a -> List(a.length()) { a.getString(it) } } ?: emptyList()
        item.history = r.optJSONArray("history")?.let { a ->
            List(a.length()) { a.getJSONObject(it).let { h -> HistoryHit(showTag(h.getString("quality")), h.getString("uri"), h.getDouble("ts")) } }
        }?.filter { uriExists(it.uri) } ?: emptyList()
        item.collection = r.optJSONObject("collection")?.let {
            CollectionInfo(it.getString("kind"), it.optString("title"), it.optInt("current", -1), it.optInt("count", -1),
                it.optString("pos"))
        }
        item.selected = 0
        item.state = "ok"
        afterParseRecorded()        // 解析成功会记一条解析记录（Python 那边记的），刷新历史记录
        item.autoRes?.let { res ->
            item.autoRes = null
            item.selected = pickByRes(item.options, res)
            if (item.history.none { it.quality == effectiveTag(item) }) startDownload(item)
        }
    }

    /** 0 = 最高；否则选不超过该清晰度里最高的一个 */
    private fun pickByRes(opts: List<QualityOpt>, res: Int): Int {
        if (res <= 0 || opts.firstOrNull()?.kind == "image") return 0       // X 的动图：默认就是存成 GIF
        val videos = opts.withIndex().filter { it.value.kind == "video" }
        return videos.firstOrNull { it.value.res in 1..res }?.index ?: videos.lastOrNull()?.index ?: 0
    }

    fun remove(item: VideoItem) {
        items.remove(item)
        if (items.isEmpty() && pan.shares.isEmpty() && tg.shares.isEmpty()) { fresh = false; refreshGreeting(force = true) }
    }

    fun clearItems() {
        items.clear()
        pan.clear()
        tg.clear()
        fresh = false
        refreshGreeting(force = true)
    }

    /** 点了「解析新链接」：回到首页（问候语）。之前的结果先留着，首页上可以点回去；在首页解析新链接时才清掉。 */
    var fresh by mutableStateOf(false)
        private set

    fun newSession() {
        if (items.isNotEmpty() || pan.shares.isNotEmpty() || tg.shares.isNotEmpty()) fresh = true
        refreshGreeting(force = true)
    }

    fun backToResults() { fresh = false }

    // ------------------------------------------------------------ 合集 / 选集

    /** 列表卡片的「选择视频」：再打开一次选集 */
    fun openList(item: VideoItem) {
        item.sheet?.let { episodeSheet = sheetOf(it) }
    }

    fun openCollection(item: VideoItem) {
        if (loadingEpisodes) return
        loadingEpisodes = true
        if (item.collection?.count == -1) toast("正在获取视频列表…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.collectionEntries(item.key) }.getOrElse { JSONObject().put("error", it.message) }
            withContext(Dispatchers.Main) {
                loadingEpisodes = false
                if (r.has("error")) toast("获取列表失败：${r.optString("error")}") else episodeSheet = sheetOf(r)
            }
        }
    }

    private fun sheetOf(o: JSONObject): EpisodeSheet {
        val src = o.optJSONArray("sources")
        return EpisodeSheet(o.optString("kind", "播放列表"), o.optString("title"), o.optInt("current", -1),
            episodesOf(o.getJSONArray("entries")), o.optString("key"),
            List(src?.length() ?: 0) { i -> src!!.getJSONObject(i).let {
                EpisodeSource(it.optString("key"), it.optString("label"), it.optInt("count"))
            } }, o.optString("source"), o.optInt("episodes"))
    }

    private fun episodesOf(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
        Episode(i, it.getString("url"), it.optString("title"), it.optDouble("duration", 0.0), it.optBoolean("invalid"),
            it.optString("group"), it.optInt("no"), it.optInt("p"))
    } }

    /** 选集面板里换来源（B站 主页的投稿 / 合集 / 收藏夹，我的收藏夹里的各个收藏夹） */
    fun switchSource(sheet: EpisodeSheet, key: String) {
        if (sheet.switching || key == sheet.source || sheet.key.isEmpty()) return
        sheet.switching = true
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.collectionSwitch(sheet.key, key) }.getOrElse { JSONObject().put("error", it.message) }
            withContext(Dispatchers.Main) {
                sheet.switching = false
                if (r.has("error")) { toast("读取列表失败：${r.optString("error")}"); return@withContext }
                sheet.episodes = episodesOf(r.optJSONArray("entries") ?: org.json.JSONArray())
                sheet.source = key
            }
        }
    }

    /** 我的 B站 收藏夹：自己的全部收藏夹（含私密）、收藏的合集、稍后再看 */
    fun openBiliFavorites() {
        if (loadingEpisodes) return
        loadingEpisodes = true
        toast("正在读取 B站 收藏夹…")
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val r = runCatching { PyBridge.biliFavorites() }.getOrElse { JSONObject().put("error", it.message) }
            withContext(Dispatchers.Main) {
                loadingEpisodes = false
                val p = r.optJSONObject("playlist")
                if (p == null) toast("读取收藏夹失败：${r.optString("error")}") else episodeSheet = sheetOf(p)
            }
        }
    }

    fun addEpisodes(selected: List<Episode>, autoDownload: Boolean, res: Int) {
        episodeSheet = null
        submitUrls(selected.map { it.url }, fromCollection = true, autoRes = if (autoDownload) res else null)
    }

    // ------------------------------------------------------------ 下载

    fun download(item: VideoItem) {
        if (item.state != "ok") return
        val tag = effectiveTag(item)
        // 下载过：先问一下（图文只选了几张时不问：用户就是要补下这几张）
        val hit = if (item.pick != null && item.gallery.isNotEmpty()) null else item.history.firstOrNull { it.quality == tag }
        if (hit != null) { duplicate = item to hit; return }
        startDownload(item)
        toast(if (DownloadRepo.willBurn(item, item.selected)) "✓ 已加入下载，下载完会生成弹幕版，进度在通知栏"
              else "✓ 已加入下载，可以切到别的 App，进度在通知栏")
        maybeAskBattery()
    }

    /** 只下载 [from, to) 秒这一段 */
    fun downloadClip(item: VideoItem, from: Double, to: Double) {
        item.clip = from to to
        DownloadRepo.enqueue(item, item.selected, from to to)
        toast("✓ 已加入下载：${Clip.clock(from)} ～ ${Clip.clock(to)}")
        maybeAskBattery()
    }

    /** 全部下载：按每张卡片选好的清晰度，跳过已经在下载或下载过的 */
    fun downloadAll() {
        var n = 0
        var skipped = 0
        // 网盘分享：还没下载过、不用先登录的，按勾选的文件下载
        pan.shares.filter { it.state == "list" && it.note.isEmpty() && it.batchIds.isEmpty() && !it.adding && pan.picked(it).isNotEmpty() }
            .forEach { pan.download(it); n++ }
        // Telegram 频道：按勾选的文件下载（已经点过下载的不重复）
        tg.shares.filter { it.state == "list" && it.batchIds.isEmpty() && !it.adding && it.picked().isNotEmpty() }
            .forEach { tg.download(it); n++ }
        items.filter { it.state == "ok" }.forEach { item ->
            val busy = tasks.any { it.item === item && it.optIndex == item.selected && it.section == null && (it.active || it.status == "done") }
            when {
                busy -> {}
                item.history.any { it.quality == effectiveTag(item) } -> skipped++
                else -> { startDownload(item); n++ }
            }
        }
        toast(when {
            n > 0 -> "✓ 已加入 $n 个下载" + if (skipped > 0) "，跳过 $skipped 个下载过的" else ""
            skipped > 0 -> "这 $skipped 个视频都下载过了（单独点「下载」可以重新下载）"
            else -> "没有可下载的视频"
        })
        if (n > 0) maybeAskBattery()
    }

    /** 历史记录里的清晰度：弹幕版带后缀，和原视频分开判断「下载过没有」 */
    fun effectiveTag(item: VideoItem): String =
        item.options[item.selected].tag + if (DownloadRepo.willBurn(item, item.selected)) DownloadTask.DANMAKU_SUFFIX else ""

    fun startDownload(item: VideoItem) = DownloadRepo.enqueue(item, item.selected)

    fun retry(task: DownloadTask) = DownloadRepo.retry(task)
    fun cancel(task: DownloadTask) = DownloadRepo.cancel(task)
    fun removeTask(task: DownloadTask) = DownloadRepo.remove(task)

    private fun onDownloaded(task: DownloadTask) {
        val uri = task.savedUri?.toString() ?: return
        if (task.cloud) cloud.uploadTask(task)
        val q = showTag(task.savedTag) + if (task.burned) DownloadTask.DANMAKU_SUFFIX else ""
        // 第一次下到字幕：说一下怎么显示，以后不再提（每次都提醒会烦人）
        if (task.subCount > 0 && !prefs.getBoolean("sub_hint_shown", false)) {
            prefs.edit().putBoolean("sub_hint_shown", true).apply()
            task.subHint = true
        }
        task.item.history = listOf(HistoryHit(q, uri, System.currentTimeMillis() / 1000.0)) +
            task.item.history.filter { it.quality != q }
        loadHistory()
    }

    // ------------------------------------------------------------ 历史
    // 历史记录页默认是「解析记录」（视频和网盘分享都记，点一下重新解析）；「已下载的视频」是下载记录。
    // 侧边栏：视频分区里是下载好的视频，网盘分区里是网盘分享的解析记录，「最近下载」只放下载好的视频。

    var historySearch by mutableStateOf("")
    /** parses 解析记录 / downloads 下载好的视频 */
    var historyMode by mutableStateOf("parses")
        private set
    /** 解析记录只看一类：空 = 全部，video / pan */
    var historyKind by mutableStateOf("")
        private set
    /** 只看某个分区（-1 = 不限） */
    var historySection by mutableStateOf(-1L)
    var sections by mutableStateOf(listOf<Section>())
        private set
    val parses = mutableStateListOf<ParseRecord>()
    var counts by mutableStateOf(JSONObject())
        private set
    /** 侧边栏「最近下载」（只有下载好的视频，不受历史页筛选影响） */
    val recent = mutableStateListOf<HistoryRecord>()
    /** 搜索页的结果：解析记录 + 下载好的视频 */
    val searchResults = mutableStateListOf<HistoryRecord>()
    val searchParses = mutableStateListOf<ParseRecord>()
    var searchQuery by mutableStateOf("")
    /** 正在重命名 / 移至分区的记录、正在编辑的分区（界面据此弹窗） */
    var renaming by mutableStateOf<HistoryRecord?>(null)
    var detailsOf by mutableStateOf<HistoryRecord?>(null)
    var moving by mutableStateOf<HistoryRecord?>(null)
    var renamingParse by mutableStateOf<ParseRecord?>(null)
    var movingParse by mutableStateOf<ParseRecord?>(null)
    var sectionEditor by mutableStateOf<SectionEdit?>(null)

    /** 片段的清晰度记成「1080P] [片段 1m23s-2m05s」（拼进文件名时两边正好各有一个方括号），显示时换成间隔点 */
    private fun showTag(tag: String) = tag.replace("] [", " · ")

    private fun parseRecords(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
        val uri = it.optString("filepath")
        HistoryRecord(it.getLong("id"), it.optString("title"), it.optString("platform"), showTag(it.optString("quality")),
            uri, it.optLong("size"), it.optDouble("ts"), it.optString("url"), uriExists(uri),
            if (it.isNull("section_id")) -1 else it.optLong("section_id", -1), it.optString("orig_title"))
    } }

    private fun parseParses(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
        ParseRecord(it.getLong("id"), it.optString("kind"), it.optString("title"), it.optString("orig_title"), it.optString("platform"),
            it.optString("url"), it.optString("info"), it.optDouble("ts"), if (it.isNull("section_id")) -1 else it.optLong("section_id", -1))
    } }

    fun loadHistory(search: String = historySearch) {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val downloads = historyMode == "downloads"
            val list = if (downloads) runCatching { parseRecords(PyBridge.historyList(search, historySection)) }.getOrNull() else null
            val pl = if (!downloads) runCatching { parseParses(PyBridge.parseList(search, if (historySection >= 0) "" else historyKind,
                historySection)) }.getOrNull() else null
            val recentList = runCatching { parseRecords(PyBridge.historyList("", -1)).take(40) }.getOrNull()
            val secs = runCatching { PyBridge.sections() }.getOrNull()?.let { a ->
                List(a.length()) { i -> a.getJSONObject(i).let {
                    Section(it.getLong("id"), it.optString("name"), it.optString("icon"), it.optInt("builtin") == 1, it.optInt("count"),
                        it.optString("kind", "video"), it.optInt("hidden") == 1)
                } }
            }
            val c = runCatching { PyBridge.parseCounts() }.getOrNull()
            withContext(Dispatchers.Main) {
                list?.let { history.clear(); history.addAll(it) }
                pl?.let { parses.clear(); parses.addAll(it) }
                recentList?.let { recent.clear(); recent.addAll(it) }
                secs?.let { sections = it }
                c?.let { counts = it }
                if (historySection >= 0 && sections.none { it.id == historySection }) historySection = -1
            }
        }
    }

    fun search(q: String) {
        searchQuery = q
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
            val pl = runCatching { parseParses(PyBridge.parseList(q.trim(), "", -1, if (q.isBlank()) 30 else 60)) }.getOrNull()
            val list = if (q.isBlank()) emptyList() else runCatching { parseRecords(PyBridge.historyList(q.trim(), -1)).take(60) }.getOrNull()
            withContext(Dispatchers.Main) {
                if (searchQuery == q) {
                    pl?.let { searchParses.clear(); searchParses.addAll(it) }
                    list?.let { searchResults.clear(); searchResults.addAll(it) }
                }
            }
        }
    }

    /** 历史记录、分区改动后：刷新历史页、侧边栏和搜索结果 */
    private fun afterChange() {
        loadHistory()
        search(searchQuery)
    }

    /** 解析成功后刷新（记录是在解析的同时写进去的） */
    fun afterParseRecorded() = loadHistory()

    /** 打开某个分区（-1 = 全部解析记录）：视频分区看下载好的视频，网盘分区看网盘分享的解析记录 */
    fun showSection(id: Long) {
        val kind = sections.firstOrNull { it.id == id }?.kind
        historySection = id
        historyMode = if (kind == "video") "downloads" else "parses"
        historyKind = if (kind == "pan") "pan" else ""
        historySearch = ""
        loadHistory("")
    }

    /** 解析记录：全部 / 视频 / 网盘 */
    fun filterKind(kind: String) {
        historyMode = "parses"; historyKind = kind; historySection = -1
        loadHistory()
    }

    fun showDownloads() {
        historyMode = "downloads"; historyKind = ""; historySection = -1
        loadHistory()
    }

    fun deleteHistory(rec: HistoryRecord) {
        viewModelScope.launch(Dispatchers.IO) { PyBridge.historyDelete(rec.id); afterChange() }
    }

    /** 清空：下载记录，或者解析记录（全部 / 只清一类） */
    fun clearHistory() {
        val downloads = historyMode == "downloads"
        val kind = historyKind
        viewModelScope.launch(Dispatchers.IO) {
            if (downloads) PyBridge.historyClear() else PyBridge.parseClear(kind)
            afterChange()
        }
    }

    /** 重命名：只改 App 里显示的名字，不动文件；留空 = 恢复原标题 */
    fun renameRecord(rec: HistoryRecord, title: String) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.historyRename(rec.id, title.trim())
            afterChange()
            withContext(Dispatchers.Main) { toast(if (title.isBlank()) "已恢复原标题" else "✓ 已重命名") }
        }
    }

    /** sectionId < 0 = 移出分区 */
    fun moveRecord(rec: HistoryRecord, sectionId: Long) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.historyMove(rec.id, sectionId)
            afterChange()
            val name = sections.firstOrNull { it.id == sectionId }?.name
            withContext(Dispatchers.Main) { toast(if (name != null) "✓ 已移至「$name」" else "已移出分区") }
        }
    }

    // ---- 解析记录
    /** 重新解析一条记录（回到首页） */
    fun reparse(url: String) = submit(url)

    fun renameParse(rec: ParseRecord, title: String) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.parseRename(rec.id, title.trim())
            afterChange()
            withContext(Dispatchers.Main) { toast(if (title.isBlank()) "已恢复原标题" else "✓ 已重命名") }
        }
    }

    fun moveParse(rec: ParseRecord, sectionId: Long) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.parseMove(rec.id, sectionId)
            afterChange()
            val name = sections.firstOrNull { it.id == sectionId }?.name
            withContext(Dispatchers.Main) { toast(if (name != null) "✓ 已移至「$name」" else "已移出分区") }
        }
    }

    fun deleteParse(rec: ParseRecord) {
        viewModelScope.launch(Dispatchers.IO) { PyBridge.parseDelete(rec.id); afterChange() }
    }

    fun createSection(name: String, icon: String, moveIn: HistoryRecord? = null, kind: String = "video", moveParse: ParseRecord? = null) {
        viewModelScope.launch(Dispatchers.IO) {
            val id = PyBridge.sectionCreate(name.trim(), icon, kind)
            moveIn?.let { PyBridge.historyMove(it.id, id) }
            moveParse?.let { PyBridge.parseMove(it.id, id) }
            afterChange()
            withContext(Dispatchers.Main) {
                toast("✓ 已新建${if (kind == "pan") "网盘" else "视频"}分区「${name.trim()}」" + if (moveIn != null || moveParse != null) "，已移进去" else "")
            }
        }
    }

    fun updateSection(s: Section, name: String, icon: String) {
        viewModelScope.launch(Dispatchers.IO) { PyBridge.sectionUpdate(s.id, name.trim(), if (s.builtin) "" else icon); afterChange() }
    }

    /** 内置分区不能删，但可以从侧边栏移除（里面的记录都还在）；hidden = false 放回来 */
    fun hideSection(s: Section, hidden: Boolean = true) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.sectionHidden(s.id, hidden)
            afterChange()
            withContext(Dispatchers.Main) {
                toast(if (hidden) "已从侧边栏移除「${s.name}」，记录还在。想找回：点分区标题右边的 +，再点「已移除」" else "「${s.name}」已放回侧边栏")
            }
        }
    }

    fun deleteSection(s: Section) {
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.sectionDelete(s.id)
            afterChange()
            withContext(Dispatchers.Main) { toast("已删除分区「${s.name}」，里面的记录回到所属平台的分区") }
        }
    }

    /** 下载的文件还在不在（用户可能在相册/文件管理里删了） */
    fun uriExists(uri: String): Boolean {
        if (!uri.startsWith("content://")) return false
        return runCatching {
            getApplication<Application>().contentResolver.query(Uri.parse(uri), arrayOf("_id"), null, null, null)
                ?.use { it.count > 0 } ?: false
        }.getOrDefault(false)
    }

    /** 网盘分享、网盘下载、网盘账号（引擎在这里启动） */
    val pan = PanModel(this, app)
    val tg = TgModel(this, app)            // Telegram 频道 / 群组（和网盘共用引擎）

    /** 让界面回到首页（停在别的页面时从别的 App 分享链接过来、从设置里选好「我的 Telegram 对话」之后）。界面切过去后改回 false */
    var homeRequest by mutableStateOf(false)
    /** 打开本 App 的那个分享已经处理过了 */
    var shareTaken = false

    /** 从「我的 Telegram 对话」里选的：放进首页（和粘贴链接一样） */
    fun openTelegramLinks(links: List<org.json.JSONObject>) {
        if (fresh) {
            items.clear()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val batch = ++batchNo
        val n = tg.addLinks(links, batch)
        showBatch(batch) { c -> c is TgShare && links.any { TgModel.linkKey(it) == c.key } }
        homeRequest = true
        if (n == 0) toast("已经在解析列表里了")
    }

    // ------------------------------------------------------------ 抓评论（见 CommentUi.kt）
    var commentOpts by mutableStateOf(CommentOpts.fromJson(prefs.getString("comment_opts", null)))
        private set
    var commentJob by mutableStateOf<CommentJob?>(null)
        private set
    /** YouTube Data API v3 密钥（可选，抓 YouTube 评论用官方接口） */
    var ytApiKey by mutableStateOf(prefs.getString("yt_api_key", "") ?: "")
        private set

    fun changeYtApiKey(key: String) {
        ytApiKey = key.trim()
        prefs.edit().putString("yt_api_key", ytApiKey).apply()
        toast(if (ytApiKey.isEmpty()) "已清空密钥，YouTube 评论改用内置方式" else "已保存密钥，YouTube 评论改用官方接口")
    }

    /** 每个视频上次抓的评论（重新打开「抓取评论」时直接显示）：{视频键: 结果} */
    private fun savedComments(): JSONObject = runCatching { JSONObject(prefs.getString("comment_exports", "{}") ?: "{}") }
        .getOrDefault(JSONObject())

    private fun rememberComments(keys: Collection<String>, res: CommentResult) {
        val all = savedComments()
        keys.filter { it.isNotEmpty() }.forEach { all.put(it, res.toJson()) }
        if (all.length() > 300) {                    // 只留最近 300 个视频
            val sorted = all.keys().asSequence().toList().sortedBy { all.getJSONObject(it).optLong("time") }
            sorted.take(all.length() - 300).forEach { all.remove(it) }
        }
        prefs.edit().putString("comment_exports", all.toString()).apply()
    }

    /** 打开「抓取评论」窗口；已经有一个在抓：把它打开（同时只抓一个，免得被 B站限流） */
    fun openComments(url: String, title: String, count: Int = 0) {
        val j = commentJob
        if (j != null && j.running) {
            j.shown = true
            if (j.url != url) toast("「${j.title.take(16)}」的评论还在抓，抓完再开始新的")
            return
        }
        val job = CommentJob(url, title, count)
        savedComments().optJSONObject(commentKey(url))?.let { job.result = CommentResult.fromJson(getApplication(), it) }
        commentJob = job
    }

    /** 关窗口：还在抓就在后台继续，抓完提示 */
    fun closeComments() {
        val j = commentJob ?: return
        if (j.running) {
            j.shown = false
            toast("评论在后台继续抓，抓完会提示你")
        } else commentJob = null
    }

    fun stopComments(job: CommentJob) {
        job.stopping = true
        job.cb?.cancelled = true
    }

    fun startComments(job: CommentJob, opts: CommentOpts) {
        commentOpts = opts
        prefs.edit().putString("comment_opts", opts.toJson()).apply()
        job.running = true; job.stopping = false; job.error = ""; job.result = null
        job.status = "正在获取视频信息…"; job.frac = 0f
        val cb = CommentCallback { d -> viewModelScope.launch(Dispatchers.Main) { if (job.running) job.apply(d) } }
        job.cb = cb
        val app = getApplication<Application>()
        viewModelScope.launch(Dispatchers.IO) {
            val stage = java.io.File(app.cacheDir, "comments").apply { deleteRecursively(); mkdirs() }
            val r = runCatching { PyBridge.commentsFetch(job.url, opts.toJson(), stage.absolutePath, cb, ytApiKey) }
                .getOrElse { JSONObject().put("error", it.message ?: "出错了") }
            val saved = if (r.has("error")) null else runCatching {
                withContext(Dispatchers.Main) { job.status = "正在存到「下载」文件夹…"; job.frac = 0.98f }
                saveCommentFiles(app, r)
            }
            stage.deleteRecursively()
            withContext(Dispatchers.Main) {
                job.running = false
                job.stopping = false
                val res = saved?.getOrNull()
                when {
                    res != null -> {
                        job.result = res
                        job.frac = 1f
                        rememberComments(listOf(commentKey(job.url), r.optString("key")), res)
                        if (!job.shown) { toast("「${res.title.take(16)}」的评论已保存，在「下载/链接解析下载器/评论」"); job.shown = true }
                    }
                    else -> {
                        job.error = r.optString("error").ifEmpty { "保存文件失败：" + (saved?.exceptionOrNull()?.message ?: "") }
                        if (!job.shown) { toast("评论没抓到：${job.error}"); job.shown = true }
                    }
                }
            }
        }
    }
}
