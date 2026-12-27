package com.videodl.app

import androidx.compose.ui.state.ToggleableState
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class MagnetRouteTest {
    private val hash = "12".repeat(20)
    private val url = "magnet:?xt=urn:btih:$hash&dn=example"
    private fun link(kind: String = "magnet", text: String = url) = JSONObject()
        .put("provider", "torrent").put("id", hash).put("url", text).put("extra", JSONObject().put("kind", kind))

    @Test fun preferenceOnlyChangesTheFirstPreviewOfNewBtihLinks() {
        val original = link()
        val current = PanShare(1, original, 1)
        val next = PanShare(2, original, 2, preferXunlei = true)
        assertFalse(current.cloudMagnet)
        assertEquals("xunlei", next.openLink().getString("provider"))
        assertEquals("torrent", original.getString("provider"))
        assertEquals(current.key, next.key)
        assertFalse(next.canSaveMagnet)
        assertFalse(next.readyForBatch)
        next.useCloudMagnet(false)
        assertSame(original, next.openLink())
        assertTrue(PanShare(3, link(), 3, preferXunlei = true).cloudMagnet)
        val v2 = "magnet:?xt=urn:btmh:1220" + "ab".repeat(32)
        assertTrue(PanShare(4, link(text = v2 + "&xt=urn:btih:$hash"), 4, true).cloudMagnet)
        val base32 = link(text = "magnet:?xt=urn:btih:" + "AZ27".repeat(8))
        assertTrue(PanShare(4, base32, 4, true).cloudMagnet)
        for (raw in listOf(link("url"), link("file"), link(text = v2), link(text = "magnet:?dn=no-hash"),
            link("url", "https://example.invalid/file.torrent"), link(text = url + "\nbad"),
            link().put("provider", "xunlei"), link(text = "https://pan.xunlei.com/s/test").put("provider", "xunlei"))) {
            val s = PanShare(5, raw, 5, true)
            assertFalse(s.cloudMagnet)
            assertSame(raw, s.openLink())
            assertNull(s.beginMagnetSave(false) { fail() })
        }
    }

    private fun file(id: String, parent: PanNode? = null) =
        PanNode(JSONObject().put("name", "$id.bin").put("id", id).put("size", 10), if (parent == null) 0 else 1, parent)

    private fun preview() = PanShare(1, link(), 1, true).apply {
        state = "list"
        session = "session1"
        note = "云端保留整份种子，勾选只决定本机下载"
        roots.add(file("a"))
        roots.add(file("b").also { it.state = ToggleableState.Off })
    }

    @Test fun explicitSaveAndDownloadRequiresOneReceiptAndTheSameSelection() {
        for (status in listOf("OK", "PENDING")) {
            val s = preview()
            assertFalse(s.readyForBatch)
            val request = s.beginMagnetSave(true) { fail(it) }!!
            assertEquals(listOf("a"), request.selected!!.map { it.id })
            assertFalse(s.readyForBatch)
            assertNull(s.beginMagnetSave(false) { fail() })
            assertNull(s.beginMagnetSave(true) { fail() })
            assertEquals(MagnetReceipt.DOWNLOAD, s.finishMagnetSave(request, status, EngineError("")))
            assertTrue(s.canDownload)
            assertNull(s.finishMagnetSave(request, status, EngineError("")))
            assertNull(s.beginMagnetSave(true) { fail() })
        }
    }

    @Test fun saveOnlyAndSelectionChangesNeverStartLocalDownloads() {
        val only = preview()
        val save = only.beginMagnetSave(false) { fail() }!!
        assertNull(save.selected)
        assertEquals(MagnetReceipt.SAVED, only.finishMagnetSave(save, "OK", EngineError("")))
        for (change in listOf<(PanShare) -> Unit>(
            { it.roots[0].state = ToggleableState.Off },
            { it.roots[1].state = ToggleableState.On },
            { it.roots[0] = file("replacement") },
            { it.roots[0] = file("a") },
        )) {
            val s = preview()
            val request = s.beginMagnetSave(true) { fail() }!!
            change(s)
            assertEquals(MagnetReceipt.CHANGED, s.finishMagnetSave(request, "OK", EngineError("")))
            assertTrue(s.magnetSaved)
        }
        val stale = preview()
        val request = stale.beginMagnetSave(true) { fail() }!!
        stale.session = "replacement"
        assertNull(stale.finishMagnetSave(request, "OK", EngineError("")))
        assertFalse(stale.magnetSaved)
        assertFalse(stale.magnetSaving)
    }

    @Test fun lateReceiptCannotApproveAnotherRequestInTheSameSession() {
        val s = preview()
        val old = s.beginMagnetSave(false) { fail() }!!
        assertEquals(MagnetReceipt.FAILED, s.finishMagnetSave(old, null, EngineError("网络错误")))
        s.magnetRetry = false
        val current = s.beginMagnetSave(true) { fail() }!!
        assertNull(s.finishMagnetSave(old, "OK", EngineError("")))
        assertTrue(s.magnetSaving)
        assertFalse(s.magnetSaved)
        assertEquals(MagnetReceipt.DOWNLOAD, s.finishMagnetSave(current, "OK", EngineError("")))
    }

    @Test fun selectionMustBeCompleteBeforeAndAfterCloudSave() {
        val s = preview()
        s.roots.clear()
        assertNull(s.beginMagnetSave(true) {})
        val dir = PanNode(JSONObject().put("id", "d").put("isDir", true), 0, null)
        dir.state = ToggleableState.Indeterminate
        dir.children.add(file("a", dir))
        dir.children.add(file("b", dir).also { it.state = ToggleableState.Off })
        s.roots.add(dir)
        assertNull(s.beginMagnetSave(true) {})
        dir.loaded = true
        val request = s.beginMagnetSave(true) { fail() }!!
        assertEquals(listOf("a"), request.selected!!.map { it.id })
        dir.loaded = false
        assertEquals(MagnetReceipt.CHANGED, s.finishMagnetSave(request, "PENDING", EngineError("")))
    }

    @Test fun incompletePreviewCannotStartEitherKindOfCloudWrite() {
        for (change in listOf<(PanShare) -> Unit>(
            { it.note = "" }, { it.session = "" }, { it.roots.clear() },
            { it.state = "error" }, { it.useCloudMagnet(false) },
        )) {
            val s = preview()
            change(s)
            assertFalse(s.canSaveMagnet)
            assertNull(s.beginMagnetSave(false) { fail() })
            assertNull(s.beginMagnetSave(true) { fail() })
        }
    }

    @Test fun invalidReceiptsAndAccountErrorsDoNotEnableBatchOrRepeat() {
        for ((result, err) in listOf(null to EngineError(""), "unknown" to EngineError(""),
            "OK" to EngineError("登录已失效", "login_expired"), "PENDING" to EngineError("网络错误"),
            "OK" to EngineError("", "login_expired"), "OK" to EngineError("", "cancelled"))) {
            val s = preview()
            val request = s.beginMagnetSave(true) { fail() }!!
            assertEquals(MagnetReceipt.FAILED, s.finishMagnetSave(request, result, err))
            assertFalse(s.canDownload || s.readyForBatch || s.canSaveMagnet)
            assertEquals(err.login, s.magnetLogin)
            assertFalse(s.magnetSaving)
        }
    }

    @Test fun originalKeyAndUrlSurviveSwitchingRoutes() {
        val original = link()
        val s = PanShare(1, original, 1)
        assertTrue(s.isMagnet)
        assertFalse(s.cloudMagnet)
        assertEquals("torrent", s.openLink().getString("provider"))
        s.useCloudMagnet(true)
        assertTrue(s.cloudMagnet)
        assertEquals("xunlei", s.openLink().getString("provider"))
        assertEquals("torrent", original.getString("provider"))
        assertEquals("torrent:$hash", s.key)
        assertEquals(url, s.shareUrl())
        s.state = "list"
        s.session = "session"
        s.note = "先存到云盘"
        s.roots.add(PanNode(JSONObject().put("name", "sample.bin").put("id", "f:0").put("size", 10), 0, null))
        assertFalse(s.readyForBatch)
        val saving = s.beginMagnetSave(false) { fail() }!!
        s.useCloudMagnet(false)
        assertTrue(s.cloudMagnet)
        s.note = ""
        assertFalse(s.readyForBatch)
        assertEquals(MagnetReceipt.SAVED, s.finishMagnetSave(saving, "OK", EngineError("")))
        assertTrue(s.readyForBatch)
        s.useCloudMagnet(false)
        assertFalse(s.cloudMagnet)
        assertEquals("torrent", s.provider)
    }

    @Test fun onlyRealMagnetLinksAllowHandOff() {
        for (link in listOf(link("url"), link("file"), link(text = "file:///x"),
                link(text = "https://example.invalid/"), link(text = url + "\nbad"),
                link().put("provider", "xunlei"))) {
            val s = PanShare(2, link, 2)
            assertFalse(s.isMagnet)
            s.useCloudMagnet(true)
            assertFalse(s.cloudMagnet)
            assertSame(link, s.openLink())
        }
    }
}
