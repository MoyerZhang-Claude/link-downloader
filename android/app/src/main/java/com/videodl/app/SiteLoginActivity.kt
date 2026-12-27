package com.videodl.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Bundle
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.WebChromeClient
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.withResumed
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

/**
 * 可以在 App 里直接登录的网站。[key] 主域名（也是保存登录信息的文件名）；[domains] 这些域名的 Cookie 都属于它；
 * [names] 出现了就说明已经登录的 Cookie（空 = 认不出来，由用户点「完成」）。
 * [use] 拿来做什么用的（网站本身不是要下载的那个、平时下载不用登录的）；[desktop] 手机版网页不能登录，要像「桌面版网站」那样打开。
 */
data class LoginSite(val key: String, val name: String, val url: String, val domains: List<String>, val names: List<String> = emptyList(),
                     val use: String = "", val desktop: Boolean = false)

/** 微信视频号要借腾讯元宝的网页来解析（Python 端 extractors.WeixinChannelsIE） */
val YUANBAO = LoginSite("tencent.com", "腾讯元宝", "https://yuanbao.tencent.com/", listOf("tencent.com"), listOf("hy_token"), "解析视频号用")

/** 下载不用登录。手机版网页只会叫人打开抖音，没有登录的地方 */
val DOUYIN = LoginSite("douyin.com", "抖音", "https://www.douyin.com/", listOf("douyin.com"), listOf("sessionid"), "看评论、作者主页用", desktop = true)

val PIXIV = LoginSite("pixiv.net", "Pixiv", "https://accounts.pixiv.net/login", listOf("pixiv.net"), listOf("PHPSESSID"))

/** 网页在登录前也可能有会话。这里只取主站实际收到的唯一候选，身份由 Python 向 Pixiv 核实。 */
internal fun pixivSession(header: String?): String? = header.orEmpty().split(';').map { it.trim() }
    .filter { it.startsWith("PHPSESSID=") }.map { it.substringAfter('=') }.filter { it.isNotBlank() }.distinct().singleOrNull()

/** 常用网站。YouTube 不在这里：谷歌不允许在 App 内嵌的网页里登录，还是用「导入 cookies.txt」。 */
val LOGIN_SITES = listOf(
    PIXIV,
    LoginSite("tiktok.com", "TikTok", "https://www.tiktok.com/login", listOf("tiktok.com"), listOf("sessionid")),
    LoginSite("x.com", "X", "https://x.com/i/flow/login", listOf("x.com", "twitter.com"), listOf("auth_token")),
    LoginSite("instagram.com", "Instagram", "https://www.instagram.com/accounts/login/", listOf("instagram.com"), listOf("sessionid")),
    LoginSite("vimeo.com", "Vimeo", "https://vimeo.com/log_in", listOf("vimeo.com"), listOf("vimeo")),
    DOUYIN,
    YUANBAO,
)

private val CHANNELS_LINK = Regex("https?://(?:weixin\\.qq\\.com/sph/|channels\\.weixin\\.qq\\.com/).*", RegexOption.IGNORE_CASE)

// 由两端一致性测试逐项对照 login_check 的 _SUFFIX2 和 ALIASES。
private val SUFFIX_TWO = setOf(
    "ac.uk", "co.in", "co.jp", "co.kr", "co.uk", "com.au", "com.br",
    "com.cn", "com.hk", "com.mx", "com.ru", "com.sg", "com.tr", "com.tw",
    "edu.cn", "gov.cn", "ne.jp", "net.cn", "or.jp", "org.cn", "org.uk"
)
private val SITE_ALIASES = mapOf(
    "b23.tv" to "bilibili.com",
    "bili2233.cn" to "bilibili.com",
    "bilibili.tv" to "bilibili.com",
    "fb.watch" to "facebook.com",
    "redd.it" to "reddit.com",
    "rednote.com" to "xiaohongshu.com",
    "sina.com.cn" to "weibo.com",
    "t.cn" to "weibo.com",
    "t.co" to "x.com",
    "twitter.com" to "x.com",
    "weibo.cn" to "weibo.com",
    "xhslink.cn" to "xiaohongshu.com",
    "xhslink.com" to "xiaohongshu.com",
    "youtu.be" to "youtube.com",
)

