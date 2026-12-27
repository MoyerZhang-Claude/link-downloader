package com.videodl.app

import android.app.Application
import android.graphics.BitmapFactory
import android.os.Environment
import android.util.Base64
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateMapOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.snapshots.SnapshotStateList
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** 扫描分类（顺序就是界面里的顺序）；post = 链接指向的那条消息 */
val TG_KINDS = listOf("video", "photo", "gif", "audio", "voice", "round", "file")
val TG_KIND_NAMES = linkedMapOf("post" to "这条消息", "video" to "视频", "photo" to "图片", "gif" to "动图", "audio" to "音频", "voice" to "语音",
    "round" to "视频消息", "file" to "文件")
const val TG_PROVIDER = "telegram"
const val TG_BATCH = 100

fun dataUriBitmap(uri: String): ImageBitmap? = if (uri.isEmpty()) null else runCatching {
    val bytes = Base64.decode(uri.substringAfter(","), Base64.DEFAULT)
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.asImageBitmap()
}.getOrNull()

internal fun telegramFileMatches(folder: String, name: String, paths: Set<String>): Boolean =
    folder.isNotEmpty() && File(folder, name).path in paths

/** 频道里的一个文件（扫描结果的一行）。 */
class TgItem(o: JSONObject) {
    val id: String = o.optString("id")
    val msgId = o.optInt("msgId")
    val kind: String = o.optString("kind")
    val isProtected = o.optBoolean("protected")
    val name: String = if (isProtected) "" else o.optString("name")
    val title: String = o.optString("title").ifEmpty { name }
    val caption: String = o.optString("caption")
    val size = o.optLong("size", -1)
    val duration = o.optInt("duration")
    val width = o.optInt("width")
    val height = o.optInt("height")
    val mime: String = o.optString("mime")
    val date = o.optLong("date")
    private val thumbUri: String = if (isProtected) "" else o.optString("thumb")
    val thumb: ImageBitmap? by lazy { dataUriBitmap(thumbUri) }
    var checked by mutableStateOf(false)
    /** "" / queued 已加入下载 / done 已下载（保存位置里已经有这个文件） */
    var state by mutableStateOf("")
    var open by mutableStateOf(false)
}

class TgScan {
    var loaded by mutableIntStateOf(0)
    var total by mutableIntStateOf(0)
    var done by mutableStateOf(false)
}

/** 首页里的一个 Telegram 频道（或其中的一条消息）。state：opening / login 要先登录 / error / list */
class TgShare(val seq: Long, val link: JSONObject, override val batch: Int) : ResultCard {
    override val cardKey get() = "t$seq"
    val token: String = link.optString("token")
    val isDirect get() = token.isNotEmpty()
    val url: String = if (isDirect) "" else link.optString("url")
    var state by mutableStateOf("opening")
    var error by mutableStateOf("")
    var res by mutableStateOf<JSONObject?>(null)
    var session = ""
    var title by mutableStateOf(if (isDirect) "私聊" else url)
    var avatar by mutableStateOf<ImageBitmap?>(null)
    val counts = mutableStateMapOf<String, Int>()
    val items = mutableStateMapOf<String, SnapshotStateList<TgItem>>()
    val byId = HashMap<String, TgItem>()
    val scans = mutableStateMapOf<String, TgScan>()
    var kind by mutableStateOf("")
    var scanning by mutableStateOf("")
    var scanNote by mutableStateOf("")
    var scanReq = 0L
    var req = 0L
    var filter by mutableStateOf("")
    var adding by mutableStateOf(false)
    private var reopenAfterAdd = false
    var repeatBatch by mutableStateOf("")
    val batchIds = mutableStateListOf<Long>()
    var saveDir = ""
    val key get() = TgModel.linkKey(link)

    fun list(kind: String = this.kind): List<TgItem> = items[kind] ?: emptyList()

    fun selectKind(next: String) {
        // 少于 31 项的分类不显示筛选框，不能继续套用上一分类的筛选词。
        if (kind != next) filter = ""
        kind = next
    }

    /** 现在列出来的行（按筛选文字过滤） */
    fun visible(): List<TgItem> {
        val f = filter.trim().lowercase()
        val l = list()
        return if (f.isEmpty()) l else l.filter { f in (it.title + " " + it.caption + " " + it.name).lowercase() }
    }

