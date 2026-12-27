package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class PixivTest {
    @Test fun reuseOnlyAnUnchangedPageAtItsOriginalPath() {
        val dir = java.nio.file.Files.createTempDirectory("pixiv-page").toFile()
        val previous = java.io.File(dir, "003.jpg")
        val incoming = java.io.File(dir, "incoming.jpg")
        try {
            incoming.writeBytes(ByteArray(80_000) { it.toByte() })
            assertFalse(Storage.samePixivPage(previous, previous, incoming) { false })
            incoming.copyTo(previous)
            assertTrue(Storage.samePixivPage(previous, previous, incoming) { false })
            assertFalse(Storage.samePixivPage(previous, java.io.File(dir, "004.jpg"), incoming) { false })
            assertThrows(java.util.concurrent.CancellationException::class.java) {
                Storage.samePixivPage(previous, previous, incoming) { true }
            }
            previous.writeBytes(previous.readBytes().apply { this[60_000] = 0 })
            assertFalse(Storage.samePixivPage(previous, previous, incoming) { false })
            assertEquals(0, previous.readBytes()[60_000].toInt())
        } finally {
            previous.delete()
            incoming.delete()
            dir.delete()
        }
    }

    private val works = "pixiv:12:works"
    private val hidden = "pixiv:12:private"
    private fun sheet() = sheetOf(JSONObject("""{
        "kind":"Pixiv 主页", "title":"作品", "key":"x", "source":"$works",
        "sources":[{"key":"$works","label":"插画·漫画"},{"key":"$hidden","label":"私密收藏"}],
        "entries":[{"url":"https://www.pixiv.net/artworks/1","title":"公开作品","image":true}],
        "posts":{"next":2,"total":3}
    }"""))

    @Test fun privateListsAreNeverCachedOrLeftOnDismissal() {
        val s = sheet()
        val visible = s.episodes
        val secret = listOf(visible.single().copy(url = "secret"))
        assertTrue(s.isPixiv && s.isPosts)
        assertTrue(s.summary().contains("插画·漫画"))
        s.selectSource(hidden, secret, JSONObject().put("next", 0))
        assertTrue(s.isPrivatePixiv)
        assertTrue(s.restorePosts(works))
        assertEquals(visible, s.episodes)
        assertFalse(s.restorePosts(hidden))
        s.selectSource(hidden, secret, JSONObject().put("next", 0))
        s.dismiss()
        assertEquals(works, s.source)
        assertEquals(visible, s.episodes)
        assertFalse(s.restorePosts(hidden))
    }

    @Test fun switchingBetweenPrivateArtworkAndNovelBookmarksForgetsPreviousRows() {
        val s = sheet()
        val novels = "pixiv:12:novels:private"
        val artwork = s.episodes.single().copy(privatePixiv = true)
        val chapter = artwork.copy(url = "https://www.pixiv.net/novel/show.php?id=111", image = false)
        s.selectSource(hidden, listOf(artwork), JSONObject())
        assertTrue(s.canSubmitPrivate(listOf(artwork)))
        s.selectSource(novels, listOf(chapter), JSONObject())
        assertTrue(s.isPrivatePixiv)
        assertFalse(s.canSubmitPrivate(listOf(artwork)))
        assertTrue(s.canSubmitPrivate(listOf(chapter)))
        assertFalse(s.restorePosts(hidden))
        s.dismiss()
        assertFalse(s.restorePosts(novels))
        assertEquals(works, s.source)
    }

    @Test fun closingDirectPrivateLinkDoesNotReopenPrivateBookmarks() {
        val seed = sheet()
        val s = EpisodeSheet(seed.kind, seed.title, 0, seed.episodes, seed.key, seed.sources, hidden)
        s.posts = JSONObject().put("next", 1)
        assertTrue(s.isPrivatePixiv)
        s.dismiss()
        assertTrue(s.isPixiv)
        assertFalse(s.isPrivatePixiv)
        assertTrue(s.episodes.isEmpty())
        assertNull(s.posts)
        assertFalse(s.restorePosts(hidden))
        assertFalse(s.summary().contains("私密"))
    }

    @Test fun onlyCurrentPrivateRowsCanBeSubmitted() {
        val s = sheet()
        val rows = episodesOf(org.json.JSONArray("""[
            {"url":"https://www.pixiv.net/artworks/111","private":true},
            {"url":"https://www.pixiv.net/artworks/222"}
        ]"""))
        s.selectSource(hidden, rows, JSONObject())
        assertTrue(s.canSubmitPrivate(rows.take(1)))
        assertFalse(s.canSubmitPrivate(rows))
        assertFalse(s.canSubmitPrivate(emptyList()))
        assertFalse(s.canSubmitPrivate(listOf(rows[0].copy(url = "unknown"))))
        s.dismiss()
        assertFalse(s.canSubmitPrivate(rows.take(1)))
    }

    @Test fun loginHasAnExplicitDomainAndRequiresItsOwnSession() {
        val site = loginSiteOfLink("", "pixiv.net")!!
        assertEquals("https://accounts.pixiv.net/login", site.url)
        assertEquals(listOf("pixiv.net"), site.domains)
        assertEquals(listOf("PHPSESSID"), site.names)
        assertEquals("candidate", pixivSession("x=1; PHPSESSID=candidate; z=2"))
        assertNull(pixivSession("x=1; PHPSESSID="))
        assertNull(pixivSession("PHPSESSID=first; PHPSESSID=other"))
    }

    @Test fun onlyOfficialImageHostsGetThePixivReferer() {
        assertTrue(isPixivImage("https://i.pximg.net/image.jpg"))
        assertTrue(isPixivImage("https://I.PXIMG.NET/image.png"))
        for (url in listOf("http://i.pximg.net/x", "https://i.pximg.net.evil.invalid/x",
            "https://evil.invalid@i.pximg.net/x", "https://i.pximg.net:444/x", "bad address")) {
            assertFalse(isPixivImage(url))
        }
    }

    @Test fun everyArtworkGetsItsOwnSafeFolderAndOriginalPageNumbers() {
        val title = "../危险/同名" + "长".repeat(100)
        val dir = Storage.pixivFolder(title, "71")
        assertNotEquals(dir, Storage.pixivFolder(title, "72"))
        assertFalse('/' in dir || '\\' in dir || dir.startsWith('.'))
        assertTrue(dir.toByteArray().size < 200)
        assertThrows(IllegalArgumentException::class.java) { Storage.pixivFolder(title, "1/../2") }
        assertEquals("001.jpg", Storage.pixivPage(1, 1, "jpg"))
        assertEquals("007.png", Storage.pixivPage(7, 88, "png"))
        assertEquals("0012.jpg", Storage.pixivPage(12, 1000, "jpg"))
        assertThrows(IllegalArgumentException::class.java) { Storage.pixivPage(2, 1, "jpg") }
        assertThrows(IllegalArgumentException::class.java) { Storage.pixivPage(1, 2, "../bad") }
        assertEquals("text/plain", Storage.mimeOf("txt"))
    }

    @Test fun batchAndProfileCanDownloadAllPagesAfterAPartialSelection() {
        val item = VideoItem(1, "https://www.pixiv.net/artworks/321", 0).apply {
            state = "ok"
            platform = "Pixiv"
            options = listOf(QualityOpt("", "原图 · 59 张", "gallery", 0, 0, 1, choice = "images"))
            images = (1..59).map { GalleryImage(it, "", false, "") }
            history = listOf(HistoryHit("选页 · 3/59 张", "partial", 1.0, 8), HistoryHit("原图 · 59 张", "full", 2.0, 9))
            pick = setOf(1, 3, 11)
        }
        val task = DownloadTask(1, item, 0, false, false).apply {
            pick = item.pick?.sorted()
            status = TaskStatus.DONE
        }
        assertTrue(item.canReloadPixiv(fromList = true))
        assertFalse(item.canReloadPixiv(fromList = false))
        assertTrue(task.newJob().pausedTask(2).unsupported)
        assertTrue(task.coversBatch(item))
        assertEquals(listOf(8L, 9L), task.priorPixivGalleries)
        item.pick = setOf(2, 4, 12)
        assertFalse(task.coversBatch(item))
        item.pick = null
        assertFalse(task.coversBatch(item))
        assertEquals(listOf(8L), DownloadTask(2, item, 0, false, false).priorPixivGalleries)
        item.state = "parsing"
        assertFalse(item.canReloadPixiv(fromList = true))
    }

    @Test fun newSeriesChapterCanBeAddedWhileAnOlderCopyIsStillListed() {
        val item = VideoItem(1, "https://www.pixiv.net/novel/series/456", 0).apply {
            state = "ok"
            platform = "Pixiv"
            options = listOf(QualityOpt("", "TXT · 6 章", "text", 0, 0, 1, choice = "txt"))
        }
        val first = DownloadTask(1, item, 0, false, false)
        assertTrue(item.canReloadPixiv(fromList = true))
        assertTrue(item.canReloadPixiv(fromList = false))
        assertFalse(first.newJob().pausedTask(2).canResume)
        assertTrue(first.coversBatch(item))
        assertTrue(first.duplicates(DownloadTask(2, item, 0, false, false)))
        item.options = listOf(item.options.single().copy(tag = "TXT · 7 章"))
        assertFalse(first.coversBatch(item))
        assertFalse(first.duplicates(DownloadTask(2, item, 0, false, false)))
        first.status = TaskStatus.DONE
        assertFalse(first.coversBatch(item))
    }

    @Test fun chapterLockedBeforeDownloadUpdatesTheCard() {
        fun book() = VideoItem(1, "https://www.pixiv.net/novel/series/456", 0).apply {
            state = "ok"
            platform = "Pixiv"
            key = "parse:1"
            novel = "小说系列 · 3 章"
            options = listOf(QualityOpt("整本 TXT", "TXT · 3 章", "text", 0, 0, 1, choice = "txt"))
        }
        val saved = JSONObject("""{"tag":"TXT · 2 章（共 3 章）","label":"能看的 2 章 TXT","novel":"能看 2 章，共 3 章","notice":"有 1 章看不了"}""")
        val item = book()
        val task = DownloadTask(1, item, 0, false, false)
        task.savedAs(saved)
        task.status = TaskStatus.DONE
        assertEquals("TXT · 2 章（共 3 章）", task.tag)
        assertEquals(task.tag, task.savedTag)
        assertFalse("还没告诉卡片", task.coversBatch(item))
        item.follow(task)
        assertTrue("不然每点一次「全部下载」都再下一份", task.coversBatch(item))
        assertEquals(listOf("能看的 2 章 TXT", "能看 2 章，共 3 章", "有 1 章看不了"), listOf(item.options.single().label, item.novel, item.notice))
        val again = book().apply { key = "parse:2" }
        again.follow(task)
        assertEquals("这期间重新解析过的，以新的为准", "TXT · 3 章", again.options.single().tag)
    }

    @Test fun otherDownloadsKeepTheirOwnTag() {
        val item = VideoItem(1, "https://example.com/1", 0).apply {
            key = "parse:1"
            options = listOf(QualityOpt("1080P", "1080P", "video", 0, 1080, 2, choice = "a"), QualityOpt("720P", "720P", "video", 0, 720, 2, choice = "b"))
        }
        val task = DownloadTask(1, item, 0, false, false)
        task.savedAs(JSONObject("""{"tag":"720P"}"""))          // 换了格式：说明里写着，选项还是原来那个
        item.follow(task)
        assertEquals(listOf("1080P", "720P"), listOf(task.tag, task.savedTag))
        assertEquals(listOf("1080P", "720P"), item.options.map { it.tag })
    }

    @Test fun wholeSeriesIsTextToo() {
        fun record(quality: String) = HistoryRecord(1, "书", "Pixiv", quality, "content://media/1", 9, 1.0, "", true)
        assertTrue(listOf("TXT", "TXT · 6 章", "TXT · 2 章（共 3 章）").all { record(it).isText })
        assertFalse(listOf("1080P", "原图 · 3 张", "").any { record(it).isText })
    }
}
