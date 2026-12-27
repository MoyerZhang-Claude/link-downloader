package com.videodl.app

import android.annotation.SuppressLint
import android.app.Application
import android.graphics.Bitmap
import android.os.Handler
import android.os.Looper
import android.view.ViewGroup
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.annotation.MainThread
import androidx.webkit.ProfileStore
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebStorageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONObject
import java.lang.ref.WeakReference
import java.util.UUID

private const val LOGIN = "vd_xunlei_login_"
private const val TEMP = "vd_xunlei_tmp_"

internal fun xunleiLoginName(id: String): String {
    require(xunleiProfileId.matches(id))
    return LOGIN + id
}

internal fun newXunleiId(temporary: Boolean): String {
    if (WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) {
        val store = ProfileStore.getInstance()
        val existing = store.allProfileNames
        // 引擎串行发起网页操作。只在新一轮匿名查询前收拾上次进程被杀时留下的临时配置。
        if (temporary) for (name in existing) {
            if (name.startsWith(TEMP) && xunleiProfileId.matches(name.removePrefix(TEMP)))
                runCatching { store.deleteProfile(name) }
        }
        val prefix = if (temporary) TEMP else LOGIN
        return generateSequence { UUID.randomUUID().toString().replace("-", "") }.first { prefix + it !in existing }
    }
    error("MULTI_PROFILE")
}

/** 必须先销毁页面。部分 WebView 会暂时占用配置，此时单独擦除这一份浏览数据。 */
internal fun forgetXunlei(name: String, done: (Boolean) -> Unit = {}) {
    require((name.startsWith(LOGIN) && xunleiProfileId.matches(name.removePrefix(LOGIN))) ||
        (name.startsWith(TEMP) && xunleiProfileId.matches(name.removePrefix(TEMP))))
    runCatching {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) return done(false)
        val store = ProfileStore.getInstance()
        try {
            store.deleteProfile(name) // 不存在也算成功
        } catch (_: IllegalStateException) {
            val profile = store.getProfile(name) ?: return done(true)
            check(profile.name == name)
            if (WebViewFeature.isFeatureSupported(WebViewFeature.DELETE_BROWSING_DATA)) {
                WebStorageCompat.deleteBrowsingData(profile.webStorage) { done(true) }
            } else {
                profile.webStorage.deleteAllData()
                val cookies = profile.cookieManager
                cookies.removeAllCookies { done(!cookies.hasCookies()) }
            }
            return
        }
    }.onFailure { return done(false) }
    done(true)
}

@SuppressLint("SetJavaScriptEnabled")
internal fun WebView.configureXunlei(name: String) {
    if (WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) WebViewCompat.setProfile(this, name)
    else error("MULTI_PROFILE")
    isSaveEnabled = false
    settings.apply {
        javaScriptEnabled = true
        domStorageEnabled = true
        allowFileAccess = false
        allowContentAccess = false
        mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        cacheMode = WebSettings.LOAD_NO_CACHE
        userAgentString = desktopAgent(context, "Windows NT 10.0; Win64; x64")
        useWideViewPort = true
        loadWithOverviewMode = true
        builtInZoomControls = true
        displayZoomControls = false
        mediaPlaybackRequiresUserGesture = true
    }
}

internal fun WebView.releaseXunlei() {
    (parent as? ViewGroup)?.removeView(this)
    destroy()
}

// 官网脚本原样从 assets 注入。参数只经 WebMessage 发送，不往脚本里拼任何数据。
private const val CHANNEL = """
(() => {
    if (window !== window.top || location.origin !== 'https://pan.xunlei.com') return;
    const channel = window.vdXunlei;
    const read = readXunlei;
    let sent = false;
    channel.addEventListener('message', async event => {
        if (sent) return;
        sent = true;
        try {
            const result = await read(JSON.parse(event.data));
            channel.postMessage(JSON.stringify(result));
        } catch (_) {
            channel.postMessage('{"error":"network"}');
        }
    });
    document.addEventListener('DOMContentLoaded', () => channel.postMessage('ready'), {once: true});
})();
"""

