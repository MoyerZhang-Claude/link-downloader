package com.videodl.app

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/*
 * 不靠手机系统的小函数，在电脑上就能测：gradlew :app:testDebugUnitTest（tools/release_check.py 里也有）。
 * 在这里安卓自己的接口都是空壳，调了什么也不做、返回 null / 0（build.gradle.kts 的 isReturnDefaultValues），
 * 所以存文件、界面、网络变化这些测不了，要在模拟器或手机上看。
 */

/** 一张表逐行比：错了会说是哪一行 */
private fun <A, B> table(vararg rows: Pair<A, B>, what: (A) -> B) = rows.forEach { (input, want) -> assertEquals("$input", want, what(input)) }

class StorageTest {
    @Test
    fun fileNames() = table(
        "普通的标题" to "普通的标题",
        "第1集|上:什么?" to "第1集｜上：什么？",                  // 看着一样的全角符号，和电脑版一致
        "a/b\\c*d\"e<f>g\r\nh\ti" to "a b c d e f g h i",        // 文件名里不能有的
        "  两头  和中间的   空格 " to "两头 和中间的 空格",
        "..hidden.." to "hidden",                                // 点开头的是隐藏文件
        "" to "video", " . " to "video", "/*<>" to "video",
        "a".repeat(100) to "a".repeat(80),
        "a".repeat(78) + "😀" to "a".repeat(78) + "😀",           // 一个表情占两位：正好放得下
        "a".repeat(79) + "😀" to "a".repeat(79),                  // 只放得下一半：整个不要，不留半个
        "字".repeat(100) to "字".repeat(50),                      // 汉字占 3 个字节，后面还要接别的，见 longestNames
        "字".repeat(48) + "ab😀了" to "字".repeat(48) + "ab😀",    // 正好 150 个字节
        "字".repeat(49) + "😀" to "字".repeat(49),
        "字".repeat(49) + " 😀" to "字".repeat(49),
        // B站 分P：号接在标题最后，截的是主标题
        "字".repeat(60) + " p12 第12讲 变量" to "字".repeat(43) + " p12 第12讲 变量",
        "字".repeat(60) + " p12 " + "讲".repeat(60) to "字".repeat(37) + " p12 " + "讲".repeat(11),
        "字".repeat(60) + " p120" to "字".repeat(48) + " p120",
        "课程 p12 " + "讲".repeat(60) to "课程 p12 " + "讲".repeat(46),              // 号截不掉的，照旧从后面截
        "手机 p40 " + "字".repeat(60) + " p03" to "手机 p40 " + "字".repeat(45) + " p03",
    ) { Storage.safeName(it) }

    /** 一套 40 个分P 存进同一个文件夹：名字各不相同，都看得出第几 P。重名超过 32 个系统就不给存了 */
    @Test
    fun courseParts() {
        for (n in 30..80) {
            val names = (1..40).map { Storage.safeName("字".repeat(n) + " p%02d 第%d讲 课程介绍".format(it, it)) }
            assertEquals("主标题 $n 个字", 40, names.toSet().size)
            names.forEachIndexed { i, name -> assertTrue(name, " p%02d".format(i + 1) in name && name.toByteArray().size <= 150) }
        }
    }

    /** 同一个名字存 60 次。[hidden]：看不见的老文件，占着名字，查不出来 */
    private fun save60(name: String, hidden: Set<String> = emptySet()): List<String> {
        val files = hidden.toMutableSet()
        val mine = mutableListOf<String>()
        repeat(60) {
            mine += Storage.numbered(name, { it in mine }) { want ->          // 系统的办法：重名加「 (1)」，加到 31 为止
                val dot = want.lastIndexOf('.').takeIf { it > 0 } ?: want.length
                ((0..31).map { if (it == 0) want else "${want.take(dot)} ($it)${want.drop(dot)}" }.firstOrNull { it !in files }
                    ?: throw IllegalStateException("Failed to build unique file: /storage/x")).also { files += it }
            }
        }
        return mine
    }