    /** 多个分类可能返回同一条消息。若新结果已受保护，移除所有分类里的旧预览和勾选。 */
    fun mergeItem(o: JSONObject): TgItem {
        val previous = byId[o.optString("id")]
        if (previous != null && (previous.isProtected || !o.optBoolean("protected"))) return previous
        val item = TgItem(o)
        if (previous != null) {
            previous.checked = false
            items.values.forEach { row ->
                val at = row.indexOf(previous)
                if (at >= 0) row[at] = item
            }
        }
        byId[item.id] = item
        return item
    }

    fun setAll(on: Boolean) = visible().forEach {
        if (!on || it.state != TaskStatus.DONE) it.checked = on && !it.isProtected
    }

    fun only(item: TgItem) {
        if (item.isProtected || byId[item.id] !== item) return
        byId.values.forEach { it.checked = it === item }
    }

    fun picked(): List<TgItem> {
        val out = LinkedHashMap<String, TgItem>()
        for (k in listOf("post") + TG_KINDS) list(k).forEach { if (!it.isProtected && it.checked) out.putIfAbsent(it.id, it) }
        return out.values.toList()
    }

    val readyForBatch get() = state == "list" && batchIds.isEmpty() && !adding &&
        items.values.any { rows -> rows.any { !it.isProtected && it.checked } }

    /** 别的分类扫描到同一条消息已不可见，撤下所有旧行及其预览和勾选。 */
    internal fun removeItems(ids: Set<String>, fallback: String) {
        if (ids.isEmpty()) return
        ids.forEach { byId.remove(it)?.checked = false }
        items.values.forEach { rows -> rows.removeAll { it.id in ids } }
        if (kind == "post" && list("post").isEmpty()) selectKind(fallback)
    }

    /** 提交期间的手动刷新和会话过期合并一次，等回执到达再关闭原会话。 */
    internal fun deferOpen(): Boolean {
        if (!adding) return false
        reopenAfterAdd = true
        return true
    }

    internal fun finishAdding(batchId: Long?, picked: List<TgItem>): Boolean {
        adding = false
        if (batchId != null) {
            if (batchId !in batchIds) batchIds.add(batchId)
            picked.forEach {
                if (byId[it.id] === it) {
                    it.checked = false
                    // 批次事件可能先于回执到达，不能把已下载的文件改回排队中。
                    if (it.state != TaskStatus.DONE) it.state = TaskStatus.QUEUED
                }
            }
        }
        return reopenAfterAdd.also { reopenAfterAdd = false }
    }

    /** 收藏夹没有链接（res 还没拿到时按链接本身判断） */
    val isSaved get() = url == TgModel.SAVED_URL

    val folder get() = if (isDirect) "私聊" else TgModel.safeDirName(title)

    /** 私聊只在本机保存，不把对话名、消息正文或临时标识写进历史或发给云盘。 */
    fun downloadTitle(picked: List<TgItem>): String = when {
        isDirect -> if (picked.size == 1) picked[0].name else "Telegram 私聊 · ${picked.size} 个文件"
        picked.size == 1 -> picked[0].title
        else -> "$title · ${picked.size} 个文件"
    }

    /** 私聊、收藏夹里的消息没有链接。 */
    fun messageUrl(it: TgItem): String {
        val r = res ?: return ""
        if (isDirect || r.optString("kind") in TgModel.PRIVATE_KINDS) return ""
        val user = r.optString("username")
        return if (user.isNotEmpty()) "https://t.me/$user/${it.msgId}" else "https://t.me/c/${r.optLong("peerId")}/${it.msgId}"
    }
}

/** 登录窗口的状态。mode：phone 手机号 / qr 扫码 / api 填 API 凭据 */
class TgLogin(mode: String) {
    var mode by mutableStateOf(mode)
    var stage by mutableStateOf("")          // qr / code / password / done / error
    var qr by mutableStateOf<ImageBitmap?>(null)
    var qrPng: ByteArray? = null
    var qrSeq = -1
    var expiresIn by mutableIntStateOf(0)
    var codeVia by mutableStateOf("")
    var codeLen by mutableIntStateOf(0)
    var nextVia by mutableStateOf("")
    var hint by mutableStateOf("")
    var status by mutableStateOf("")
    var error by mutableStateOf(false)
    var busy by mutableStateOf(false)
}

