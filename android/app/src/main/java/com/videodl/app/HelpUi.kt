package com.videodl.app

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import androidx.activity.compose.PredictiveBackHandler
import androidx.compose.animation.AnimatedContent
import androidx.compose.animation.SizeTransform
import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInHorizontally
import androidx.compose.animation.slideOutHorizontally
import androidx.compose.animation.togetherWith
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextIndent
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject

/*
 * 新手帮助（设置 →「新手帮助」、左上角菜单 →「新手帮助」）和第一次打开时的引导。
 * 文字在电脑版的 app/help_guide.py 里（电脑版、手机版、使用文档/新手帮助.md 共用一份），通过 Python 桥读出来。
 */

/** help_guide 里的一条：标题 + 正文 */
private data class HelpEntry(val title: String, val text: String)

private fun entries(a: JSONArray?): List<HelpEntry> =
    if (a == null) emptyList() else (0 until a.length()).map { HelpEntry(a.getJSONArray(it).getString(0), a.getJSONArray(it).getString(1)) }

/** 帮助页里的几组：组名 + 条目（help_guide.groups） */
private fun groups(h: JSONObject): List<Pair<String, List<HelpEntry>>> =
    h.optJSONArray("groups")?.let { a -> List(a.length()) { a.getJSONArray(it).let { g -> g.getString(0) to entries(g.getJSONArray(1)) } } }.orEmpty()

/** 搜索：关键词按空格分开，每个都要在标题或正文里出现（和电脑版一样） */
private fun matches(e: HelpEntry, q: String): Boolean {
    val words = q.lowercase().split(' ', '　').filter { it.isNotBlank() }
    val hay = (e.title + "\n" + e.text.replace("**", "")).lowercase()
    return words.all { it in hay }
}

fun copyQq(ctx: Context, vm: MainViewModel) {
    val qq = vm.help?.optString("qq")?.ifEmpty { null } ?: QQ_GROUP
    (ctx.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("QQ", qq))
    vm.toast("已复制 QQ 群号 $qq，打开 QQ →「加好友 / 群」里粘贴搜索")
}

const val QQ_GROUP = "1139904997"
private val NUMBERED = Regex("^\\d+\\. ")

/** 一段正文：每行一段，「· 」开头的是列表项，**粗体** */
@Composable
private fun HelpBody(text: String, size: Int = 14) {
    Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
        text.split('\n').forEach { line ->
            val indent = if (line.startsWith("   ")) 18.dp else 0.dp
            // 「· 」「1. 」开头的：换行后的字和第一行的字对齐
            val hang = if (line.startsWith("· ")) 0.62f else if (NUMBERED.containsMatchIn(line)) 1.15f else 0f
            Text(richText(line.trimStart()), fontSize = size.sp, color = P.text2, lineHeight = (size * 1.5f).sp,
                style = LocalTextStyle.current.copy(textIndent = TextIndent(restLine = (size * hang).sp)), modifier = Modifier.padding(start = indent))
        }
    }
}

/** 帮助的内容（放在设置页或单独的帮助页里，外面负责滚动） */
@Composable
fun HelpContent(vm: MainViewModel) {
    val ctx = LocalContext.current
    LaunchedEffect(Unit) { vm.loadHelp() }
    val h = vm.help
    var query by rememberSaveable { mutableStateOf("") }
    var open by rememberSaveable { mutableStateOf(setOf<String>()) }
    Column(verticalArrangement = Arrangement.spacedBy(14.dp)) {
        Surface(shape = RoundedCornerShape(18.dp), color = P.subtle) {
            Column(Modifier.padding(16.dp)) {
                Text((h?.optString("qq_text")?.ifEmpty { null } ?: "还有问题？加 QQ 交流群 $QQ_GROUP，和其他用户、作者一起交流") + "。",
                    fontSize = 14.sp, color = P.text2, lineHeight = 21.sp)
                Spacer(Modifier.height(10.dp))
                Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    PrimaryButton("复制群号", icon = LineIcons.Copy) { copyQq(ctx, vm) }
                    OutlineButton("再看一遍新手引导") { vm.openTour() }
                }
            }
        }
        SearchField(query, { query = it }, "搜索帮助：登录、VPN、字幕、找不到文件…", Modifier.fillMaxWidth())
        if (h == null) {
            Text("正在读取帮助…", fontSize = 14.sp, color = P.text3, modifier = Modifier.padding(6.dp))
            return@Column
        }
        var any = false
        for ((title, all) in groups(h)) {
            val list = all.filter { matches(it, query) }
            if (list.isEmpty()) continue
            any = true
            SettingsGroup(title) {
                list.forEachIndexed { i, e ->
                    val expanded = query.isNotBlank() || e.title in open
                    Column(Modifier.fillMaxWidth().clickable {
                        open = if (e.title in open) open - e.title else open + e.title
                    }.padding(horizontal = 16.dp, vertical = 13.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(e.title, fontSize = 16.sp, color = P.text, lineHeight = 22.sp,
                                fontWeight = if (expanded) FontWeight.SemiBold else FontWeight.Normal, modifier = Modifier.weight(1f))
                            Spacer(Modifier.width(8.dp))
                            ExpandArrow(expanded, 18.dp)
                        }
                        ExpandSection(expanded) {
                            Spacer(Modifier.height(8.dp))
                            HelpBody(e.text)
                        }
                    }
                    if (i < list.lastIndex) Box(Modifier.fillMaxWidth().padding(horizontal = 16.dp).height(1.dp).background(P.border))
                }
            }
        }
        if (!any) Text("没有找到相关的帮助。换个词试试，或者加 QQ 群 $QQ_GROUP 问问。", fontSize = 14.sp, color = P.text3,
            lineHeight = 21.sp, modifier = Modifier.padding(6.dp))
    }
}

