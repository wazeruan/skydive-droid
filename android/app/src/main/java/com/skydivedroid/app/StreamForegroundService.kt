package com.skydivedroid.app

import android.Manifest
import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.projection.MediaProjectionManager
import android.os.Build
import android.os.IBinder
import androidx.core.content.ContextCompat

/**
 * Android 14+ ForegroundService (`mediaProjection`) hosting continuous ScreenStreamController.
 * Forwards live binary `SKDR` video frames directly into SkydiveAccessibilityService.
 */
class StreamForegroundService : Service() {

    companion object {
        const val ACTION_START = "com.skydivedroid.app.ACTION_START_STREAM"
        const val ACTION_STOP = "com.skydivedroid.app.ACTION_STOP_STREAM"
        const val EXTRA_RESULT_CODE = "result_code"
        const val EXTRA_RESULT_DATA = "result_data"
        private const val CHANNEL_ID = "skydive_stream_channel"
        private const val NOTIF_ID = 4201

        @Volatile
        var isStreaming: Boolean = false
            private set
    }

    private var streamer: ScreenStreamController? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopStreamAndSelf()
            return START_NOT_STICKY
        }

        val resultCode = intent?.getIntExtra(EXTRA_RESULT_CODE, Activity.RESULT_CANCELED)
            ?: Activity.RESULT_CANCELED
        val resultData: Intent? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            intent?.getParcelableExtra(EXTRA_RESULT_DATA, Intent::class.java)
        } else {
            @Suppress("DEPRECATION")
            intent?.getParcelableExtra(EXTRA_RESULT_DATA)
        }

        if (resultCode != Activity.RESULT_OK || resultData == null) {
            stopSelf()
            return START_NOT_STICKY
        }

        startForegroundWithNotification()
        SkydiveAccessibilityService.instance?.onForegroundMicReady()
        val mpm = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        val projection = mpm.getMediaProjection(resultCode, resultData)
        if (projection == null) {
            stopStreamAndSelf()
            return START_NOT_STICKY
        }

        streamer?.stop()
        streamer = ScreenStreamController(
            context = this,
            mediaProjection = projection,
            onBinaryFrame = { packet ->
                SkydiveAccessibilityService.instance?.onStreamBinaryFrame(packet)
            },
            onStopped = {
                isStreaming = false
                SkydiveAccessibilityService.instance?.onStreamStopped()
                stopSelf()
            },
        ).also {
            it.start()
            isStreaming = true
        }
        return START_NOT_STICKY
    }

    private fun startForegroundWithNotification() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = NotificationChannel(
            CHANNEL_ID,
            "SkydiveDroid Live Stream",
            NotificationManager.IMPORTANCE_LOW,
        )
        nm.createNotificationChannel(channel)

        val notif = Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("SkydiveDroid Live Stream Active")
            .setContentText("Streaming screen frames to your Mac M4 Sico-GUI server")
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setOngoing(true)
            .build()

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            val hasMic = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.RECORD_AUDIO,
            ) == PackageManager.PERMISSION_GRANTED
            val fgsType = if (hasMic) {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION or
                    ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE
            } else {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
            }
            startForeground(NOTIF_ID, notif, fgsType)
        } else {
            startForeground(NOTIF_ID, notif)
        }
    }

    private fun stopStreamAndSelf() {
        isStreaming = false
        streamer?.stop()
        streamer = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        isStreaming = false
        streamer?.stop()
        streamer = null
        super.onDestroy()
    }
}
