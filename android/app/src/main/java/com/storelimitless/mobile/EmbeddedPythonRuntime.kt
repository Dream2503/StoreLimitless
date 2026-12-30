package com.storelimitless.mobile

import android.app.Activity
import android.content.Context
import android.util.Log
import com.chaquo.python.android.AndroidPlatform
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

/**
 * Owns the in-process CPython runtime and the two loopback servers.
 * The runtime is process-wide so Activity recreation does not restart FastAPI.
 */
internal object EmbeddedPythonRuntime {
    private const val TAG = "StoreLimitlessPython"
    private const val FRONTEND_DIR = "frontend-dist"
    private const val DIRECTORY_PREVIEW_MIGRATION_ASSET =
        "runtime/migrations/20261225030000_directory_preview_schema_cleanup.sql"
    @Volatile private var module: PyObject? = null
    @Volatile private var directoryRenderer: AndroidBhadooRenderer? = null

    @Synchronized
    fun start(context: Context): PyObject {
        val app = context.applicationContext
        val config: JSONObject = try {
            app.assets.open("runtime/mobile-env.json").bufferedReader(Charsets.UTF_8).use { reader ->
                JSONObject(reader.readText())
            }
        } catch (error: Exception) {
            throw IllegalStateException(
                "Android environment values were not bundled. Run 'python3 android/build_android.py' after configuring core/utils/env.py.",
                error
            )
        }
        val buildInfo = readBuildInfo(app)
        val databaseCaCertificate = installDatabaseCaCertificate(app)
        config.put("POSTGRES_CA_CERT_FILE_PATH", databaseCaCertificate?.absolutePath ?: "")
        val previewMigration = installDirectoryPreviewMigration(app)
        config.put("DIRECTORY_PREVIEW_SCHEMA_MIGRATION_PATH", previewMigration.absolutePath)

        if (!Python.isStarted()) {
            Python.start(AndroidPlatform(app))
        }

        val pythonModule = module ?: Python.getInstance().getModule("mobile_runtime").also {
            module = it
        }

        val activity = context as? Activity
            ?: throw IllegalArgumentException("Android's Activity context is required for WebView directory rendering.")
        val nativeDirectoryRenderer = directoryRenderer ?: AndroidBhadooRenderer().also {
            directoryRenderer = it
        }
        nativeDirectoryRenderer.attach(activity)
        pythonModule.callAttr("set_android_directory_renderer", nativeDirectoryRenderer)
        // Use the same visible layout as desktop data/: transfer/, logs.log,
        // logs.lock. Android's app-specific external
        // media directory is visible to file managers without broad permissions.
        val storageRoot = app.externalMediaDirs.firstOrNull()
            ?: throw IllegalStateException(
                "Shared Android media storage is unavailable. Check that phone storage is mounted."
            )
        check(storageRoot.mkdirs() || storageRoot.isDirectory) {
            "Could not create StoreLimitless storage at ${storageRoot.absolutePath}."
        }
        check(storageRoot.canWrite()) {
            "StoreLimitless storage is not writable: ${storageRoot.absolutePath}."
        }

        // Older Android builds used a file-based flock lock for logging.
        // The Android runtime now uses an in-process lock, so remove that
        // obsolete zero-byte lock file from the visible data directory.
        File(storageRoot, "logs.lock").delete()

        val transferDirectory = File(storageRoot, "transfer")
        check(transferDirectory.mkdirs() || transferDirectory.isDirectory) {
            "Could not create StoreLimitless transfer directory."
        }

        // Preserve user files, backups, logs, and reusable transfer data from older
        // layouts. Operational state is volatile process memory and is intentionally
        // not imported from any legacy on-disk state database.
        migrateLegacyRuntimeData(app.filesDir, storageRoot, transferDirectory)
        migratePreviousSharedLayout(storageRoot, transferDirectory)

        // Compare the source-derived backend identity from this APK with the
        // last successfully started build. If backend code changed, remove
        // disposable Python/WebView caches before importing any backend module.
        val backendChanged = prepareRuntimeForBuild(app, transferDirectory, buildInfo)
        Log.i(
            TAG,
            "Runtime build versionCode=${buildInfo.optLong("versionCode")} " +
                "backendChanged=$backendChanged backend=${buildInfo.getString("backendFingerprint")}"
        )

        // Static frontend assets are packaged with the APK, not user data.
        // Install them whenever their source fingerprint changes, independent
        // of the human-readable versionName (which may remain unchanged).
        val logsDirectory = storageRoot
        val frontendDirectory = File(app.filesDir, FRONTEND_DIR)
        installFrontendAssets(app, frontendDirectory, buildInfo.getString("frontendFingerprint"))

        val result = pythonModule.callAttr(
            "start",
            storageRoot.absolutePath,
            frontendDirectory.absolutePath,
            config.toString(),
            logsDirectory.absolutePath
        )
        Log.i(TAG, "Embedded localhost server start requested: $result")
        return pythonModule
    }

