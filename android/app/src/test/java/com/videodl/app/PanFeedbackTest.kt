package com.videodl.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PanFeedbackTest {
    @Test fun reportsKeptAndFailed() {
        val items = JSONArray()
        fun add(id: String, status: String, reason: String = "") {
            items.put(JSONObject().put("id", id).put("kind", "file").put("status", status).put("reason", reason))
        }
        add("a", "deleted")
        add("b", "kept", "requested")
        add("c", "kept", "changed")
        add("d", "failed")
        val result = JSONObject().put("items", items).put("kept", 2).put("failed", 1).put("deleted", 1)
        val text = removalMessage(result)
        assertTrue(text.contains("保留 1") && text.contains("未能删除 1"))
        assertEquals(listOf("A"), removedPaths(mapOf("a" to "A", "c" to "C", "d" to "D"), result))
        assertEquals("", removalMessage(null))
    }

    @Test fun keptCopyIsMentionedOncePerDrive() {
        val told = mutableSetOf<String>()
        fun say(provider: String, pending: Int, kept: Int) =
            cleanupWarning(JSONObject().put("provider", provider).put("pending", pending).put("retained", kept), told)
        val first = say("baidu", 0, 1)
        assertTrue(first, first.contains("百度网盘") && first.contains("PanDL临时转存（可删除）") && first.contains("不用管"))
        assertEquals("一批文件逐个下完，不能每个都说一遍", "", say("baidu", 0, 1))
        assertTrue("别的网盘另算", say("pan123", 0, 1).contains("123"))
        assertTrue("没转存完就移除的在另一个文件夹", say("pikpak", 0, 1).contains("默认") && !first.contains("默认"))
        assertTrue("没清理掉的每次都要说", say("baidu", 2, 1).let { it.contains("2 份") && !it.contains("PanDL") })
        assertEquals("", say("quark", 0, 0))
        assertEquals("保留", PanTask.from(JSONObject().put("notice", "保留")).notice)
    }
}
