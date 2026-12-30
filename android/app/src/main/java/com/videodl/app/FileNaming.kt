package com.videodl.app

import org.json.JSONObject
import java.time.LocalDate
import java.time.format.DateTimeFormatter

internal val FILE_FIELDS = linkedMapOf(
    "title" to "标题", "author" to "作者", "id" to "作品 ID", "episode" to "集数",
    "saved" to "保存日期", "published" to "发布日期", "quality" to "清晰度",
)
internal val FILE_GROUPS = linkedMapOf(0 to "不分文件夹", 1 to "按平台", 2 to "按平台 + 作者")

/** 入队时固定规则，保存时再取当天日期、实际清晰度和这次作品的信息。 */
internal data class FileNaming(val order: List<String> = listOf("title"), val group: Int = 0,
                               val legacy: Boolean = false) {
    init {
        require(group in FILE_GROUPS && order.isNotEmpty() && order.all { it in FILE_FIELDS })
        require(order.distinct() == order && (!legacy || order == listOf("title", "quality")))
    }

    val encoded get() = (if (legacy) "legacy" else order.joinToString(",")) + ":$group"

    fun toggle(key: String): FileNaming = when {
        key !in FILE_FIELDS || order == listOf(key) -> this
        key in order -> FileNaming(order - key, group)
        else -> FileNaming(order + key, group)
    }

    fun move(from: Int, to: Int): FileNaming {
        if (from == to || from !in order.indices || to !in order.indices) return this
        return FileNaming(order.toMutableList().apply { add(to, removeAt(from)) }, group)
    }

    fun folders(platform: String, author: String): String {
        if (group == 0) return ""
        val site = Storage.safeName(platform, 40, 96, "其它")
        return if (group == 1) site else "$site/" + Storage.safeName(author, 40, 96, "未知作者")
    }

    fun sample(): String {
        val data = JSONObject().put("title", "今天过得好舒服").put("author", "小夏").put("workId", "12345")
            .put("episode", "第03集").put("published", "20260520").put("tag", "1080P")
        return base(data, "video") + ".mp4"
    }

    fun base(result: JSONObject, kind: String, section: Pair<Double, Double>? = null,
             burn: Boolean = false, today: String = LocalDate.now().format(DateTimeFormatter.BASIC_ISO_DATE)): String {
        // 片段的 tag 供历史记录和卡片显示，文件名从起止时间单独拼，以免关闭清晰度后漏掉。
        val tag = result.optString("tag").substringBefore("] [片段 ")
        val suffix = (section?.let { (a, b) -> " [片段 ${Clip.label(a)}-${Clip.label(b)}]" }.orEmpty()) +
            if (burn) " [弹幕版]" else ""
        val title = Storage.safeName(if (result.isNull("title")) "" else result.optString("title"),
            if (legacy && kind == "gallery") 40 else 80)
        val parts = order.mapNotNull { key ->
            val raw = when (key) {
                "title" -> title
                "author" -> result.optString("author")
                "id" -> result.optString("workId")
                "episode" -> result.optString("episode").takeUnless {
                    "title" in order && (title == it || title.startsWith("$it "))
                }.orEmpty()
                "saved" -> today
                "published" -> result.optString("published")
                "quality" -> when {
                    legacy && kind !in listOf("gallery", "cover") -> tag
                    kind == "video" && tag != "默认" && tag != "动图" -> tag
                    else -> ""
                }
                else -> ""
            }
            Storage.safeName(raw, fallback = "").ifBlank { null }
        }.ifEmpty { listOf(title) }

        // 给系统的 .pending- 前缀、两次重名编号、字幕语言和封面后缀预留 69 字节。
        // 优先缩短最长的段，后面的日期、集号和清晰度也要保住。
        val bracket = legacy && parts.size == 2
        val room = 186 - suffix.toByteArray().size - (if (bracket) 3 else parts.size - 1)
        val sizes = parts.map { it.toByteArray().size }
        val cap = if (sizes.sum() <= room) 150 else (150 downTo 1).first { n -> sizes.sumOf { minOf(it, n) } <= room }
        val fit = parts.map { Storage.safeName(it, bytes = cap) }
        return (if (bracket) "${fit.first()} [${fit.last()}]" else fit.joinToString("_")) + suffix
    }

    companion object {
        val OLD = FileNaming(listOf("title", "quality"), legacy = true)

        /** 没保存过规则的旧安装和队列保持原有方括号，编辑命名项后才切换到下划线。 */
        fun read(raw: String?, fresh: Boolean = false): FileNaming {
            if (raw.isNullOrEmpty()) return if (fresh) FileNaming() else OLD
            val mode = raw.substringAfterLast(':', "").toIntOrNull()?.takeIf { it in FILE_GROUPS } ?: 0
            val fields = raw.substringBefore(':')
            if (fields == "legacy") return OLD.copy(group = mode)
            val names = fields.split(',').filter { it in FILE_FIELDS }.distinct()
            return FileNaming(names.ifEmpty { listOf("title") }, mode)
        }
    }
}