    @Synchronized
    fun statusText(context: Context): String {
        return start(context).callAttr("status_text").toString()
    }

    @Synchronized
    fun detachDirectoryRenderer(activity: Activity) {
        directoryRenderer?.detach(activity)
    }

    @Synchronized
    fun stop() {
        try {
            module?.callAttr("stop")
        } catch (error: Exception) {
            Log.w(TAG, "Local server shutdown request failed", error)
        }
    }

    private fun copyTreeMissing(source: File, destination: File) {
        if (!source.exists()) return
        if (source.isDirectory) {
            check(destination.mkdirs() || destination.isDirectory) {
                "Could not create migrated directory: ${destination.absolutePath}"
            }
            source.listFiles()?.forEach { child ->
                copyTreeMissing(child, File(destination, child.name))
            }
        } else if (!destination.exists()) {
            destination.parentFile?.let { parent ->
                check(parent.mkdirs() || parent.isDirectory)
            }
            source.inputStream().use { input ->
                destination.outputStream().use { output -> input.copyTo(output) }
            }
        }
    }

    private fun migrateLegacyRuntimeData(
        oldPrivateRoot: File,
        sharedRoot: File,
        transferDirectory: File
    ) {
        listOf("logs.log", "logs.lock")
            .forEach { name ->
                copyTreeMissing(File(oldPrivateRoot, name), File(sharedRoot, name))
            }

        copyTreeMissing(File(oldPrivateRoot, "transfer"), transferDirectory)
        copyTreeMissing(File(oldPrivateRoot, "backup"), File(transferDirectory, "backup"))
    }

    private fun migratePreviousSharedLayout(sharedRoot: File, transferDirectory: File) {
        val oldLogs = File(sharedRoot, "logs")
        listOf("logs.log", "logs.lock", "mobile-startup.log").forEach { name ->
            copyTreeMissing(File(oldLogs, name), File(sharedRoot, name))
        }
        copyTreeMissing(File(sharedRoot, "backup"), File(transferDirectory, "backup"))
        copyTreeMissing(File(sharedRoot, "cache"), File(transferDirectory, ".cache"))
        copyTreeMissing(File(sharedRoot, "tmp"), File(transferDirectory, ".tmp"))
        copyTreeMissing(File(sharedRoot, "home"), File(transferDirectory, ".home"))

        // The old public frontend copy is disposable and is now kept privately.
        File(sharedRoot, FRONTEND_DIR).deleteRecursively()
        if (oldLogs.isDirectory && oldLogs.listFiles().isNullOrEmpty()) {
            oldLogs.delete()
        }
        File(sharedRoot, "backup").deleteRecursively()
        File(sharedRoot, "cache").deleteRecursively()
        File(sharedRoot, "tmp").deleteRecursively()
        File(sharedRoot, "home").deleteRecursively()
    }