/** CookieManager 给的那一行 → 名字和值。有的 Cookie 没有名字，网站只写了内容：记成「内容 → null」，电脑版也这么存 */
internal fun cookiePairs(line: String?): Map<String, String?> = line.orEmpty().split(';').map { it.trim() }.filter { it.isNotEmpty() && it[0] != '=' }
    .associate { if ('=' in it) it.substringBefore('=').trim() to it.substringAfter('=').trim() else it to null }

internal fun siteKey(host: String): String {
    val parts = host.lowercase().trim('.').split('.')
    val suffix = parts.takeLast(2).joinToString(".")
    val key = if (parts.size >= 3 && suffix in SUFFIX_TWO) parts.takeLast(3).joinToString(".") else suffix
    return SITE_ALIASES[key] ?: key
}

/** 解析失败、说要登录时，卡片上的「去登录」登录哪个网站。谷歌不让在 App 里登录，B站 有自己的扫码登录：这两个返回 null */
fun loginSiteOfLink(url: String, key: String = ""): LoginSite? = LOGIN_SITES.firstOrNull { it.key == key }
    ?: if (CHANNELS_LINK.matches(url)) YUANBAO
    else loginSiteFor(url)?.takeIf { it.key !in setOf("youtube.com", "bilibili.com") }

/** 显示在界面上的网页。网页自己的进程没了（内存不够）：不接住的话，系统会把整个 App 关掉，正在下载的也断。只关这一页，说一声 */
open class PageClient(private val why: String) : WebViewClient() {
    override fun onRenderProcessGone(view: WebView, detail: android.webkit.RenderProcessGoneDetail): Boolean {
        android.widget.Toast.makeText(view.context.applicationContext, why, android.widget.Toast.LENGTH_LONG).show()
        (view.context as? android.app.Activity)?.finish()
        return true
    }
}

/**
 * 登录页用的 WebViewClient：网页链接都在本页打开；「打开 App」一类的 intent:// / snssdk:// 等链接 WebView 打不开
 * （会变成一个错误页），直接忽略，用户留在登录页上。
 */
open class InAppClient : LoginPageClient("登录的网页中途关了（手机内存不够），请再打开一次") {
    override fun shouldOverrideUrlLoading(view: WebView, request: android.webkit.WebResourceRequest): Boolean {
        val scheme = request.url.scheme?.lowercase() ?: return false
        return scheme != "http" && scheme != "https" && scheme != "about" && scheme != "data" && scheme != "blob"
    }
}

/** 撑满父布局。WebView 默认「按内容自适应高度」时，网页里的 100vh / 100dvh 会算成 0，
 * X、TikTok 的登录框用它限制高度，结果被压成 0 高、整页空白。 */
fun WebView.fillParent() {
    layoutParams = android.view.ViewGroup.LayoutParams(android.view.ViewGroup.LayoutParams.MATCH_PARENT,
        android.view.ViewGroup.LayoutParams.MATCH_PARENT)
}

/** 用户填的网址 → 网站（不在常用列表里的按主域名算）；不像网址返回 null */
fun loginSiteFor(text: String): LoginSite? {
    val t = text.trim()
    if (t.isEmpty()) return null
    val url = if (t.startsWith("http://", true) || t.startsWith("https://", true)) t else "https://$t"
    val host = runCatching { android.net.Uri.parse(url).host }.getOrNull()?.lowercase() ?: return null
    if ('.' !in host || ' ' in host) return null
    if (CHANNELS_LINK.matches(url)) return YUANBAO
    val key = siteKey(host)
    LOGIN_SITES.firstOrNull { it.key == key }?.let { return it }
    // 短链仅供识别，登录仍去原网站，不能把第三方短链的登录保存到目标站点。
    val target = if (host == key || host.endsWith(".$key")) url else "https://$key/"
    return LoginSite(key, key, target, listOf(key))
}

