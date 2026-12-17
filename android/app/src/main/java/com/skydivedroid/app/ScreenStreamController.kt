package com.skydivedroid.app

import android.content.Context
import android.graphics.Bitmap
import android.graphics.PixelFormat
import android.hardware.display.DisplayManager
import android.hardware.display.VirtualDisplay
import android.media.ImageReader
import android.media.projection.MediaProjection
import android.os.Handler
import android.os.HandlerThread
import android.view.WindowManager
import java.io.ByteArrayOutputStream

/**
 * Continuous Android screen video streamer using MediaProjection + VirtualDisplay + ImageReader.
 *
 * Streams binary `SKDR` JPEG frames up to `targetFps` (default 12 FPS) whenever screen pixels
 * change, dropping to 1 FPS keepalive on static screens and relying on `acquireLatestImage()`
 * so capture never builds a frame backlog.
 */
class ScreenStreamController(
    private val context: Context,
    private val mediaProjection: MediaProjection,
    private val onBinaryFrame: (ByteArray) -> Unit,
    private val onStopped: () -> Unit,
    private val targetFps: Int = 12,
    private val maxHeight: Int = 1280,
    private val jpegQuality: Int = 72,
) {
    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private var imageReader: ImageReader? = null
    private var virtualDisplay: VirtualDisplay? = null

    private var lastEmitMs: Long = 0L
    private var lastFingerprint: Long = 0L
    private val minIntervalMs: Long = (1000L / targetFps.coerceIn(1, 30))
    private val keepaliveMs: Long = 1000L

    private val projectionCallback = object : MediaProjection.Callback() {
        override fun onStop() {
            stop()
            onStopped()
        }
    }

    fun start() {
        val wm = context.getSystemService(Context.WINDOW_SERVICE) as WindowManager
        val bounds = wm.currentWindowMetrics.bounds
        val origW = bounds.width().coerceAtLeast(1)
        val origH = bounds.height().coerceAtLeast(1)
        val dpi = context.resources.displayMetrics.densityDpi

        val scale = if (origH > maxHeight) maxHeight.toFloat() / origH.toFloat() else 1.0f
        val capW = (origW * scale).toInt().coerceAtLeast(2) and 1.inv()
        val capH = (origH * scale).toInt().coerceAtLeast(2) and 1.inv()

        val ht = HandlerThread("SkydiveScreenStream").apply { start() }
        val h = Handler(ht.looper)
        thread = ht
        handler = h

        mediaProjection.registerCallback(projectionCallback, h)

        val reader = ImageReader.newInstance(capW, capH, PixelFormat.RGBA_8888, 2)
        imageReader = reader
        reader.setOnImageAvailableListener({ r ->
            val img = r.acquireLatestImage() ?: return@setOnImageAvailableListener
            try {
                val now = System.currentTimeMillis()
                if (now - lastEmitMs < minIntervalMs) {
                    return@setOnImageAvailableListener
                }
                val plane = img.planes[0]
                val buffer = plane.buffer
                val pixelStride = plane.pixelStride
                val rowStride = plane.rowStride
                val rowPadding = rowStride - pixelStride * capW

                val rawBmp = Bitmap.createBitmap(
                    capW + rowPadding / pixelStride,
                    capH,
                    Bitmap.Config.ARGB_8888,
                )
                rawBmp.copyPixelsFromBuffer(buffer)
                val cropped = if (rowPadding > 0) {
                    Bitmap.createBitmap(rawBmp, 0, 0, capW, capH).also { rawBmp.recycle() }
                } else {
                    rawBmp
                }

                // Fast sampled pixel fingerprint to skip redundant static frames (<1 FPS keepalive)
                val fp = computeFingerprint(cropped)
                if (fp == lastFingerprint && (now - lastEmitMs) < keepaliveMs) {
                    cropped.recycle()
                    return@setOnImageAvailableListener
                }
                lastFingerprint = fp
                lastEmitMs = now

                val baos = ByteArrayOutputStream(48 * 1024)
                cropped.compress(Bitmap.CompressFormat.JPEG, jpegQuality, baos)
                cropped.recycle()

                val packet = Protocol.encodeBinaryFrame(
                    jpegBytes = baos.toByteArray(),
                    origWidth = origW,
                    origHeight = origH,
                    timestampMs = now,
                )
                onBinaryFrame(packet)
            } finally {
                img.close()
            }
        }, h)

        virtualDisplay = mediaProjection.createVirtualDisplay(
            "SkydiveDroidStream",
            capW,
            capH,
            dpi,
            DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
            reader.surface,
            null,
            h,
        )
    }

    private fun computeFingerprint(bmp: Bitmap): Long {
        var h = 1125899906842597L
        val stepX = (bmp.width / 12).coerceAtLeast(1)
        val stepY = (bmp.height / 16).coerceAtLeast(1)
        var y = stepY / 2
        while (y < bmp.height) {
            var x = stepX / 2
            while (x < bmp.width) {
                h = 31L * h + bmp.getPixel(x, y).toLong()
                x += stepX
            }
            y += stepY
        }
        return h
    }

    @Synchronized
    fun stop() {
        runCatching { virtualDisplay?.release() }
        virtualDisplay = null
        runCatching { imageReader?.setOnImageAvailableListener(null, null) }
        runCatching { imageReader?.close() }
        imageReader = null
        runCatching { mediaProjection.unregisterCallback(projectionCallback) }
        runCatching { mediaProjection.stop() }
        thread?.quitSafely()
        thread = null
        handler = null
    }
}