    /** 重名的超过 32 个，系统不给存了，自己接着编号：Instagram 上同一个作者的视频常常全叫一个名字 */
    @Test
    fun manySameNames() {
        for ((name, last) in listOf("Video by 甲 [1080P].mp4" to "Video by 甲 [1080P] (59).mp4", "没有扩展名" to "没有扩展名 (59)")) {
            val names = save60(name)
            assertEquals(60, names.toSet().size)
            assertEquals(listOf(name, last), listOf(names.first(), names.last()))
        }
        // 卸载重装过：老文件还占着名字
        val old = (0..40).map { if (it == 0) "a.mp4" else "a ($it).mp4" }.toSet()
        save60("a.mp4", old).let { assertEquals(60, (it - old).toSet().size) }
        // 别的毛病照旧报，也不反复试
        var asked = 0
        val why = runCatching { Storage.numbered("a.mp4", { false }) { asked++; throw IllegalArgumentException("not allowed") } }.exceptionOrNull()
        assertEquals(1 to "not allowed", asked to why?.message)
        val full = runCatching { Storage.numbered("a.mp4", { false }) { asked++; error("Failed to create unique file") } }.exceptionOrNull()
        assertEquals(12 to "Failed to create unique file", asked to full?.message)
    }

    /** 标题再长，后面该接的全接上（怎么接见 DownloadRepo），再加系统写的时候临时放在前面的「.pending-10 位数字-」，也不超过 255 个字节 */
    @Test
    fun longestNames() {
        for (long in listOf("字".repeat(100), "字".repeat(80) + " p120 " + "讲".repeat(80))) longestNames(Storage.safeName(long))
    }

    private fun longestNames(title: String) {
        val whole = "$title [杜比视界4K60帧] [弹幕版] (1)"              // 第二次下的：系统加了「 (1)」，字幕、弹幕跟着它叫
        val clip = "$title [1080P高码率60帧] [片段 ${Clip.label(36000.0)}-${Clip.label(45296.0)}] [弹幕版] (1)"        // 片段没有字幕
        for (name in listOf("$whole.mp4", Storage.subtitleFile(whole, "zh-Hans-orig", "srt").first.replace(".srt", " (1).srt"),
            "$clip.mp4", "$clip (1).xml", "$title [封面] (1).jpg"))
            for (n in listOf(name, name.replace("(1)", "(99)")))            // 重名超过 32 个的，号是自己编的，多一位
                assertTrue("$n 太长", ".pending-1799999999-$n".toByteArray().size <= 255)
        for (base in listOf(whole, clip, clip.replace("(1)", "(99)"))) {
            val cover = Storage.coverName(base)
            assertTrue(cover.startsWith(base))
            assertTrue("$cover 太长", ".pending-1799999999-$cover (99).jpg".toByteArray().size <= 255)
        }
    }

    @Test
    fun subtitleNames() {
        // 歌词和歌同名，播放器才找得到；字幕照旧带上语言
        assertEquals("歌名 - 歌手 [AAC].lrc" to "application/octet-stream", Storage.subtitleFile("歌名 - 歌手 [AAC]", "歌词", "lrc"))
        assertEquals("标题.zh-CN.srt" to "application/x-subrip", Storage.subtitleFile("标题", "zh-CN", "srt"))
        assertEquals("标题.en.vtt" to "application/octet-stream", Storage.subtitleFile("标题", "en", "vtt"))      // 真机上是 text/vtt；报成 srt 会存成「.vtt.srt」
    }

    @Test
    fun coverFollowsSavedName() {
        assertEquals("课程 [720P] (1) [封面]", Storage.coverName("课程 [720P] (1)"))
        val longName = "字".repeat(72) + " (99)"
        assertEquals(longName, Storage.coverName(longName))
    }

    @Test
    fun whereFilesGo() {
        for (location in listOf("download", "movies", "tree")) {
            val tree = if (location == "tree") "内部存储/收藏" else null
            val root = tree ?: "下载/链接解析下载器"
            val video = Storage.mediaTarget(location, "video", "webm")
            assertEquals("video/webm", video.mime)
            assertEquals(location == "movies", video.movies)
            assertEquals(if (video.movies) "影片/链接解析下载器" else root, video.describe(tree))
            val audio = Storage.mediaTarget(location, "audio", "WebM")
            assertEquals("audio/webm", audio.mime)
            assertTrue(!audio.movies)
            assertEquals("音频", audio.subfolder)
            assertEquals("$root/音频", audio.describe(tree))
            assertEquals("$root/音频", Storage.mediaTarget(location, "audio", "m4a").describe(tree))
            for (ext in listOf("txt", "epub")) {
                val novel = Storage.mediaTarget(location, "text", ext)
                assertEquals("小说", novel.subfolder)
                assertEquals("$root/小说", novel.describe(tree))
            }
        }
    }