    private fun installDatabaseCaCertificate(context: Context): File? {
        // A custom VM CA is optional: public CA chains are verified using
        // Certifi inside Python. Keep private roots in app-private storage.
        val directory = File(context.filesDir, "certificates")
        check(directory.mkdirs() || directory.isDirectory) {
            "Could not create the private PostgreSQL certificate directory."
        }
        val certificate = File(directory, "postgres-ca.crt")
        val temporary = File(directory, ".postgres-ca.crt.tmp")
        val input = try {
            context.assets.open("runtime/postgres-ca.crt")
        } catch (_: java.io.FileNotFoundException) {
            // Remove an obsolete CA from an older APK so it cannot override
            // the current VM's public certificate chain.
            certificate.delete()
            return null
        }

        try {
            input.use { source ->
                FileOutputStream(temporary).use { output ->
                    source.copyTo(output)
                    output.fd.sync()
                }
            }
            val pem = temporary.readText(Charsets.US_ASCII)
            check(pem.contains("-----BEGIN CERTIFICATE-----") &&
                pem.contains("-----END CERTIFICATE-----")) {
                "The bundled VM PostgreSQL CA certificate is not valid PEM."
            }
            if (certificate.exists()) {
                check(certificate.delete()) {
                    "Could not replace the previous VM PostgreSQL CA certificate."
                }
            }
            check(temporary.renameTo(certificate)) {
                "Could not install the bundled VM PostgreSQL CA certificate."
            }
            check(certificate.isFile && certificate.length() > 0) {
                "The installed VM PostgreSQL CA certificate is empty."
            }
            return certificate
        } finally {
            temporary.delete()
        }
    }

    private fun installDirectoryPreviewMigration(context: Context): File {
        val directory = File(context.filesDir, "schema-migrations")
        check(directory.mkdirs() || directory.isDirectory) {
            "Could not create StoreLimitless private schema-migration directory."
        }

        val filename = DIRECTORY_PREVIEW_MIGRATION_ASSET.substringAfterLast('/')
        val destination = File(directory, filename)
        val temporary = File(directory, "$filename.tmp")
        val contents = try {
            context.assets.open(DIRECTORY_PREVIEW_MIGRATION_ASSET).use { it.readBytes() }
        } catch (error: Exception) {
            throw IllegalStateException(
                "The APK is missing its directory preview schema migration. Rebuild StoreLimitless with the current Android builder.",
                error
            )
        }
        check(contents.isNotEmpty()) {
            "The APK contains an empty directory preview schema migration."
        }

        if (destination.isFile && destination.readBytes().contentEquals(contents)) {
            return destination
        }

        try {
            FileOutputStream(temporary).use { output ->
                output.write(contents)
                output.fd.sync()
            }
            if (destination.exists()) {
                check(destination.delete()) {
                    "Could not replace the installed directory preview schema migration."
                }
            }
            check(temporary.renameTo(destination)) {
                "Could not install the directory preview schema migration."
            }
            check(destination.isFile && destination.length() == contents.size.toLong()) {
                "The installed directory preview schema migration is incomplete."
            }
        } finally {
            temporary.delete()
        }
        return destination
    }

    private fun readBuildInfo(context: Context): JSONObject {
        val info = try {
            context.assets.open("runtime/build-info.json").bufferedReader(Charsets.UTF_8).use { reader ->
                JSONObject(reader.readText())
            }
        } catch (error: Exception) {
            throw IllegalStateException(
                "The APK is missing its runtime build identity. Rebuild StoreLimitless with the current Android builder.",
                error
            )
        }

        for (key in listOf("backendFingerprint", "frontendFingerprint")) {
            val fingerprint = info.optString(key)
            check(fingerprint.matches(Regex("[a-f0-9]{64}"))) {
                "The APK contains an invalid $key."
            }
        }
        check(info.optInt("schema") == 1) { "The APK uses an unsupported runtime build identity schema." }
        check(info.optString("buildTimestampUtc").matches(Regex("\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}Z"))) {
            "The APK is missing a valid UTC build timestamp."
        }
        return info
    }

