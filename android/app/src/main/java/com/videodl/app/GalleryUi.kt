package com.videodl.app

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import coil3.compose.AsyncImage
import coil3.network.NetworkHeaders
import coil3.network.httpHeaders
import coil3.request.ImageRequest

internal fun isPixivImage(url: String): Boolean {
    if (!url.contains("pximg.net", ignoreCase = true)) return false
    val uri = runCatching { java.net.URI(url) }.getOrNull() ?: return false
    return uri.scheme.equals("https", true) && uri.host?.endsWith(".pximg.net", true) == true &&
        uri.rawAuthority == uri.host && uri.fragment == null
}

/** 预览、选集及任务缩略图沿用 Coil。只给 Pixiv 图床加来源，不传登录 Cookie。 */
@Composable
internal fun previewImage(url: String): Any {
    val context = LocalContext.current
    return remember(context, url) {
        if (!isPixivImage(url)) url else ImageRequest.Builder(context).data(url)
            .httpHeaders(NetworkHeaders.Builder().set("Referer", "https://www.pixiv.net/").build()).build()
    }
}

/*
 * 图文帖：卡片上一排小缩略图（前几张 +「+34」），点一下打开网格，勾选要下载的几张（默认全部）。
 * 网格是 LazyVerticalGrid：滚到哪才加载到哪的缩略图（各平台的小图地址，见 extractors.gallery_info 的 thumb）。
 */

/** 卡片上的一排小缩略图 */
@Composable
fun GalleryStrip(item: VideoItem, onOpen: () -> Unit) {
    val imgs = item.images
    val pick = item.pick
    val label = if (pick != null) "已选 ${pick.size}/${imgs.size} 张 · 改选" else "选择图片"
    val style = LocalTextStyle.current.copy(fontSize = 13.sp, color = P.accent)
    val measurer = rememberTextMeasurer()
    BoxWithConstraints(Modifier.fillMaxWidth().padding(top = 10.dp)) {
        // 先给文字留够位置，剩下的放小图（一格 43）：系统字体调大时少放几张，字不能被切掉
        val words = with(LocalDensity.current) { measurer.measure(label, style).size.width.toDp() } + 6.dp
        val cells = ((maxWidth - words) / 43.dp).toInt().coerceIn(2, 6)
        val shown = if (imgs.size <= cells) imgs else imgs.take(cells - 1)
        Row(Modifier.fillMaxWidth().clip(RoundedCornerShape(10.dp)).clickable(onClick = onOpen)
            .padding(vertical = 2.dp), verticalAlignment = Alignment.CenterVertically) {
            shown.forEach { g ->
                Box(Modifier.padding(end = 5.dp).size(38.dp).clip(RoundedCornerShape(8.dp)).background(P.subtle)) {
                    AsyncImage(previewImage(g.thumb), null, contentScale = ContentScale.Crop, modifier = Modifier.fillMaxSize())
                    if (pick != null && g.i !in pick) Box(Modifier.fillMaxSize().background(P.bg.copy(alpha = 0.6f)))
                }
            }
            if (imgs.size > shown.size) Box(Modifier.padding(end = 5.dp).size(38.dp).clip(RoundedCornerShape(8.dp)).background(P.subtle),
                contentAlignment = Alignment.Center) {
                Text("+${imgs.size - shown.size}", fontSize = 12.sp, color = P.text2)
            }
            Spacer(Modifier.width(4.dp))
            Text(label, style = style, maxLines = 1, modifier = Modifier.weight(1f))
        }
    }
}