/**
 * 网站登录：在 App 里打开网站的登录页（系统 WebView），登录后用 CookieManager 把这个网站的 Cookie 取出来，
 * 交给 Python 端加密保存（和导入的 cookies.txt 同一个位置，解析时自动带上）。
 * 检测到关键登录 Cookie 时自动保存并关闭；检测不到的网站，登录好以后点右上角「完成」。
 *
 * 「使用 Google 继续」这类第三方登录用 window.open 开一个小窗口，验证完通过 window.opener 把结果传回登录页、再自己关掉。
 * WebView 默认不支持小窗口：它会直接顶掉登录页，验证完没有「原来的页面」可传，就停在白屏（1-15）。
 * 所以打开多窗口，小窗口（[popups]）是另一个 WebView，盖在登录页上面。
 */
class SiteLoginActivity : ComponentActivity() {
    companion object {
        const val RESULT_SAID = "said"           // 登录成功没有（给用户看的话）

        /** again：以前登录过、现在不能用了（过期）。先把网页组件里旧的 Cookie 清掉，不然一打开就会被当成已经登录好了 */
        fun intent(ctx: Context, site: LoginSite, again: Boolean = false): Intent = Intent(ctx, SiteLoginActivity::class.java)
            .putExtra("key", site.key).putExtra("name", site.name).putExtra("url", site.url)
            .putExtra("domains", site.domains.toTypedArray()).putExtra("names", site.names.toTypedArray())
            .putExtra("desktop", site.desktop).putExtra("again", again)
    }

    private lateinit var site: LoginSite
    private var saving = false
    private var web: LoginWebView? = null
    private var canGoBack by mutableStateOf(false)

    private class Popup(val web: LoginWebView) { var host by mutableStateOf("") }
    private val popups = mutableStateListOf<Popup>()