    private fun prepareRuntimeForBuild(
        context: Context,
        transferDirectory: File,
        buildInfo: JSONObject
    ): Boolean {
        val backendMarker = File(context.filesDir, ".storelimitless-backend-build")
        val expectedBackend = buildInfo.getString("backendFingerprint")
        val backendChanged = !backendMarker.isFile ||
            backendMarker.readText().trim() != expectedBackend

        val frontendMarker = File(File(context.filesDir, FRONTEND_DIR), ".storelimitless-version")
        val expectedFrontend = buildInfo.getString("frontendFingerprint")
        val frontendChanged = !frontendMarker.isFile ||
            frontendMarker.readText().trim() != expectedFrontend

        if (!backendChanged && !frontendChanged) {
            return false
        }

        Log.i(
            TAG,
            "Runtime build changed; backendChanged=$backendChanged " +
                "frontendChanged=$frontendChanged. Clearing disposable caches."
        )

        if (backendChanged) {
            // These directories contain generated Python state and temporary
            // data, not user files or transfer records. Android operational job/session state is process-local.
            listOf(".cache", ".tmp", ".home").forEach { name ->
                val directory = File(transferDirectory, name)
                if (directory.exists()) {
                    check(directory.deleteRecursively()) {
                        "Could not clear the old runtime cache: ${directory.absolutePath}"
                    }
                }
            }

            // Remove Python bytecode caches that may shadow freshly packaged source.
            context.filesDir.walkTopDown()
                .filter { it.isDirectory && it.name == "__pycache__" }
                .toList()
                .forEach { directory ->
                    check(directory.deleteRecursively()) {
                        "Could not clear Python bytecode cache: ${directory.absolutePath}"
                    }
                }

        }

        // WebView HTTP cache and temporary updater downloads are disposable.
        // Clear it for either frontend or backend changes so no old local API/UI
        // response survives the newly installed package.
        if (context.cacheDir.exists()) {
            check(context.cacheDir.deleteRecursively()) {
                "Could not clear the old application cache."
            }
        }
        check(context.cacheDir.mkdirs() || context.cacheDir.isDirectory) {
            "Could not recreate the application cache directory."
        }

        // Commit the backend fingerprint only after every required cache
        // invalidation has succeeded. A failed cleanup is retried next launch.
        if (backendChanged) {
            val temporaryMarker = File(context.filesDir, backendMarker.name + ".tmp")
            temporaryMarker.writeText(expectedBackend + "\n", Charsets.UTF_8)
            if (backendMarker.exists()) {
                check(backendMarker.delete()) { "Could not replace the backend build marker." }
            }
            check(temporaryMarker.renameTo(backendMarker)) {
                "Could not save the backend build marker."
            }
        }

        return backendChanged
    }

    private fun installFrontendAssets(
        context: Context,
        destination: File,
        frontendFingerprint: String
    ) {
        val indexFile = File(destination, "index.html")
        val versionMarker = File(destination, ".storelimitless-version")
        val installedVersion = frontendFingerprint

        if (
            indexFile.isFile &&
            indexFile.length() > 0 &&
            versionMarker.isFile &&
            versionMarker.readText().trim() == installedVersion
        ) {
            return
        }

        destination.deleteRecursively()
        check(destination.mkdirs() || destination.isDirectory) {
            "Could not create shared StoreLimitless frontend directory."
        }

        fun copyAsset(source: String, target: File) {
            val children = context.assets.list(source).orEmpty()
            if (children.isNotEmpty()) {
                check(target.mkdirs() || target.isDirectory)
                children.forEach { child ->
                    val childSource = if (source.isEmpty()) child else "$source/$child"
                    copyAsset(childSource, File(target, child))
                }
            } else {
                target.parentFile?.mkdirs()
                context.assets.open(source).use { input ->
                    FileOutputStream(target).use { output -> input.copyTo(output) }
                }
            }
        }

        // Runtime configuration contains credentials and the database CA. It
        // belongs to the native runtime only, never in the served frontend tree.
        val privateRuntimeAssets = setOf("runtime", "mobile-env.json", "postgres-ca.crt")
        val rootAssets = context.assets.list("").orEmpty().filterNot { it in privateRuntimeAssets }
        check(rootAssets.isNotEmpty()) { "The APK does not contain the bundled React frontend." }
        rootAssets.forEach { name -> copyAsset(name, File(destination, name)) }
        check(indexFile.isFile && indexFile.length() > 0) {
            "The bundled React frontend is missing index.html."
        }
        versionMarker.writeText(installedVersion + "\n", Charsets.UTF_8)
        Log.i(TAG, "Installed frontend assets fingerprint=$installedVersion")
    }
}
