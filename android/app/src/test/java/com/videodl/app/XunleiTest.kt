package com.videodl.app

import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class XunleiTest {
    private val profile = "0123456789abcdef0123456789abcdef"
    private val origin = "https://pan.xunlei.com"
    private fun request(op: String) = JSONObject().put("op", op).put("id", "reply1")
    private fun list() = request("list").put("shareId", "Ab_cd-123")
    private fun link() = list().put("op", "link").put("owner", "123").put("profile", profile).put("fileId", "f1")
    private val digest = "Ab09".repeat(10)
    private fun magnet(op: String) = request(op).put("profile", profile).put("owner", "123")
        .put("infoHash", digest.lowercase()).apply {
            if (op == "magnetSave") put("name", "demo")
            if (op == "magnetFile") put("taskId", "task1").put("path", "demo/file.mp4")
                .put("bytes", "31").put("digest", digest)
        }

    @Test fun magnetOperationsHaveSeparatePayloads() {
        for (op in listOf("magnetList", "magnetSave", "magnetFile")) {
            val req = XunleiRequest.parse(magnet(op))!!
            assertTrue(req.matches("$origin/"))
            assertFalse(req.matches("https://i.xunlei.com/"))
            assertFalse(req.payload.contains(profile))
            for (field in listOf("url", "shareId", "pass", "script", "folder", "backup"))
                assertNull(XunleiRequest.parse(magnet(op).put(field, "foreign")))
            for (field in listOf("infoHash", "profile", "owner"))
                assertNull(XunleiRequest.parse(magnet(op).apply { remove(field) }))
            assertNull(XunleiRequest.parse(magnet(op).put("infoHash", "a".repeat(40) + "&tr=test")))
        }
        for (path in listOf("../file", "folder/./file", "/home", "a//b", "a\\b", "a\nb"))
            assertNull(XunleiRequest.parse(magnet("magnetFile").put("path", path)))
        assertNull(XunleiRequest.parse(magnet("magnetFile").put("taskId", "0")))
        assertNull(XunleiRequest.parse(magnet("magnetList").put("name", "example")))
        assertNull(XunleiRequest.parse(magnet("magnetSave").put("name", "..")))
    }

    @Test fun magnetProjectionAndPendingReceipt() {
        val list = XunleiRequest.parse(magnet("magnetList"))!!
        val files = """[{"path":"demo/file.mp4","size":"31","digest":"$digest","token":"secret"}]"""
        val reply = list.result("""{"status":"OK","title":"demo","files":$files,"cookie":"secret"}""")
        assertEquals("31", reply.getJSONArray("files").getJSONObject(0).getString("size"))
        assertFalse(reply.toString().contains("secret"))
        val save = XunleiRequest.parse(magnet("magnetSave"))!!
        assertEquals("magnetHistory", save.result("""{"error":"magnetHistory"}""").getString("error"))
        for (status in listOf("OK", "PENDING")) {
            val saved = save.result("""{"status":"$status","taskId":"task1","token":"secret"}""")
            assertEquals("task1", saved.getString("taskId"))
            assertFalse(saved.has("token"))
            assertTrue(save.result("""{"status":"$status"}""").has("error"))
        }
        val file = XunleiRequest.parse(magnet("magnetFile"))!!
        assertEquals("PENDING", file.result("""{"status":"PENDING"}""").getString("status"))
        assertEquals(digest, file.result("""{"status":"OK","url":"https://dl.xunlei.com/test","digest":"$digest"}""").getString("digest"))
        assertTrue(file.result("""{"status":"OK","url":"https://fake.invalid/test","digest":"$digest"}""").has("error"))
    }

    @Test fun oversizedMagnetPreviewIsReportedAsAnIncompleteList() {
        val oversized = " ".repeat(2_000_001)
        val list = XunleiRequest.parse(magnet("magnetList"))!!
        val save = XunleiRequest.parse(magnet("magnetSave"))!!
        assertEquals("magnet", list.result(oversized).getString("error"))
        assertEquals("network", save.result(oversized).getString("error"))
    }

    private fun transfer(op: String) = link().put("op", op).put("digest", digest)
        .put("name", "文档.pdf").put("bytes", "42").apply {
            if (op != "stage") put("dir", "folder1").put("backup", "saved1")
        }

    @Test fun navigationAfterSendingDoesNotReplayCloudWrites() {
        for ((raw, error) in listOf(magnet("magnetSave") to "magnetPending", transfer("stage") to "restore",
            transfer("trash") to "retained")) {
            val req = XunleiRequest.parse(raw)!!
            val exchange = XunleiExchange(req)
            val first = Any()
            var sent = 0
            fun ready(frame: Any) = exchange.receive(frame, true, origin, req.url, "ready") { sent++ }
            // 在官网完成重定向、第一次握手之前，尚未送出写操作。
            assertNull(exchange.pageStarted(req.url))
            assertNull(exchange.pageStarted(req.url))
            assertNull(ready(first))
            assertEquals(1, sent)
            val interrupted = exchange.pageStarted(req.url)
            assertNull(ready(Any()))
            assertNull(exchange.receive(first, true, origin, req.url, """{"status":"OK"}""") { fail() })
            assertEquals(req.op, 1, sent)
            assertEquals(req.op, error, interrupted?.optString("error"))
        }
    }

    @Test fun readCanReconnectAfterNavigationButOnlyTheNewDocumentCanReply() {
        val req = XunleiRequest.parse(magnet("magnetFile"))!!
        val exchange = XunleiExchange(req)
        val first = Any()
        val next = Any()
        var sent = 0
        fun receive(frame: Any, data: String) = exchange.receive(frame, true, origin, req.url, data) { sent++ }
        assertNull(exchange.pageStarted(req.url))
        assertNull(receive(first, "ready"))
        assertNull(exchange.pageStarted(req.url))
        assertNull(receive(next, "ready"))
        assertEquals(2, sent)
        val reply = """{"status":"PENDING"}"""
        assertNull(receive(first, reply))
        assertEquals("PENDING", receive(next, reply)?.optString("status"))
        assertNull(exchange.pageStarted(req.url))
        assertNull(receive(Any(), "ready"))
        assertEquals(2, sent)
    }

    @Test fun transferUsesOnlyThisProfileAndTheIntendedPage() {
        for (op in listOf("stage", "saved", "trash")) {
            val raw = transfer(op)
            if (op == "stage") raw.put("pass", "aB12").put("folder", "input1")
            val req = XunleiRequest.parse(raw)!!
            val expected = if (op == "stage") "$origin/s/Ab_cd-123" else "$origin/"
            assertEquals(expected, req.url)
            assertTrue(req.matches(expected))
            assertEquals(profile, req.profile)
            val exchange = XunleiExchange(req)
            val frame = Any()
            var count = 0
            fun ready(main: Boolean = true, source: String = origin, url: String = expected) =
                exchange.receive(frame, main, source, url, "ready") {
                    count++
                    val sent = JSONObject(it)
                    assertFalse(sent.has("id") || sent.has("profile"))
                    assertEquals(raw.length() - 2, sent.length())
                    for (key in sent.keys()) assertEquals(raw.get(key), sent.get(key))
                }
            ready(main = false)
            ready(source = "https://pan.xunlei.com.evil.invalid")
            ready(url = "https://pan.xunlei.com@evil.invalid/")
            if (op == "stage") ready(url = "$origin/s/other")
            assertEquals(0, count)
            ready()
            ready()
            assertEquals(1, count)
            exchange.close()
            ready()
            assertEquals(1, count)
        }
    }

    @Test fun transferRequiresAnExactFileAndAccount() {
        for (op in listOf("stage", "saved", "trash")) {
            for (key in transfer(op).keys().asSequence().toList())
                assertNull("$op missing $key", XunleiRequest.parse(transfer(op).apply { remove(key) }))
            for ((key, invalid) in listOf(
                "digest" to "", "digest" to digest.drop(1), "digest" to digest + "0", "digest" to "g".repeat(40),
                "owner" to "0", "owner" to "bad/id", "profile" to "uc_login", "fileId" to "bad/id", "fileId" to "0",
                "shareId" to "bad/123", "name" to "", "name" to "n".repeat(1025), "name" to "a\nb",
                "name" to "a\u0085b", "bytes" to "", "bytes" to "1.5", "bytes" to "-2", "bytes" to "+1",
                "bytes" to "１２", "bytes" to "1e4", "bytes" to "1".repeat(20), "bytes" to 12, "bytes" to JSONObject.NULL,
                "page" to "cursor", "url" to origin, "script" to "alert(1)"
            )) assertNull("$op $key", XunleiRequest.parse(transfer(op).put(key, invalid)))
            assertNotNull(XunleiRequest.parse(transfer(op).put("name", "n".repeat(1024)).put("bytes", "0")))
        }
        for (op in listOf("saved", "trash")) {
            for ((key, invalid) in listOf("dir" to "bad/id", "dir" to "0", "backup" to "0", "dir" to "f1", "backup" to "f1",
                "backup" to "folder1", "backup" to "", "pass" to "code", "folder" to "f2"))
                assertNull(XunleiRequest.parse(transfer(op).put(key, invalid)))
        }
        assertNull(XunleiRequest.parse(transfer("stage").put("backup", "saved1")))
        assertNull(XunleiRequest.parse(transfer("stage").put("dir", "folder1")))
        assertNull(XunleiRequest.parse(transfer("stage").put("pass", "p".repeat(65))))
        assertNull(XunleiRequest.parse(transfer("stage").put("folder", "../")))
        assertNull(XunleiRequest.parse(link().put("digest", digest)))
    }

    @Test fun transferResultsDoNotPromoteOrLeakWebData() {
        val stage = XunleiRequest.parse(transfer("stage"))!!
        val saved = XunleiRequest.parse(transfer("saved"))!!
        val trash = XunleiRequest.parse(transfer("trash"))!!
        val response = JSONObject().put("status", "OK").put("dir", "folder1").put("backup", "saved1")
            .put("cookie", "private").put("url", "https://cdn.xunlei.com/data")
        for (owned in listOf(true, false)) {
            val result = stage.result(response.put("owned", owned).toString())
            assertEquals(4, result.length())
            assertEquals("folder1", result.getString("dir"))
            assertEquals("saved1", result.getString("backup"))
            assertEquals(owned, result.get("owned"))
        }
        val downloaded = saved.result(response.toString())
        assertEquals(2, downloaded.length())
        assertEquals("https://cdn.xunlei.com/data", downloaded.getString("url"))
        assertEquals("""{"status":"OK"}""", trash.result(response.toString()).toString())
        for ((key, value) in listOf("dir" to "f1", "backup" to "f1", "backup" to "folder1", "dir" to "../",
            "dir" to "0", "backup" to "0",
            "backup" to "", "owned" to "true", "owned" to 1, "owned" to JSONObject.NULL)) {
            val bad = JSONObject(response.toString()).put(key, value)
            assertEquals("network", stage.result(bad.toString()).getString("error"))
        }
        for (address in listOf("", "http://cdn.xunlei.com/f", "https://evilxunlei.com/f",
            "https://user@cdn.xunlei.com/f", "https://cdn.xunlei.com:8443/f", "https://cdn.xunlei.com.evil.invalid/f")) {
            assertEquals("network", saved.result(response.put("url", address).toString()).getString("error"))
        }
        for (code in listOf("retained", "space", "restore", "missing", "noLink", "changed", "conflict")) {
            val error = trash.result(response.put("error", code).toString())
            assertEquals(1, error.length())
            assertEquals(code, error.getString("error"))
        }
    }

    @Test fun mobileSignInIsSeparateFromTheDriveBridge() {
        val account = XunleiRequest.parse(request("account").put("profile", profile))!!
        for (url in listOf("https://i.xunlei.com/login?return_url=x", "https://I.XUNLEI.COM:443/")) {
            assertTrue(isXunleiLoginPage(url))
            assertFalse(isXunleiPage(url))
            assertFalse(account.matches(url))
            assertFalse(XunleiRequest.parse(transfer("trash"))!!.matches(url))
        }
        assertTrue(isXunleiLoginPage("$origin/login/"))
        for (url in listOf("http://i.xunlei.com", "https://i.xunlei.com:1234", "https://i.xunlei.com.evil.example",
            "https://i.xunlei.com@evil.example", "https://other.xunlei.com", "https://i.xunleı.com")) {
            assertFalse(isXunleiLoginPage(url))
        }
    }

    @Test fun readOnlyOnExactOfficialPage() {
        val req = XunleiRequest.parse(list())!!
        assertEquals("$origin/s/Ab_cd-123", req.url)
        assertTrue(req.matches(req.url + "/?foo=1#bar"))
        assertTrue(req.matches("https://PAN.XUNLEI.COM:443/s/Ab_cd-123"))
        assertFalse(req.matches(req.url + "-other"))
        assertFalse(req.matches("$origin/s/%41b_cd-123"))
        for (url in listOf(null, "", "https://pan.xunlei.com.evil.example", "https://pan.xunlei.com@evil.example",
            "https://evil.example@pan.xunlei.com", "https://pan.xunlei.com:444", "https://pan.xunlei.com.",
            "https://pan.xunleı.com", "https://pan.xunleİ.com",
            "http://pan.xunlei.com", "file://pan.xunlei.com", "https://pan.xunlei.com\\@evil.example")) {
            assertFalse(isXunleiPage(url))
            assertFalse(req.matches("$url/s/Ab_cd-123"))
        }
    }

    @Test fun onlyKnownCommandsAndBoundedParameters() {
        for (profileName in listOf("", "../", "uc_login", profile.uppercase(), profile + "0", profile.drop(1))) {
            assertNull(XunleiRequest.parse(request("account").put("profile", profileName)))
            assertNull(XunleiRequest.parse(request("forget").put("profile", profileName)))
        }
        for (share in listOf("short", "abc../", "a".repeat(129), "ab?cd#ef", "abcde\nf"))
            assertNull(XunleiRequest.parse(list().put("shareId", share)))
        for (invalid in listOf(request("script"), list().put("url", origin), list().put("profile", profile),
            list().put("id", JSONObject()), list().put("page", "p".repeat(10000)), list().put("pass", true),
            link().put("profile", ""), link().put("owner", ""), link().put("fileId", ""), link().put("owner", "0"),
            request("forget").put("profile", profile).put("script", "alert(1)")))
            assertNull(XunleiRequest.parse(invalid))
        assertNotNull(XunleiRequest.parse(request("forget").put("profile", profile)))
    }

    @Test fun cleanupCanOnlyAddressThisProvidersProfile() {
        assertEquals("vd_xunlei_login_$profile", xunleiLoginName(profile))
        for (name in listOf("", "Default", "uc_login", "vd_xunlei_login_", "vd_xunlei_tmp_../$profile",
            "vd_xunlei_login_" + profile.uppercase(), "vd_xunlei_login_" + profile + "/x")) {
            assertThrows(IllegalArgumentException::class.java) { xunleiLoginName(name) }
            assertThrows(IllegalArgumentException::class.java) { forgetXunlei(name) }
        }
    }

    @Test fun passesOnlyStructuredDataToThePackagedScript() {
        val sample = JSONObject(File("../../pan/protocol.json").readText()).getJSONArray("events")
        val data = (0 until sample.length()).map(sample::getJSONObject).single { it.getString("event") == "xunleiWeb" }
            .getJSONObject("data")
        assertNull(XunleiRequest.parse(data)!!.profile)
        val raw = link().put("pass", "1234").put("folder", "f2")
        val req = XunleiRequest.parse(raw)!!
        raw.put("script", "alert(1)").put("pass", "changed")
        val payload = JSONObject(req.payload)
        assertEquals("1234", payload.getString("pass"))
        assertEquals("f2", payload.getString("folder"))
        assertEquals("123", payload.getString("owner"))
        assertFalse(payload.has("id") || payload.has("profile") || payload.has("script"))
        assertEquals(profile, req.profile)
    }

    @Test fun requiresHandshakeWithTheSameMainFrame() {
        val req = XunleiRequest.parse(request("account").put("profile", profile))!!
        val exchange = XunleiExchange(req)
        var sent = 0
        val frame = Any()
        val reply = """{"uid":"123","cookie":"private"}"""
        fun message(data: String, from: Any = frame, main: Boolean = true, source: String = origin, url: String = req.url) =
            exchange.receive(from, main, source, url, data) {
                assertEquals("""{"op":"account"}""", it)
                sent++
            }
        assertNull(message(reply))
        assertNull(message("ready", main = false))
        assertNull(message("ready", source = "https://example.org"))
        assertNull(message("ready", url = "https://example.org"))
        assertEquals(0, sent)
        assertNull(message("ready"))
        assertNull(message("ready"))
        assertEquals(1, sent)
        assertNull(message(reply, from = Any()))
        assertNull(message(reply, main = false))
        assertNull(message(reply, url = "https://example.org"))
        assertEquals("""{"uid":"123"}""", message(reply)!!.toString())
        assertNull(message(reply))
    }

    @Test fun cancellationAndWrongShareCannotSendThePassword() {
        val req = XunleiRequest.parse(list().put("pass", "p123"))!!
        val exchange = XunleiExchange(req)
        val frame = Any()
        fun ready(url: String) = exchange.receive(frame, true, origin, url, "ready") { fail("不应发送参数") }
        assertNull(ready(req.url + "other"))
        exchange.close()
        assertNull(exchange.pageStarted(req.url))
        assertNull(ready(req.url))
        val wrong = XunleiExchange(req)
        assertEquals("origin", wrong.pageStarted(req.url + "other")?.optString("error"))
        assertNull(wrong.receive(frame, true, origin, req.url, "ready") { fail("导航失败后不能再发送") })
    }

    @Test fun projectRepliesWithoutCredentialsOrForeignDownloads() {
        val req = XunleiRequest.parse(list())!!
        val file = """{"id":"f1","kind":"drive#file","name":"文档.pdf","size":"42","modified":"","token":"private"}"""
        val projected = req.result("""{"status":"OK","files":[$file],"title":"示例","next":"next+==","cookie":"private"}""")
        assertEquals("next+==", projected.getString("next"))
        assertEquals("文档.pdf", projected.getJSONArray("files").getJSONObject(0).getString("name"))
        assertFalse(projected.toString().contains("private"))
        assertEquals("PASS_CODE_ERROR", req.result("""{"status":"PASS_CODE_ERROR"}""").getString("status"))
        assertEquals("verify", req.result("""{"error":"verify"}""").getString("error"))
        for (bad in listOf("bad", """{"status":"OK"}""", """{"error":"private"}""",
            """{"status":"OK","files":[null]}""")) {
            assertEquals("network", req.result(bad).getString("error"))
        }
        val download = XunleiRequest.parse(link())!!
        fun result(url: String) = download.result("""{"status":"OK","file":$file,"url":"$url"}""")
        assertEquals("", result("").getString("url"))
        assertEquals("https://cdn.xunlei.com/f", result("https://cdn.xunlei.com/f").getString("url"))
        fun withDigest(value: Any) = download.result(
            JSONObject().put("status", "OK").put("file", JSONObject(file)).put("url", "").put("digest", value).toString())
        for (value in listOf("", digest)) assertEquals(value, withDigest(value).getString("digest"))
        for (bad in listOf("bad", "z".repeat(40), JSONObject.NULL, 3)) assertEquals("network", withDigest(bad).getString("error"))
        for (url in listOf("http://cdn.xunlei.com", "https://user@cdn.xunlei.com", "https://other.example",
            "https://cdn.xunlei.com:8443", "https://evilxunlei.com"))
            assertTrue(result(url).has("error"))
    }
}
