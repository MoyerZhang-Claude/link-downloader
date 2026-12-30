package com.videodl.app

import org.json.JSONObject

internal fun coreInfoOf(o: JSONObject) =
    CoreInfo(o.optString("version"), o.optString("bundled"), o.optString("downloaded"), o.optBoolean("active"),
        o.optString("error"))

internal fun parseCookies(st: JSONObject): List<CookieSite> {
    val arr = st.optJSONArray("sites") ?: return emptyList()
    return List(arr.length()) { i ->
        arr.getJSONObject(i).let {
            CookieSite(it.getString("site"), it.optString("name"), it.optInt("count"), it.optInt("age_days"),
                it.optLong("expires"))
        }
    }
}

internal fun sheetOf(o: JSONObject): EpisodeSheet {
    val src = o.optJSONArray("sources")
    return EpisodeSheet(o.optString("kind", "播放列表"), o.optString("title"), o.optInt("current", -1),
        episodesOf(o.getJSONArray("entries")), o.optString("key"),
        List(src?.length() ?: 0) { i -> src!!.getJSONObject(i).let {
            EpisodeSource(it.optString("key"), it.optString("label"), it.optInt("count"), it.optBoolean("secret"))
        } }, o.optString("source"), o.optInt("episodes")).apply {
            posts = o.optJSONObject("posts")
            o.optJSONObject("pages")?.let { p -> for (k in p.keys()) p.getJSONObject(k).let { pages[k] = episodesOf(it.getJSONArray("entries")) to it.getJSONObject("posts") } }
        }
}

internal fun episodesOf(arr: org.json.JSONArray, offset: Int = 0) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    Episode(i + offset, it.getString("url"), it.optString("title"), it.optDouble("duration", 0.0), it.optBoolean("invalid"),
        it.optString("group"), it.optInt("no"), it.optInt("p"),
        (it.optJSONObject("playlet") ?: it.optJSONObject("numbering"))?.toString().orEmpty(),
        it.optString("thumbnail"), it.optString("date"), it.optBoolean("image"), it.optBoolean("private"), it.optBoolean("paid"))
} }

/** 存起来的样子，和 [episodesOf] 对得上。私密收藏的不会存 */
internal fun entriesJson(rows: List<Episode>) = org.json.JSONArray().apply {
    for (e in rows) put(JSONObject().apply {
        put("url", e.url)
        put("title", e.title)
        if (e.duration > 0) put("duration", e.duration)
        for ((k, v) in listOf("group" to e.group, "thumbnail" to e.thumbnail, "date" to e.date)) if (v.isNotEmpty()) put(k, v)
        for ((k, v) in listOf("no" to e.no, "p" to e.p)) if (v != 0) put(k, v)
        for ((k, v) in listOf("invalid" to e.invalid, "image" to e.image, "paid" to e.paid)) if (v) put(k, true)
        if (e.playlet.isNotEmpty()) put("playlet", JSONObject(e.playlet))
    })
}

/** 解析好的一个视频填进卡片，卡片要用的那一份（[VideoItem.key]）由调用的去留住。存着的读回来也用它，所以这里不提示、不下载。
 *  [removed]：解析期间删掉的下载记录；[exists]：下载好的文件还在不在；[default]：按设置选第几种清晰度 */
internal fun VideoItem.fill(r: JSONObject, removed: Set<Long>, exists: (String) -> Boolean, default: (List<QualityOpt>) -> Int) {
    key = r.getString("key")
    videoKey = r.getString("video_key")
    pageUrl = r.optString("url")
    title = r.getString("title")
    platform = r.optString("platform")
    uploader = r.optString("uploader")
    duration = r.optDouble("duration", 0.0)
    thumbnail = r.optString("thumbnail")
    locked = r.optString("locked")
    notice = r.optString("notice")
    unseen = r.optString("unseen")
    gate = r.optString("gate")
    options = qualityOptions(r)
    danmaku = r.optBoolean("danmaku")
    gallery = r.optString("gallery")
    seriesUrl = r.optString("series_url")
    novel = r.optString("novel")
    images = galleryImages(r)
    pick = null
    commentCount = r.optInt("comment_count")
    subs = subtitleNames(r)
    history = historyHits(r, removed).filter { exists(it.uri) }
    collection = collectionInfo(r)
    cached = r.optDouble("cached", 0.0)
    settle(default(options), keep = true)
}