/** 与 Go 引擎的串行请求一一对应。只在主线程创建和释放 WebView，取消后不回传旧结果。 */
internal object XunleiWeb {
    private val main = Handler(Looper.getMainLooper())
    // 主线程的超时回调持有任务，单例只保留用于取消的弱引用。
    private var active = WeakReference<Job>(null)

    @MainThread
    fun execute(app: Application, request: JSONObject, done: (JSONObject) -> Unit) {
        val query = XunleiRequest.parse(request) ?: return done(xunleiError("operation"))
        val current = active.get()
        if (current?.query?.id == query.id) return
        if (current != null) return done(xunleiError("browser"))
        val job = Job(query, done)
        active = WeakReference(job)
        runCatching { job.start(app) }.onFailure { job.finish(xunleiError("browser")) }
    }

    @MainThread fun cancel(id: String) { active.get()?.takeIf { it.query.id == id }?.finish(null) }
    @MainThread fun cancelAll() { active.get()?.finish(null) }

    private class Job(val query: XunleiRequest, private val done: (JSONObject) -> Unit) : WebViewClient() {
        private val timeout = Runnable { finish(xunleiError("timeout")) }
        private var web: WebView? = null
        private var temporary: String? = null
        private val exchange = XunleiExchange(query)

        fun start(app: Application) {
            main.postDelayed(timeout, 55_000)
            val name = query.profile?.let(::xunleiLoginName) ?: (TEMP + newXunleiId(true)).also { temporary = it }
            if (query.op == "forget") {
                forgetXunlei(name) { ok ->
                    finish(if (ok) JSONObject().put("status", "OK") else xunleiError("browser"))
                }
                return
            }
            if (!WebViewFeature.isFeatureSupported(WebViewFeature.MULTI_PROFILE)) return finish(xunleiError("browser"))
            if (query.profile != null && name !in ProfileStore.getInstance().allProfileNames)
                return finish(xunleiError("login"))
            if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) return finish(xunleiError("browser"))
            if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return finish(xunleiError("browser"))
            val script = app.assets.open("xunlei_web.js").bufferedReader(Charsets.UTF_8).use { it.readText() }
            val page = WebView(app)
            web = page
            page.configureXunlei(name)
            page.webViewClient = this
            if (WebViewFeature.isFeatureSupported(WebViewFeature.MUTE_AUDIO)) WebViewCompat.setAudioMuted(page, true)
            val origins = setOf(XUNLEI_ORIGIN)
            WebViewCompat.addWebMessageListener(page, "vdXunlei", origins) { view, msg, source, top, proxy ->
                if (web !== view || !top || msg.type != WebMessageCompat.TYPE_STRING)
                    return@addWebMessageListener
                val data = msg.data ?: return@addWebMessageListener
                runCatching {
                    exchange.receive(proxy, top, source.toString(), view.url, data, proxy::postMessage)
                }.getOrElse { xunleiError("network") }?.let(::finish)
            }
            WebViewCompat.addDocumentStartJavaScript(page, script, origins)
            WebViewCompat.addDocumentStartJavaScript(page, CHANNEL, origins)
            val scale = app.resources.displayMetrics.density
            page.layout(0, 0, (1280 * scale).toInt(), (800 * scale).toInt())
            page.loadUrl(query.url)
        }

        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean =
            if (request.isForMainFrame) !query.matches(request.url.toString())
            else request.url.scheme != "https" && request.url.toString() != "about:blank"

        override fun onPageStarted(view: WebView, url: String?, favicon: Bitmap?) {
            if (web !== view) return
            exchange.pageStarted(url)?.let(::finish)
        }

        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
            val ext = request.url.lastPathSegment?.substringAfterLast('.')?.lowercase()
            if (request.requestHeaders.containsKey("Range") || ext in listOf("mp4", "mp3", "m3u8", "webm"))
                return WebResourceResponse("text/plain", "UTF-8", null)
            return null
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (request.isForMainFrame) finish(xunleiError("network"))
        }

        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
            finish(xunleiError("browser"))
            return true
        }

        fun finish(result: JSONObject?) {
            if (active.get() !== this) return
            active.clear()
            main.removeCallbacks(timeout)
            exchange.close()
            val view = web
            web = null
            view?.releaseXunlei()
            temporary?.let { forgetXunlei(it) }
            if (result != null) done(result)
        }
    }
}