/** 解析失败的卡片上点「看详细步骤」：只显示对应的那一条，看完关掉还在原来的地方 */
@Composable
fun HelpEntryDialog(title: String, vm: MainViewModel, openAll: () -> Unit) {
    LaunchedEffect(Unit) { vm.loadHelp() }
    val h = vm.help
    val text = h?.let { groups(it).flatMap { g -> g.second }.firstOrNull { e -> e.title == title }?.text }
    AlertDialog(onDismissRequest = { vm.helpTitle = "" }, containerColor = P.surface, shape = RoundedCornerShape(22.dp),
        title = { Text(title, color = P.text, fontSize = 18.sp, lineHeight = 25.sp) },
        text = { Column(Modifier.verticalScroll(rememberScrollState())) { HelpBody(text ?: "正在读取帮助…") } },
        confirmButton = { TextButton(onClick = { vm.helpTitle = "" }) { Text("知道了", color = P.accent) } },
        dismissButton = { TextButton(onClick = { vm.helpTitle = ""; openAll() }) { Text("所有帮助", color = P.text2) } })
}

/** 单独的帮助页（左上角菜单 →「新手帮助」） */
@Composable
fun HelpScreen(vm: MainViewModel, back: () -> Unit) {
    Column(Modifier.fillMaxSize().statusBarsPadding().navigationBarsPadding()) {
        TopBar("新手帮助", onBack = back)
        Column(Modifier.fillMaxSize().verticalScroll(rememberScrollState(), rememberPageBounce()).padding(horizontal = 16.dp, vertical = 6.dp)) {
            HelpContent(vm)
            Spacer(Modifier.height(24.dp))
        }
    }
}

/** 第一次打开时的引导：4 页，可以跳过；设置 →「新手帮助」里能再看 */
@Composable
fun TourDialog(vm: MainViewModel) {
    val pages = entries(vm.help?.optJSONArray("tour"))
    if (pages.isEmpty()) return
    var i by rememberSaveable { mutableIntStateOf(0) }
    val last = i == pages.lastIndex
    var closing by remember { mutableStateOf(false) }
    val reveal = remember { Animatable(0f) }
    val scope = rememberCoroutineScope()
    LaunchedEffect(closing) {
        if (closing) {
            reveal.animateTo(0f, tween(160))
            vm.finishTour()
        } else reveal.animateTo(1f, tween(230))
    }
    Dialog(onDismissRequest = { closing = true }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
        PredictiveBackHandler(enabled = !closing) { events ->
            try {
                events.collect { reveal.snapTo(1f - it.progress * 0.65f) }
                closing = true
            } catch (cancel: CancellationException) {
                scope.launch { reveal.animateTo(1f, tween(160)) }
                throw cancel
            }
        }
        Surface(Modifier.fillMaxWidth(0.92f).graphicsLayer {
            alpha = reveal.value
            scaleX = 0.91f + 0.09f * reveal.value
            scaleY = scaleX
            translationY = 18.dp.toPx() * (1f - reveal.value)
        }, shape = RoundedCornerShape(24.dp), color = P.surface) {
            Column(Modifier.padding(start = 22.dp, end = 22.dp, top = 20.dp, bottom = 14.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Spark(22.dp)
                    Spacer(Modifier.width(8.dp))
                    Text("新手引导", fontSize = 13.sp, color = P.text3, modifier = Modifier.weight(1f))
                    pages.indices.forEach { k ->
                        val width by animateDpAsState(if (k == i) 18.dp else 6.dp, tween(210))
                        Box(Modifier.padding(start = 5.dp).size(width, 6.dp).clip(CircleShape)
                            .background(motionColor(if (k == i) P.accent else P.borderStrong)))
                    }
                }
                Spacer(Modifier.height(14.dp))
                AnimatedContent(i, modifier = Modifier.weight(1f, fill = false).fillMaxWidth(), transitionSpec = {
                    val direction = if (targetState > initialState) 1 else -1
                    val enter = fadeIn(tween(180, 50)) + slideInHorizontally(tween(250)) { direction * it / 4 }
                    val exit = fadeOut(tween(125)) + slideOutHorizontally(tween(180)) { -direction * it / 4 }
                    (enter togetherWith exit).using(SizeTransform { _, _ -> tween(250) })
                }, label = "tourPage") { index ->
                    Column(Modifier.fillMaxWidth()) {
                        Text(pages[index].title, fontFamily = Serif, fontSize = 23.sp, lineHeight = 31.sp, color = P.text)
                        Spacer(Modifier.height(12.dp))
                        Column(Modifier.weight(1f, fill = false).heightIn(max = (LocalConfiguration.current.screenHeightDp * 0.6f).dp)
                            .verticalScroll(rememberScrollState(), rememberPageBounce())) {
                            HelpBody(pages[index].text, 15)
                        }
                    }
                }
                Spacer(Modifier.height(16.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    androidx.compose.animation.AnimatedVisibility(!last) {
                        TextButton(onClick = { closing = true }) { Text("跳过", color = P.text3) }
                    }
                    Spacer(Modifier.weight(1f))
                    androidx.compose.animation.AnimatedVisibility(i > 0) {
                        TextButton(onClick = { if (i > 0) i-- }) { Text("上一步", color = P.text2) }
                    }
                    Spacer(Modifier.width(4.dp))
                    PrimaryButton(if (last) "开始使用" else "下一步") {
                        if (i == pages.lastIndex) closing = true else i++
                    }
                }
            }
        }
    }
}