/** 主页、收藏夹、播放列表：卡片留着当「列表卡片」，点「选择视频」随时再打开选集 */
internal fun VideoItem.fillList(p: JSONObject) {
    sheet = sheetOf(p)
    key = p.optString("key")
    title = p.optString("title").ifEmpty { url }
    platform = p.optString("platform")
    uploader = p.optString("uploader").takeIf { it != title } ?: ""
    listLabel = p.optString("label").ifEmpty { p.optString("kind", "播放列表") }
    listInfo = sheet?.takeIf { it.isPixiv }?.summary() ?: p.optString("summary")
}

/** 片段的清晰度记成「1080P] [片段 1m23s-2m05s」（拼进文件名时两边正好各有一个方括号），显示时换成间隔点 */
internal fun showTag(tag: String) = tag.replace("] [", " · ")

internal fun parseRecords(arr: org.json.JSONArray, uriExists: (String) -> Boolean) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    val uri = it.optString("filepath")
    HistoryRecord(it.getLong("id"), it.optString("title"), it.optString("platform"), showTag(it.optString("quality")),
        uri, it.optLong("size"), it.optDouble("ts"), it.optString("url"), uriExists(uri),
        if (it.isNull("section_id")) -1 else it.optLong("section_id", -1), it.optString("orig_title"))
} }

internal fun parseParses(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    ParseRecord(it.getLong("id"), it.optString("kind"), it.optString("title"), it.optString("orig_title"), it.optString("platform"),
        it.optString("url"), it.optString("info"), it.optDouble("ts"), if (it.isNull("section_id")) -1 else it.optLong("section_id", -1))
} }

internal fun qualityOptions(r: JSONObject): List<QualityOpt> {
    val arr = r.getJSONArray("options")
    return List(arr.length()) {
        val o = arr.getJSONObject(it)
        QualityOpt(o.getString("label"), o.getString("tag"), o.getString("kind"), o.optLong("size"),
            o.optInt("res"), o.optInt("streams", 1), o.optString("save"), o.getString("choice"), o.optBoolean("direct"),
            o.optBoolean("preview"), o.optBoolean("original"), o.optBoolean("premium"), o.optBoolean("convertMp3"),
            o.optBoolean("compressed"))
    }
}

internal fun galleryImages(r: JSONObject): List<GalleryImage> = r.optJSONArray("images")?.let { a ->
    List(a.length()) { a.getJSONArray(it).let { g -> GalleryImage(g.getInt(0), g.getString(1), g.getBoolean(2), g.getString(3)) } }
} ?: emptyList()

internal fun subtitleNames(r: JSONObject): List<String> = r.optJSONArray("subs")?.let { a -> List(a.length()) { a.getString(it) } } ?: emptyList()

internal fun historyHits(r: JSONObject, removed: Set<Long> = emptySet()): List<HistoryHit> = buildList {
    val rows = r.optJSONArray("history") ?: return@buildList
    for (i in 0 until rows.length()) {
        val h = rows.getJSONObject(i)
        val id = h.optLong("id")
        if (id !in removed) add(HistoryHit(showTag(h.getString("quality")), h.getString("uri"), h.getDouble("ts"), id))
    }
}

internal fun collectionInfo(r: JSONObject): CollectionInfo? = r.optJSONObject("collection")?.let {
    CollectionInfo(it.getString("kind"), it.optString("title"), it.optInt("current", -1), it.optInt("count", -1),
        it.optString("pos"))
}

internal fun historySections(a: org.json.JSONArray) = List(a.length()) { i -> a.getJSONObject(i).let {
    Section(it.getLong("id"), it.optString("name"), it.optString("icon"), it.optInt("builtin") == 1, it.optInt("count"),
        it.optString("kind", "video"), it.optInt("hidden") == 1)
} }

internal fun biliAccount(r: JSONObject) = BiliAccount(r.optBoolean("logged_in"), r.optString("name"), r.optString("vip_label"),
    r.optBoolean("expired"))
