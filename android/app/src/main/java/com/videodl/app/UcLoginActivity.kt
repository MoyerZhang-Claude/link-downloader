package com.videodl.app

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebStorage
import android.webkit.WebView
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.ActivityResult
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.Lifecycle
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import kotlinx.coroutines.delay
import java.net.URI
import java.util.UUID

private const val LOGIN_PAGE = "https://drive.uc.cn/"
private const val MEMBER_URL = "https://pc-api.uc.cn/1/clouddrive/member"
private const val UC_PROFILE = "uc_login"
private const val INSTRUCTIONS = "请在 UC 官网选择登录方式。可以双指放大网页，登录成功后会自动返回。"

internal fun isUcLoginPage(url: String?): Boolean {
    val uri = runCatching { URI(url ?: return false) }.getOrNull() ?: return false
    return uri.scheme.equals("https", true) && uri.rawAuthority.equals("drive.uc.cn", true)
}

internal fun ucLoginCookie(raw: String?): String? {
    if (raw.isNullOrBlank() || raw.any { it.code < 32 }) return null
    val values = mutableMapOf<String, String>()
    for (part in raw.split(';')) {
        val name = part.substringBefore('=').trim()
        if (name != "__pus" && name != "__puus") continue
        val value = part.substringAfter('=', "")
        if (value.isEmpty() || value.any { it.code !in 33..126 || it in "\",\\" }) return null
        if (values[name]?.let { it != value } == true) return null
        values[name] = value
    }
    val main = values["__pus"] ?: return null
    return "__pus=$main" + (values["__puus"]?.let { "; __puus=$it" } ?: "")
}

/** Intent 只传一次性编号，真正的结果只在当前进程里停留到登录页返回。 */
internal class UcLoginResult {
    private var pending: Pair<String, String>? = null

    fun save(cookie: String): String {
        val key = UUID.randomUUID().toString()
        pending = key to cookie
        return key
    }

    fun take(key: String?): String? {
        val pair = pending?.takeIf { it.first == key } ?: return null
        pending = null
        return pair.second
    }
}

/** 网盘登录的备用方式。UC 官网页面负责短信、微信或账号登录，凭证交给网盘引擎复核和加密保存。 */
class UcLoginActivity : ComponentActivity() {
    companion object {
        private const val RESULT_ID = "ucLoginResult"
        private val result = UcLoginResult()

        fun intent(ctx: Context) = Intent(ctx, UcLoginActivity::class.java)

        fun takeResult(reply: ActivityResult): String? {
            if (reply.resultCode != Activity.RESULT_OK) return null
            return result.take(reply.data?.getStringExtra(RESULT_ID))
        }
    }

    private var web: WebView? = null
    private var isolatedCookies: CookieManager? = null
    private var isolatedStorage: WebStorage? = null
    private var ready = false
    private var hint by mutableStateOf(INSTRUCTIONS)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        val page = runCatching {
            LoginWebView(this, LOGIN_PAGE, ::isUcLoginPage).also { view ->
                web = view
                // 只持有 UC 专用配置的存储对象，不触碰默认 WebView 的登录。
                if (WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) {
                    WebViewCompat.setProfile(view, UC_PROFILE)
                    val profile = WebViewCompat.getProfile(view)
                    check(profile.name == UC_PROFILE)
                    val cookies = profile.cookieManager
                    isolatedCookies = cookies
                    isolatedStorage = profile.webStorage
                    configure(view, cookies)
                } else error("MULTI_PROFILE")
            }
        }.getOrElse {
            Toast.makeText(this, "无法打开独立登录页，请更新系统 WebView 或使用 UC 扫码登录", Toast.LENGTH_LONG).show()
            finish()
            return
        }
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
                Column(Modifier.fillMaxSize().background(P.bg).systemBarsPadding().imePadding()) {
                    TopBar("登录 UC网盘", { finish() }) {
                        TextButton(onClick = { checkLogin(manual = true) }) { Text("完成", color = P.accent, fontSize = 15.sp) }
                    }
                    Text(hint, color = P.text3, fontSize = 13.sp, modifier = Modifier.padding(16.dp, 4.dp, 16.dp, 8.dp).reloadAction { page })
                    LoginPage(needsVpn("uc.cn")) { page }
                }
                LaunchedEffect(Unit) {
                    while (!isFinishing) {
                        delay(1000)
                        if (lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED)) checkLogin(manual = false)
                    }
                }
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configure(view: LoginWebView, cookies: CookieManager) {
        view.fillParent()
        view.isSaveEnabled = false
        view.settings.apply {
            // UC 手机首页会跳转至 App 引导页，选择“桌面版网站”才能停留在官网的登录页。
            userAgentString = desktopAgent(view.context)
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            cacheMode = WebSettings.LOAD_NO_CACHE
            useWideViewPort = true
            loadWithOverviewMode = true
            builtInZoomControls = true
            displayZoomControls = false
        }
        view.webChromeClient = WebChromeClient()
        view.webViewClient = object : LoginPageClient("登录页已关闭，请重新打开 UC 网页登录") {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (request.isForMainFrame) return !isUcLoginPage(request.url.toString())
                return request.url.scheme != "https" && request.url.toString() != "about:blank"
            }

            override fun onPageStarted(view: WebView, url: String?, favicon: android.graphics.Bitmap?) {
                super.onPageStarted(view, url, favicon)
                hint = if (isUcLoginPage(url)) INSTRUCTIONS else {
                    view.stopLoading()
                    "登录页离开了 UC 官网，请返回后重试。"
                }
            }
        }
        isolatedStorage?.deleteAllData()
        cookies.apply {
            setAcceptCookie(true)
            setAcceptThirdPartyCookies(view, true)
            removeAllCookies {
                if (web === view && !isFinishing && !isDestroyed) {
                    ready = true
                    view.open()
                }
            }
        }
    }

    private fun checkLogin(manual: Boolean) {
        if (!ready || isFinishing || !isUcLoginPage(web?.url)) return
        val cookie = ucLoginCookie(isolatedCookies?.getCookie(MEMBER_URL))
        if (cookie == null) {
            if (manual) hint = "还没有检测到 UC 登录，请在网页里完成验证后再试。"
            return
        }
        ready = false
        val key = result.save(cookie)
        Handler(Looper.getMainLooper()).postDelayed({ result.take(key) }, 60_000)
        setResult(Activity.RESULT_OK, Intent().putExtra(RESULT_ID, key))
        finish()
    }

    override fun onDestroy() {
        ready = false
        web?.let {
            web = null
            (it.parent as? ViewGroup)?.removeView(it)
            it.destroy()
        }
        isolatedCookies?.removeAllCookies(null)
        isolatedStorage?.deleteAllData()
        isolatedCookies = null
        isolatedStorage = null
        super.onDestroy()
    }
}
