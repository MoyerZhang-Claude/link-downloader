package com.videodl.app

import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.SolidColor
import androidx.compose.ui.layout.ContentScale
import coil3.compose.AsyncImage
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties

// ================================================================ 选集

@Composable
internal fun EpisodeDialog(sheet: EpisodeSheet, vm: MainViewModel) {
    // 勾选按链接记，连同它在哪个来源里：B站 主页 / 收藏夹换来源后，之前勾的还在（一起加入解析）
    // 进入或离开私密收藏时重新勾选，避免将另一份列表中不可见的作品一起加入。
    val privateSource = sheet.source.takeIf { sheet.isPrivatePixiv }
    val picked = remember(sheet, privateSource) { mutableStateMapOf<String, Pair<String, Episode>>() }
    var search by remember(sheet, if (sheet.hasOpus || sheet.isPixiv) sheet.source else "") { mutableStateOf("") }
    var autoDl by remember(sheet, privateSource) { mutableStateOf(!sheet.isPrivatePixiv) }
    var res by remember(sheet) { mutableIntStateOf(vm.defaultRes) }
    var sourceMenu by remember { mutableStateOf(false) }
    val known = remember(sheet) {
        vm.items.filterNot { sheet.isPixiv && it.canReloadPixiv(fromList = true) }.map { it.url }.toSet()
    }
    val episodes = sheet.episodes
    val displayedSource = sheet.source
    // 搜索：标题或所在那一集的标题（合集里的分P）对上就显示
    val visible = remember(episodes, search) {
        if (search.isBlank()) episodes else episodes.filter { search.trim() in it.title || search.trim() in it.group }
    }
    val groupSize = remember(episodes) { episodes.filter { it.group.isNotEmpty() }.groupingBy { it.no }.eachCount() }
    val count = picked.size
    val listState = remember(sheet, sheet.source) {
        // 打开时滚到当前这一集附近（合集里有分P时，前面还有几行集标题）
        val heads = (0..minOf(sheet.current, episodes.lastIndex)).count { k ->
            episodes[k].group.isNotEmpty() && (k == 0 || episodes[k - 1].no != episodes[k].no || episodes[k - 1].group.isEmpty())
        }
        val cur = episodes.getOrNull(sheet.current)
        // 当前是某一集的前几个分P：把这一集的标题那行也露出来
        LazyListState(maxOf(0, if (cur != null && cur.group.isNotEmpty() && cur.p in 1..4) sheet.current + heads - cur.p
                               else sheet.current + heads - 2))
    }
    fun ok(e: Episode) = !sheet.switching && e.url !in known && e.index != sheet.current && !e.invalid
    fun set(e: Episode, on: Boolean) { if (on) picked[e.url] = sheet.source to e else picked.remove(e.url) }
    // 上面那个表不记先后：按列表里的顺序排好再加入（不然解析出来、下载的顺序是乱的）
    fun inOrder() = sheet.sources.map { it.key }.let { keys ->
        picked.values.sortedWith(compareBy({ keys.indexOf(it.first) }, { it.second.index })).map { it.second }
    }

    Dialog(onDismissRequest = { vm.episodeSheet = null }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
        Column(Modifier.fillMaxSize().background(P.bg).systemBarsPadding().padding(horizontal = 14.dp)) {
            TopBar(if (sheet.isPixiv) "选择作品" else "选集", { vm.episodeSheet = null })
            val grouped = sheet.episodeCount > 0 && episodes.any { it.group.isNotEmpty() }
            Text("${sheet.kind}：${sheet.title.ifEmpty { "未命名" }}" + when {
                    sheet.sources.size > 1 || sheet.posts != null && sheet.isPosts -> ""
                    grouped -> "（${sheet.episodeCount} 集，展开分P后共 ${episodes.size} 个）"
                    else -> "（共 ${episodes.size} 个）"
                },
                fontSize = 13.sp, color = P.text3, maxLines = 2, modifier = Modifier.padding(horizontal = 6.dp))
            if (sheet.sources.size > 1) Row(Modifier.fillMaxWidth().padding(top = 10.dp), verticalAlignment = Alignment.CenterVertically) {
                val cur = sheet.sources.firstOrNull { it.key == sheet.source }
                Row(Modifier.weight(1f).clip(RoundedCornerShape(14.dp)).background(P.surface)
                    .border(1.dp, P.border, RoundedCornerShape(14.dp)).clickable(enabled = !sheet.switching) { sourceMenu = true }
                    .padding(horizontal = 12.dp, vertical = 11.dp), verticalAlignment = Alignment.CenterVertically) {
                    LIcon(LineIcons.List, P.text3, 18.dp)
                    Spacer(Modifier.width(10.dp))
                    Text(when {
                        sheet.switching -> "正在读取…"
                        sheet.isPosts -> cur?.label ?: "选择列表" // 下方单独显示已读数量，后续还可翻页
                        else -> (cur?.label ?: "选择列表") + "（${episodes.size} 个）"
                    },
                        fontSize = 15.sp, color = P.text, maxLines = 1, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                    LIcon(LineIcons.ChevronDown, P.text3, 18.dp)
                }
                if (sheet.hasOpus && !sheet.switching) {
                    val target = if (sheet.isOpus) "up:" else "opus:"
                    sheet.sources.firstOrNull { it.key.startsWith(target) }?.let { other ->
                        Spacer(Modifier.width(8.dp))
                        SmallChip(if (sheet.isOpus) "投稿视频" else "图文投稿") { vm.switchSource(sheet, other.key) }
                    }
                }
                DropdownMenu(sourceMenu, { sourceMenu = false }, containerColor = P.surface, shape = RoundedCornerShape(14.dp),
                    modifier = Modifier.heightIn(max = 520.dp)) {
                    sheet.sources.forEach { s ->
                        DropdownMenuItem(text = { Text(s.label + if (s.count > 0) "（${s.count}）" else "", Modifier.padding(vertical = 7.dp),
                            fontSize = 14.sp, color = P.text) },
                            trailingIcon = { if (s.key == sheet.source) LIcon(LineIcons.Check, P.accent, 18.dp) },
                            onClick = { sourceMenu = false; vm.switchSource(sheet, s.key) })
                    }
                }
            }
            sheet.posts?.takeIf { sheet.isPosts && !sheet.switching }?.let { page ->
                val total = page.optInt("total")
                val message = sheet.postMessage.ifEmpty { page.optString("note") }
                Row(Modifier.padding(top = 6.dp).horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("已读 ${episodes.size}" + (if (total > 0) " / $total" else ""), fontSize = 13.sp, color = P.text2)
                    if (sheet.reader != null) {
                        SmallChip("停止读取") { sheet.stopReading(); sheet.postMessage = "已停止" }
                    } else if (page.optInt("next") > 0) {
                        SmallChip(if (page.optInt("next") == 1) "重试" else "继续读") { vm.readPosts(sheet, false) }
                        if (page.optInt("next") > 1) SmallChip("读取剩余全部") { vm.readPosts(sheet, true) }
                    }
                }
                if (message.isNotEmpty()) Text(message, fontSize = 12.sp, color = P.text3)
            }
            Row(Modifier.padding(vertical = 10.dp).fillMaxWidth().clip(RoundedCornerShape(14.dp)).background(P.surface)
                .border(1.dp, P.border, RoundedCornerShape(14.dp)).padding(horizontal = 12.dp, vertical = 11.dp),
                verticalAlignment = Alignment.CenterVertically) {
                LIcon(LineIcons.Search, P.text3, 19.dp)
                Spacer(Modifier.width(10.dp))
                BasicTextField(search, { search = it }, singleLine = true, textStyle = TextStyle(fontFamily = Sans, fontSize = 15.sp, color = P.text),
                    cursorBrush = SolidColor(P.accent), modifier = Modifier.weight(1f),
                    decorationBox = { inner -> Box {
                        if (search.isEmpty()) Text(if (sheet.isOpus) "搜索图文标题或摘要…" else "搜索标题…", color = P.text4, fontSize = 15.sp)
                        inner()
                    } })
            }
            Row(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
                SmallChip("全选") { visible.forEach { if (ok(it)) set(it, true) } }
                SmallChip("全不选") {
                    if (sheet.hasOpus) visible.forEach { if (ok(it)) set(it, false) } else if (!sheet.switching) picked.clear()
                }
                SmallChip("反选") { visible.forEach { if (ok(it)) set(it, it.url !in picked) } }
                if (sheet.current >= 0) SmallChip("当前之后") { episodes.forEach { if (ok(it)) set(it, it.index > sheet.current) } }
                Spacer(Modifier.weight(1f))
                Text("已选 $count", fontSize = 12.sp, color = P.text3)
            }
            LazyColumn(Modifier.weight(1f).padding(vertical = 6.dp), state = listState) {
                visible.forEachIndexed { k, e ->
                // B站 合集里有分P的那一集：先放一行集标题，点一下整集勾选 / 取消
                if (e.group.isNotEmpty() && (k == 0 || visible[k - 1].no != e.no || visible[k - 1].group.isEmpty())) {
                    item(key = "${sheet.source}:g${e.no}") {
                        val kids = visible.filter { it.no == e.no && it.group.isNotEmpty() && ok(it) }
                        val all = kids.isNotEmpty() && kids.all { it.url in picked }
                        Row(Modifier.fillMaxWidth().padding(top = 8.dp).clip(RoundedCornerShape(12.dp))
                            .clickable(enabled = kids.isNotEmpty()) { kids.forEach { set(it, !all) } }
                            .padding(horizontal = 6.dp, vertical = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                            Text("${e.no}. ${e.group}", fontSize = 14.sp, fontWeight = FontWeight.SemiBold, color = P.text,
                                maxLines = 2, overflow = TextOverflow.Ellipsis, modifier = Modifier.weight(1f))
                            Text(" ${groupSize[e.no] ?: 0} 个分P · " + if (all) "取消" else "全选", fontSize = 12.sp, color = P.accent)
                        }
                    }
                }
                item(key = "${sheet.source}:${e.index}") {
                    val have = e.url in known || e.index == sheet.current
                    val on = e.url in picked
                    Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(12.dp))
                        .background(if (on) P.tintAccent else Color.Transparent)
                        .clickable(enabled = ok(e)) { set(e, !on) }
                        .padding(vertical = 4.dp), verticalAlignment = Alignment.CenterVertically) {
                        if (e.group.isNotEmpty()) Spacer(Modifier.width(14.dp))           // 分P：缩进一点，看得出属于上面那一集
                        Checkbox(checked = on, onCheckedChange = { set(e, it) }, enabled = ok(e))
                        if (e.thumbnail.isNotBlank()) AsyncImage(previewImage(e.thumbnail), null, contentScale = ContentScale.Crop,
                            modifier = Modifier.padding(end = 8.dp).size(44.dp, 52.dp).clip(RoundedCornerShape(6.dp)))
                        Column(Modifier.weight(1f)) {
                            Text(if (e.group.isNotEmpty() || sheet.kind == "短剧") e.title else "${if (e.no > 0) e.no else e.index + 1}. ${e.title}",
                                fontSize = 14.sp, maxLines = 2, overflow = TextOverflow.Ellipsis,
                                color = if (have || e.invalid) P.text3 else P.text)
                            val meta = listOfNotNull(if (sheet.isPixiv) null else if (e.image) "图文" else if (sheet.isDouyin) "视频" else null,
                                e.date.ifEmpty { null }, fmtDuration(e.duration).ifEmpty { null },
                                if (e.index == sheet.current) "▶ 当前" else null, if (e.url in known) "已在列表里" else null,
                                if (e.invalid) "已失效" else null)
                            if (meta.isNotEmpty()) Text(meta.joinToString(" · "), fontSize = 12.sp, color = P.text3)
                        }
                    }
                }
                }
            }
            CardBox(Modifier.padding(bottom = 10.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("解析完自动下载", fontSize = 15.sp, color = P.text, modifier = Modifier.weight(1f))
                    Switch(checked = autoDl, onCheckedChange = { autoDl = it }, enabled = !sheet.switching)
                }
                val picturesOnly = sheet.hasOpus && (if (picked.isEmpty()) sheet.isOpus else picked.values.all { it.second.image })
                if (autoDl && !picturesOnly && !sheet.isPixiv) FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    VIDEO_RESOLUTIONS.forEach { (v, name) ->
                        Text(name, fontSize = 13.sp, color = if (res == v) P.accent else P.text2,
                            modifier = Modifier.clip(CircleShape)
                                .background(if (res == v) P.tintAccent else Color.Transparent)
                                .border(1.dp, if (res == v) P.accent.copy(alpha = 0.4f) else P.borderStrong, CircleShape)
                                .clickable { res = v }.padding(horizontal = 12.dp, vertical = 6.dp))
                    }
                }
                Spacer(Modifier.height(10.dp))
                PrimaryButton(if (count > 0) "加入解析（$count）" else if (sheet.isDouyin || sheet.hasOpus || sheet.isPixiv) "请勾选要下载的作品" else "请勾选要下载的视频",
                    Modifier.fillMaxWidth(), enabled = count > 0 && !sheet.switching) {
                    if (vm.episodeSheet === sheet && displayedSource == sheet.source && !sheet.switching) {
                        vm.addEpisodes(inOrder(), autoDl, res)
                    }
                }
            }
        }
    }
}

@Composable
private fun SmallChip(text: String, onClick: () -> Unit) {
    Text(text, fontSize = 13.sp, color = P.text2, modifier = Modifier.clip(CircleShape).border(1.dp, P.borderStrong, CircleShape)
        .clickable(onClick = onClick).padding(horizontal = 11.dp, vertical = 5.dp))
}
