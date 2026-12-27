package com.videodl.app

import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class EngineProtocolTest {
    private val samples = JSONObject(File("../../pan/protocol.json").readText(Charsets.UTF_8))

    @Test fun requestsAndReplies() {
        val methods = samples.getJSONArray("methods")
        val names = mutableSetOf<String>()
        for (i in 0 until methods.length()) {
            val pair = methods.getJSONObject(i)
            val req = pair.getJSONObject("request")
            val resp = pair.getJSONObject("reply")
            assertTrue(names.add(req.getString("method")))
            req.getJSONObject("params")
            assertEquals(req.getLong("id"), resp.getLong("id"))
            assertTrue(resp.has("result"))
            if (req.getString("method") == "listTasks") {
                val task = PanTask.from(resp.getJSONArray("result").getJSONObject(0))
                assertTrue(task.needLogin)
                assertEquals(TaskStatus.FAILED, task.status)
                assertEquals("login_expired", task.code)
            }
        }
        assertTrue(names.containsAll(listOf("openShare", "tgOpen", "removeMany", "shutdown")))
        val failure = samples.getJSONObject("failure")
        assertTrue(EngineError(failure.getString("error"), failure.getString("code")).expired)
    }

    @Test fun eventBodies() {
        val events = samples.getJSONArray("events")
        val seen = mutableSetOf<String>()
        for (i in 0 until events.length()) {
            val e = events.getJSONObject(i)
            val name = e.getString("event")
            assertTrue(seen.add(name))
            when (name) {
                "fatal" -> e.getString("data")
                "captcha", "tgAuthLost" -> assertFalse(e.has("data"))
                "tasks" -> {
                    val data = e.getJSONObject("data")
                    assertTrue(PanTask.from(data.getJSONArray("updated").getJSONObject(0)).needLogin)
                    data.getJSONArray("removed")
                }
                "progress" -> e.getJSONObject("data").getJSONArray("items")
                "ready" -> e.getJSONObject("data").getJSONObject("settings")
                "cleanupWarning" -> {
                    val message = cleanupWarning(e.getJSONObject("data"), mutableSetOf())
                    assertTrue(message, message.contains("迅雷云盘有 1 份") && message.contains("再试") && message.contains("留在迅雷云盘"))
                }
                "xunleiWeb" -> {
                    val data = e.getJSONObject("data")
                    assertEquals("list", data.getString("op"))
                    assertTrue(data.getString("id").isNotBlank())
                    assertTrue(data.getString("shareId").isNotBlank())
                }
                "addProgress", "listProgress", "tgScanProgress" -> e.getJSONObject("data").getString("sessionId")
                else -> fail(name)
            }
        }
        assertEquals(11, seen.size)
    }
}
