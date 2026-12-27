package com.videodl.app

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Bitmap
import android.net.http.SslError
import android.os.Message
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputConnection
import android.webkit.SslErrorHandler
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.material3.pulltorefresh.PullToRefreshDefaults
import androidx.compose.material3.pulltorefresh.rememberPullToRefreshState
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.input.nestedscroll.NestedScrollConnection
import androidx.compose.ui.input.nestedscroll.NestedScrollDispatcher
import androidx.compose.ui.input.nestedscroll.NestedScrollSource
import androidx.compose.ui.input.nestedscroll.nestedScroll
import androidx.compose.ui.semantics.CustomAccessibilityAction
import androidx.compose.ui.semantics.customActions
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.paneTitle
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.Velocity
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.viewinterop.AndroidView
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.net.URI
import kotlin.math.abs

// 登录窗口里的网页（SiteLogin、B站、UC、迅雷共用）：往下拉重新加载；没打开时盖一页说明和「重新加载」按钮。

// ================================================================ 判断（不碰界面，单元测试在 LoginPageTest）

/**
 * 一根手指从网页最顶上往下拉，多拉了多远。到没到顶由网页内核说（[reachedTop]，见 [LoginWebView.overScrollBy]），这里只看手指：
 * 两根手指（放大缩小）、先往旁边动的（滑块验证）、拉着拉着歪到一边、网页自己滚起来了，这一次都不算。
 */
internal class PullGesture(private val slop: Float) {
    private var watching = false
    private var pulling = false
    private var startX = 0f
    private var startY = 0f
    private var x = 0f
    private var y = 0f
    private var pulled = 0f

    /** 这一次没有上下划：点了一下、长按、横着拖，可能填了、选了、验证了什么 */
    var acted = false
        private set

    /** 手指按下。[atTop] 整页没有滚下去；从中间一口气拖到顶的不算，松手再拉一次 */
    fun down(x: Float, y: Float, atTop: Boolean) {
        startX = x
        startY = y
        this.x = x
        this.y = y
        watching = atTop
        pulling = false
        pulled = 0f
        acted = true
    }

    /** 内核说：到顶了，手指还在往下拉。它是隔一会儿才说的，松手以后才到的不算 */
    fun reachedTop() {
        val down = y - startY
        if (watching && down > slop && down > abs(x - startX) * 1.5f) pulling = true
    }

    /** 手指挪到这里。返回这一下多拉了多少，往回推是负的 */
    fun move(x: Float, y: Float, atTop: Boolean): Float {
        val step = y - this.y
        this.x = x
        this.y = y
        val side = abs(x - startX)
        if (abs(y - startY) > slop && abs(y - startY) > side) acted = false
        if (!atTop || side > slop && side > y - startY) return cancel()
        if (!pulling) return 0f
        val before = pulled
        pulled = (pulled + step).coerceAtLeast(0f)
        return pulled - before
    }

    /** 这一次不算了。返回要退回去的距离 */
    fun cancel(): Float {
        val back = 0f - pulled
        watching = false
        pulling = false
        pulled = 0f
        return back
    }

    /** 松手。返回刚才是不是在往下拉 */
    fun end(): Boolean = pulling.also { cancel() }
}

internal fun isWebPage(url: String) = url.startsWith("http://", true) || url.startsWith("https://", true)

/** 主页面没打开。[url] 原来要去的地址；[code] 系统说的原因，形如 net::ERR_CONNECTION_CLOSED；[post] 是在提交表单时断的 */
internal data class LoadFailure(val url: String, val code: String, val post: Boolean = false)

/**
 * 网页打开到哪一步了。只看主页面，图片、脚本没加载出来不算。
 * 没打开时系统照样会说「显示出来了」「加载完了」（说的是它自己的错误页），被打断的那一次也会说「加载完了」，所以要一步步记着。
 *
 * [home] 登录页的地址。网页自己开的小窗口没有，用它打开的第一个地址。[allowed] 只许停在哪些网页上（UC、迅雷只许官网）。
 */
internal class PageLoad(home: String?, private val allowed: (String) -> Boolean = ::isWebPage) {
    private enum class Step { ASKED, STARTED, COMMITTED, FAILED }

