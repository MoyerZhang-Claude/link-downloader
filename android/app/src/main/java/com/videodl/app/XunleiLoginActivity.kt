package com.videodl.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.WindowManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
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
import java.util.UUID

private const val LOGGED_IN = "location.origin === 'https://pan.xunlei.com' && !!window.\$nuxt?.\$store?.getters['users/isLogin']"
private const val INSTRUCTIONS = "请在迅雷官网里登录并完成验证。可双指放大网页，登录成功后会自动返回。"

/** 每次都新建独立的浏览器配置。登录全程由官网处理，只读取已登录标志。 */
class XunleiLoginActivity : ComponentActivity() {
    companion object {
        private const val RESULT_ID = "xunleiLoginResult"
        private val pending = mutableMapOf<String, String>()

        fun intent(ctx: Context) = Intent(ctx, XunleiLoginActivity::class.java)

        fun takeResult(reply: ActivityResult): String? {
            if (reply.resultCode != Activity.RESULT_OK) return null
            return pending.remove(reply.data?.getStringExtra(RESULT_ID) ?: return null)
        }

        private fun claimTicket(id: String): String {
            val ticket = UUID.randomUUID().toString()
            pending[ticket] = id
            Handler(Looper.getMainLooper()).postDelayed({
                pending.remove(ticket)?.let { forgetXunlei(xunleiLoginName(it)) }
            }, 60_000)
            return ticket
        }
    }

    private var web: WebView? = null
    private var profileId: String? = null
    private var navigation = 0
    private var checking = false
    private var failed by mutableStateOf(false)
    private var hint by mutableStateOf(INSTRUCTIONS)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_SECURE)
        val page = runCatching {
            val id = newXunleiId(temporary = false)
            profileId = id
            LoginWebView(this, "$XUNLEI_ORIGIN/", ::isXunleiLoginPage).also { view ->
                web = view
                view.configureXunlei(xunleiLoginName(id))
                view.fillParent()
                if (WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) {
                    val profile = WebViewCompat.getProfile(view)
                    check(profile.name == xunleiLoginName(id))
                    profile.cookieManager.setAcceptThirdPartyCookies(view, true)
                } else error("MULTI_PROFILE")
                view.webChromeClient = WebChromeClient()
                view.webViewClient = loginClient()
                view.open()
            }
        }.getOrElse {
            Toast.makeText(this, "无法打开迅雷独立登录页，请更新系统 WebView 后重试", Toast.LENGTH_LONG).show()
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
                    TopBar("登录迅雷云盘", { finish() }) {
                        TextButton(onClick = {
                            if (!failed) checkLogin(manual = true)
                            else if (page.load.failure == null) page.open()         // 离开了官网
                            else page.refresh()
                        }) { Text(if (failed) "重试" else "完成", color = P.accent, fontSize = 15.sp) }
                    }
                    Text(hint, color = P.text3, fontSize = 13.sp, modifier = Modifier.padding(16.dp, 4.dp, 16.dp, 8.dp).reloadAction { page })
                    LoginPage(needsVpn("xunlei.com")) { page }
                }
                LaunchedEffect(Unit) {
                    while (!isFinishing) {
                        delay(1000)
                        checkLogin(manual = false)
                    }
                }
            }
        }
    }

    private fun loginClient() = object : LoginPageClient("登录页已关闭，请重新打开迅雷官网") {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            if (request.isForMainFrame) {
                if (isXunleiLoginPage(request.url.toString())) return false
                hint = "请在迅雷官网内登录。若无法跳转，请选择网页提供的其他登录方式。"
                return true
            }
            return request.url.scheme != "https" && request.url.toString() != "about:blank"
        }

        override fun onPageStarted(view: WebView, url: String?, favicon: Bitmap?) {
            super.onPageStarted(view, url, favicon)
            navigation++
            checking = false
            failed = !isXunleiLoginPage(url)
            if (failed) view.stopLoading()
            hint = when {
                failed -> "登录页离开了迅雷官网，请点右上角重试。"
                !isXunleiPage(url) -> "请在迅雷账号页完成验证。登录后若未自动返回，点右上角「完成」回到云盘检查。"
                else -> INSTRUCTIONS
            }
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            super.onReceivedError(view, request, error)
            if (!request.isForMainFrame) return
            failed = true
            hint = "暂时无法打开迅雷官网，请检查网络后点右上角重试。"
        }
    }

    private fun active(view: WebView) = web === view && !failed && !isFinishing && !isDestroyed &&
        lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED) && view.isShown && isXunleiPage(view.url)

    private fun checkLogin(manual: Boolean) {
        val page = web ?: return
        val id = profileId ?: return
        if (manual && !failed && isXunleiLoginPage(page.url) && !isXunleiPage(page.url)) {
            page.loadUrl("$XUNLEI_ORIGIN/")
            return
        }
        if (checking || !active(page)) return
        val generation = navigation
        checking = true
        page.evaluateJavascript(LOGGED_IN) { result ->
            if (generation != navigation) return@evaluateJavascript
            checking = false
            if (!active(page)) return@evaluateJavascript
            if (result != "true") {
                if (manual) hint = "尚未检测到登录，请在迅雷官网完成验证后再试。"
                return@evaluateJavascript
            }
            if (WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE))
                WebViewCompat.getProfile(page).cookieManager.flush()
            profileId = null
            setResult(Activity.RESULT_OK, Intent().putExtra(RESULT_ID, claimTicket(id)))
            finish()
        }
    }

    override fun onDestroy() {
        val page = web
        web = null
        page?.releaseXunlei()
        profileId?.let { forgetXunlei(xunleiLoginName(it)) }
        profileId = null
        super.onDestroy()
    }
}
