package com.videodl.app

import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import org.json.JSONObject

/** 解析内核（yt-dlp）：version 正在用的版本；downloaded 已下载的新版本（重启 App 后生效）；active 这次用的是在线更新的版本 */
data class CoreInfo(val version: String, val bundled: String, val downloaded: String, val active: Boolean,
                    val warning: String = "") {
    val label get() = "yt-dlp $version" + if (active) "（已在线更新）" else ""
    // 下载了新版本，或用户已要求下次启动时停用仍在运行的在线版。
    val pending get() = if (downloaded.isNotEmpty()) downloaded != version else active
}

/** save：图文的存法（图片 + 视频 / 动态照片 / 只要图片），别的选项是空的 */
data class QualityOpt(val label: String, val tag: String, val kind: String, val size: Long, val res: Int, val streams: Int,
                      val save: String = "", val choice: String = "", val direct: Boolean = false, val preview: Boolean = false) {
    /** 卡片上那一行窄，放不下全部：知道大小时不写码率（大小更要紧，展开的列表里都写着） */
    val short get() = if (size > 0) label.split(" · ").filterNot { it.endsWith("bps") }.joinToString(" · ") else label
}

/**
 * 「仅音频」开着时默认选哪一个：合并视频用的那条音轨（普通音轨里音质最好的，标着「音频」）> 列出来的第一条音频。
 * 没有单独音轨的视频，列表里是「提取 M4A」（先下视频再取出声音），也算。没有音频可选的（没声音的视频、动图、图文）不动。
 */
internal fun pickAudio(opts: List<QualityOpt>): Int {
    if (opts.firstOrNull()?.kind in listOf("image", "gallery")) return 0
    val audio = opts.withIndex().filter { it.value.kind == "audio" }
    return (audio.firstOrNull { it.value.tag == "音频" } ?: audio.firstOrNull())?.index ?: 0
}

/** 普通解析和选集共用的画质档位，和电脑版输入框下的预设一致。 */
internal val VIDEO_RESOLUTIONS = mapOf(0 to "最高", 1080 to "1080p", 720 to "720p", 480 to "480p", 360 to "360p")
internal fun savedResolution(value: Int) = value.takeIf { it in VIDEO_RESOLUTIONS } ?: 0

/** 0 = 最高。优先选不超过该档位的最高画质，都超过时取最低一档。 */
internal fun pickByRes(opts: List<QualityOpt>, res: Int): Int {
    if (res <= 0 || opts.firstOrNull()?.kind in listOf("image", "gallery")) return 0
    val videos = opts.withIndex().filter { it.value.kind == "video" && !it.value.preview }
    return videos.firstOrNull { it.value.res in 1..res }?.index ?: videos.lastOrNull()?.index ?: 0
}

/** 选集自动下载按这次在面板上选的档位。普通解析先看「仅音频」，没有声音可选时仍按默认清晰度。 */
internal fun pickDefaultQuality(opts: List<QualityOpt>, res: Int, audioOnly: Boolean, autoRes: Int? = null): Int {
    if (autoRes != null) return pickByRes(opts, autoRes)
    if (audioOnly) {
        val index = pickAudio(opts)
        if (opts.getOrNull(index)?.kind == "audio") return index
    }
    return pickByRes(opts, res)
}

data class HistoryHit(val quality: String, val uri: String, val ts: Double, val id: Long = 0)
data class CollectionInfo(val kind: String, val title: String, val current: Int, val count: Int, val pos: String = "")
/** invalid：B站 收藏夹里已经失效（被删 / 下架）的视频，灰着显示、不能勾 */
/** group：B站 合集里有分P的那一集的标题（这一行是其中一个分P），no：第几集，p：第几P（见 app/collection.py） */
data class Episode(val index: Int, val url: String, val title: String, val duration: Double, val invalid: Boolean = false,
                   val group: String = "", val no: Int = 0, val p: Int = 0, val playlet: String = "",
                   val thumbnail: String = "", val date: String = "", val image: Boolean = false,
                   val privatePixiv: Boolean = false)