    @Test
    fun mediaKindsAndFallbacks() {
        assertEquals("audio/mp4", Storage.mediaTarget("movies", "audio", "mp4").mime)
        assertEquals("application/epub+zip", Storage.mediaTarget("tree", "text", "EPUB").mime)
        assertEquals("下载/链接解析下载器/音频", Storage.mediaTarget("tree", "audio", "mp3").describe(null))
        assertEquals("下载/链接解析下载器/小说", Storage.mediaTarget("tree", "text", "txt").describe(null))
        assertEquals("下载/链接解析下载器/音频", Storage.mediaTarget("movies", "", "m4a").describe(null))
        assertEquals("相册「链接解析下载器」", Storage.mediaTarget("movies", "video", "gif").describe(null))
        assertEquals("内部存储/收藏", Storage.mediaTarget("tree", "video", "gif").describe("内部存储/收藏"))
    }

    @Test
    fun shorterLimit() {
        assertEquals("一二三", Storage.safeName("一二三四五", 3))
        assertEquals("一二", Storage.safeName("一二😀四五", 3))
        val name = "字".repeat(80) + " [1080P].mp4"                // 已经存在手机里的文件，上传前复制一份：名字照旧，扩展名不能丢
        assertEquals(name, Storage.safeName(name, 120, 255))
    }
}

class CookieLineTest {
    @Test
    fun pairs() = table(
        "a=1; b=x=y ;c=" to mapOf("a" to "1", "b" to "x=y", "c" to ""),
        "a=1; Abc-123; b=2" to mapOf("a" to "1", "Abc-123" to null, "b" to "2"),        // 没有名字的，只有内容
        "=x; ; " to emptyMap(),
        null to emptyMap(),
    ) { cookiePairs(it) }
}

/** 评论：链接是哪个网站的、同一个作品记成同一个名字。和电脑版 tools/offline/comments.py 的 test_links 一样 */
class CommentLinkTest {
    @Test
    fun links() = table(
        "https://www.douyin.com/video/812" to ("douyin" to "dy:812"),
        "https://www.douyin.com/note/812?x=1" to ("douyin" to "dy:812"),
        "https://www.iesdouyin.com/share/video/812/?a=b" to ("douyin" to "dy:812"),
        "https://m.douyin.com/share/slides/812" to ("douyin" to "dy:812"),
        "https://www.douyin.com/user/abc?modal_id=812" to ("douyin" to "dy:812"),
        "https://www.douyin.com/jingxuan?a=1&modal_id=812" to ("douyin" to "dy:812"),
        "https://v.douyin.com/a-B_1/" to ("douyin" to "https://v.douyin.com/a-B_1/"),
        "https://www.douyin.com/user/abc" to ("" to "https://www.douyin.com/user/abc"),
        "https://www.douyin.com/collection/812" to ("" to "https://www.douyin.com/collection/812"),
        "https://live.douyin.com/812" to ("" to "https://live.douyin.com/812"),
        "https://qishui.douyin.com/s/abc/" to ("" to "https://qishui.douyin.com/s/abc/"),
        "https://www.bilibili.com/video/av12" to ("bili" to "bili:av12"),
        "https://www.bilibili.com/bangumi/play/ep12" to ("bili" to "bili:ep12"),
        "https://m.bilibili.com/zh-Hans/bangumi/play/ep12" to ("bili" to "bili:ep12"),
        "https://www.bilibili.com/cheese/play/ep12" to ("" to "bili:ep12"),     // 课程的编号是另一套，抓不了
        "https://example.org/podcast/ep12-title" to ("" to "bili:ep12"),        // 别的网站的网址里也会有这样的字
        "https://example.org/av12/" to ("" to "bili:av12"),
        "https://www.bilibili.com/s/video/av12" to ("bili" to "bili:av12"),
        "https://youtu.be/abcdefghi_1" to ("youtube" to "yt:abcdefghi_1"),
    ) { commentPlatform(it) to commentKey(it) }
}

/** 「抓取评论」窗口里，照着抓的情况该说什么 */
class CommentJobTest {
    private fun job(url: String) = CommentJob(url, "", 0)
    private val douyin = "https://www.douyin.com/video/812"

