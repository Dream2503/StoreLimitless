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
            connection.setRequestProperty("Cache-Control", "no-cache")
            connection.setRequestProperty("User-Agent", "StoreLimitless-Android/1.0")
            val status = connection.responseCode
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() }.orEmpty()
            val json = body.takeIf { it.isNotBlank() }?.let {
                runCatching { JSONObject(it) }.getOrNull()
            }
            return status to json
        } finally {
            connection.disconnect()
        }
    }

    private fun hasStoreLimitlessApi(document: JSONObject?): Boolean {
        val paths = document?.optJSONObject("paths") ?: return false
        // This fallback is only for older FastAPI deployments that predate
        // /health. Require real account routes, not just any JSON response.
        return paths.has("/auth/login") && paths.has("/auth/tree")
    }

    fun discoverHosted(): String? {
        val origin = validatedHostedOrigin(HOSTED_FRONTEND) ?: return null
        var lastFailure = "no response"

        for (attempt in 0 until 3) {
            try {
                val (status, health) = readJson(HEALTH, 8_000)
                if (status == 200 && health?.optString("service") == "StoreLimitless" &&
                    health.optString("status") == "ok") {
                    return origin
                }

                if (status == 404) {
                    val (schemaStatus, schema) = readJson("$HOSTED_FRONTEND/openapi.json", 8_000)
                    if (schemaStatus == 200 && hasStoreLimitlessApi(schema)) {
                        Log.i(
                            "StoreLimitlessMobile",
                            "Direct VM API accepted through the legacy OpenAPI readiness check."
                        )
                        return origin
                    }
                    lastFailure = "health route returned 404 and API schema check returned HTTP $schemaStatus"
                    break
                }

                val detail = health?.optString("detail").orEmpty().take(160)
                lastFailure = "health check returned HTTP $status" +
                    if (detail.isNotBlank()) ": $detail" else ""
                // A 503 means the server itself reports that it is not ready.
                // Retry transient gateway/server responses, but do not hide
                // authentication, routing, or application-level failures.
                if (status !in setOf(408, 425, 429, 500, 502, 503, 504)) break
            } catch (error: Exception) {
                lastFailure = "${error.javaClass.simpleName}: ${error.message.orEmpty().take(160)}"
            }

            if (attempt < 2) {
                try {
                    Thread.sleep(600L * (attempt + 1))
                } catch (interrupted: InterruptedException) {
                    Thread.currentThread().interrupt()
                    lastFailure = "health check was interrupted"
                    break
                }
            }
        }

        Log.w("StoreLimitlessMobile", "Direct VM backend unavailable: $lastFailure")
        return null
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
