package com.videodl.app

import android.app.Application
import android.content.Context
import android.net.Uri
import android.os.PowerManager
import android.webkit.CookieManager
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.ui.graphics.asImageBitmap
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicLong

/** 解析内核（yt-dlp）：version 正在用的版本；downloaded 已下载的新版本（重启 App 后生效）；active 这次用的是在线更新的版本 */
data class CoreInfo(val version: String, val bundled: String, val downloaded: String, val active: Boolean)

/** GitHub 上的新版本。[sections]：分好组的更新内容（新功能 / 改进 / 修复，标题为空 = 没分组的普通列表） */
data class AppRelease(val version: String, val page: String, val download: String, val notes: String,
                      val sections: List<Pair<String, List<String>>> = emptyList(), val published: String = "", val size: Long = 0)

data class QualityOpt(val label: String, val tag: String, val kind: String, val size: Long, val res: Int, val streams: Int)
data class HistoryHit(val quality: String, val uri: String, val ts: Double)
data class CollectionInfo(val key: String, val kind: String, val current: Int, val count: Int)
/** invalid：B站 收藏夹里已经失效（被删 / 下架）的视频，灰着显示、不能勾 */
data class Episode(val index: Int, val url: String, val title: String, val duration: Double, val invalid: Boolean = false)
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

class VideoItem(val id: Long, val url: String) {
    var state by mutableStateOf("parsing")        // parsing / ok / error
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
    var collections by mutableStateOf(emptyList<CollectionInfo>())
    var gallery by mutableStateOf("")              // 图文帖：「17 张图片」（空 = 视频）
    var danmaku by mutableStateOf(false)           // B站 视频有弹幕（可以生成弹幕版）
    var commentCount by mutableStateOf(0)          // B站显示的评论数（可以抓取评论区）
    var outdated by mutableStateOf(false)          // 解析失败，报错像是解析内核过期了
    var latestError = ""                           // 查到已经是最新内核时换上的报错（不再叫人去更新内核）
    var key = ""
    var fromCollection = false
    /** 列表卡片（state = "list"：B站 主页 / 收藏夹 / 播放列表）：选集面板的内容，点「选择视频」再打开 */
    var sheet: JSONObject? = null
    var listLabel by mutableStateOf("")     // 列表的类型：UP 主主页 / 收藏夹 / 合集…
    var listInfo by mutableStateOf("")      // 投稿视频 305 个 · 共 19 个列表
    var autoRes: Int? = null          // 从选集加入且勾了「自动下载」：解析完按这个清晰度下载（0 = 最高）
}

/** 选集窗口的内容。key / sources：B站 主页、收藏夹这类有好几个来源的列表（换来源时 episodes 跟着换） */
class EpisodeSheet(val kind: String, val title: String, val current: Int, episodes: List<Episode>,
                   val key: String = "", val sources: List<EpisodeSource> = emptyList(), source: String = "") {
    var episodes by mutableStateOf(episodes)
    var source by mutableStateOf(source)
    var switching by mutableStateOf(false)
}

/** 导入的某个网站的登录信息：ageDays 导入了几天；expires 最早过期的 cookie（秒，0 未知） */
data class CookieSite(val site: String, val name: String, val count: Int, val ageDays: Int, val expires: Long) {
    val expired get() = expires > 0 && expires * 1000 < System.currentTimeMillis()
}

data class BiliAccount(val loggedIn: Boolean, val name: String = "", val vipLabel: String = "", val expired: Boolean = false)