/** 「我的 Telegram 对话」窗口 */
class TgPicker(val direct: Boolean = false) {
    var request = 0L
    var dialogs by mutableStateOf<List<JSONObject>?>(null)
    var error by mutableStateOf("")
    var search by mutableStateOf("")
    val checked = mutableStateListOf<String>()

    fun value(d: JSONObject): String = d.optString(if (direct) "token" else "url")

    fun load(rows: JSONArray) {
        dialogs = List(rows.length()) { rows.getJSONObject(it) }
            .filter { (it.optString("kind") == "private") == direct && value(it).isNotBlank() }
            .distinctBy { value(it) }
    }

    fun selected(): List<JSONObject> {
        val allowed = dialogs.orEmpty().map { value(it) }.toSet()
        return checked.distinct().filter { it in allowed }.map { u ->
            if (direct) return@map JSONObject().put("token", u)
            val o = JSONObject().put("url", u)
            Regex("https://t\\.me/c/(\\d+)").find(u)?.let { o.put("channel", it.groupValues[1].toLong()) }
                ?: Regex("https://t\\.me/([A-Za-z0-9_]+)").find(u)?.let { o.put("username", it.groupValues[1]) }
            o
        }
    }
}

/**
 * Telegram 频道 / 群组 / 机器人 / 收藏夹：解析（打开、分类扫描）、登录、下载。和网盘共用后台引擎（PanEngine，Telegram 部分见
 * pan/internal/provider/telegram）；每点一次「下载」是一批任务，和网盘的批次放在一起（PanModel.batches）。
 * 文件存到「下载/链接解析下载器/Telegram/频道名」。
 */
class TgModel(private val vm: MainViewModel, private val app: Application) {
    val shares = mutableStateListOf<TgShare>()
    var status by mutableStateOf(JSONObject())
        private set
    var login by mutableStateOf<TgLogin?>(null)
    var picker by mutableStateOf<TgPicker?>(null)
    private var afterLogin: (() -> Unit)? = null
    private var seq = 1L

    companion object {
        private const val HOST = "(?:https?://)?(?:www\\.)?(?:t|telegram)\\.(?:me|dog)/"
        private val TG_HOST = Regex("^$HOST", RegexOption.IGNORE_CASE)
        private val TG_POST = Regex("[?&]post=(\\d+)(?:&|$)")
        private const val RESERVED = "addstickers|addemoji|addtheme|addlist|share|proxy|socks|login|iv|setlanguage|bg|" +
            "confirmphone|invoice|m|boost|giftcode|contact|nft|auth|web|k|a|z|dl|apps|blog|faq|privacy|tos|api|addstickerset|stickers|emoji"
        private val TG_URL = Regex("^$HOST(?!(?:$RESERVED)(?:[/?#]|$))[A-Za-z0-9_+]", RegexOption.IGNORE_CASE)
        /** 收藏夹（本软件自己定的写法，Telegram 没有收藏夹的链接） */
        const val SAVED_URL = "tg://saved"
        /** 私聊、自己的收藏夹里的消息没有链接。 */
        val PRIVATE_KINDS = setOf("bot", "saved", "private")
        private val TG_TEXT = Regex("$HOST[A-Za-z0-9_+]|tg://(?:resolve|privatepost|join)\\?|$SAVED_URL\\b", RegexOption.IGNORE_CASE)

        fun isTgUrl(url: String) = url.trim().let { it == SAVED_URL || TG_URL.containsMatchIn(it) }
        fun hasTgLink(text: String) = TG_TEXT.containsMatchIn(text)

        fun linkKey(l: JSONObject): String {
            l.optString("token").takeIf { it.isNotEmpty() }?.let { return "private:$it" }
            val base = when {
                l.optBoolean("saved") || l.optString("url") == SAVED_URL -> "saved"
                l.optString("username").isNotEmpty() -> "u:" + l.optString("username").lowercase()
                l.optLong("channel") != 0L -> "c:" + l.optLong("channel")
                l.optString("invite").isNotEmpty() -> "i:" + l.optString("invite")
                else -> return pendingKey(l.optString("url"))
            }
            return "$base/${l.optInt("post")}"
        }

        // 引擎启动前只有原网址。按引擎的频道、邀请和消息号分卡，重贴时能找到已有卡片。
        private fun pendingKey(url: String): String {
            val raw = url.trim()
            val fallback = "url:$raw"
            if (!TG_URL.containsMatchIn(raw)) return fallback
            val path = raw.substringBefore('#').substringBefore('?').replaceFirst(TG_HOST, "")
            val parts = path.split('/').filter { it.isNotEmpty() }.toMutableList()
            if (parts.size > 1 && parts.first().equals("s", true)) parts.removeAt(0)
            val first = parts.firstOrNull() ?: return fallback
            if (first.startsWith('+')) return "i:${first.trimStart('+')}/0"
            if (first.equals("joinchat", true)) return parts.getOrNull(1)?.let { "i:$it/0" } ?: fallback
            val privateChannel = first.equals("c", true)
            val base = if (privateChannel) {
                val channel = parts.getOrNull(1)?.toLongOrNull()?.takeIf { it > 0 } ?: return fallback
                "c:$channel"
            } else "u:${first.lowercase()}"
            // 话题链接可能有两段数字，最后一个才是消息号。
            val post = parts.drop(if (privateChannel) 2 else 1).asReversed().firstNotNullOfOrNull {
                it.toIntOrNull()?.takeIf { n -> n > 0 }
            } ?: if (privateChannel) 0 else TG_POST.find(raw.substringBefore('#'))?.groupValues?.get(1)?.toIntOrNull() ?: 0
            return "$base/$post"
        }

        fun safeDirName(name: String): String {
            val s = name.replace(Regex("[\\\\/:*?\"<>|\\u0000-\\u001f]+"), " ").replace(Regex("\\s+"), " ")
                .trim().trimEnd('.', ' ').take(60).trimEnd('.', ' ')
            return s.ifEmpty { "Telegram 频道" }
        }

        fun fmtCount(n: Int): String = if (n >= 10000) {
            "%.1f".format(n / 10000.0).trimEnd('0').trimEnd('.') + " 万"
        } else "$n"
    }