    /** 登录过没过期只看 Python 给的标记，不看提示里有没有「重新登录」这几个字；刚登录好的不再给按钮 */
    @Test
    fun login() {
        fun note(need: Boolean, saved: Boolean, signedIn: Boolean = false) = job(douyin).run {
            error = if (need) "" else "多半是登录过期了，重新登录一次"
            needLogin = need
            this.signedIn = signedIn
            loginNote(saved)
        }
        assertEquals("登录抖音", note(need = false, saved = false)?.second)            // 没登录过：抓之前就说
        assertEquals("登录抖音", note(need = true, saved = false)?.second)
        assertEquals("重新登录", note(need = true, saved = true)?.second)
        assertEquals(null, note(need = false, saved = true))                         // 登录好好的
        for (saved in listOf(true, false)) {                                         // 登录列表可能还没来得及刷新
            assertEquals("登录好了，再抓一次。" to "", note(need = true, saved = saved, signedIn = true))
            assertEquals("登录好了，可以抓了。" to "", note(need = false, saved = saved, signedIn = true))
        }
        assertEquals(null, job("https://www.bilibili.com/video/av12").apply { needLogin = true }.loginNote(false))
    }

    /** 用移动数据时，只有要下图片的才先问。YouTube 的评论没有图片 */
    @Test
    fun pictures() = table(
        ("https://www.bilibili.com/video/av12" to true) to true,
        ("https://www.bilibili.com/video/av12" to false) to false,
        (douyin to true) to true,
        ("https://youtu.be/abcdefghi_1" to true) to false,
    ) { (url, images) -> job(url).hasPics(CommentOpts(images = images)) }

    /** 存储满了要直说，和 Python 那边写网页时满了说的一样（tools/offline/comments.py 的 test_phone_is_full） */
    @Test
    fun saving() = table(
        java.io.IOException("write failed: ENOSPC (No space left on device)") to "手机的存储空间不够，清理一些空间再试",
        IllegalStateException("未能完成文件保存") to "保存文件失败：未能完成文件保存",
        null to "保存文件失败：",
    ) { saveError(it) }

    /** 下视频时也一样，别的错照原样说 */
    @Test
    fun full() = table(
        java.io.IOException("write failed: ENOSPC (No space left on device)") to "手机的存储空间不够，清理一些空间再试",
        java.io.IOException("write failed: EIO (I/O error)") to null,
        java.io.IOException() to null,
    ) { storageFull(it) }

    /** 图片没存成也不当没事 */
    @Test
    fun lostPictures() = table(
        emptyList<Throwable>() to emptyList(),
        List(3) { java.io.IOException("write failed: ENOSPC (No space left on device)") } to listOf("有 3 张图片没能存进「图片」文件夹：手机的存储空间不够"),
        listOf(IllegalStateException("未能完成文件保存")) to listOf("有 1 张图片没能存进「图片」文件夹：未能完成文件保存"),
    ) { picsNote(it) }
}

/** 登录页要不要像「桌面版网站」那样打开：只有抖音 */
class LoginSiteTest {
    @Test
    fun desktopOnes() {
        assertEquals(listOf(DOUYIN), LOGIN_SITES.filter { it.desktop })
        assertEquals(LOGIN_SITES.size, LOGIN_SITES.map { it.key }.toSet().size)
    }
}

/** 「仅音频」开着时默认选哪一个 */
class PickAudioTest {
    private fun opt(kind: String, tag: String) = QualityOpt("$kind $tag", tag, kind, 0, 0, 1)

    @Test
    fun picks() = table(
        // B站、YouTube：有单独的音轨。无损、杜比排在前面，默认要普通音轨里最好的那条（标着「音频」）
        listOf(opt("video", "1080P"), opt("video", "720P"), opt("audio", "FLAC"), opt("audio", "音频"), opt("audio", "AAC64k")) to 3,
        // 抖音这类只有合在一起的视频：列表里是「提取 M4A」
        listOf(opt("video", "1080p"), opt("audio", "音频")) to 1,
        // 只有别的音轨（没标「音频」的）：第一条
        listOf(opt("video", "1080p"), opt("audio", "Opus128k"), opt("audio", "AAC64k")) to 1,
        // 没有声音可选：不动
        listOf(opt("video", "1080p"), opt("video", "720p")) to 0,
        // X 的动图、图文帖（背景音乐也列在里面）：不动
        listOf(opt("image", "GIF"), opt("video", "MP4")) to 0,
        listOf(opt("gallery", "图文"), opt("audio", "音频")) to 0,
        emptyList<QualityOpt>() to 0,
    ) { pickAudio(it) }
}

