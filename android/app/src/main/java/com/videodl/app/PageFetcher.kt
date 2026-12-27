package com.videodl.app

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Bitmap
import android.graphics.ImageDecoder
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.InputDevice
import android.view.MotionEvent
import android.webkit.CookieManager
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONArray
import org.json.JSONObject
import org.json.JSONTokener
import java.io.ByteArrayInputStream
import java.io.File
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** 和浏览器菜单里的「桌面版网站」一样，网站就会给电脑版的网页。system：写什么系统。安卓的 Chrome 选了那一项，写的就是默认的这个 */
internal fun desktopAgent(ctx: Context, system: String = "X11; Linux x86_64"): String {
    val chrome = Regex("Chrome/(\\d+)").find(WebSettings.getDefaultUserAgent(ctx))?.groupValues?.get(1) ?: "120"
    return "Mozilla/5.0 ($system) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/$chrome.0.0.0 Safari/537.36"
}

/**
 * 用一个看不见的网页组件打开网页，拿它的源码。和电脑版的 webpage.py 同一个用处：抖音网页版要先跑一段脚本才给数据，
 * 直接去请求只会得到验证页；这里就是让真的浏览器内核去打开，碰到要人来点的验证码就算了，返回空的。
 * 由 Python 在后台线程里调用（android_bridge.set_page_fetcher）。
 *
 * [watch] 是手机版的「从网页里找视频」（电脑版是 page_sniff.sniff_dynamic）：很多网站的视频地址，播放器运行起来才会去请求，
 * 网页源码里没有。
 */
class PageFetcher(private val ctx: Context) {
    private val main = Handler(Looper.getMainLooper())
    private val posts = mutableMapOf<String, WebView>()   // 只在主线程读写，Python 在末页或闲置后关闭

    /** 后台打开抖音的作者主页、作品（看评论）。要像「桌面版网站」那样打开：手机版网页只会叫人打开抖音，不给看。不点登录或验证弹窗。
     *  [login]：软件里存着的登录，见 [lend]。网页组件太旧、看不到网页加载了什么的，返回 false */
    fun openPosts(key: String, url: String, observer: String, login: String): Boolean {
        val done = CountDownLatch(1)
        var opened = false
        main.post {
            runCatching {
                if (!WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) return@runCatching
                val client = object : Client() {
                    override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean =
                        r.url.scheme != "https" || r.url.host !in setOf("www.douyin.com", "www.iesdouyin.com", "m.douyin.com")

                    // 网页里的视频不下，省流量：请求视频时总是带着 Range
                    override fun shouldInterceptRequest(v: WebView, r: WebResourceRequest): WebResourceResponse? =
                        if (!r.isForMainFrame && r.requestHeaders.keys.any { it.equals("Range", true) }) nothing()
                        else super.shouldInterceptRequest(v, r)
                }
                val v = web(client)
                posts[key] = v
                v.settings.userAgentString = desktopAgent(ctx)
                val d = ctx.resources.displayMetrics.density
                v.layout(0, 0, (1280 * d).toInt(), (800 * d).toInt())        // 和电脑上的窗口一样宽，网页才会把作品、评论排出来
                lend(url, login)
                WebViewCompat.addDocumentStartJavaScript(v, observer, setOf("https://www.douyin.com"))
                v.loadUrl(url)
                opened = true
            }
            done.countDown()
        }
        if (done.await(5, TimeUnit.SECONDS) && opened) return true
        closePosts(key)
        return false
    }

    fun readPosts(key: String, script: String): String {
        val done = CountDownLatch(1)
        var answer = ""
        main.post {
            val v = posts[key]
            if (v == null) done.countDown() else runCatching {
                v.evaluateJavascript(script) {
                    answer = runCatching { JSONTokener(it).nextValue() as? String }.getOrNull().orEmpty()
                    done.countDown()
                }
            }.onFailure { done.countDown() }
        }
        return if (done.await(3, TimeUnit.SECONDS)) answer else ""
    }

