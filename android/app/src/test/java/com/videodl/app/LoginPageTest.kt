package com.videodl.app

import android.net.http.SslError
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class LoginPageTest {
    // ------------------------------------------------------------ 手指

    private val pull = PullGesture(slop = 20f)

    @Test fun pullsOnlyAfterTheEngineSaysTheTopIsReached() {
        pull.down(100f, 100f, atTop = true)
        assertEquals(0f, pull.move(100f, 200f, atTop = true))
        pull.reachedTop()
        assertEquals(60f, pull.move(105f, 260f, atTop = true))
        assertEquals(40f, pull.move(105f, 300f, atTop = true))
        assertTrue(pull.end())
        assertFalse(pull.end())
    }

    /** 弹窗、协议正文在网页里面自己滚：整页一直在顶上，内核不会说到顶了 */
    @Test fun scrollingInsideTheWebPageNeverPulls() {
        pull.down(100f, 100f, atTop = true)
        for (y in 120..700 step 20) assertEquals(0f, pull.move(100f, y.toFloat(), atTop = true))
        assertFalse(pull.end())
    }

    @Test fun startingInTheMiddleOfThePageDoesNotCount() {
        pull.down(100f, 100f, atTop = false)
        pull.move(100f, 300f, atTop = true)
        pull.reachedTop()
        assertEquals(0f, pull.move(100f, 600f, atTop = true))
        assertFalse(pull.end())
    }

    @Test fun draggingASliderNeverTurnsIntoAPull() {
        pull.down(100f, 100f, atTop = true)
        assertEquals(0f, pull.move(130f, 105f, atTop = true))
        pull.reachedTop()
        assertEquals(0f, pull.move(130f, 500f, atTop = true))
        assertFalse(pull.end())
        // 没先往旁边动，但是斜着的：等到明显是往下了才算
        pull.down(100f, 100f, atTop = true)
        pull.move(180f, 200f, atTop = true)
        pull.reachedTop()
        assertEquals(0f, pull.move(180f, 210f, atTop = true))
        pull.reachedTop()
        assertEquals(0f, pull.move(180f, 240f, atTop = true))
        pull.reachedTop()
        assertEquals(10f, pull.move(180f, 250f, atTop = true))
    }

    @Test fun anythingUnusualTakesThePullBack() {
        fun pulling() {
            pull.down(100f, 100f, atTop = true)
            pull.move(100f, 150f, atTop = true)
            pull.reachedTop()
            assertEquals(50f, pull.move(100f, 200f, atTop = true))
        }
        pulling()
        assertEquals("推回去", -30f, pull.move(100f, 170f, atTop = true))
        assertEquals("不会推过头", -20f, pull.move(100f, 120f, atTop = true))
        assertTrue(pull.end())
        pulling()
        assertEquals("第二根手指、被系统拿走", -50f, pull.cancel())
        assertEquals(0f, pull.move(100f, 400f, atTop = true))
        assertFalse(pull.end())
        pulling()
        assertEquals("歪到一边", -50f, pull.move(260f, 200f, atTop = true))
        assertFalse(pull.end())
        pulling()
        assertEquals("网页滚起来了", -50f, pull.move(100f, 210f, atTop = false))
        assertFalse(pull.end())
    }

    @Test fun lateOrTinyReportsAreIgnored() {
        pull.down(100f, 100f, atTop = true)
        pull.reachedTop()                                   // 上一次甩动的余波
        assertEquals(0f, pull.move(100f, 115f, atTop = true))
        pull.reachedTop()                                   // 手指还没怎么动
        assertEquals(0f, pull.move(100f, 118f, atTop = true))
        pull.end()
        pull.reachedTop()                                   // 松手以后才到
        assertFalse(pull.end())
    }

    @Test fun tapsAndSidewaysDragsMayHaveFilledSomething() {
        fun acted(vararg way: Pair<Float, Float>): Boolean {
            pull.down(100f, 100f, atTop = true)
            for ((x, y) in way) pull.move(x, y, atTop = true)
            pull.end()
            return pull.acted
        }
        assertTrue("点一下", acted())
        assertTrue("手抖", acted(103f to 110f))
        assertTrue("滑块", acted(200f to 110f, 300f to 150f))
        assertFalse("往下拉", acted(105f to 200f, 110f to 400f))
        assertFalse("拉下来又推回去", acted(105f to 400f, 100f to 100f))
        assertFalse("往上划", acted(110f to 10f))
    }

    // ------------------------------------------------------------ 打开到哪一步了

    private val start = "https://x.com/i/flow/login"
    private val load = PageLoad(start)
    private val closed = LoadFailure(start, "net::ERR_CONNECTION_CLOSED")

    private fun opens(url: String = start, page: PageLoad = load) = page.run { started(url); committed(); shown(); finished() }

    /** 系统的顺序：先说出错，再说加载完了，最后它的错误页也「显示出来了」 */
    private fun breaks(why: LoadFailure = closed, page: PageLoad = load) = page.run { started(why.url); failed(why); finished(); committed(); shown() }

    @Test fun theSystemErrorPageIsNotMistakenForSuccess() {
        breaks()
        assertEquals(closed, load.failure)
        assertFalse(load.busy)
        assertTrue(load.blank)
    }

    @Test fun reloadingKeepsTheNoticeUntilThePageReallyAppears() {
        breaks()
        load.asked()
        assertTrue(load.busy)
        load.started(start)
        load.committed()
        assertEquals(closed, load.failure)
        load.shown()
        assertNull(load.failure)
        assertFalse(load.busy)
        assertFalse(load.blank)
        breaks()
        assertNotNull(load.failure)
        load.asked()
        breaks(LoadFailure(start, "net::ERR_TIMED_OUT"))
        assertEquals("net::ERR_TIMED_OUT", load.failure?.code)
        assertFalse(load.busy)
    }

    /** 转了太久又拉一次：前一次被打断时也会说「加载完了」 */
    @Test fun anInterruptedLoadIsNotSuccess() {
        breaks()
        load.asked()
        load.started(start)
        load.idle()
        assertFalse(load.busy)
        load.asked()
        load.finished()
        assertTrue(load.busy)
        assertEquals(closed, load.failure)
        load.started(start)
        load.finished()                                     // 离开官网时 stopLoading
        assertFalse(load.busy)
        assertEquals(closed, load.failure)
        opens()
        assertNull(load.failure)
    }

    @Test fun goingBackFromAFailedPageRemovesTheNotice() {
        opens()
        breaks(LoadFailure("https://x.com/tos", "net::ERR_TIMED_OUT"))
        assertNotNull(load.failure)
        opens()
        assertNull(load.failure)
    }

    @Test fun asksFirstOnlyWhenSomethingMayBeLost() {
        load.acted()
        assertFalse("还是白屏", load.needsAsking)
        opens()
        assertFalse("白屏时点的不算", load.needsAsking)
        load.acted()
        load.committed()                                    // 网页自己改地址栏，还是原来那一页
        assertTrue(load.needsAsking)
        val code = "https://x.com/account/code"
        opens(code)
        assertTrue("换了一页也要问：短信验证码已经发了，正等着填", load.needsAsking)
        breaks(LoadFailure(code, "net::ERR_CONNECTION_CLOSED"))
        assertFalse("已经没有东西可丢", load.needsAsking)
        load.asked()
        opens(code)
        assertFalse("重新加载过了，还没再点", load.needsAsking)
    }

    /** 还没开始显示网页的时候只可能是主页面的：系统给的地址是规范过的，和填的不一定一字不差；也可能是转去的另一个网站 */
    @Test fun badCertificateBeforeAnythingOpensIsAlwaysThePage() {
        val bad = certError(SslError.SSL_EXPIRED)
        for ((home, url) in listOf("https://www.Example.com" to "https://www.example.com/", start to "https://login.other.test/",
                null to "https://accounts.google.com/o/oauth2")) {
            val page = PageLoad(home)
            repeat(2) {
                page.refused(url, bad)
                page.finished()                             // 拦下以后系统只会再说一次「加载完了」
                assertEquals(LoadFailure(url, bad), page.failure)
                assertFalse(page.busy)
                page.asked()
            }
        }
        opens()
        load.asked()
        load.refused("https://x.com/", bad)
        load.finished()
        assertNull("原来的网页还在，不盖住", load.failure)
        assertFalse("别再转圈", load.busy)
    }

    @Test fun badCertificateOfThePageItselfIsReported() {
        val bad = certError(SslError.SSL_UNTRUSTED)
        load.started(start)
        load.refused("https://cdn.example/style.css", bad)
        assertNull("图片、脚本的不管", load.failure)
        load.refused("$start#top", bad)
        assertEquals(LoadFailure("$start#top", "net::ERR_CERT_AUTHORITY_INVALID"), load.failure)
        opens()
        load.started("https://x.com/tos")
        load.refused("https://x.com/tos", bad)
        assertNull("原来的网页还在，不盖住", load.failure)
        assertEquals("net::ERR_CERT_COMMON_NAME_INVALID", certError(SslError.SSL_IDMISMATCH))
        assertEquals("net::ERR_CERT_DATE_INVALID", certError(SslError.SSL_EXPIRED))
        assertEquals("net::ERR_CERT_INVALID", certError(SslError.SSL_INVALID))
    }

    // ------------------------------------------------------------ 重新加载去哪里

    @Test fun reloadsInPlaceWheneverItCan() {
        opens()
        assertNull(load.target(start))
        assertNull(load.target("https://x.com/i/flow/login?step=2#code"))
        val gone = LoadFailure("https://x.com/account/access", "net::ERR_CONNECTION_CLOSED")
        breaks(gone)
        assertNull("错误页的地址就是原来要去的地址", load.target(gone.url))
        assertEquals("错误页的地址不对就重新打开", gone.url, load.target("about:blank"))
        assertEquals(gone.url, load.target(null))
    }

    @Test fun blankPageOpensTheAddressAgain() {
        assertEquals(start, load.target(null))
        load.started("https://x.com/i/redirect")
        assertEquals("https://x.com/i/redirect", load.target("https://x.com/i/redirect"))
    }

    /** 小窗口重新打开地址会丢掉 window.opener，验证完没有登录页可传 */
    @Test fun popupKeepsItsLinkToTheLoginPage() {
        val popup = PageLoad(null)
        assertNull(popup.target(null))
        val google = "https://accounts.google.com/o/oauth2"
        breaks(LoadFailure(google, "net::ERR_CONNECTION_CLOSED"), popup)
        assertEquals(google, popup.home)
        assertNull(popup.target(google))
        opens("https://accounts.google.com/v3/signin", popup)
        assertEquals(google, popup.home)
        assertNull(popup.target("https://accounts.google.com/v3/signin"))
    }

    @Test fun neverSubmitsAFormAgain() {
        opens()
        breaks(LoadFailure("https://x.com/sessions", "net::ERR_CONNECTION_CLOSED", post = true))
        assertEquals(start, load.target("https://x.com/sessions"))
    }

    @Test fun reloadNeverLeavesTheOfficialSites() {
        for ((home, allowed, inside) in listOf<Triple<String, (String) -> Boolean, String>>(
                Triple("https://drive.uc.cn/", ::isUcLoginPage, "https://drive.uc.cn/login"),
                Triple("$XUNLEI_ORIGIN/", ::isXunleiLoginPage, "https://i.xunlei.com/xluser/login"))) {
            val page = PageLoad(home, allowed)
            opens(home, page)
            assertNull(page.target(inside))
            for (url in listOf(null, "about:blank", "https://other.test/", "http://drive.uc.cn/", "http://pan.xunlei.com/"))
                assertEquals(home, page.target(url))
            breaks(LoadFailure("https://other.test/", "net::ERR_CONNECTION_CLOSED"), page)
            assertEquals(home, page.target("https://other.test/"))
        }
    }

    // ------------------------------------------------------------ 说明

    /** 加了新的网站要写清楚它在国内要不要开 VPN，不然没打开时的说明会两头都讲一遍 */
    @Test fun everyKnownSiteSaysWhetherItNeedsVpn() {
        for (site in LOGIN_SITES) assertNotNull(site.key, needsVpn(site.key))
        assertEquals(true, needsVpn("x.com"))
        assertEquals(false, needsVpn("douyin.com"))
        assertNull(needsVpn("example.com"))
    }

    @Test fun explainsWhatToDo() {
        val code = "net::ERR_CONNECTION_CLOSED"
        for (vpn in listOf(true, false, null)) {
            assertTrue(failureText(code, vpn).startsWith("多半是网络或代理（VPN）的问题。"))
            assertTrue("连上" in failureText("net::ERR_INTERNET_DISCONNECTED", vpn))
            assertTrue("安全证书" in failureText("net::ERR_CERT_AUTHORITY_INVALID", vpn))
            assertTrue("https://" in failureText("net::ERR_CLEARTEXT_NOT_PERMITTED", vpn))
        }
        assertTrue("把本 App 也勾上" in failureText(code, true))
        assertFalse("国外" in failureText(code, false))
        assertTrue("有没有写错" in failureText("net::ERR_NAME_NOT_RESOLVED", null))
        assertFalse("有没有写错" in failureText("net::ERR_NAME_NOT_RESOLVED", true))
    }
}