    private val popup = home == null
    private var step = Step.ASKED
    private var going = home

    var home = home
        private set

    /** 不是空的：盖上说明。重新加载时先不撤，等新的一页真的出来了再撤，不然会闪一下系统的错误页 */
    var failure by mutableStateOf<LoadFailure?>(null)
        private set

    /** 正在重新加载（转圈、按钮按不动） */
    var busy by mutableStateOf(false)
        private set

    /** 正在问「重新加载网页？」 */
    var asking by mutableStateOf(false)

    /** 还什么都没显示出来 */
    var blank = true
        private set

    /** 上次重新加载以后，在网页里点过、填过东西。换了一页也还算：短信验证码已经发了，下一页正等着填 */
    var touched = false
        private set

    /** 误拉一下，不能把填好的账号、验证码弄丢：先问一句。没点过的、没打开的没有东西可丢，直接重新加载 */
    val needsAsking get() = touched && !blank && failure == null

    /** 点了、填了什么。白屏的时候点的不算 */
    fun acted() { if (!blank && failure == null) touched = true }

    /** 要重新加载了。上一次的如果还没完，会被打断，它的「加载完了」不算 */
    fun asked() {
        step = Step.ASKED
        busy = true
        asking = false
        touched = false
    }

    fun started(url: String?) {
        step = Step.STARTED
        going = url
        if (home == null && url != null && allowed(url)) home = url
    }

    /** 换成新的一页了（网页自己改地址栏时也会叫，那时还是原来那一页） */
    fun committed() { if (step == Step.STARTED) step = Step.COMMITTED }

    fun shown() {
        if (step != Step.STARTED && step != Step.COMMITTED) return
        failure = null
        blank = false
        busy = false
    }

    fun finished() {
        if (step == Step.COMMITTED) shown()
        else if (step == Step.STARTED) busy = false            // 被打断了，还是原来那一页
    }

    fun failed(why: LoadFailure) {
        step = Step.FAILED
        failure = why
        busy = false
        asking = false
    }

    /**
     * 证书不对。系统只给地址，不说是不是主页面。新的一页还没开始显示，就只可能是主页面的（地址不一定和要打开的一字不差：
     * 系统会补上斜杠，网站会转到别处）；开始了以后，和这一页地址一样的才是。已经有网页显示着的时候什么都不会变，别再转圈就行。
     */
    fun refused(url: String, code: String) {
        if (step != Step.ASKED && step != Step.FAILED && !samePage(url, going)) return
        if (blank || failure != null) failed(LoadFailure(url, code)) else busy = false
    }

    /** 转了太久：不转了，让人可以再拉一次（网页还在接着开） */
    fun idle() { busy = false }

    /**
     * 重新加载要打开哪个地址；null = 就地重新加载。
     * 能就地的都就地：不会多出一条历史记录，小窗口和登录页之间的联系（window.opener，LOGIN-11）也还在，重新打开地址就断了。
     * 提交表单时断的不替用户再提交一遍，地址不许去的也不去：都回登录页。
     */
    fun target(current: String?): String? {
        val waiting = blank && failure == null && !popup       // 第一页还没出来，没有「这一页」可以重新加载
        val want = failure?.url ?: if (waiting) going else current
        if (want == null || !allowed(want) || failure?.post == true) return home
        return want.takeIf { waiting || !samePage(want, current) }
    }

    private fun samePage(a: String?, b: String?) = a?.substringBefore('#') == b?.substringBefore('#')
}

/** 这个网站在国内要不要开 VPN；用户自己填的网站不知道，是 null */
internal fun needsVpn(site: String): Boolean? = when (site) {
    "pixiv.net", "tiktok.com", "x.com", "instagram.com", "vimeo.com" -> true
    "douyin.com", "tencent.com", "bilibili.com", "uc.cn", "xunlei.com" -> false
    else -> null
}

private const val WITH_VPN = "国外的网站在国内要开 VPN 才能打开：确认 VPN 开着，或者换个节点；VPN 里设了只代理选中的 App，把本 App 也勾上。"