class MainViewModel(app: Application) : AndroidViewModel(app) {
    val items = mutableStateListOf<VideoItem>()
    val tasks get() = DownloadRepo.tasks
    val history = mutableStateListOf<HistoryRecord>()
    var message by mutableStateOf("")
    var ready by mutableStateOf(false)
    var bili by mutableStateOf<BiliAccount?>(null)
    var episodeSheet by mutableStateOf<EpisodeSheet?>(null)
    var loadingEpisodes by mutableStateOf(false)
    var duplicate by mutableStateOf<Pair<VideoItem, HistoryHit>?>(null)
    var wantSubs by mutableStateOf(true)
        private set
    var wantCover by mutableStateOf(false)
        private set
    var wantDanmaku by mutableStateOf(false)
    var danmakuFps by mutableStateOf(60)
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
    var codecPref by mutableStateOf("compat")                  // 编码偏好：compat 兼容优先 / quality 体积优先
        private set
    var showHdr by mutableStateOf(true)                        // 列出 HDR / 杜比视界版本
        private set
    var connections by mutableStateOf(8)                       // 直链多连接下载：每个文件的连接数
        private set

    private val prefs = app.getSharedPreferences("settings", Context.MODE_PRIVATE)
    private val ids = AtomicLong(1)
    val cloud = CloudModel(this, app)              // 谷歌云盘备份
    private val parseSlots = Semaphore(3)

