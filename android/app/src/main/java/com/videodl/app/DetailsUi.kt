package com.videodl.app

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.graphics.BitmapFactory
import android.media.MediaExtractor
import android.media.MediaFormat
import android.net.Uri
import android.provider.DocumentsContract
import android.provider.MediaStore
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject

/** 视频的「详细信息」（app/details.py）：下载好的是下载时记下来的 + 从文件里读出来的，还没下载的是这次解析到的 */
object VideoDetails {
    class Line(val name: String, val value: String, val kind: String)

    /** [texts]：能单独复制的几段（叫什么, 内容）：标题、简介，或者抖音那样只有一段的「文案」 */
    class Got(val rows: List<Line> = emptyList(), val texts: List<Pair<String, String>> = emptyList())

    private fun read(o: JSONObject): Got {
        fun <T> rows(key: String, make: (JSONArray) -> T) = o.optJSONArray(key)?.let { a -> List(a.length()) { make(a.getJSONArray(it)) } }.orEmpty()
        return Got(rows("rows") { Line(it.getString(0), it.getString(1), it.getString(2)) }, rows("texts") { it.getString(0) to it.getString(1) })
    }

    fun parsed(item: VideoItem) = read(PyBridge.parsedDetails(item.key, item.url))

    fun load(ctx: Context, h: HistoryRecord): Got {
        val uri = Uri.parse(h.uri)
        val media = if (h.exists && !h.isText) runCatching { probe(ctx, uri) }.getOrDefault(JSONObject()) else JSONObject()
        val where = if (h.exists) runCatching { where(ctx, uri) }.getOrDefault("") else "文件已被删除"
        return read(PyBridge.historyDetails(h.id, media.toString(), where))
    }

    /** 分辨率、帧率、编码、时长：details.rows 的 media（字段名和电脑版 ffprobe 读出来的一样） */
    private fun probe(ctx: Context, uri: Uri): JSONObject {
        val out = JSONObject()
        if (ctx.contentResolver.getType(uri)?.startsWith("image/") == true) {
            val o = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            ctx.contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, o) }
            if (o.outWidth > 0) out.put("w", o.outWidth).put("h", o.outHeight)
            return out
        }
        val ex = MediaExtractor()
        try {
            ex.setDataSource(ctx, uri, null)
            var us = 0L
            out.put("ac", "")
            for (i in 0 until ex.trackCount) {
                val f = ex.getTrackFormat(i)
                val mime = f.getString(MediaFormat.KEY_MIME) ?: continue
                fun num(key: String) = if (f.containsKey(key)) runCatching { f.getInteger(key) }.recoverCatching { f.getFloat(key).toInt() }.getOrDefault(0) else 0
                if (f.containsKey(MediaFormat.KEY_DURATION)) us = maxOf(us, f.getLong(MediaFormat.KEY_DURATION))
                val codec = mime.substringAfter('/').substringAfterLast('.')          // video/x-vnd.on2.vp9 → vp9
                if (mime.startsWith("audio/") && out.optString("ac").isEmpty()) out.put("ac", codec)
                if (mime.startsWith("video/") && !out.has("vc")) {
                    val turned = num(MediaFormat.KEY_ROTATION) % 180 != 0
                    val (w, h) = num(MediaFormat.KEY_WIDTH) to num(MediaFormat.KEY_HEIGHT)
                    out.put("vc", codec).put("w", if (turned) h else w).put("h", if (turned) w else h).put("fps", num(MediaFormat.KEY_FRAME_RATE))
                    when {
                        mime == DolbyVision.MIME -> out.put("hdr", "DV")
                        num(MediaFormat.KEY_COLOR_TRANSFER) == MediaFormat.COLOR_TRANSFER_ST2084 -> out.put("hdr", "HDR10")
                        num(MediaFormat.KEY_COLOR_TRANSFER) == MediaFormat.COLOR_TRANSFER_HLG -> out.put("hdr", "HLG")
                    }
                }
            }
            out.put("dur", us / 1e6)
        } finally {
            ex.release()
        }
        return out
    }

    /** 文件在哪，给人看的：下载/链接解析下载器/xxx.mp4 */
    private fun where(ctx: Context, uri: Uri): String {
        val path = if (DocumentsContract.isDocumentUri(ctx, uri)) DocumentsContract.getDocumentId(uri).substringAfter(':')
        else ctx.contentResolver.query(uri, arrayOf(MediaStore.MediaColumns.RELATIVE_PATH, MediaStore.MediaColumns.DISPLAY_NAME), null, null, null)
            ?.use { if (it.moveToFirst()) (it.getString(0) ?: "") + (it.getString(1) ?: "") else "" } ?: ""
        return if (path.startsWith("Download/")) "下载/" + path.removePrefix("Download/") else path
    }
}

