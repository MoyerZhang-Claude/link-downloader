package com.videodl.app

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI

internal const val XUNLEI_ORIGIN = "https://pan.xunlei.com"
internal val xunleiProfileId = Regex("[a-f0-9]{32}")
private val shareId = Regex("[A-Za-z0-9_-]{6,128}")
private val requestId = Regex("[A-Za-z0-9_-]{1,128}")
private val remoteId = Regex("[A-Za-z0-9_+=-]{1,256}")
private val fileDigest = Regex("[A-Fa-f0-9]{40}")
private val fileFields = setOf("profile", "shareId", "owner", "fileId")
private val transferFields = fileFields + setOf("digest", "name", "bytes")
private val magnetFields = setOf("profile", "owner", "infoHash")
private val infoHash = Regex("[a-f0-9]{40}")
private val errors = setOf("login", "verify", "file", "timeout", "operation", "origin", "network",
    "magnet", "magnetConflict", "magnetPending", "magnetFailed", "magnetHistory", "quota",
    "retained", "space", "restore", "missing", "noLink", "changed", "conflict")

private fun magnetPart(s: String) = s.isNotBlank() && s.length <= 1024 && s != "." && s != ".." &&
    s.none { it.isISOControl() || it == '/' || it == '\\' }

private fun magnetPath(s: String) = s.length in 1..4096 && s.count { it == '/' } < 64 && s.split('/').all(::magnetPart)

// 与引擎的转存回执一致，根目录和原文件都不能当作待清理的副本。
private fun separateCopy(dir: String, backup: String, fileId: String?) =
    remoteId.matches(dir) && remoteId.matches(backup) && fileId != null &&
        dir != "0" && backup != "0" && dir != backup && dir != fileId && backup != fileId

private fun officialPage(url: String?, allowAccount: Boolean = false): URI? {
    val uri = runCatching { URI(url ?: return null) }.getOrNull() ?: return null
    val authority = uri.rawAuthority ?: return null
    if (authority.any { it.code > 127 }) return null
    if (!uri.scheme.equals("https", true)) return null
    return when (authority.lowercase()) {
        "pan.xunlei.com", "pan.xunlei.com:443" -> uri
        "i.xunlei.com", "i.xunlei.com:443" -> uri.takeIf { allowAccount }
        else -> null
    }
}

// 窄屏官网会把「登录查看我的云盘」导航到账号站，而不是嵌在云盘页中。
// 账号站只用于交互登录，不接收文件请求，也不接受它发来的引擎消息。
internal fun isXunleiLoginPage(url: String?) = officialPage(url, allowAccount = true) != null
internal fun isXunleiPage(url: String?) = officialPage(url) != null
internal fun xunleiError(code: String): JSONObject = JSONObject().put("error", code)

