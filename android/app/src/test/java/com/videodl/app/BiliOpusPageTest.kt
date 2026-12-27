package com.videodl.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class BiliOpusPageTest {
    private fun page(key: String, offset: String = ""): JSONObject {
        val opus = key.startsWith("opus:")
        val row = JSONObject().put("title", if (opus) "图文" else "视频").put("url", "https://example.com/$key")
            .put("image", opus).put("thumbnail", if (opus) "https://example.com/thumb.jpg" else "")
        return JSONObject().put("kind", "UP 主").put("key", "test").put("source", key)
            .put("sources", JSONArray().put(JSONObject().put("key", "up:1").put("label", "投稿视频"))
                .put(JSONObject().put("key", "opus:1").put("label", "图文投稿（含动态）")))
            .put("entries", JSONArray().put(row))
            .put("posts", JSONObject().put("next", 2).put("offset", offset).put("total", if (opus) 0 else 2))
    }

    @Test fun differentCursorsSurviveSwitchingAndReopening() {
        val card = VideoItem(1, "https://example.com/", 1)
        val sheet = sheetOf(page("up:1"))
        card.sheet = sheet
        assertFalse(sheet.restorePosts("opus:1"))
        val opus = page("opus:1", "1234567890123456789")
        sheet.selectSource("opus:1", episodesOf(opus.getJSONArray("entries")), opus.getJSONObject("posts"))
        assertTrue(sheet.isOpus && sheet.isPosts)
        assertTrue(sheet.episodes.single().image)
        assertTrue(sheet.episodes.single().thumbnail.isNotEmpty())
        assertTrue(sheet.summary().contains("图文"))
        sheet.episodes += Episode(1, "https://example.com/second", "第二篇", 0.0, image = true)
        sheet.posts = JSONObject().put("next", 3).put("offset", "1234567890123456788")
        assertTrue(sheet.restorePosts("up:1"))
        assertEquals("视频", sheet.episodes.single().title)
        assertEquals(2, sheet.posts?.getInt("next"))
        assertFalse(sheet.isOpus)
        sheet.selectSource("fav:2", emptyList(), null)
        assertFalse(sheet.isPosts)
        assertNull(sheet.posts)
        sheet.dismiss()
        val again = checkNotNull(card.sheet)
        assertSame(sheet, again)
        assertTrue(again.restorePosts("opus:1"))
        assertEquals(listOf("图文", "第二篇"), again.episodes.map { it.title })
        assertEquals("1234567890123456788", again.posts?.getString("offset"))
        assertEquals(3, again.posts?.getInt("next"))
    }

    @Test fun openingOnOpusAndClosingDuringSwitch() {
        val sheet = sheetOf(page("opus:1", "1234567890123456789"))
        assertTrue(sheet.hasOpus)
        assertTrue(sheet.isOpus)
        assertFalse(sheet.restorePosts("up:1"))
        sheet.loading = Any()
        assertTrue(sheet.switching)
        sheet.dismiss()
        assertFalse(sheet.switching)
        assertEquals("opus:1", sheet.source)
        assertEquals("1234567890123456789", sheet.posts?.getString("offset"))
    }
}