    fun onReady() {
        clearPrivate()
        refreshStatus()
    }

    fun refreshStatus(then: ((JSONObject) -> Unit)? = null) {
        PanEngine.call("tgStatus") { r, _ ->
            (r as? JSONObject)?.let {
                if (!it.optBoolean("loggedIn") ||
                    status.optJSONObject("user")?.optLong("id") != it.optJSONObject("user")?.optLong("id")) {
                    clearPrivate()
                }
                status = it
            }
            then?.invoke(status)
        }
    }

    val loggedIn get() = status.optBoolean("loggedIn")

    // ---------------------------------------------------------------- 首页：频道卡片
    /** 识别文字里的 Telegram 链接（在后台线程调用） */
    fun detect(text: String): List<JSONObject> {
        if (!PanEngine.alive || !hasTgLink(text)) return emptyList()
        val (r, e) = PanEngine.callBlocking("tgDetect", JSONObject().put("text", text))
        val arr = r as? JSONArray
        if (e.isNotEmpty() || arr == null) return emptyList()
        return List(arr.length()) { arr.getJSONObject(it) }
    }

    /** 引擎还没启动好、识别不了时：直接用链接本身（打开时引擎会再解析一遍） */
    fun fallbackLinks(urls: List<String>): List<JSONObject> =
        if (PanEngine.alive) emptyList() else urls.filter { isTgUrl(it) }.map { JSONObject().put("url", it) }

    /** 返回开始打开的个数（上次没打开的又粘贴一次：再打开一次） */
    fun addLinks(links: List<JSONObject>, batch: Int): Int {
        var n = 0
        var again = 0
        for (link in links) {
            val old = shares.firstOrNull { it.key == linkKey(link) }
            if (old != null) {
                if (old.state == "error" || old.state == "login") { open(old); again++ }
                continue
            }
            val s = TgShare(seq++, link, batch)
            shares.add(n, s)
            open(s)
            n++
        }
        return n + again
    }