    init {
        wantSubs = prefs.getBoolean("want_subs", true)
        wantCover = prefs.getBoolean("want_cover", false)
        wantDanmaku = prefs.getBoolean("want_danmaku", false)
        danmakuFps = prefs.getInt("danmaku_fps", 60).let { if (it == 120) 120 else 60 }
        danmakuHevc = prefs.getBoolean("danmaku_hevc", false)
        danmakuPreferFps = prefs.getBoolean("danmaku_prefer_fps", false)
        themeMode = prefs.getString("theme", "system") ?: "system"
        darkOled = prefs.getBoolean("dark_oled", false)
        fontScale = prefs.getInt("font_scale", 100)
        sideFontScale = prefs.getInt("side_font_scale", 100)
        fontNames = mapOf("latin" to (prefs.getString("font_latin_name", "") ?: ""), "serif" to (prefs.getString("font_serif_name", "") ?: ""))
        AppFonts.apply(app)
        nickname = prefs.getString("nickname", "") ?: ""
        codecPref = prefs.getString("codec_pref", "compat").let { if (it == "quality" || it == "best") it else "compat" }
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
        DownloadRepo.danmakuHevc = danmakuHevc
        DownloadRepo.danmakuPreferFps = danmakuPreferFps
        refreshBattery()
        DownloadRepo.onMessage = { toast(it) }
        DownloadRepo.onDone = { task -> onDownloaded(task) }
        viewModelScope.launch(Dispatchers.IO) {
            val a = runCatching { AvatarStore.load(app) }.getOrNull()
            withContext(Dispatchers.Main) { avatar = a }
        }
        viewModelScope.launch(Dispatchers.IO) {
            PyBridge.init(getApplication())      // 第一次启动要解压 Python 运行环境，稍慢
            runCatching { PyBridge.setCodecPref(codecPref) }
            runCatching { PyBridge.setShowHdr(showHdr) }
            runCatching { PyBridge.setConnections(connections) }
            cloud.start()
            withContext(Dispatchers.Main) { ready = true }
            refreshBili()
            refreshCookies()
            loadHistory()
            refreshCore()
            resumeRetry()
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

    /** 有下载在进行时不能重启（会中断） */
    val canRestart get() = DownloadRepo.tasks.none { it.active } && !pan.anyActive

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
                val v = r.optString("version")
                when {
                    !r.optBoolean("ok") -> if (manual) appCheckStatus = "检查失败：" + r.optString("error")
                    v.isEmpty() -> if (manual) appCheckStatus = "已经是最新版本"
                    else -> {
                        val secs = r.optJSONArray("sections")?.let { a ->
                            List(a.length()) { i ->
                                val o = a.getJSONObject(i)
                                val items = o.optJSONArray("items")
                                o.optString("title") to List(items?.length() ?: 0) { items!!.getString(it) }
                            }
                        }.orEmpty()
                        appRelease = AppRelease(v, r.optString("page"), r.optString("download"), r.optString("notes"),
                            secs, r.optString("published"), r.optLong("size"))
                        appCheckStatus = "有新版本 $v"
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

    /** 首页要不要显示「新版本 x.y.z · 查看」的提示条（跳过的版本、这次已经关掉的不显示） */
    val appBanner: AppRelease? get() = appRelease?.takeIf {
        !appBannerHidden && prefs.getString("skip_app_version", "") != it.version
    }

    fun changeCheckAppUpdate(on: Boolean) {
        checkAppUpdate = on
        prefs.edit().putBoolean("check_app_update", on).apply()
    }

    override fun onCleared() {
        DownloadRepo.onMessage = null
        DownloadRepo.onDone = null
        super.onCleared()
    }

    fun toast(text: String) { message = text; toastSeq++ }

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
            else -> "兼容优先：之后解析的视频优先选 H.264，任何播放器都能放"
        })
    }

    fun chooseDanmakuFps(fps: Int) {
        danmakuFps = fps
        DownloadRepo.danmakuFps = fps
        prefs.edit().putInt("danmaku_fps", fps).apply()
        toast(if (fps == 120) "弹幕 120 帧：高刷屏上更顺滑，文件更大、生成更久" else "弹幕 60 帧")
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
                if (r.has("error")) {
                    android.util.Log.w("videodl", "导入 cookies 失败：${r.getString("error")}")
                    toast(r.getString("error"))
                    return@withContext
                }
                cookieSites = parseCookies(r)
                val names = r.optJSONArray("imported")?.let { a -> List(a.length()) { a.getString(it) } }.orEmpty()
                // 之前失败的链接（可能就是因为没登录）：自动重新解析
                val failed = items.filter { it.state == "error" }
                failed.forEach { parse(it) }
                toast("✓ 已导入 ${names.joinToString("、")} 的登录信息" +
                    if (failed.isNotEmpty()) "，正在重新解析 ${failed.size} 个失败的链接" else "")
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

    /** 在 App 里网页登录成功：刷新状态，之前失败的链接（多半就是因为没登录）自动重新解析 */
    fun onSiteLoggedIn(name: String) {
        refreshCookies()
        val failed = items.filter { it.state == "error" }
        failed.forEach { parse(it) }
        toast("✓ 已登录 $name，登录信息已加密保存" + if (failed.isNotEmpty()) "，正在重新解析 ${failed.size} 个失败的链接" else "")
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
                toast(if (ok) "✓ 封面已保存到相册「${Storage.FOLDER}」" else "保存封面失败，请稍后重试")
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
    fun submit(text: String) {
        viewModelScope.launch(Dispatchers.IO) {
            awaitReady()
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
            withContext(Dispatchers.Main) {
                if (urls.isEmpty() && shares.isEmpty() && tgLinks.isEmpty()) {
                    toast(if (hasPan || hasTg) PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" } else "没有识别到链接")
                    return@withContext
                }
                if (fresh) {        // 新的一批：清掉之前的解析结果（下载不受影响）
                    items.clear()
                    pan.clear()
                    tg.clear()
                    fresh = false
                }
                val nv = if (urls.isNotEmpty()) submitUrls(urls, quiet = true) else 0
                val np = pan.addShares(shares) + tg.addLinks(tgLinks)
                val total = urls.size + shares.size + tgLinks.size
                toast(if (nv + np == 0) "这些链接已经在列表里了"
                      else "开始解析 ${nv + np} 个链接" + if (total > nv + np) "（${total - nv - np} 个已在列表中）" else "")
            }
        }
    }

    fun submitUrls(urls: List<String>, fromCollection: Boolean = false, autoRes: Int? = null, quiet: Boolean = false): Int {
        if (fresh && urls.isNotEmpty()) {       // 新的一批：清掉之前的解析结果（下载不受影响）
            items.clear()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val known = items.map { it.url }.toSet()
        val fresh = urls.filter { it !in known }
        // 新解析的放在最上面；一次加入多个时保持原来的先后顺序
        fresh.forEachIndexed { i, url ->
            VideoItem(ids.getAndIncrement(), url).also {
                it.fromCollection = fromCollection
                it.autoRes = autoRes
                items.add(i, it)
                parse(it)
            }
        }
        if (!quiet) toast(when {
            fresh.isEmpty() -> "这些链接已经在列表里了"
            autoRes != null -> "已加入 ${fresh.size} 个视频，解析完自动下载"
            else -> "开始解析 ${fresh.size} 个链接"
        })
        return fresh.size
    }

    fun parse(item: VideoItem) {
        item.state = "parsing"
        item.error = ""
        item.outdated = false
        viewModelScope.launch(Dispatchers.IO) {
            val r: JSONObject = parseSlots.withPermit {
                runCatching { PyBridge.parse(item.url, !item.fromCollection) }
                    .getOrElse { JSONObject().put("error", it.message ?: "解析出错") }
            }
            withContext(Dispatchers.Main) { applyParse(item, r) }
        }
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
                    val v = VideoItem(ids.getAndIncrement(), item.url).also {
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
            item.outdated = r.optBoolean("outdated")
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
                o.optInt("res"), o.optInt("streams", 1))
        }
        item.danmaku = r.optBoolean("danmaku")
        item.gallery = r.optString("gallery")
        item.commentCount = r.optInt("comment_count")
        item.subs = r.optJSONArray("subs")?.let { a -> List(a.length()) { a.getString(it) } } ?: emptyList()
        item.history = r.optJSONArray("history")?.let { a ->
            List(a.length()) { a.getJSONObject(it).let { h -> HistoryHit(h.getString("quality"), h.getString("uri"), h.getDouble("ts")) } }
        }?.filter { uriExists(it.uri) } ?: emptyList()
        item.collections = r.optJSONArray("collections")?.let { arr ->
            List(arr.length()) { i -> arr.getJSONObject(i).let {
                CollectionInfo(it.getString("key"), it.getString("kind"), it.optInt("current", -1), it.optInt("count", -1))
            } }
        } ?: emptyList()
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
        if (res <= 0) return 0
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

    fun openCollection(collection: CollectionInfo) {
        if (loadingEpisodes) return
        loadingEpisodes = true
        if (collection.count == -1) toast("正在获取视频列表…")
        viewModelScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.collectionEntries(collection.key) }.getOrElse { JSONObject().put("error", it.message) }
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
            } }, o.optString("source"))
    }

    private fun episodesOf(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
        Episode(i, it.getString("url"), it.optString("title"), it.optDouble("duration", 0.0), it.optBoolean("invalid"))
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
        val hit = item.history.firstOrNull { it.quality == tag }
        if (hit != null) { duplicate = item to hit; return }       // 下载过：先问一下
        startDownload(item)
        toast(if (DownloadRepo.willBurn(item, item.selected)) "✓ 已加入下载，下载完会生成弹幕版，进度在通知栏"
              else "✓ 已加入下载，可以切到别的 App，进度在通知栏")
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
            val busy = tasks.any { it.item === item && it.optIndex == item.selected && (it.active || it.status == "done") }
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
        val q = task.savedTag + if (task.burned) DownloadTask.DANMAKU_SUFFIX else ""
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
    var moving by mutableStateOf<HistoryRecord?>(null)
    var renamingParse by mutableStateOf<ParseRecord?>(null)
    var movingParse by mutableStateOf<ParseRecord?>(null)
    var sectionEditor by mutableStateOf<SectionEdit?>(null)

    private fun parseRecords(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
        val uri = it.optString("filepath")
        HistoryRecord(it.getLong("id"), it.optString("title"), it.optString("platform"), it.optString("quality"),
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

    /** 加 1 时界面回到首页（从设置里打开「我加入的频道」选好之后） */
    var homeRequest by mutableIntStateOf(0)
        private set

    /** 从「我加入的频道和群组」里选的：放进首页（和粘贴链接一样） */
    fun openTelegramLinks(links: List<org.json.JSONObject>) {
        if (fresh) {
            items.clear()
            pan.clear()
            tg.clear()
            fresh = false
        }
        val n = tg.addLinks(links)
        homeRequest++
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
