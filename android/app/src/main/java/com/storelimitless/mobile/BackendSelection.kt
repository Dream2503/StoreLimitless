package com.storelimitless.mobile

import android.content.Context
import android.net.Uri
import android.util.Log
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.MimeTypeMap
import org.json.JSONObject
import java.io.ByteArrayInputStream
import java.net.HttpURLConnection
import java.net.URI
import java.net.URL

/** Choose one backend at startup. Remote native calls and APK-owned UI use the VM directly. */
internal object BackendSelection {
    const val LOCAL_API = "http://127.0.0.1:8000"
    private const val LOCAL_FRONTEND = "http://127.0.0.1:5173"
    private const val HOSTED_FRONTEND = "https://129-203-43-21.sslip.io:8000"
    private const val HEALTH = "$HOSTED_FRONTEND/health"
    private const val PREFS = "storelimitless_backend"
    private const val REMOTE = "remote"
    @Volatile var apiBase: String = LOCAL_API
        private set

    val isRemote: Boolean get() = apiBase != LOCAL_API
    val frontendOrigin: String get() = if (isRemote) HOSTED_FRONTEND else LOCAL_FRONTEND

    fun wasRemote(context: Context): Boolean =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(REMOTE, false)

    fun select(context: Context, origin: String) {
        require(origin == LOCAL_API || validatedHostedOrigin(origin) == origin)
        apiBase = origin
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putBoolean(REMOTE, isRemote).commit()
    }

    private fun validatedHostedOrigin(value: String): String? {
        val uri = runCatching { URI(value.trim()) }.getOrNull() ?: return null
        if (uri.scheme != "https"
            || !uri.host.equals("129-203-43-21.sslip.io", ignoreCase = true)
            || uri.userInfo != null
            || uri.port != 8000
            || uri.rawQuery != null
            || uri.rawFragment != null
            || uri.rawPath !in listOf("", "/")) return null
        return HOSTED_FRONTEND
    }

    private fun readJson(url: String, timeout: Int): Pair<Int, JSONObject?> {
        val connection = URL(url).openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = timeout
            connection.readTimeout = timeout
            connection.useCaches = false
            connection.setRequestProperty("Accept", "application/json")
            connection.setRequestProperty("User-Agent", "StoreLimitless-Android/1.0")
            val status = connection.responseCode
            if (status != 200) return status to null
            val body = connection.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
            return status to JSONObject(body)
        } finally {
            connection.disconnect()
        }
    }

    fun discoverHosted(): String? {
        return try {
            val origin = validatedHostedOrigin(HOSTED_FRONTEND) ?: return null
            val (status, health) = readJson(HEALTH, 3500)
            if (status == 200 && health?.optString("service") == "StoreLimitless" &&
                health.optString("status") == "ok") {
                origin
            } else null
        } catch (error: Exception) {
            Log.i("StoreLimitlessMobile", "Direct VM backend unavailable: ${error.javaClass.simpleName}")
            null
        }
    }

    private fun matchesOrigin(uri: Uri, origin: String): Boolean {
        val expected = Uri.parse(origin)
        val defaultPort = if (expected.scheme == "https") 443 else 80
        return uri.scheme == expected.scheme && uri.host.equals(expected.host, ignoreCase = true) &&
            (if (uri.port == -1) defaultPort else uri.port) ==
            (if (expected.port == -1) defaultPort else expected.port) &&
            uri.userInfo == null
    }

    fun isFrontendUrl(uri: Uri): Boolean = matchesOrigin(uri, frontendOrigin)
    fun isStreamUrl(uri: Uri): Boolean = matchesOrigin(uri, apiBase) &&
        uri.path.orEmpty().startsWith("/public/stream/")

    fun refreshStreamOrigin(context: Context, uri: Uri): Boolean {
        if (isStreamUrl(uri)) return true
        if (!isRemote) return false
        val origin = discoverHosted() ?: return false
        if (!matchesOrigin(uri, origin) || !uri.path.orEmpty().startsWith("/public/stream/")) return false
        select(context, origin)
        return true
    }

    private fun denied(): WebResourceResponse = WebResourceResponse(
        "text/plain", "UTF-8", 404, "Not Found", emptyMap(),
        ByteArrayInputStream("Not found".toByteArray(Charsets.UTF_8))
    )

    /** Use only APK-owned HTML/JS under the direct VM origin; no embedded Python server. */
    fun bundledResponse(context: Context, request: WebResourceRequest): WebResourceResponse? {
        val uri = request.url
        if (!isRemote || !matchesOrigin(uri, HOSTED_FRONTEND)) return null
        if (request.method != "GET") return denied()
        val path = uri.path.orEmpty().trimStart('/')
        if (path.split('/').any { it == "." || it == ".." } ||
            path.contains('\\') || path.contains('\u0000')) return denied()
        val first = path.substringBefore('/')
        // API and media requests must reach FastAPI on this same VM origin.
        // Only APK-owned UI documents/config/assets are intercepted locally.
        if (first in setOf("auth", "public", "health", "openapi.json", "docs", "redoc")) {
            return null
        }
        if (request.method != "GET") return denied()
        if (path == "config.js") {
            val js = "window.STORELIMITLESS_CONFIG = { API_URL: " + JSONObject.quote(apiBase) + " };"
            return WebResourceResponse("application/javascript", "UTF-8",
                200, "OK", mapOf("Cache-Control" to "no-store"),
                ByteArrayInputStream(js.toByteArray(Charsets.UTF_8)))
        }
        val asset = when {
            path == "vite.svg" || path.startsWith("assets/") -> path
            path == "index.html" || path.isEmpty() || first in setOf(
                "home", "guide", "login", "signup", "upload", "upload-tray",
                "clipboard", "dashboard", "view", "f", "s"
            ) -> "index.html"
            else -> return null
        }
        val extension = asset.substringAfterLast('.', "").lowercase()
        val mime = when (extension) {
            "html" -> "text/html"
            "js", "mjs" -> "application/javascript"
            "css" -> "text/css"
            "svg" -> "image/svg+xml"
            "wasm" -> "application/wasm"
            else -> MimeTypeMap.getSingleton().getMimeTypeFromExtension(extension)
                ?: "application/octet-stream"
        }
        return try {
            val headers = mutableMapOf("Cache-Control" to "no-store", "X-Content-Type-Options" to "nosniff")
            if (asset == "index.html") headers["Content-Security-Policy"] = "frame-src 'none'; object-src 'none'; base-uri 'none'"
            WebResourceResponse(mime, if (mime.startsWith("text/") || extension in setOf("js", "mjs", "svg")) "UTF-8" else null,
                200, "OK", headers, context.assets.open(asset))
        } catch (_: Exception) {
            denied()
        }
    }
}