class ClipTest {
    /** 写进文件名的：和电脑版 app/clip.py 的 label 一样（那边的测试用的也是这几个数） */
    @Test
    fun inFileNames() = table(0.0 to "0m00s", 83.0 to "1m23s", 125.7 to "2m05s", 3599.9 to "59m59s", 3600.0 to "1h00m00s",
        3723.0 to "1h02m03s", 36_000.0 to "10h00m00s") { Clip.label(it) }

    @Test
    fun onScreen() = table(0.0 to "0:00", 83.0 to "1:23", 125.7 to "2:05", 3599.9 to "59:59", 3600.0 to "1:00:00",
        3723.0 to "1:02:03") { Clip.clock(it) }
}

class SizeTest {
    @Test
    fun sizes() = table(-1L to "", 0L to "", 1L to "1 B", 1023L to "1023 B", 1024L to "1 KB", 1_048_575L to "1024 KB",
        1_048_576L to "1.0 MB", 5_452_595L to "5.2 MB", 1_073_741_824L to "1.00 GB", 5_000_000_000L to "4.66 GB") { fmtSize(it) }
}

class AppUpdateTest {
    /** a 比 b 新吗 */
    @Test
    fun newer() = table(
        ("2.9.8-preview.1" to "2.9.7") to true, ("2.9.7" to "2.9.8-preview.1") to false,
        ("2.9.8" to "2.9.8-preview.1") to true, ("2.9.8-preview.1" to "2.9.8") to false,
        ("2.9.8-preview.10" to "2.9.8-preview.2") to true, ("2.9.8-preview.1" to "2.9.8-preview.1") to false,
        ("2.9.0" to "2.8.1") to true, ("2.8.1" to "2.9.0") to false, ("2.9.0" to "2.9.0") to false,
        ("2.10.0" to "2.9.0") to true, ("2.9.0" to "2.10.0") to false,            // 按数字比，不是按字母比
        ("2.8.1" to "2.8") to true, ("2.8" to "2.8.1") to false, ("2.8.0" to "2.8") to false,
        ("3" to "2.9.9") to true, ("2.9.0" to "") to true,                        // 读不到现在的版本号：当作有新的
    ) { (a, b) -> AppUpdate.newer(a, b) }
}

class PanModelTest {
    /** 整条网址是不是网盘分享、磁力、种子：是的交给网盘引擎，不是的去解析视频 */
    @Test
    fun panUrls() = table(
        "https://pan.baidu.com/s/1abcDEF" to true, "https://pan.baidu.com/s/1abc?pwd=abcd" to true, "http://yun.baidu.com/s/1abc" to true,
        "https://pan.baidu.com/share/init?surl=abc" to true, "https://pan.baidu.com/p/s/1abc" to true, "https://pan.baidu.com/wap/init?surl=a" to true,
        "https://pan.quark.cn/s/abc123" to true, "HTTPS://PAN.QUARK.CN/S/ABC" to true,
        "https://www.123pan.com/s/abc-def" to true, "https://123pan.cn/s/a" to true, "https://123684.com/s/abc-def" to true,
        "https://www.123865.com/s/a" to true, "https://www.123912.com/s/a" to true, "https://123592.com/s/a" to true,
        "https://1812345678.share.123pan.cn/123pan/abc" to true,
        "https://mega.nz/file/abc#key" to true, "https://mega.co.nz/#!abc" to true, "https://mega.io/file/abc" to true,
        "https://mypikpak.com/s/VNabc" to true, "https://www.mypikpak.net/s/VNabc" to true,
        "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567" to true,
        "https://example.com/a/b.torrent" to true, "https://example.com/b.torrent?x=1" to true,
        // 网盘自己的别的页面、别的网站
        "https://pan.baidu.com/disk/main" to false, "https://pan.quark.cn/list" to false, "https://www.123pan.com/Downloads" to false,
        "https://www.bilibili.com/video/BV1xx411c7mD" to false, "https://www.youtube.com/watch?v=abc" to false,
        "https://example.com/b.torrent.html" to false, "https://example.com/?f=b.torrent" to false,
        "https://example.com/?to=https://pan.quark.cn/s/abc" to false,            // 网盘链接只是别的网址里的一截
        "pan.quark.cn/s/abc" to false, "看看这个 https://pan.quark.cn/s/abc" to false, "" to false,
    ) { PanModel.isPanUrl(it) }