    /** 在网页里用手指点一下。[x]、[y]：从左到右、从上到下的几分之几。抖音只理真的点击，用脚本点的不理 */
    fun pressPosts(key: String, x: Double, y: Double) {
        val down = SystemClock.uptimeMillis()
        fun touch(action: Int) = posts[key]?.let { v ->
            val e = MotionEvent.obtain(down, SystemClock.uptimeMillis(), action, (x * v.width).toFloat(), (y * v.height).toFloat(), 0)
            e.source = InputDevice.SOURCE_TOUCHSCREEN
            v.dispatchTouchEvent(e)
            e.recycle()
        }
        main.post { touch(MotionEvent.ACTION_DOWN) }
        main.postDelayed({ touch(MotionEvent.ACTION_UP) }, 90)
    }

    fun closePosts(key: String) {
        main.post { posts.remove(key)?.let { v -> runCatching { v.stopLoading(); v.destroy() } } }
    }

    /** 导入的登录只有软件里存着，网页组件还不知道，放进去。一行一条，第一条是表示登录的：
     *  网页组件里已经是同一个登录（在 App 里登录的、上次放过的），就不动，那边的更新 */
    private fun lend(url: String, login: String) {
        val rows = login.split('\n').filter { it.isNotEmpty() }
        val jar = CookieManager.getInstance()
        if (rows.isEmpty() || rows[0].substringBefore(';') in jar.getCookie(url).orEmpty().split("; ")) return
        rows.forEach { jar.setCookie(url, it) }
    }

    /** 评论里的图另存成 JPG：苹果手机拍的（HEIC）网页认不出来，太大的缩小一点。[width]：比这宽的缩到这么宽，0 = 不缩。解不开返回 false */
    fun toJpeg(src: String, dest: String, width: Int): Boolean = synchronized(painting) {        // 一次一张：几张大图一起解开很占内存
        runCatching {
            val bmp = ImageDecoder.decodeBitmap(ImageDecoder.createSource(File(src))) { d, info, _ ->
                d.allocator = ImageDecoder.ALLOCATOR_SOFTWARE
                if (width in 1 until info.size.width) d.setTargetSize(width, maxOf(1, info.size.height * width / info.size.width))
            }
            File(dest).outputStream().use { bmp.compress(Bitmap.CompressFormat.JPEG, if (width > 0) 85 else 95, it) }.also { bmp.recycle() }
        }.getOrElse {
            Log.i("VideoDL", "评论里的一张图没有转成 JPG（${it.javaClass.simpleName}）")
            false
        }
    }

    /** 打开 url（电脑版网页），等源码里 marks（一行一段）都有了就返回源码；timeoutMs 内没有返回空的。一次只开一个。 */
    @JvmOverloads       // Python 那边只传前两个
    @Synchronized
    fun fetch(url: String, marks: String, timeoutMs: Long = 12_000): String {
        val want = marks.split('\n').filter { it.isNotEmpty() }
        val done = CountDownLatch(1)
        var html = ""
        var view: WebView? = null
        val t0 = System.currentTimeMillis()
        /** 不等整个网页加载完：数据就在源码里，边加载边看 */
        val look = object : Runnable {
            override fun run() {
                view?.evaluateJavascript("document.documentElement ? document.documentElement.outerHTML : ''") { res ->
                    val src = runCatching { JSONTokener(res).nextValue() as? String }.getOrNull().orEmpty()
                    if (want.all { it in src }) {
                        html = src
                        done.countDown()
                    } else if (view != null) main.postDelayed(this, 400)
                }
            }
        }
        main.post {
            runCatching {
                view = open(url)
                main.postDelayed(look, 600)
            }.onFailure {          // 系统没有网页组件、正在更新
                Log.w("VideoDL", "网页组件用不了", it)
                done.countDown()
            }
        }
        done.await(timeoutMs, TimeUnit.MILLISECONDS)
        main.post {
            main.removeCallbacks(look)
            val v = view
            view = null
            runCatching { v?.run { stopLoading(); destroy() } }
        }
        Log.i("VideoDL", "后台打开网页：${if (html.isEmpty()) "没有拿到" else "${html.length} 字"}，${System.currentTimeMillis() - t0} 毫秒")
        return html
    }