    fun open(s: TgShare) {
        if (s !in shares || s.deferOpen()) return
        s.repeatBatch = ""
        s.filter = ""
        PanEngine.retryIfNeeded()
        close(s)
        s.state = "opening"
        s.error = ""
        s.items.clear(); s.byId.clear(); s.scans.clear(); s.counts.clear()
        s.req = PanEngine.call("tgOpen", JSONObject().put("url", s.url).put("token", s.token)) { r, e ->
            s.req = 0
            if (s !in shares) {
                (r as? JSONObject)?.optString("sessionId")?.takeIf { it.isNotEmpty() }?.let {
                    PanEngine.call("tgClose", JSONObject().put("sessionId", it))
                }
                return@call
            }
            val res = r as? JSONObject
            if (e.isNotEmpty() || res == null) {
                val needLogin = e.login
                if (privateExpired(s, e)) return@call
                s.state = if (needLogin) "login" else "error"
                s.error = e.message.ifEmpty { "打开失败" }
                return@call
            }
            s.res = res
            s.session = res.optString("sessionId")
            s.title = res.optString("title").ifEmpty { if (s.isDirect) "私聊" else s.url }
            s.avatar = dataUriBitmap(res.optString("avatar"))
            s.saveDir = File(root(), s.folder).path
            res.optJSONObject("counts")?.let { c -> c.keys().forEach { k -> s.counts[k] = c.optInt(k) } }
            val post = res.remove("postItems") as? JSONArray
            if (post != null && post.length() > 0) {
                val l = mutableStateListOf<TgItem>()
                for (i in 0 until post.length()) TgItem(post.getJSONObject(i)).let {
                    s.byId[it.id] = it
                    l.add(it)
                }
                s.items["post"] = l
                s.scans["post"] = TgScan().also { it.loaded = l.size; it.total = l.size; it.done = true }
                markFiles(s, l)
                l.forEach { if (!it.isProtected && it.state != TaskStatus.DONE) it.checked = true }
                s.selectKind("post")
            } else {
                s.selectKind(TG_KINDS.firstOrNull { (s.counts[it] ?: 0) > 0 } ?: "video")
            }
            s.state = "list"
            recordParse(s)
            if (s.kind != "post" && (s.counts[s.kind] ?: 0) > 0) scan(s, s.kind, TG_BATCH)
        }
    }

    private fun root() = File(Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
        "${Storage.FOLDER}/Telegram")

    /** 打开成功：记一条解析记录（历史记录页 + 网盘分区里的 Telegram，以后点一下就能重新打开） */
    private fun recordParse(s: TgShare) {
        if (s.isDirect) return
        val res = s.res ?: return
        val info = TG_KINDS.filter { (s.counts[it] ?: 0) > 0 }.joinToString(" · ") { "${TG_KIND_NAMES[it]} ${s.counts[it]}" }
        val post = s.link.optInt("post")
        val pkey = "tg:${res.optLong("peerId")}" + if (post > 0) "/$post" else ""
        val url = if (post > 0) s.url else res.optString("url").ifEmpty { s.url }
        vm.viewModelScope.launch(Dispatchers.IO) {
            runCatching { PyBridge.parseAdd("pan", pkey, s.title, "Telegram", "", url, info, s.counts.values.sum(), 0) }
            vm.afterParseRecorded()
        }
    }

    private fun close(s: TgShare) {
        if (s.req != 0L) PanEngine.cancel(s.req)
        if (s.scanReq != 0L) PanEngine.cancel(s.scanReq)
        s.req = 0
        s.scanReq = 0
        s.scanning = ""
        if (s.session.isNotEmpty()) PanEngine.call("tgClose", JSONObject().put("sessionId", s.session))
        s.session = ""
    }

    fun remove(s: TgShare) {
        close(s)
        shares.remove(s)
    }

    fun clear() = shares.toList().forEach { remove(it) }

    private fun clearPrivate() {
        dismissPicker()
        shares.filter { it.isDirect }.forEach { remove(it) }
    }

    fun onAuthLost() {
        clearPrivate()
        status = JSONObject(status.toString()).put("loggedIn", false).apply { remove("user") }
    }

    private fun privateExpired(s: TgShare, e: EngineError): Boolean {
        if (e.login) onAuthLost()
        if (!s.isDirect || (!e.login && !e.expired)) return false
        if (e.expired) {
            remove(s)
            vm.toast("请在「私聊」里重新选择这个对话")
        } else {
            vm.toast("请重新登录后在「私聊」里选择对话")
        }
        return true
    }