/** 没打开的原因，写给用户看 */
internal fun failureText(code: String, vpn: Boolean?): String = when {
    "ERR_INTERNET_DISCONNECTED" in code -> "手机现在没有连上网，连上以后再点「重新加载」。"
    "ERR_CLEARTEXT_NOT_PERMITTED" in code ->
        "这一页的网址是没有加密的 http://，在里面登录不安全，所以没有打开。网址是自己填的，把开头改成 https:// 再试。"
    "ERR_CERT_" in code -> "这个网站的安全证书不对，怕泄露账号和密码，没有打开。多半是网络或代理（VPN）的问题：公共 Wi-Fi 要先在浏览器里登录；" +
        "开着 VPN 的话，换个节点或者先关掉再试。手机的日期、时间不对也会这样。"
    vpn == null && "ERR_NAME_NOT_RESOLVED" in code -> "找不到这个网址，先看看有没有写错。没写错的话，" + failureText("", null)
    else -> "多半是网络或代理（VPN）的问题。" + when (vpn) {
        true -> WITH_VPN
        false -> "先看看手机能不能上网；开着 VPN 的话，换个节点或者先关掉再试。"
        null -> "国内的网站打不开，先关掉 VPN 再试。$WITH_VPN"
    }
}

/** 证书错误的编号 → 和别的错误一样的写法 */
internal fun certError(code: Int): String = "net::ERR_CERT_" + when (code) {
    SslError.SSL_UNTRUSTED -> "AUTHORITY_INVALID"
    SslError.SSL_IDMISMATCH -> "COMMON_NAME_INVALID"
    SslError.SSL_NOTYETVALID, SslError.SSL_EXPIRED, SslError.SSL_DATE_INVALID -> "DATE_INVALID"
    else -> "INVALID"
}

// ================================================================ 网页

/**
 * 能下拉重新加载的网页。手指的动作照旧全部交给网页，这里只在旁边看，不抢。
 *
 * 到没到顶不能看 scrollY / canScrollVertically：X、抖音的登录弹窗和协议正文是网页里面自己滚的，整页一直在顶上，往回翻一下就误触。
 * 内核自己知道：手指底下能滚的（弹窗、别的网站的框架）都到头了、网页也没把这一下接过去（滑块验证），才会来叫 [overScrollBy]。
 * Chrome 自己的下拉刷新用的也是这个消息。
 */
@SuppressLint("ViewConstructor", "ClickableViewAccessibility")
class LoginWebView(context: Context, home: String? = null, allowed: (String) -> Boolean = ::isWebPage) : WebView(context) {
    internal val load = PageLoad(home, allowed)
    internal var onPull: (Float) -> Unit = {}
    internal var onLetGo: () -> Unit = {}
    private val pull = PullGesture(ViewConfiguration.get(context).scaledTouchSlop.toFloat())
    private var opened = home == null          // 小窗口的网页由登录页打开
    private var touch = 0                      // 第几次按下
    private var stuck = false                  // 这一次：到顶了，可是网页不让内核往外说，见 [STUCK_AT_TOP]

    /** 打开登录页 */
    fun open() {
        opened = true
        load.home?.let { loadUrl(it) }
    }

    /** 往下拉了，或者读屏的人点了「重新加载网页」 */
    internal fun pulled() {
        if (load.needsAsking) load.asking = true else refresh()
    }