    private class CameraRequest(val view: WebView, val request: PermissionRequest, val url: String, val sites: LoginCameraSites)
    private var cameraDenied by mutableStateOf(false)
    private val askCamera = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        // 系统对话框关闭时，登录页可能还没有回到前台。
        lifecycleScope.launch { lifecycle.withResumed { cameraResult(granted) } }
    }
    private val camera = LoginCameraRequests<CameraRequest>(
        current = { c ->
            !isFinishing && !isDestroyed && !cameraDenied && lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) &&
                c.view === (popups.lastOrNull()?.web ?: web) && c.view.isShown && c.view.isAttachedToWindow &&
                c.view.url == c.url && loginCameraSites(site.key, c.url, c.request.origin.toString(), c.request.resources) == c.sites
        },
        reply = { c, allow ->
            if (allow) c.request.grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) else c.request.deny()
        },
        askPermission = {
            runCatching { askCamera.launch(Manifest.permission.CAMERA) }.onFailure { cameraResult(false) }
        }
    )

    private fun hasCameraPermission() = checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED

    private fun cameraResult(granted: Boolean) {
        if (camera.permissionResult(granted && hasCameraPermission())) cameraDenied = true
    }

    private fun dismissCamera(view: WebView? = null) {
        camera.pending?.takeIf { view == null || it.view === view }?.let { camera.dismiss(it) }
    }

    override fun onStop() {
        dismissCamera()
        cameraDenied = false
        super.onStop()
    }

    @Composable
    private fun CameraDialog() {
        camera.question?.let { c ->
            val (page, requester) = c.sites
            val text = if (page == requester) "$requester 想使用相机。"
                else "正在登录 $page。页面中的 $requester 想使用相机。"
            VdAlert("允许网页使用相机？", text + "\n\n允许后，$requester 可以获取相机画面。仅在你正在验证身份并信任这个网站时允许。",
                "本次允许", dismiss = "拒绝", onConfirm = { camera.allow(c, hasCameraPermission()) }, onDismiss = { camera.dismiss(c) })
        }
        if (cameraDenied) VdAlert("没有相机权限", "如需验证，请在系统设置里允许本应用使用相机，回到网页后点「重试」。",
            "去设置", onConfirm = { cameraDenied = false; openAppSettings(this) }, onDismiss = { cameraDenied = false })
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        AppInit.login(this) { openLogin(savedInstanceState) }
    }

    private fun openLogin(savedInstanceState: Bundle?) {
        site = LoginSite(intent.getStringExtra("key") ?: "", intent.getStringExtra("name") ?: "",
            intent.getStringExtra("url") ?: "", intent.getStringArrayExtra("domains")?.toList() ?: emptyList(),
            intent.getStringArrayExtra("names")?.toList() ?: emptyList(), desktop = intent.getBooleanExtra("desktop", false))
        if (site.key.isEmpty() || site.url.isEmpty()) { finish(); return }
        CookieManager.getInstance().setAcceptCookie(true)
        if (intent.getBooleanExtra("again", false) && savedInstanceState == null) forget()
        val prefs = getSharedPreferences("settings", MODE_PRIVATE)
        val mode = prefs.getString("theme", "system") ?: "system"
        setContent {
            val dark = isDarkMode(mode)
            LaunchedEffect(dark) {
                val style = if (dark) SystemBarStyle.dark(android.graphics.Color.TRANSPARENT)
                            else SystemBarStyle.light(android.graphics.Color.TRANSPARENT, android.graphics.Color.TRANSPARENT)
                enableEdgeToEdge(statusBarStyle = style, navigationBarStyle = style)
            }
            VdTheme(mode, prefs.getBoolean("dark_oled", false)) {
                var status by remember { mutableStateOf(
                    if (site.key == YUANBAO.key) "微信不在网页上放视频号的视频，要借腾讯元宝的网页来解析。用手机号或 QQ 登录一次，登录好会自动保存"
                    else if (site.key == DOUYIN.key) "这是抖音的电脑版网页，可以用两个手指放大。点网页右上角的「登录」，用手机号登录，登录好会自动保存"
                    else if (site.key == PIXIV.key) "请在 Pixiv 网页登录，完成验证后点「完成」。核对账号后才会加密保存登录信息。"
                    else (if (site.names.isEmpty()) "登录好，或者做完网站弹出来的验证、看得到视频了，就点右上角的「完成」" else "登录好以后会自动保存；没有反应就点右上角的「完成」") +
                        "。用谷歌账号登录会弹出小窗口，停住不动的话关掉它，改用邮箱或手机号登录") }
                Column(Modifier.fillMaxSize().background(P.bg).systemBarsPadding()) {
                    TopBar("登录 ${site.name}", { finish() }) {
                        TextButton(onClick = { save(manual = true) { status = it } }) { Text("完成", color = P.accent, fontSize = 15.sp) }
                    }
                    Text(status, fontSize = 12.sp, color = P.text3, modifier = Modifier.padding(16.dp, 4.dp, 16.dp, 8.dp).reloadAction { web })
                    Box(Modifier.fillMaxSize()) {
                        WebPage()
                        popups.forEach { p -> key(p) { PopupPage(p) } }
                    }
                    // 返回键先在网页里后退（比如点了网页上的「打开 App」跳到了别的页面），退到头才关闭登录页；
                    // 开着小窗口时先退小窗口
                    BackHandler(enabled = canGoBack || popups.isNotEmpty()) {
                        val p = popups.lastOrNull()
                        if (p == null) web?.goBack() else if (p.web.canGoBack()) p.web.goBack() else popups.remove(p)
                    }
                }
                CameraDialog()
                // 登录成功后页面不一定跳转：每秒看一次有没有出现登录 Cookie
                LaunchedEffect(Unit) {
                    while (site.names.isNotEmpty()) {
                        delay(1000)
                        if (!saving && loggedIn() && (site.key != PIXIV.key || web?.url?.startsWith("https://www.pixiv.net/") == true)) {
                            status = "已检测到登录，正在保存…"
                            delay(1500)               // 等登录后的跳转走完
                            save(manual = false) { status = it }
                            break
                        }
                    }
                }
            }
        }
    }

    private inner class LoginClient(private val popup: Popup? = null) : InAppClient() {
        override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
            super.onPageStarted(view, url, favicon)
            dismissCamera(view)
            popup?.host = url?.let { android.net.Uri.parse(it).host } ?: ""
        }

        override fun doUpdateVisitedHistory(view: WebView, url: String?, isReload: Boolean) {
            super.doUpdateVisitedHistory(view, url, isReload)
            if (popup == null) canGoBack = view.canGoBack()
            camera.pending?.takeIf { it.view === view && it.url != url }?.let { camera.dismiss(it) }
        }

        override fun onRenderProcessGone(view: WebView, detail: android.webkit.RenderProcessGoneDetail): Boolean {
            camera.pending?.takeIf { it.view === view }?.let { camera.dismiss(it, withdrawn = true) }
            return super.onRenderProcessGone(view, detail)
        }
    }

    /** 登录页和小窗口共用的设置 */
    @SuppressLint("SetJavaScriptEnabled")
    private fun setup(w: LoginWebView): LoginWebView = w.apply {
        fillParent()
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        @Suppress("DEPRECATION")
        settings.databaseEnabled = true
        settings.useWideViewPort = true
        settings.loadWithOverviewMode = true
        if (site.desktop) {
            settings.userAgentString = desktopAgent(context)
            settings.builtInZoomControls = true
            settings.displayZoomControls = false
        }
        settings.javaScriptCanOpenWindowsAutomatically = true
        settings.setSupportMultipleWindows(true)
        settings.mediaPlaybackRequiresUserGesture = false
        CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
        webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest) {
                val page = w.url.orEmpty()
                val sites = loginCameraSites(site.key, page, request.origin.toString(), request.resources)
                if (sites == null) request.deny() else camera.offer(CameraRequest(w, request, page, sites))
            }

            override fun onPermissionRequestCanceled(request: PermissionRequest) {
                camera.pending?.takeIf { it.request === request }?.let { camera.dismiss(it, withdrawn = true) }
            }

            override fun onCreateWindow(view: WebView, isDialog: Boolean, isUserGesture: Boolean, resultMsg: android.os.Message): Boolean {
                val transport = resultMsg.obj as? WebView.WebViewTransport ?: return false
                if (popups.size >= 3) return false
                dismissCamera()
                val p = Popup(LoginWebView(this@SiteLoginActivity))
                setup(p.web).webViewClient = LoginClient(p)
                popups.add(p)
                transport.webView = p.web
                resultMsg.sendToTarget()
                return true
            }

            override fun onCloseWindow(window: WebView) {
                dismissCamera(window)
                popups.removeAll { it.web === window }
            }
        }
    }

    /** 网页开的小窗口：盖住整个登录页；上面一行写明是哪个网站（要在里面输密码），可以手动关掉 */
    @Composable
    private fun PopupPage(p: Popup) {
        Column(Modifier.fillMaxSize().background(P.bg)) {
            Row(Modifier.fillMaxWidth().padding(16.dp, 0.dp, 4.dp, 0.dp), verticalAlignment = Alignment.CenterVertically) {
                Text(p.host.ifEmpty { "正在打开…" }, fontSize = 13.sp, color = P.text2, maxLines = 1, overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f).reloadAction { p.web })
                TextButton(onClick = { popups.remove(p) }) { Text("关闭小窗口", color = P.accent, fontSize = 14.sp) }
            }
            LoginPage(needsVpn(site.key), onRelease = { dismissCamera(it); it.destroy() }) { p.web }
        }
    }

    @Composable
    private fun WebPage() {
        LoginPage(needsVpn(site.key), onRelease = {     // 不关的话，登录完了网页还在后台放视频、跑流量
            dismissCamera(it)
            web = null
            it.destroy()
        }) { ctx ->
            setup(LoginWebView(ctx, site.url)).apply {
                webViewClient = LoginClient()
                web = this
                open()
            }
        }
    }

    /** 这个网站每个域名下的 Cookie：{域名: {名字: 值}}（CookieManager 只给名字和值，不给过期时间） */
    private fun collect(): JSONObject {
        val cm = CookieManager.getInstance()
        val out = JSONObject()
        if (site.key == PIXIV.key) {
            val session = pixivSession(cm.getCookie("https://www.pixiv.net/")) ?: return out
            return out.put(PIXIV.key, JSONObject().put("PHPSESSID", session))
        }
        for (d in site.domains) {
            val pairs = JSONObject()
            for (url in listOf("https://$d/", "https://www.$d/", "https://m.$d/")) {
                for ((name, value) in cookiePairs(cm.getCookie(url))) pairs.put(name, value ?: JSONObject.NULL)
            }
            if (pairs.length() > 0) out.put(d, pairs)
        }
        return out
    }

    /** 清掉这个网站在网页组件里的 Cookie（系统只能全清或者一条条设成过期） */
    private fun forget() {
        val cm = CookieManager.getInstance()
        fun names(host: String) = cookiePairs(cm.getCookie("https://$host/")).map { (name, value) -> if (value == null) name else "$name=" }
        for (d in site.domains) for (host in listOfNotNull(d, "www.$d", "m.$d", if (d == PIXIV.key) "accounts.$d" else null)) {
            for (n in names(host)) for (scope in listOf("", "; domain=.$d", "; domain=.$host"))
                cm.setCookie("https://$host/", "$n; Max-Age=0; path=/; Secure$scope")
        }
        cm.flush()
        android.util.Log.i("VideoDL", "重新登录 ${site.name}：旧的 Cookie 清掉以后还剩 ${site.domains.sumOf { names(it).size }} 条")
    }

    private fun loggedIn(): Boolean {
        val all = collect()
        return site.domains.any { d -> all.optJSONObject(d)?.let { c -> site.names.any { n -> c.optString(n).isNotEmpty() } } == true }
    }

    /** 保存登录信息，再问一下网站认不认：登录好了关掉这一页，网站说没登录上就留在这里 */
    private fun save(manual: Boolean, onStatus: (String) -> Unit) {
        if (saving) return
        val cookies = collect()
        // 「完成」点早了（还没登录上）：不要保存，不然会盖掉以前的登录信息，别处还显示成「登录已失效」
        if (cookies.length() == 0 || site.names.isNotEmpty() && !loggedIn()) {
            if (manual) onStatus("还没有登录上 ${site.name}：先在下面登录，登录好会自动保存")
            return
        }
        saving = true
        val pixiv = site.key == PIXIV.key
        onStatus(if (pixiv) "正在向 Pixiv 确认登录…" else "正在保存登录信息…")
        CookieManager.getInstance().flush()
        lifecycleScope.launch(Dispatchers.IO) {
            val r = runCatching { PyBridge.saveSiteCookies(site.key, cookies.toString()) }.getOrNull()
            val saved = r != null && !r.has("error") && (!pixiv || r.optBoolean("verified"))
            if (saved && !pixiv && site.names.isNotEmpty()) withContext(Dispatchers.Main) { onStatus("保存好了，正在问 ${site.name} 认不认这个登录…") }
            val test = if (saved && !pixiv) runCatching { PyBridge.loginTest(site.key) }.getOrNull() else null
            withContext(Dispatchers.Main) {
                if (test?.optString("state") == "bad") {
                    saving = false
                    onStatus("${site.name} 说还没有登录上：看看下面是不是还要输验证码、确认身份，弄完再点右上角的「完成」")
                } else if (saved) {
                    setResult(Activity.RESULT_OK, intent.putExtra(RESULT_SAID, when {
                        pixiv || test?.optString("state") == "ok" -> "✓ ${site.name} 登录成功，登录信息已加密保存"
                        site.key == "x.com" -> "X 的登录信息已加密保存。" +
                            (test?.optString("detail")?.takeIf { it.isNotBlank() } ?: "登录状态未确认，请稍后重新检查")
                        test?.optBoolean("offline") == true -> "${site.name} 的登录信息已加密保存（刚才没连上它，没法确认有没有效）"
                        else -> "${site.name} 的登录信息已加密保存（这个网站没法自动确认，解析一个要登录才能看的视频就知道了）"
                    }))
                    finish()
                } else {
                    saving = false
                    onStatus(r?.optString("error")?.ifEmpty { null } ?: "保存登录信息失败，请重试")
                }
            }
        }
    }
}