    // ---- 扫描
    fun scan(s: TgShare, kind: String, limit: Int) {
        if (s.scanReq != 0L || s.session.isEmpty() || kind == "post") return
        s.scanning = kind
        s.scanNote = ""
        s.scanReq = PanEngine.call("tgScan", JSONObject().put("sessionId", s.session).put("kind", kind)
            .put("limit", maxOf(0, limit))) { r, e ->
            s.scanReq = 0
            s.scanning = ""
            s.scanNote = ""
            if (s !in shares) return@call
            if (e.isNotEmpty()) {
                if (privateExpired(s, e)) return@call
                if (e.expired) { vm.toast("打开太久了，已重新打开"); open(s) }
                else if (!e.cancelled) vm.toast("扫描失败：$e")
                return@call
            }
            val res = r as? JSONObject ?: return@call
            val arr = res.optJSONArray("items") ?: JSONArray()
            val removed = res.optJSONArray("removed")?.let { ids ->
                List(ids.length()) { ids.getString(it) }.toHashSet()
            }.orEmpty()
            s.removeItems(removed, kind)
            val list = s.items.getOrPut(kind) { mutableStateListOf() }
            val have = list.map { it.id }.toHashSet()
            val added = ArrayList<TgItem>()
            for (i in 0 until arr.length()) {
                val row = arr.getJSONObject(i)
                if (row.optString("id") in removed) continue
                val it = s.mergeItem(row)
                if (have.add(it.id)) added.add(it)
            }
            markFiles(s, added)
            list.addAll(added)
            s.scans.getOrPut(kind) { TgScan() }.apply {
                loaded = res.optInt("scanned", res.optInt("loaded"))
                total = res.optInt("total")
                done = res.optBoolean("done")
            }
            // 在上一类请求完成前切了标签，继续加载最后选中的分类。
            if (s.kind != kind && s.kind !in s.scans) scan(s, s.kind, TG_BATCH)
        }
    }

    fun stopScan(s: TgShare) {
        if (s.scanReq != 0L) {
            PanEngine.interrupt(s.scanReq)          // 已经扫到的还会返回
            s.scanNote = "正在停止…"
        }
    }

    fun onScanProgress(p: JSONObject) {
        val s = shares.firstOrNull { it.session.isNotEmpty() && it.session == p.optString("sessionId") } ?: return
        if (p.optString("kind") != s.scanning) return
        val n = p.optInt("loaded")
        val total = p.optInt("total")
        s.scanNote = if (total > 0) "正在扫描 $n / $total" else "正在扫描 $n"
    }

    fun switchKind(s: TgShare, kind: String) {
        if (kind == s.kind) return
        s.selectKind(kind)
        if (kind != "post" && kind !in s.scans && s.scanReq == 0L) scan(s, kind, TG_BATCH)
    }

    /** 保存位置里已经有的文件标成「已下载」 */
    private fun markFiles(s: TgShare, list: List<TgItem>) {
        if (s.saveDir.isEmpty() || list.all { it.isProtected }) return
        val dir = File(s.saveDir)
        val names = runCatching { dir.list()?.toHashSet() }.getOrNull() ?: return
        list.forEach { if (!it.isProtected && it.name in names && it.state != TaskStatus.QUEUED) it.state = TaskStatus.DONE }
    }