    internal fun refresh() {
        if (!opened || load.busy) return       // UC 要先清掉上次的登录才能打开网页，这之前不能抢着开
        val address = load.target(url)
        load.asked()
        if (address == null) reload() else loadUrl(address)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        val handled = super.onTouchEvent(event)
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                pull.down(event.x, event.y, scrollY <= 0)
                stuck = false
                val now = ++touch
                if (scrollY <= 0 && width > 0 && height > 0) evaluateJavascript("$STUCK_AT_TOP(${event.x / width}, ${event.y / height})") {
                    if (now == touch) stuck = it == "true"
                }
            }
            MotionEvent.ACTION_MOVE -> {
                if (load.blank || stuck) pull.reachedTop()         // 白屏时网页可能还没起来，没有谁会来叫，只看手指
                pullBy(pull.move(event.x, event.y, scrollY <= 0))
            }
            MotionEvent.ACTION_UP -> {
                if (pull.acted) load.acted()
                if (pull.end()) onLetGo()
            }
            MotionEvent.ACTION_POINTER_DOWN, MotionEvent.ACTION_CANCEL -> pullBy(pull.cancel())
        }
        return handled
    }

    private fun pullBy(distance: Float) { if (distance != 0f) onPull(distance) }

    /** 平常滚动也走这里，滚到比 0 还小才是到顶了 */
    override fun overScrollBy(deltaX: Int, deltaY: Int, scrollX: Int, scrollY: Int, scrollRangeX: Int, scrollRangeY: Int,
                              maxOverScrollX: Int, maxOverScrollY: Int, isTouchEvent: Boolean): Boolean {
        if (deltaY < 0 && scrollY + deltaY < 0) pull.reachedTop()
        return super.overScrollBy(deltaX, deltaY, scrollX, scrollY, scrollRangeX, scrollRangeY, maxOverScrollX, maxOverScrollY, isTouchEvent)
    }

    /** 光标进了输入框（读屏的人点网页不走 onTouchEvent） */
    override fun onCreateInputConnection(outAttrs: EditorInfo): InputConnection? =
        super.onCreateInputConnection(outAttrs).also { if (it != null) load.acted() }
}

/**
 * 手指底下能滚的都在最顶上，可是有一层写着「拉到头了不要往外传」（overscroll-behavior，X 的登录弹窗）：内核不会来叫 overScrollBy，只好问网页。
 * 手指底下是框架的（人机验证）看不见里面，写着要自己接手拖动的（touch-action）也不算。
 */
private const val STUCK_AT_TOP = """((fx, fy) => {
    const v = visualViewport, x = v.offsetLeft + fx * v.width, y = v.offsetTop + fy * v.height;
    let n = document.elementFromPoint(x, y), stuck = false;
    while (n && n.shadowRoot) { const m = n.shadowRoot.elementFromPoint(x, y); if (!m || m === n) break; n = m; }
    for (; n; n = n.assignedSlot || n.parentElement || n.getRootNode().host) {
        const c = getComputedStyle(n);
        if (n.tagName === 'IFRAME' || n.scrollTop > 0 || !/auto|manipulation|pan-y|pan-up/.test(c.touchAction)) return false;
        if (c.overscrollBehaviorY !== 'auto') stuck = true;
    }
    return stuck;
})"""

/** 登录窗口都用它：把主页面到了哪一步告诉 [LoginWebView]。子类改写这几个方法时要叫 super */
open class LoginPageClient(why: String) : PageClient(why) {
    private val WebView.load get() = (this as? LoginWebView)?.load

    override fun onPageStarted(view: WebView, url: String?, favicon: Bitmap?) { view.load?.started(url) }

    override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) { view.load?.committed() }

    override fun onPageCommitVisible(view: WebView, url: String?) { view.load?.shown() }

    override fun onPageFinished(view: WebView, url: String?) { view.load?.finished() }

    override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
        if (request.isForMainFrame) view.load?.failed(
            LoadFailure(request.url.toString(), error.description.toString(), request.method.equals("POST", true)))
    }

    /** 证书不对的一律不放行（和原来一样）。这时系统不会再叫 [onReceivedError]，窗口就停在白屏上，所以在这里说 */
    override fun onReceivedSslError(view: WebView, handler: SslErrorHandler, error: SslError) {
        handler.cancel()
        view.load?.refused(error.url, certError(error.primaryError))
    }

    /** 要重新加载的这一页是提交表单得来的：不替用户再提交一遍（会重复登录、重发验证码），回登录页。不管它的话，拉了没有反应 */
    override fun onFormResubmission(view: WebView, dontResend: Message, resend: Message) {
        dontResend.sendToTarget()
        (view as? LoginWebView)?.let { it.post { it.open() } }
    }
}

// ================================================================ 界面

/** 拉过头的那一段交给外面的下拉刷新，自己什么都不用 */
private object NoScroll : NestedScrollConnection