@Composable
fun DetailsSheet(h: HistoryRecord, vm: MainViewModel) = DetailsSheet(h.id, h.title, { vm.detailsOf = null }, { rows ->
    if (rows.any { it.name in setOf("发布时间", "简介", "文案", "文字内容", "下载时的数据", "标签") }) ""
    else "没有发布时间、简介这些：可能是旧版本下载的，也可能网站没有给。"
}) { VideoDetails.load(it, h) }

/** 解析好、还没下载的 */
@Composable
fun DetailsSheet(item: VideoItem, vm: MainViewModel) = DetailsSheet(item.key, item.title, { vm.detailsItem = null }, { rows ->
    if (rows.isEmpty()) "这次解析的结果已经不在了，重新解析一下再看。" else ""
}) { VideoDetails.parsed(item) }

/** [tip]：内容下面要不要补一句说明 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun DetailsSheet(id: Any, title: String, close: () -> Unit, tip: (List<VideoDetails.Line>) -> String, load: (Context) -> VideoDetails.Got) {
    val ctx = LocalContext.current
    var got by remember(id) { mutableStateOf<VideoDetails.Got?>(null) }
    LaunchedEffect(id) { got = withContext(Dispatchers.IO) { runCatching { load(ctx) }.getOrDefault(VideoDetails.Got()) } }
    var copied by remember(id) { mutableStateOf("") }        // 刚才复制的是哪一样。页面底下的提示会被这个面板挡住，写在按钮上
    val copy = @Composable { name: String, text: () -> String ->
        TextButton(enabled = got?.rows?.isNotEmpty() == true, onClick = {
            (ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("details", text()))
            copied = name
        }) { Text(if (copied == name) "已复制" else "复制$name", color = P.text2) }
    }
    ModalBottomSheet(onDismissRequest = close, containerColor = P.bg,
        sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)) {
        Column(Modifier.fillMaxHeight(0.88f).padding(start = 22.dp, end = 22.dp, bottom = 12.dp)) {
            val rows = got?.rows
            Column(Modifier.weight(1f).nestedScroll(KeepUpwardScroll).verticalScroll(rememberScrollState())) {
                // 抖音文案、没有独立标题的 B站 图文：下面有完整的，这里只留两行
                val short = rows == null || rows.any { it.name == "文案" } || got?.texts?.singleOrNull()?.first == "文字内容"
                SelectionContainer { Text(title, fontSize = 18.sp, lineHeight = 25.sp, fontWeight = FontWeight.SemiBold, color = P.text,
                    maxLines = if (short) 2 else Int.MAX_VALUE, overflow = TextOverflow.Ellipsis) }
                Spacer(Modifier.height(14.dp))
                if (rows == null) Text("正在读取…", fontSize = 14.sp, color = P.text3)
                rows?.forEach { row ->
                    Row(Modifier.fillMaxWidth().padding(vertical = 6.dp), verticalAlignment = Alignment.Top) {
                        Text(row.name, fontSize = 13.sp, lineHeight = 21.sp, color = P.text3, modifier = Modifier.width(96.dp))
                        if (row.kind == "url") Text(row.value, fontSize = 15.sp, lineHeight = 21.sp, color = P.accent,
                            modifier = Modifier.weight(1f).clickable { openWeb(ctx, row.value) })
                        else SelectionContainer(Modifier.weight(1f)) {
                            Text(row.value, fontSize = if (row.kind == "long") 14.sp else 15.sp, lineHeight = 21.sp, color = if (row.kind == "long") P.text2 else P.text)
                        }
                    }
                }
                val more = rows?.let(tip).orEmpty()
                if (more.isNotEmpty()) Text(more, fontSize = 13.sp, color = P.text3, modifier = Modifier.padding(top = 6.dp))
            }
            Row(Modifier.fillMaxWidth().padding(top = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                FlowRow(Modifier.weight(1f)) {
                    copy("全部") {
                        (listOf(title) + rows.orEmpty().map { if (it.kind == "long") "${it.name}：\n${it.value}" else "${it.name}：${it.value}" }).joinToString("\n")
                    }
                    got?.texts?.forEach { (name, text) -> copy(name) { text } }
                }
                TextButton(onClick = close) { Text("关闭", color = P.accent) }
            }
        }
    }
}
