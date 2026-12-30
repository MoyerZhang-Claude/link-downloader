package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class FileNamingTest {
    private val item = JSONObject().put("title", "今天过得好舒服").put("author", "阿文")
        .put("workId", "BV123").put("published", "20260820").put("tag", "1080P")

    @Test fun oldDefaultUntilEditedAndOnlyTitleForNewInstall() {
        assertEquals("今天过得好舒服", FileNaming.read(null, fresh = true).base(item, "video"))
        val old = FileNaming.read(null)
        assertEquals("今天过得好舒服 [1080P]", old.base(item, "video"))
        assertEquals("今天过得好舒服 [1080P]", FileNaming.read(old.copy(group = 2).encoded).base(item, "video"))
        assertEquals("今天过得好舒服_1080P_阿文", old.toggle("author").base(item, "video"))
        assertEquals("今天过得好舒服", old.base(item, "gallery"))
        assertEquals(FileNaming(), FileNaming.read("corrupt"))
    }

    @Test fun orderingExamplesAndMissingParts() {
        val rule = FileNaming().toggle("author").move(1, 0).toggle("id").toggle("saved").toggle("published").toggle("quality")
        assertEquals("阿文_今天过得好舒服_BV123_20261229_20260820_1080P", rule.base(item, "video", today = "20261229"))
        assertEquals(rule, FileNaming.read(rule.encoded))
        assertEquals(FileNaming(), FileNaming().toggle("title"))
        val onlyQuality = FileNaming().toggle("quality").toggle("title")
        for (kind in listOf("audio", "gallery", "text", "image", "cover"))
            assertEquals("今天过得好舒服", onlyQuality.base(item, kind))
        for (tag in listOf("默认", "动图"))
            assertEquals("今天过得好舒服", onlyQuality.base(JSONObject(item.toString()).put("tag", tag), "video"))
        item.remove("published")
        item.remove("workId")
        item.remove("author")
        assertEquals("今天过得好舒服_20261229", rule.base(item, "audio", today = "20261229"))
        assertEquals("今天过得好舒服_20261229_1080P", rule.base(item, "video", today = "20261229"))
    }

    @Test fun episodeIsOptionalAndSurvivesReopeningAList() {
        val raw = JSONObject().put("url", "video").put("numbering", JSONObject().put("episode", "第02集 P2"))
        val entry = episodesOf(org.json.JSONArray().put(raw)).single()
        val restored = episodesOf(entriesJson(listOf(entry))).single()
        val naming = FileNaming().toggle("episode").move(1, 0)
        assertEquals(naming, FileNaming.read(naming.encoded))
        assertEquals("今天过得好舒服", naming.base(item, "video"))
        item.put("episode", JSONObject(restored.playlet).getString("episode"))
        assertEquals("第02集 P2_今天过得好舒服", naming.base(item, "video"))
        assertEquals("今天过得好舒服", FileNaming().base(item, "video"))
        item.put("title", "第03集 旅行").put("episode", "第03集")
        assertEquals("第03集 旅行", naming.base(item, "video"))
        assertEquals("第03集_今天过得好舒服.mp4", naming.sample())
    }

    @Test fun savedJobKeepsOriginalChoiceAndOldRowsStillLoad() {
        val naming = FileNaming(listOf("saved", "title", "id"), group = 2)
        val row = VideoJob(nameRules = naming)
        val json = row.json()
        val task = VideoJob.parse(json).pausedTask(1)
        assertEquals(naming, task.nameRules)
        assertEquals(naming, task.newJob().nameRules)
        assertEquals("视频平台/阿文", task.nameRules.folders("视频平台", "阿文"))
        assertEquals(FileNaming.read(null), VideoJob.parse(json.apply { remove("naming") }).nameRules)
        assertFalse(row.copy(history = 1).json().has("naming"))
    }

    @Test fun noPathTraversalMissingAuthorAndFilenameBudget() {
        val rules = FileNaming(FILE_FIELDS.keys.toList(), group = 2)
        assertEquals("其它/未知作者", rules.folders("", ""))
        assertEquals("其它/未知作者", rules.folders("../..", "\u0000/./..\\.."))
        val folders = rules.folders("../a/b", "\\..\\..\\c\u0000")
        assertEquals(2, folders.split('/').size)
        assertTrue(folders.split('/').none { it.isBlank() || it.startsWith('.') || '\\' in it || '\u0000' in it })
        assertEquals("测试", rules.copy(group = 1).folders("测试", "作者"))
        assertEquals("", rules.copy(group = 0).folders("测试", "作者"))
        assertEquals("作品", Storage.subpath("", "作品"))
        assertEquals("字幕", Storage.subpath("字幕", ""))
        assertEquals("字幕/平台/作者", Storage.subpath("字幕", "平台/作者"))
        item.put("title", "字".repeat(80) + " p128 课程 / 简介")
            .put("author", "作".repeat(80)).put("workId", "😅".repeat(60))
            .put("tag", "杜比视界4K60帧] [片段 10h00m00s-12h34m56s")
        val name = rules.base(item, "video", section = 36000.0 to 45296.0, burn = true)
        assertTrue(name, " p128" in name)
        assertTrue(name, name.endsWith("_杜比视界4K60帧 [片段 10h00m00s-12h34m56s] [弹幕版]"))
        assertFalse('/' in name)
        for (suffix in listOf(" (99) [封面] (99).jpg", " (99).zh-Hans-orig (99).srt", " (99) (99).xml"))
            assertTrue(name, (".pending-1799999999-" + name + suffix).toByteArray().size <= 255)
        assertEquals("今天 [片段 0m10s-1m30s]", FileNaming().base(item.put("title", "今天"), "audio", 10.0 to 90.0))
    }

    @Test fun audioContainersKeepTheExtensionAndAudioRouteWhenCreatingFiles() {
        for (ext in listOf("webm", "mp4")) {
            val target = Storage.mediaTarget("movies", "audio", ext, "网页")
            assertEquals("video/$ext", target.creationMime("音轨 (1).${ext.uppercase()}"))
            assertEquals("audio/$ext", target.mime)
            assertEquals("音频/网页", target.folder)
            assertFalse(target.movies || target.pictures)
        }
        for ((ext, type) in listOf("m4a" to "audio/mp4", "mp3" to "audio/mpeg")) {
            val target = Storage.mediaTarget("tree", "audio", ext, "")
            assertEquals(type, target.creationMime("带.mp4.的歌名.$ext"))
        }
    }

    @Test fun sameRouteForSavingAndShowing() {
        val folders = "视频平台/作者"
        for (location in listOf("tree", "movies", "download")) {
            val audio = Storage.mediaTarget(location, "audio", "webm", folders)
            assertEquals("audio/webm", audio.mime)
            assertFalse(audio.movies || audio.pictures)
            assertEquals("音频/$folders", audio.folder)
            assertEquals("「下载/链接解析下载器/音频/$folders」", audio.describe(null))
            for (ext in listOf("txt", "epub"))
                assertEquals("小说/$folders", Storage.mediaTarget(location, "text", ext, folders).folder)
            val video = Storage.mediaTarget(location, "video", "webm", folders)
            assertEquals("video/webm", video.mime)
            assertEquals(location == "movies", video.movies)
            assertEquals(folders, video.folder)
            assertTrue(Storage.mediaTarget(location, "image", "gif", folders).pictures)
            assertEquals("audio/mpeg", Storage.mediaTarget(location, "audio", "mp3", "").mime)
        }
    }
}