/** 放一个 [LoginWebView]。[vpn] 见 [needsVpn] */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
internal fun LoginPage(vpn: Boolean?, onRelease: (LoginWebView) -> Unit = {}, factory: (Context) -> LoginWebView) {
    var web by remember { mutableStateOf<LoginWebView?>(null) }
    val load = web?.load
    val busy = load?.busy == true
    val pull = rememberPullToRefreshState()
    val scroll = remember { NestedScrollDispatcher() }
    val scope = rememberCoroutineScope()
    LaunchedEffect(busy) {
        if (busy) { delay(20_000); load.idle() }
    }
    PullToRefreshBox(busy, { web?.pulled() }, Modifier.fillMaxSize(), pull, indicator = {
        PullToRefreshDefaults.Indicator(pull, busy, Modifier.align(Alignment.TopCenter), containerColor = P.surface, color = P.accent)
    }) {
        // 还没有画面时，网页组件会把能画的地方全涂成白的，不圈住它，上面的标题栏也被涂掉
        AndroidView(modifier = Modifier.fillMaxSize().clipToBounds().nestedScroll(NoScroll, scroll), factory = { ctx ->
            factory(ctx).also { w ->
                w.overScrollMode = View.OVER_SCROLL_NEVER          // 只是不要系统那个拉伸效果，不影响到顶的消息
                w.onPull = { distance ->
                    val all = Offset(0f, distance)
                    val used = scroll.dispatchPreScroll(all, NestedScrollSource.UserInput)
                    scroll.dispatchPostScroll(used, all - used, NestedScrollSource.UserInput)
                }
                w.onLetGo = { scope.launch { scroll.dispatchPreFling(Velocity.Zero) } }
                web = w
            }
        }, update = {
            // 盖着说明时，读屏不要念底下的错误页。不能藏起来：扫码、迅雷查登录都要看网页在不在屏幕上
            it.importantForAccessibility = if (it.load.failure == null) View.IMPORTANT_FOR_ACCESSIBILITY_AUTO
                else View.IMPORTANT_FOR_ACCESSIBILITY_NO_HIDE_DESCENDANTS
        }, onRelease = { onRelease(it) })
        load?.failure?.let { LoadFailed(it, vpn, busy) { web?.refresh() } }
    }
    if (load?.asking == true) VdAlert("重新加载网页？", "已经填好的账号、密码和验证码会清空，要重新填。", "重新加载",
        onConfirm = { load.asking = false; web?.refresh() }, onDismiss = { load.asking = false })
}

/** 主页面没打开：盖住系统的错误页 */
@Composable
private fun LoadFailed(why: LoadFailure, vpn: Boolean?, busy: Boolean, onRetry: () -> Unit) {
    val title = "网页没有打开"
    // 出现时读屏会念 paneTitle；字体调得很大、横屏时一屏放不下，可以滚
    Column(Modifier.fillMaxSize().semantics { paneTitle = title }.background(P.bg).verticalScroll(rememberScrollState()).padding(28.dp, 24.dp),
        horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.Center) {
        LIcon(LineIcons.Globe, P.text3, 34.dp)
        Spacer(Modifier.height(14.dp))
        Text(title, fontSize = 17.sp, fontWeight = FontWeight.SemiBold, color = P.text, textAlign = TextAlign.Center,
            modifier = Modifier.semantics { heading() })
        Spacer(Modifier.height(8.dp))
        Text(failureText(why.code, vpn), fontSize = 14.sp, lineHeight = 22.sp, color = P.text2)
        Spacer(Modifier.height(20.dp))
        PrimaryButton(if (busy) "正在重新加载…" else "重新加载", icon = LineIcons.Refresh, enabled = !busy, onClick = onRetry)
        Spacer(Modifier.height(16.dp))
        // 截图反馈时看得出是哪个网站、什么错误。只写域名，后面的地址里可能有登录用的参数
        Text(listOfNotNull(runCatching { URI(why.url).host }.getOrNull(), why.code).joinToString(" · "), fontSize = 12.sp,
            lineHeight = 17.sp, color = P.text3, textAlign = TextAlign.Center)
    }
}

/** 读屏、用按键操作的人没法往下拉：在网页上面的说明文字上加一个「重新加载网页」的操作 */
internal fun Modifier.reloadAction(web: () -> LoginWebView?): Modifier = semantics {
    customActions = listOf(CustomAccessibilityAction("重新加载网页") { web()?.pulled(); true })
}