    // ---- 下载
    fun download(s: TgShare, repeat: String = "") {
        if (s.adding || s.state != "list") return
        s.repeatBatch = ""
        val picked = s.picked()
        if (picked.isEmpty()) { vm.toast("还没有勾选要下载的文件"); return }
        val dir = File(s.saveDir.ifEmpty { File(root(), s.folder).path })
        if (!dir.isDirectory && !dir.mkdirs()) {
            vm.toast("没法写入「下载/${Storage.FOLDER}/Telegram」：请在系统设置里允许本应用使用存储空间")
            return
        }
        s.adding = true
        val title = s.downloadTitle(picked)
        val owner = if (s.isDirect) "" else vm.cloud.wantedAccount
        val ids = picked.map { it.id }
        val addedBatch = (app as LinkApplication).transfers.Addition(TG_PROVIDER, title, s.url, dir.path, owner)
        // 卡片移除时只关闭列表和扫描，不要丢掉进程负责登记的下载回执。
        PanEngine.call("tgDownload", JSONObject().put("sessionId", s.session).put("ids", JSONArray(ids))
            .put("saveDir", dir.path).put("repeatBatch", repeat), save = addedBatch::save) { r, e ->
            if (s !in shares) return@call
            val refresh = s.finishAdding(addedBatch.batch?.id, picked)
            if (e.isNotEmpty()) {
                if (privateExpired(s, e)) return@call
                if (e.expired) { vm.toast("打开太久了，已重新打开，请重新勾选后再点下载"); open(s) }
                else {
                    vm.toast("未能确认添加：$e")
                    if (refresh) open(s)
                }
                return@call
            }
            if (refresh) open(s)
            val res = r as? JSONObject ?: return@call
            if (refresh && res.optString("duplicate").isNotEmpty()) return@call
            s.repeatBatch = res.optString("duplicate")
            if (s.repeatBatch.isNotEmpty()) return@call
            val added = res.optJSONArray("added") ?: JSONArray()
            val errors = res.optJSONArray("errors")?.length() ?: 0
            if (added.length() == 0) {
                vm.toast("没有加入任何文件" + if (errors > 0) "：${res.getJSONArray("errors").getString(0)}" else "")
                return@call
            }
            val b = addedBatch.batch ?: return@call
            vm.toast("✓ 已开始下载 ${b.taskIds.size} 个文件，进度在通知栏" + if (errors > 0) "（$errors 个没加进去）" else "")
            vm.maybeAskBattery()
        }
    }

    /** 系统相册的扫描归进程，这里只更新还开着的卡片。 */
    fun onTasks(fresh: List<String>) {
        val completed = fresh.toHashSet()
        shares.forEach { s -> s.byId.values.forEach {
            if (telegramFileMatches(s.saveDir, it.name, completed)) it.state = TaskStatus.DONE
        } }
    }

    /** 下载页里连同文件删掉了：卡片里不再标「已下载」 */
    fun onFilesDeleted(paths: List<String>) {
        val deleted = paths.filterNot { File(it).exists() }.toSet()
        shares.forEach { s -> s.byId.values.forEach {
            if (telegramFileMatches(s.saveDir, it.name, deleted) && it.state == TaskStatus.DONE) it.state = ""
        } }
    }