/** 选图片：全屏网格。单击勾选，长按看大图；「下载选中的 N 张」记下勾选并开始下载 */
@OptIn(ExperimentalFoundationApi::class)
@Composable
fun GalleryPicker(item: VideoItem, vm: MainViewModel) {
    val imgs = item.images
    var chosen by remember(item) { mutableStateOf(item.pick ?: imgs.map { it.i }.toSet()) }
    var preview by rememberSaveable { mutableStateOf<Int?>(null) }
    val saves = remember(item) { item.options.withIndex().filter { it.value.save.isNotEmpty() } }       // 有实况图时有几种存法
    var save by remember(item) { mutableStateOf(saves.firstOrNull { it.index == item.selected }?.index ?: saves.firstOrNull()?.index ?: 0) }
    val close = { vm.galleryItem = null }
    Dialog(onDismissRequest = close, properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        Surface(Modifier.fillMaxSize(), color = P.bg) {
            Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
                TopBar("选择图片", onBack = close)
                Row(Modifier.padding(horizontal = 14.dp), verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    SmallAction("全选") { chosen = imgs.map { it.i }.toSet() }
                    SmallAction("全不选") { chosen = emptySet() }
                    SmallAction("反选") { chosen = imgs.map { it.i }.toSet() - chosen }
                    Spacer(Modifier.weight(1f))
                    val lives = imgs.count { it.live && it.i in chosen }
                    Text("已选 ${chosen.size}/${imgs.size}" + if (lives > 0) " · $lives 实况" else "", fontSize = 13.sp, color = P.text2)
                }
                Spacer(Modifier.height(8.dp))
                LazyVerticalGrid(GridCells.Adaptive(104.dp), Modifier.weight(1f).padding(horizontal = 10.dp),
                    horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    items(imgs, key = { it.i }) { g ->
                        val on = g.i in chosen
                        Box(Modifier.aspectRatio(1f).clip(RoundedCornerShape(10.dp)).background(P.subtle)
                            .then(if (on) Modifier.border(2.5.dp, P.accent, RoundedCornerShape(10.dp)) else Modifier)
                            .combinedClickable(onClick = { chosen = if (on) chosen - g.i else chosen + g.i },
                                onLongClick = { preview = g.i })) {
                            AsyncImage(previewImage(g.thumb), null, contentScale = ContentScale.Crop, modifier = Modifier.fillMaxSize())
                            if (!on) Box(Modifier.fillMaxSize().background(P.bg.copy(alpha = 0.55f)))
                            Box(Modifier.align(Alignment.TopEnd).padding(6.dp).size(22.dp).clip(CircleShape)
                                .background(if (on) P.accent else Color.Black.copy(alpha = 0.3f))
                                .border(1.5.dp, Color.White, CircleShape), contentAlignment = Alignment.Center) {
                                if (on) LIcon(LineIcons.Check, Color.White, 14.dp)
                            }
                            Badge("%02d".format(g.i), Modifier.align(Alignment.BottomStart))
                            if (g.live) Badge("实况", Modifier.align(Alignment.TopStart))
                        }
                    }
                }
                Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 10.dp)) {
                    if (saves.size > 1) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text("存成", fontSize = 13.sp, color = P.text2)
                            Spacer(Modifier.width(8.dp))
                            Choice(saves.map { it.index to it.value.save }, save) { save = it }
                        }
                        if (saves.any { it.index == save && it.value.save == "动态照片" })
                            Text("照片和视频合成一张，在相册里长按会动；你的相册长按不动，就改用「图片 + 视频」", fontSize = 12.sp, color = P.text3,
                                lineHeight = 17.sp, modifier = Modifier.padding(top = 6.dp))
                        Spacer(Modifier.height(8.dp))
                    }
                    Text("单击勾选，长按看大图。只下勾选的几张，文件名保留原来的序号，以后补下别的不会重名",
                        fontSize = 12.sp, color = P.text3, lineHeight = 17.sp)
                    Spacer(Modifier.height(8.dp))
                    PrimaryButton(if (chosen.isEmpty()) "先勾选图片" else "下载选中的 ${chosen.size} 张", Modifier.fillMaxWidth(),
                        icon = LineIcons.Download, enabled = chosen.isNotEmpty()) {
                        item.pick = if (chosen.size == imgs.size) null else chosen
                        item.selected = save            // 卡片上选的是「仅音频」时，在这里也是下图片
                        vm.galleryItem = null
                        vm.download(item)
                    }
                }
            }
        }
        preview?.let { i ->
            ImagePreview(imgs, i, chosen, onToggle = { k -> chosen = if (k in chosen) chosen - k else chosen + k },
                onMove = { preview = it }, onClose = { preview = null })
        }
    }
}

@Composable
private fun SmallAction(text: String, onClick: () -> Unit) {
    Text(text, fontSize = 13.sp, color = P.text, modifier = Modifier.clip(CircleShape).border(1.dp, P.borderStrong, CircleShape)
        .clickable(onClick = onClick).padding(horizontal = 12.dp, vertical = 6.dp))
}

@Composable
private fun Badge(text: String, modifier: Modifier) {
    Text(text, fontSize = 11.sp, color = Color.White, fontWeight = FontWeight.SemiBold,
        modifier = modifier.padding(6.dp).clip(RoundedCornerShape(5.dp)).background(Color.Black.copy(alpha = 0.45f))
            .padding(horizontal = 5.dp, vertical = 1.dp))
}

/** 看大图：上一张 / 下一张，勾选这张 */
@Composable
private fun ImagePreview(imgs: List<GalleryImage>, i: Int, chosen: Set<Int>, onToggle: (Int) -> Unit, onMove: (Int) -> Unit,
                         onClose: () -> Unit) {
    val k = imgs.indexOfFirst { it.i == i }.coerceAtLeast(0)
    val g = imgs[k]
    BackHandler(onBack = onClose)
    Dialog(onDismissRequest = onClose, properties = DialogProperties(usePlatformDefaultWidth = false, decorFitsSystemWindows = false)) {
        Surface(Modifier.fillMaxSize(), color = Color.Black) {
            Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
                Row(Modifier.fillMaxWidth().padding(horizontal = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                    RoundIcon(LineIcons.X, onClose, size = 44.dp, iconSize = 22.dp, tint = Color.White)
                    Text("第 ${g.i} / ${imgs.size} 张" + if (g.live) " · 有实况视频" else "", color = Color.White, fontSize = 15.sp,
                        modifier = Modifier.weight(1f))
                }
                Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
                    AsyncImage(previewImage(g.url), null, contentScale = ContentScale.Fit, modifier = Modifier.fillMaxSize())
                }
                Row(Modifier.fillMaxWidth().padding(14.dp), verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlineButton("上一张", color = Color.White) { if (k > 0) onMove(imgs[k - 1].i) }
                    OutlineButton("下一张", color = Color.White) { if (k < imgs.lastIndex) onMove(imgs[k + 1].i) }
                    Spacer(Modifier.weight(1f))
                    val on = g.i in chosen
                    PrimaryButton(if (on) "取消勾选" else "勾选这张", color = if (on) null else P.accent) { onToggle(g.i) }
                }
            }
        }
    }
}