/** 只把官网需要的业务参数发给页面。浏览器配置名、引擎请求编号都留在本地。 */
internal class XunleiRequest private constructor(
    val id: String, val op: String, val profile: String?, val payload: String, private val path: String,
    private val fileId: String?,
) {
    val url = XUNLEI_ORIGIN + path

    fun matches(url: String?): Boolean {
        val page = officialPage(url) ?: return false
        return when (op) {
            "account", "saved", "trash" -> true
            "magnetList", "magnetSave", "magnetFile" -> page.rawPath == "/"
            "forget" -> false
            else -> page.rawPath.removeSuffix("/") == path
        }
    }

    companion object {
        fun parse(request: JSONObject): XunleiRequest? {
            val id = request.opt("id") as? String ?: return null
            if (!requestId.matches(id)) return null
            val op = request.opt("op") as? String ?: return null
            val required = when (op) {
                "account", "forget" -> setOf("profile")
                "list" -> setOf("shareId")
                "link" -> fileFields
                "magnetList" -> magnetFields
                "magnetSave" -> magnetFields + "name"
                "magnetFile" -> magnetFields + setOf("taskId", "path", "bytes")
                "stage" -> transferFields
                "saved", "trash" -> transferFields + setOf("dir", "backup")
                else -> return null
            }
            if (required.any { !request.has(it) }) return null
            val allowed = when (op) {
                "list" -> required + setOf("pass", "folder", "page")
                "link", "stage" -> required + setOf("pass", "folder")
                "magnetFile" -> required + "digest"
                else -> required
            }
            val data = JSONObject().put("op", op)
            for (key in request.keys()) {
                if (key == "id" || key == "op") continue
                if (key !in allowed) return null
                val value = request.opt(key) as? String ?: return null
                val valid = when (key) {
                    "profile" -> xunleiProfileId.matches(value)
                    "shareId" -> shareId.matches(value)
                    "pass" -> value.length <= 64 && value.none { it.isISOControl() }
                    "page" -> value.length <= 4096 && value.none { it.isISOControl() }
                    "owner" -> value != "0" && remoteId.matches(value)
                    "infoHash" -> infoHash.matches(value)
                    "taskId" -> value != "0" && remoteId.matches(value)
                    "path" -> magnetPath(value)
                    "fileId" -> (op == "link" || value != "0") && remoteId.matches(value)
                    "digest" -> fileDigest.matches(value)
                    "name" -> if (op == "magnetSave") magnetPart(value)
                              else value.length in 1..1024 && value.none { it.isISOControl() }
                    "bytes" -> value.length in 1..19 && value.all { it in '0'..'9' }
                    else -> remoteId.matches(value)
                }
                if (!valid) return null
                if (key != "profile") data.put(key, value)
            }
            val profile = request.opt("profile") as? String
            val fileId = data.opt("fileId") as? String
            if ((op == "saved" || op == "trash") && !separateCopy(data.getString("dir"), data.getString("backup"), fileId))
                return null
            val path = when (op) {
                "list", "link", "stage" -> "/s/" + data.getString("shareId")
                else -> "/"
            }
            return XunleiRequest(id, op, profile, data.toString(), path, fileId)
        }
    }

    /** 同样只允许传回约定的字段。网页错误、验证信息和任意额外数据不进入引擎或日志。 */
    fun result(raw: String): JSONObject = runCatching {
        if (raw.length > 2_000_000) return xunleiError(if (op == "magnetList") "magnet" else "network")
        val reply = JSONObject(raw)
        if (reply.has("error")) return xunleiError((reply.opt("error") as? String)?.takeIf { it in errors } ?: "network")
        if (op == "account") {
            val uid = reply.get("uid") as String
            require(uid.isEmpty() || remoteId.matches(uid))
            return JSONObject().put("uid", uid)
        }
        val status = reply.get("status") as String
        require(status.length in 1..64 && status.all { it in 'A'..'Z' || it in '0'..'9' || it == '_' })
        val output = JSONObject().put("status", status)
        if (op == "magnetSave" && status in setOf("OK", "PENDING")) {
            val task = reply.get("taskId") as String
            require(task != "0" && remoteId.matches(task))
            return output.put("taskId", task)
        }
        if (status != "OK") return output
        when (op) {
            "magnetList" -> {
                val title = reply.get("title") as String
                val entries = reply.getJSONArray("files")
                require(magnetPart(title) && entries.length() in 1..10000 && !reply.has("next"))
                val files = JSONArray()
                for (i in 0 until entries.length()) {
                    val entry = entries.getJSONObject(i)
                    val name = entry.get("path") as String
                    val size = entry.get("size") as String
                    val digest = entry.get("digest") as String
                    require(magnetPath(name) && size.length in 1..19 && size.all { it in '0'..'9' })
                    require(digest.isEmpty() || fileDigest.matches(digest))
                    files.put(JSONObject().put("path", name).put("size", size).put("digest", digest))
                }
                output.put("title", title).put("files", files)
            }
            "magnetFile" -> {
                val digest = reply.get("digest") as String
                require(fileDigest.matches(digest))
                output.put("digest", digest).put("url", downloadUrl(reply))
            }
            "list" -> {
                val entries = reply.getJSONArray("files")
                require(entries.length() <= 100)
                val files = JSONArray()
                for (i in 0 until entries.length()) files.put(project(entries.getJSONObject(i)))
                output.put("files", files).put("title", reply.opt("title") as? String ?: "")
                    .put("next", reply.opt("next") as? String ?: "")
            }
            "link" -> {
                if (reply.has("digest")) {
                    val digest = reply.get("digest") as String
                    require(digest.isEmpty() || fileDigest.matches(digest))
                    output.put("digest", digest)
                }
                output.put("file", project(reply.getJSONObject("file"))).put("url", downloadUrl(reply))
            }
            "stage" -> {
                val dir = reply.get("dir") as String
                val backup = reply.get("backup") as String
                require(separateCopy(dir, backup, fileId))
                output.put("dir", dir).put("backup", backup).put("owned", reply.get("owned") as Boolean)
            }
            "saved" -> output.put("url", downloadUrl(reply))
            "trash" -> output
            else -> xunleiError("operation")
        }
    }.getOrElse { xunleiError("network") }

    private fun downloadUrl(reply: JSONObject): String {
        val address = reply.get("url") as String
        if (op == "link" && address.isEmpty()) return address
        val uri = URI(address)
        require(uri.scheme == "https" && uri.rawAuthority == uri.host && uri.host.endsWith(".xunlei.com", true))
        return address
    }

    private fun project(file: JSONObject): JSONObject {
        val result = JSONObject()
        for (key in listOf("id", "kind", "size", "modified", "name"))
            result.put(key, file.get(key) as String)
        return result
    }
}

/** 一条引擎请求只用一个交换对象。握手和结果必须来自同一个顶层文档。 */
internal class XunleiExchange(private val request: XunleiRequest) {
    private var frame: Any? = null
    private var closed = false

    fun pageStarted(url: String?): JSONObject? {
        if (closed) return null
        // 官网即使只刷新原页，也可能已经收到上一页的写操作。回执丢失时交给引擎核对。
        val error = when {
            !request.matches(url) -> "origin"
            frame == null -> return null
            request.op == "magnetSave" -> "magnetPending"
            request.op == "stage" -> "restore"
            request.op == "trash" -> "retained"
            else -> null
        }
        if (error != null) {
            close()
            return xunleiError(error)
        }
        frame = null // 只读请求允许新文档重新握手，原文档的回信作废。
        return null
    }

    fun receive(from: Any, main: Boolean, source: String?, url: String?, message: String,
                send: (String) -> Unit): JSONObject? {
        if (closed || !main || !isXunleiPage(source) || !request.matches(url)) return null
        if (message == "ready") {
            if (frame == null) {
                frame = from
                send(request.payload)
            }
            return null
        }
        if (frame !== from) return null
        close()
        return request.result(message)
    }

    fun close() { frame = null; closed = true }
}