    /** 后台打开网页、自动播放，看它去请求哪些视频地址。视频只记下地址、不真的下载：不费流量，也不会出声。
     *  play：自动播放用的脚本（sniffer.AUTOPLAY_JS）。返回 {title, url, html, ua, drm, hits: [{url, referer}]}，打不开时是空的。 */
    @JvmOverloads
    fun watch(url: String, play: String, timeoutMs: Long = 25_000, note: ParseNote? = null): String {
        fun stopped() = note?.show("正在从网页里找视频…") == false
        while (!hunting.tryLock(200, TimeUnit.MILLISECONDS)) if (stopped()) return "{}"
        try {
            if (stopped()) return "{}"
            return watchPage(url, play, timeoutMs, ::stopped)
        } finally {
            watching = ""
            hunting.unlock()
        }
    }

    private fun watchPage(url: String, play: String, timeoutMs: Long, stopped: () -> Boolean): String {
        val found = Hunter()
        val done = CountDownLatch(1)
        var view: WebView? = null
        var out = ""
        val t0 = System.currentTimeMillis()
        watching = url
        /** 最后看一眼网页：播放器运行以后，<video> 的地址有时就写在里面 */
        fun finish(v: WebView) = v.evaluateJavascript("JSON.stringify({title: document.title, url: location.href, html: " +
            "(document.documentElement ? document.documentElement.outerHTML : '').slice(0, 3000000)})") { res ->
            out = runCatching { JSONTokener(res).nextValue() as? String }.getOrNull().orEmpty()
            done.countDown()
        }
        val look = object : Runnable {
            override fun run() {
                val v = view ?: return
                val now = System.currentTimeMillis()
                // 广告、预览和音频不能让查找提前结束。正片出现后再等一会儿，收齐其他清晰度。
                if (now - t0 >= timeoutMs || found.hasVideo && now - t0 >= 8000 && now - found.last >= 6000) return finish(v)
                v.evaluateJavascript(play, null)
                main.postDelayed(this, 1500)
            }
        }
        main.post {
            runCatching {
                view = web(found).also { v ->
                    v.layout(0, 0, 1280, 800)           // 没有显示在屏幕上：给它一个窗口大小，不然有的播放器不开始
                    v.settings.mediaPlaybackRequiresUserGesture = false
                    if (WebViewFeature.isFeatureSupported(WebViewFeature.MUTE_AUDIO)) WebViewCompat.setAudioMuted(v, true)
                    if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT))        // 播放器常常在别的网站的框架里
                        WebViewCompat.addDocumentStartJavaScript(v, "(() => { let n = 0; const t = setInterval(() => { $play; if (++n > 15) clearInterval(t) }, 1500) })()", setOf("*"))
                    v.loadUrl(url)
                }
                main.postDelayed(look, 2500)
            }.onFailure {
                Log.w("VideoDL", "网页组件用不了", it)
                done.countDown()
            }
        }
        var cancelled = false
        while (!done.await(200, TimeUnit.MILLISECONDS)) {
            if (stopped()) {
                cancelled = true
                break
            }
            if (System.currentTimeMillis() - t0 >= timeoutMs + 2_000) break
        }
        val ua = CountDownLatch(1)
        var agent = ""
        main.post {
            main.removeCallbacks(look)
            val v = view
            view = null
            runCatching { v?.run { agent = settings.userAgentString; stopLoading(); destroy() } }
            ua.countDown()
        }
        ua.await(2, TimeUnit.SECONDS)
        if (cancelled) return "{}"
        val page = runCatching { JSONObject(out) }.getOrNull() ?: JSONObject()
        Log.i("VideoDL", "后台打开网页找视频：「${page.optString("title").take(40)}」${page.optString("html").length} 字，${found.hits.size} 个地址，${System.currentTimeMillis() - t0} 毫秒")
        return page.put("ua", agent).put("drm", found.drm).put("hits", JSONArray().apply { synchronized(found.hits) { found.hits.values.forEach { put(it) } } }).toString()
    }

    /** 看网页请求了什么。在网页组件自己的线程里被叫 */
    private class Hunter : Client() {
        val hits: MutableMap<String, JSONObject> = java.util.Collections.synchronizedMap(LinkedHashMap())
        @Volatile var hasVideo = false
        @Volatile var last = 0L
        @Volatile var drm = false

        override fun shouldInterceptRequest(v: WebView, r: WebResourceRequest): WebResourceResponse? {
            val name = r.url.path.orEmpty().lowercase().substringAfterLast('/')
            val ext = name.substringAfterLast('.', "")
            fun header(k: String) = r.requestHeaders.entries.firstOrNull { it.key.equals(k, true) }?.value.orEmpty()
            if (r.method == "POST" && LICENSE.containsMatchIn(r.url.toString())) drm = true
            if (ext in SEGMENTS) return nothing()
            // 没有后缀的视频地址：<video> 请求时总是带着 Range
            if (ext in VIDEOS || ext in AUDIO || !r.isForMainFrame && header("Range").startsWith("bytes=") && ext !in setOf("js", "css", "json")) {
                val path = r.url.path.orEmpty()
                val quality = r.url.queryParameterNames.filter { it.lowercase() in MEDIA_FIELDS }.sorted()
                    .map { it.lowercase() to r.url.getQueryParameter(it) }
                val key = "${r.url.host}$path$quality"
                synchronized(hits) {
                    if (hits.size < 60 && key !in hits) {
                        hits[key] = JSONObject().put("url", r.url.toString()).put("referer", header("Referer"))
                        if (ext !in AUDIO && !PREVIEW.containsMatchIn(path)) {
                            last = System.currentTimeMillis()
                            hasVideo = true
                        }
                    }
                }
                return nothing()
            }
            return super.shouldInterceptRequest(v, r)
        }

        /** 网页想打开别的 App（intent://、market://）：不理它 */
        override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest) = r.url.scheme !in setOf("http", "https")
    }

    /** 只要网页本身，图片、视频、字体都不下 */
    private open class Client : WebViewClient() {
        override fun shouldInterceptRequest(v: WebView, r: WebResourceRequest): WebResourceResponse? {
            val path = r.url.path.orEmpty().lowercase()
            return if (!r.isForMainFrame && SKIP.any { path.endsWith(it) }) WebResourceResponse("text/plain", "utf-8", ByteArrayInputStream(ByteArray(0))) else null
        }

        override fun onRenderProcessGone(v: WebView, d: RenderProcessGoneDetail) = true     // 网页进程崩了也别把 App 带走
    }

    private fun open(url: String): WebView = web(Client()).apply {
        // 和浏览器里的「桌面版网站」一样：手机版网页会跳到分享页，那里没有要的数据
        settings.userAgentString = desktopAgent(ctx, "Windows NT 10.0; Win64; x64")
        loadUrl(url)
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun web(client: WebViewClient): WebView = WebView(ctx).apply {
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        settings.blockNetworkImage = true
        webViewClient = client
    }

    companion object {
        /** 正在后台打开哪个网页找视频（卡片上说一声，要等一会儿） */
        var watching by mutableStateOf("")
            private set
        private val AUDIO = setOf("mp3", "m4a", "ogg", "wav", "opus")
        private val MEDIA_FIELDS = setOf("quality", "resolution", "height", "width", "bitrate", "br", "definition", "qn", "res", "codec",
            "id", "v", "vid", "video_id", "videoid", "file_id", "media_id", "episode", "asset")
        private val PREVIEW = Regex("(?:^|[/._-])(?:ads?|advert|promo|preroll|pre-roll|trailer|preview|teaser|sample|thumb)(?:[/._-]|$)", RegexOption.IGNORE_CASE)
        private val painting = Any()
        private val hunting = java.util.concurrent.locks.ReentrantLock()         // 一次只找一个网页；和上面的 fetch 不共用，抖音不用等它
        private val SKIP = listOf(".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".heic", ".mp4", ".mp3", ".m4a", ".woff", ".woff2", ".ttf")
        private val VIDEOS = setOf("m3u8", "mpd", "mp4", "m4v", "webm", "flv", "mov", "mkv")
        private val SEGMENTS = setOf("ts", "m4s", "m4f", "cmfv", "cmfa", "aac", "key", "vtt")
        private val LICENSE = Regex("widevine|playready|fairplay|/license|licen[cs]e[_-]?server|/drm[/?]|getlicense", RegexOption.IGNORE_CASE)

        /** 视频不给它：播放器报个错就停了 */
        private fun nothing() = WebResourceResponse("text/plain", "utf-8", 403, "Blocked", mapOf("Access-Control-Allow-Origin" to "*"), ByteArrayInputStream(ByteArray(0)))
    }
}