/** B站 主页 / 我的收藏夹 的一个来源（投稿视频、某个收藏夹、合集…），选集面板顶上可以切换 */
data class EpisodeSource(val key: String, val label: String, val count: Int)
data class HistoryRecord(val id: Long, val title: String, val platform: String, val quality: String, val uri: String,
                         val size: Long, val ts: Double, val url: String, val exists: Boolean,
                         val sectionId: Long = -1, val origTitle: String = "") {
    /** 小说：单篇是「TXT」，整本是「TXT · 6 章」 */
    val isText get() = quality.startsWith("TXT")
}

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
    var account by mutableStateOf("")
    var duration by mutableStateOf(0.0)
    var thumbnail by mutableStateOf("")
    var error by mutableStateOf("")
    var locked by mutableStateOf("")
    var notice by mutableStateOf("")               // 下载前要知道的：会员歌只有一段试听
    var options by mutableStateOf(listOf<QualityOpt>())
    var selected by mutableStateOf(0)
    var subs by mutableStateOf(listOf<String>())
    var history by mutableStateOf(listOf<HistoryHit>())
    /** 后台开始解析以后删除的下载记录。结果可能早已读出，回到界面时不能又显示「已下载」。 */
    internal var removedDuringParse: Set<Long> = emptySet()
    var collection by mutableStateOf<CollectionInfo?>(null)
    var gallery by mutableStateOf("")              // 图文帖：「17 张图片」（空 = 视频）
    var seriesUrl by mutableStateOf("")           // 单章小说所属的整本作品
    var novel by mutableStateOf("")               // 章节数和连载状态，不含正文
    val isText get() = options.getOrNull(selected)?.kind == "text"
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
    val identity = Any()             // 卡片重解析后仍能找到自己的任务，不用让任务一直拿着卡片
    var key = ""                    // 这次解析
    var pageUrl = ""                // 作品自己的网址。贴的是短链时，看它才知道是视频还是图文
    var videoKey = ""               // 同一个视频，重新解析也不变
    var generation = 0
    var fromCollection = false
    internal var privatePick = ""    // 本次私密收藏核验的临时标识，不写入历史或任务快照
    var playlet = ""
    /** 列表卡片保留已读取的各来源。再开选集时沿用同一份，避免把一页图文追加到视频列表。 */
    var sheet: EpisodeSheet? = null
    var listLabel by mutableStateOf("")     // 列表的类型：UP 主主页 / 收藏夹 / 合集…
    var listInfo by mutableStateOf("")      // 投稿视频 305 个 · 共 19 个列表
    var clip: Pair<Double, Double>? = null      // 上次「只下一段」填的时间（再打开时还在）
    var autoRes: Int? = null          // 从选集加入且勾了「自动下载」：解析完按这个清晰度下载（0 = 最高）
    /** 小说下载时能看的章数和解析时不一样：卡片跟着改，不然和下载记录对不上，「全部下载」每次都再下一份。这期间重新解析过的不动 */
    internal fun follow(task: DownloadTask) {
        val r = task.novel ?: return
        if (key != task.parseKey) return
        options = listOf(task.option)
        novel = r.getString("novel")
        notice = r.getString("notice")
    }

    // 同一篇漫画可能只保存了选页，连载小说的章数也可能增加。再次勾选或重新提交小说时重新解析。
    internal fun canReloadPixiv(fromList: Boolean) = platform == "Pixiv" && state == "ok" && (fromList || isText)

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
        private set
    val hasOpus = sources.any { it.key.startsWith("opus:") }
    val isOpus get() = source.startsWith("opus:")
    val isDouyin get() = source.startsWith("douyin:")
    val isPixiv = source.startsWith("pixiv:") || sources.any { it.key.startsWith("pixiv:") }
    val isPrivatePixiv get() = isPixiv && source.endsWith(":private")
    internal fun canSubmitPrivate(rows: List<Episode>) = isPrivatePixiv && rows.isNotEmpty() &&
        rows.all { it.privatePixiv && !it.invalid && episodes.getOrNull(it.index) === it }
    val isPosts get() = isDouyin || isOpus || source.startsWith("up:") || isPixiv
    internal var loading by mutableStateOf<Any?>(null)
    val switching get() = loading != null
    internal var posts by mutableStateOf<JSONObject?>(null)
    private val pages = mutableMapOf<String, Pair<List<Episode>, JSONObject>>()
    internal var postMessage by mutableStateOf("")
    internal var reader by mutableStateOf<kotlinx.coroutines.Job?>(null)
    internal fun selectSource(key: String, rows: List<Episode>, cursor: JSONObject?) {
        if (!isPrivatePixiv) posts?.let { pages[source] = episodes to it }
        source = key
        episodes = rows
        posts = cursor
        postMessage = ""
    }
    internal fun restorePosts(key: String): Boolean {
        val (rows, cursor) = pages.remove(key) ?: return false
        selectSource(key, rows, cursor)
        return true
    }
    internal fun summary(): String {
        if (isPrivatePixiv) return "私密收藏"
        if (isPixiv && source.isEmpty()) return "选择列表"
        if (!isPosts) return "${sources.firstOrNull { it.key == source }?.label.orEmpty()} ${episodes.size} 个 · 共 ${sources.size} 个列表"
        val what = when {
            isPixiv -> sources.firstOrNull { it.key == source }?.label ?: "作品"
            isDouyin -> "作品"
            isOpus -> "图文投稿"
            else -> "投稿视频"
        }
        val total = posts?.optInt("total") ?: 0
        return "${what}已读 ${episodes.size}" + (if (total > 0) " / $total" else "") + " 个"
    }
    internal fun stopReading() {
        reader?.cancel()
        reader = null
    }
    internal fun dismiss() {
        stopReading()
        loading = null
        postMessage = ""
        if (isPrivatePixiv) {
            // 先前看过公开列表就回到那里。直接打开的私密链接关掉后不再自动读取私密收藏。
            val previous = pages.keys.lastOrNull()
            if (previous == null || !restorePosts(previous)) selectSource("", emptyList(), null)
        }
    }
}

/** 导入的某个网站的登录信息：ageDays 导入了几天；expires 登录什么时候过期（秒，0 看不出来） */
data class CookieSite(val site: String, val name: String, val count: Int, val ageDays: Int, val expires: Long) {
    val expired get() = expires > 0 && expires * 1000 < System.currentTimeMillis()
}

/** 一个网站的登录还有没有效（问过网站了）。state：ok 有效 / bad 失效 / saved 没法确认 */
data class LoginState(val state: String, val text: String)

data class BiliAccount(val loggedIn: Boolean, val name: String = "", val vipLabel: String = "", val expired: Boolean = false)