    /** 一段文字里像不像有网盘的链接：没写 https 的也算。宽一点没关系，到底有没有、是哪几个由引擎再认一遍（所以只写了个文件名的「种子.torrent」也算） */
    @Test
    fun panText() = table(
        "看看这个 https://pan.quark.cn/s/abc 提取码 abcd" to true, "pan.baidu.com/s/1abc" to true, "yun.baidu.com/s/1abc" to true,
        "123pan.com/s/a" to true, "123pan.cn/s/a" to true, "123684.com/s/a" to true, "123865.com/s/a" to true, "123912.com/s/a" to true,
        "123592.com/s/a" to true, "mega.nz/file/a" to true, "mega.co.nz/#!a" to true, "mega.io/file/a" to true,
        "mypikpak.com/s/a" to true, "mypikpak.net/s/a" to true, "种子在这 magnet:?xt=urn:btih:abc" to true, "种子.torrent" to true,
        "https://www.bilibili.com/video/BV1xx411c7mD" to false, "今天吃什么" to false, "" to false,
    ) { PanModel.hasPanLink(it) }
}

class NetGuardTest {
    /** 流量保护拦不拦：设置「用移动数据时」，在不在用流量，这段时间里选过「继续用流量下载」没有 */
    private val cases = arrayOf(
        Triple("ask", false, false) to false, Triple("ask", false, true) to false,
        Triple("ask", true, false) to true, Triple("ask", true, true) to false,
        Triple("continue", false, false) to false, Triple("continue", false, true) to false,
        Triple("continue", true, false) to false, Triple("continue", true, true) to false,
        Triple("wifi", false, false) to false, Triple("wifi", false, true) to false,
        Triple("wifi", true, false) to true, Triple("wifi", true, true) to true,          // 只用 Wi-Fi：选过「继续」也照样拦新加的
        Triple("没见过的值", true, false) to true,                                          // 设置坏了：先问，不偷跑流量
    )

    @Test
    fun rule() = table(*cases) { (mode, metered, allowed) -> NetGuard.blocks(mode, metered, allowed) }

    /** 软件里问的是 blocked，它自己去读那三个状态。后两个都是「是 / 否」，传反了编译器不会说，所以真的设好了再问一遍 */
    @Test
    fun blocked() = table(*cases) { (mode, metered, allowed) ->
        set("setMode", mode)
        set("setMetered", metered)
        set("setAllowMetered", allowed)
        NetGuard.blocked
    }

    /** 这三个状态外面改不了（private set），测试里绕过去 */
    private fun set(how: String, value: Any) =
        NetGuard::class.java.declaredMethods.first { it.name == how }.apply { isAccessible = true }.invoke(NetGuard, value)
}

class PickByResTest {
    private fun opts(vararg o: Pair<String, Int>) = o.map { (kind, res) -> QualityOpt("", "", kind, 0, res, 1) }

    @Test
    fun previewIsNotAnAutomaticAlternative() {
        val options = qualityOptions(org.json.JSONObject("""{"options":[
            {"label":"原画","tag":"原画","kind":"video","choice":"Source"},
            {"label":"540p","tag":"540p","kind":"video","choice":"540","res":540},
            {"label":"预览","tag":"预览","kind":"video","choice":"preview","preview":true}
        ]}"""))
        table(0 to 0, 720 to 1, 540 to 1, 360 to 1) { pickByRes(options, it) }
        assertEquals(0, pickByRes(listOf(options[0], options[2]), 720))
        assertEquals(0, pickByRes(listOf(options[2]), 720))
    }

    /** 批量下载「统一选 1080P」时，每个视频选列表里的第几个：不超过它的里面最高的 */
    @Test
    fun picks() {
        val full = opts("video" to 2160, "video" to 1080, "video" to 720, "video" to 360, "audio" to 0)
        table(0 to 0, -1 to 0, 2160 to 0, 4320 to 0, 1440 to 1, 1080 to 1, 1079 to 2, 720 to 2, 480 to 3,
            240 to 3) { pickByRes(full, it) }                                              // 240：都比它高，选最低的视频，不选音频
    }

    @Test
    fun oddLists() {
        assertEquals("什么都没有", 0, pickByRes(emptyList(), 1080))
        assertEquals("只有音频", 0, pickByRes(opts("audio" to 0), 1080))
        assertEquals("动图、图文：默认的存法", 0, pickByRes(opts("image" to 0, "video" to 720), 720))
        assertEquals("网站没说多高的，不当成合适的", 1, pickByRes(opts("video" to 0, "video" to 720), 1080))
    }
}
