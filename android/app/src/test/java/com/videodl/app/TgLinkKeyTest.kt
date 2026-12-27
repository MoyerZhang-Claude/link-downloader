package com.videodl.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class TgLinkKeyTest {
    private fun waiting(url: String) = TgModel.linkKey(JSONObject().put("url", url))

    @Test fun sameCardBeforeAndAfterEngineStartup() {
        val publicPost = JSONObject().put("username", "Example").put("post", 45)
        assertEquals(TgModel.linkKey(publicPost), waiting("https://t.me/Example/45"))
        assertEquals(TgModel.linkKey(publicPost), waiting("https://telegram.me/s/example/45?single"))
        assertEquals(TgModel.linkKey(publicPost), waiting("t.me/example?post=45"))
        val privatePost = JSONObject().put("channel", 12345678901L).put("post", 12)
        assertEquals(TgModel.linkKey(privatePost), waiting("https://t.me/c/12345678901/7/12"))
        val invite = JSONObject().put("invite", "Code_abC")
        assertEquals(TgModel.linkKey(invite), waiting("https://t.me/+Code_abC"))
        assertEquals(TgModel.linkKey(invite), waiting("https://t.me/joinchat/Code_abC"))
        assertEquals(TgModel.linkKey(JSONObject().put("saved", true)), waiting("tg://saved"))
    }

    @Test fun keepDifferentMessagesAndInvitesSeparate() {
        assertNotEquals(waiting("t.me/example"), waiting("t.me/example/10"))
        assertNotEquals(waiting("t.me/example/10"), waiting("t.me/example/11"))
        assertNotEquals(waiting("t.me/c/456/7/1"), waiting("t.me/c/456/7/2"))
        assertNotEquals(waiting("t.me/c/456/10"), waiting("t.me/c/457/10"))
        assertNotEquals(waiting("t.me/+Code_abC"), waiting("t.me/+CODE_ABC"))
    }

    @Test fun protectedRowsAreVisibleButNotPicked() {
        val s = TgShare(1, JSONObject().put("url", "https://t.me/example_bot"), 1)
        s.state = "list"
        val locked = s.mergeItem(JSONObject().put("id", "7").put("kind", "video").put("protected", true)
            .put("name", "ignore.mp4").put("thumb", "data:image/jpeg;base64,ZmFrZQ==")
            .put("title", "演出预告").put("caption", "星期六").put("duration", 80).put("size", 78041))
        val video = s.mergeItem(JSONObject().put("id", "6").put("kind", "video").put("name", "演出.mp4"))
        s.items["video"] = androidx.compose.runtime.mutableStateListOf(locked, video)
        s.selectKind("video")
        s.filter = "星期六"
        assertEquals(listOf(locked), s.visible())
        assertEquals("", locked.name)
        assertEquals(null, locked.thumb)
        assertEquals(80, locked.duration)
        s.setAll(true)
        assertEquals(false, locked.checked)
        assertEquals(false, s.readyForBatch)
        s.filter = ""
        s.setAll(true)
        assertEquals(true, video.checked)
        assertEquals(false, locked.checked)
        assertEquals(true, s.readyForBatch)
        s.only(locked)
        assertEquals(true, video.checked)
        // 即便旧界面残留了勾选状态，下载入口也必须过滤。
        locked.checked = true
        assertEquals(listOf(video), s.picked())
        s.batchIds.add(1)
        assertEquals(false, s.readyForBatch)
        s.batchIds.clear()
        s.setAll(false)
        assertEquals(false, s.readyForBatch)
    }

    @Test fun newlyProtectedMessageIsReplacedAcrossTabs() {
        val s = TgShare(2, JSONObject(), 1)
        s.state = "list"
        val raw = JSONObject().put("id", "25").put("kind", "photo").put("name", "sample.jpg")
        val first = s.mergeItem(raw)
        first.checked = true
        s.items["photo"] = androidx.compose.runtime.mutableStateListOf(first)
        s.items["file"] = androidx.compose.runtime.mutableStateListOf(s.mergeItem(raw))
        assertEquals(listOf(first), s.picked())
        val locked = s.mergeItem(raw.put("protected", true))
        assertEquals(true, locked.isProtected)
        assertEquals(false, first.checked)
        assertEquals(listOf(locked), s.list("photo"))
        assertEquals(listOf(locked), s.list("file"))
        s.only(first)
        assertEquals(false, s.readyForBatch)
        assertEquals(emptyList<TgItem>(), s.picked())
    }

    @Test fun removedMessageLeavesNoSelectionWhenReplyArrives() {
        val s = TgShare(2, JSONObject(), 1)
        s.state = "list"
        val item = s.mergeItem(JSONObject().put("id", "8").put("name", "sample.mp4"))
        val other = s.mergeItem(JSONObject().put("id", "7"))
        s.items["post"] = androidx.compose.runtime.mutableStateListOf(item)
        s.items["video"] = androidx.compose.runtime.mutableStateListOf(item, other)
        s.selectKind("post")
        s.only(item)
        s.adding = true
        s.removeItems(setOf("8"), "video")
        assertEquals("video", s.kind)
        assertEquals(listOf(other), s.list())
        assertEquals(emptyList<TgItem>(), s.list("post"))
        assertEquals(null, s.byId["8"])
        assertEquals(false, item.checked)
        assertEquals(false, s.finishAdding(3L, listOf(item)))
        assertEquals("", item.state)
        assertEquals(listOf(3L), s.batchIds.toList())
    }

    @Test fun refreshWaitsForReceiptAndKeepsEarlierProgress() {
        val s = TgShare(3, JSONObject(), 1)
        s.state = "list"
        val item = s.mergeItem(JSONObject().put("id", "8").put("name", "sample.mp4"))
        s.items["video"] = androidx.compose.runtime.mutableStateListOf(item)
        s.only(item)
        s.adding = true
        assertEquals(true, s.deferOpen())
        assertEquals(true, s.deferOpen())
        assertEquals(false, s.readyForBatch)
        item.state = TaskStatus.DONE
        assertEquals(true, s.finishAdding(4L, listOf(item)))
        assertEquals(false, s.adding)
        assertEquals(false, s.deferOpen())
        assertEquals(TaskStatus.DONE, item.state)
        assertEquals(false, item.checked)
        assertEquals(listOf(4L), s.batchIds.toList())
        s.adding = true
        assertEquals(false, s.finishAdding(null, emptyList()))
        assertEquals(false, s.adding)
    }

    @Test fun privateChatsRequireExplicitSelectionAndNeverBecomeLinks() {
        val chat = JSONObject().put("kind", "private").put("token", "first").put("title", "示例")
        val rows = JSONArray().put(chat).put(JSONObject().put("kind", "private").put("token", "second"))
            .put(JSONObject().put("kind", "channel").put("url", "https://t.me/example"))
            .put(JSONObject().put("kind", "private").put("url", "https://t.me/fake"))
        val normal = TgPicker()
        normal.load(rows)
        assertEquals(1, normal.dialogs?.size)
        normal.checked.addAll(listOf("first", "https://t.me/example"))
        assertEquals("example", normal.selected().single().getString("username"))
        val personal = TgPicker(true)
        personal.load(rows)
        assertEquals(2, personal.dialogs?.size)
        personal.checked.addAll(listOf("first", "second", "https://t.me/example", "other"))
        val links = personal.selected()
        assertEquals(2, links.size)
        assertNotEquals(TgModel.linkKey(links[0]), TgModel.linkKey(links[1]))
        assertEquals(false, TgModel.isTgUrl(TgModel.linkKey(links[0])))
        val s = TgShare(1, links[0], 1)
        s.res = chat
        s.title = chat.getString("title")
        assertEquals("", s.url)
        assertEquals("私聊", s.folder)
        val photo = TgItem(JSONObject().put("id", "1").put("kind", "photo").put("name", "Telegram [1].jpg").put("title", "正文"))
        s.items["photo"] = androidx.compose.runtime.mutableStateListOf(photo)
        s.selectKind("video")
        s.filter = "视频筛选词"
        s.selectKind("photo")
        assertEquals("", s.filter)
        assertEquals(listOf(photo), s.visible())
        assertEquals("", s.messageUrl(photo))
        assertEquals("Telegram [1].jpg", s.downloadTitle(listOf(photo)))
        assertEquals("图片", TG_KIND_NAMES["photo"])
        assertEquals("动图", TG_KIND_NAMES["gif"])
        assertEquals(true, TG_KINDS.containsAll(listOf("photo", "gif")))
    }
}