    // ---------------------------------------------------------------- 登录
    fun startLogin(after: (() -> Unit)? = null) {
        if (!PanEngine.alive) { vm.toast(PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" }); return }
        afterLogin = after
        refreshStatus { st ->
            val l = TgLogin(if (st.optBoolean("hasApi")) "phone" else "api")
            login = l
        }
    }

    fun setMode(l: TgLogin, mode: String) {
        if (l.busy) return
        PanEngine.call("tgCancelLogin")
        l.mode = mode
        l.stage = ""
        l.status = ""
        l.error = false
        if (mode == "qr") requestQr(l)
    }

    fun requestQr(l: TgLogin) {
        l.stage = ""
        l.qr = null
        l.qrSeq = -1
        l.status = "正在连接 Telegram…"
        l.error = false
        PanEngine.call("tgLoginQR") { r, e ->
            if (login !== l || l.mode != "qr") return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = "获取二维码失败：$e"; l.error = true; return@call }
            apply(l, r)
        }
    }

    /** 查一次登录状态（登录窗口每秒调一次） */
    fun poll(l: TgLogin) {
        if (login !== l || l.stage !in setOf("qr", "code", "password")) return
        PanEngine.call("tgLoginState") { r, _ -> if (login === l && r is JSONObject) apply(l, r) }
    }

    fun sendCode(l: TgLogin, phone: String) {
        if (phone.isBlank() || l.busy) return
        l.busy = true
        l.status = "正在发送验证码…"
        l.error = false
        PanEngine.call("tgSendCode", JSONObject().put("phone", phone)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun resendCode(l: TgLogin) {
        PanEngine.call("tgResendCode") { r, e ->
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun signIn(l: TgLogin, code: String) {
        if (code.isBlank() || l.busy) return
        l.busy = true
        l.status = "正在登录…"
        l.error = false
        PanEngine.call("tgSignIn", JSONObject().put("code", code)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun password(l: TgLogin, pw: String) {
        if (pw.isEmpty() || l.busy) return
        l.busy = true
        l.status = "正在验证密码…"
        l.error = false
        PanEngine.call("tgPassword", JSONObject().put("password", pw)) { r, e ->
            l.busy = false
            if (login !== l) return@call
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            apply(l, r)
        }
    }

    fun setApi(l: TgLogin, id: String, hash: String, reset: Boolean = false) {
        val p = if (reset) JSONObject().put("apiId", 0).put("apiHash", "")
        else {
            val n = id.trim().toIntOrNull()
            if (n == null) { l.status = "api_id 应该是一串数字"; l.error = true; return }
            JSONObject().put("apiId", n).put("apiHash", hash.trim())
        }
        PanEngine.call("tgSetApi", p) { r, e ->
            if (e.isNotEmpty() || r !is JSONObject) { l.status = e.message; l.error = true; return@call }
            status = r
            if (r.optBoolean("hasApi")) setMode(l, "phone") else { l.status = "还没有可用的 API 凭据"; l.error = true }
        }
    }

    private fun apply(l: TgLogin, st: JSONObject) {
        val stage = st.optString("stage")
        when (stage) {
            "qr" -> {
                if (st.optInt("qrSeq") != l.qrSeq) {
                    l.qrSeq = st.optInt("qrSeq")
                    val bytes = runCatching { Base64.decode(st.optString("qrImage").substringAfter(","), Base64.DEFAULT) }.getOrNull()
                    l.qrPng = bytes
                    l.qr = bytes?.let { BitmapFactory.decodeByteArray(it, 0, it.size)?.asImageBitmap() }
                }
                l.expiresIn = st.optInt("expiresIn")
                l.status = "等待扫码…"
                l.error = false
            }
            "code" -> {
                l.codeVia = st.optString("codeVia")
                l.codeLen = st.optInt("codeLen")
                l.nextVia = st.optString("nextVia")
                if (!l.error) l.status = ""
            }
            "password" -> {
                l.hint = st.optString("hint")
                if (l.stage != "password") { l.status = ""; l.error = false }
            }
            TaskStatus.DONE -> {
                login = null
                val who = st.optJSONObject("user")?.optString("name").orEmpty()
                vm.toast("✓ 已登录 Telegram" + if (who.isNotEmpty()) "：$who" else "")
                clearPrivate()
                refreshStatus()
                shares.filter { it.state == "login" && !it.isDirect }.forEach { open(it) }
                afterLogin?.invoke()
                afterLogin = null
                return
            }
            "error" -> { l.status = st.optString("error").ifEmpty { "登录失败" }; l.error = true }
        }
        l.stage = stage
    }

    fun cancelLogin() {
        login = null
        afterLogin = null
        PanEngine.call("tgCancelLogin")
    }

    fun logout() {
        clearPrivate()
        PanEngine.call("tgLogout") { _, e ->
            vm.toast(if (e.isNotEmpty()) "退出登录出错：$e" else "已退出 Telegram 登录")
            refreshStatus()
        }
    }

    // ---------------------------------------------------------------- 我的 Telegram 对话
    fun openPicker() {
        if (!PanEngine.alive) { vm.toast(PanEngine.error.ifEmpty { "解析组件还没启动好，请稍后再试" }); return }
        refreshStatus { st ->
            if (!st.optBoolean("loggedIn")) { startLogin { openPicker() }; return@refreshStatus }
            showPicker(false)
        }
    }

    fun dismissPicker() {
        val old = picker ?: return
        picker = null
        if (old.request != 0L) PanEngine.cancel(old.request)
        old.dialogs = null
        old.checked.clear()
        old.search = ""
    }

    fun showPicker(direct: Boolean) {
        if (picker?.direct == direct) return
        dismissPicker()
        val p = TgPicker(direct)
        picker = p
        p.request = PanEngine.call("tgDialogs", JSONObject().put("kind", if (direct) "private" else "")) { r, e ->
            if (picker !== p) return@call
            p.request = 0
            val arr = r as? JSONArray
            if (e.isNotEmpty() || arr == null) {
                if (e.login) {
                    onAuthLost()
                    vm.toast("Telegram 登录已失效，请重新登录")
                    return@call
                }
                p.error = "读取失败：$e"
                return@call
            }
            p.load(arr)
        }
    }

    fun openPicked(p: TgPicker) {
        if (picker !== p) return
        val links = p.selected()
        dismissPicker()
        if (links.isNotEmpty()) vm.openTelegramLinks(links)
    }
}
