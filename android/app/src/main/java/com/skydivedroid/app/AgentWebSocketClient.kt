package com.skydivedroid.app

import android.net.Uri
import android.os.Handler
import android.os.Looper
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import org.json.JSONObject
import java.util.concurrent.TimeUnit

class AgentWebSocketClient(
    private val onConnected: () -> Unit,
    private val onDisconnected: (String) -> Unit,
    private val onMessage: (JSONObject) -> Unit,
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private val httpClient = OkHttpClient.Builder()
        .pingInterval(20, TimeUnit.SECONDS)
        .connectTimeout(8, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    @Volatile
    private var webSocket: WebSocket? = null
    private var currentUrl: String = ""
    private var currentToken: String = ""
    @Volatile
    private var shouldReconnect: Boolean = false

    fun connect(wsUrl: String, token: String = "") {
        currentUrl = wsUrl.trim()
        currentToken = token.trim()
        shouldReconnect = true
        openSocket()
    }

    private fun openSocket() {
        webSocket?.cancel()
        val finalUrl = if (currentToken.isNotEmpty()) {
            Uri.parse(currentUrl).buildUpon()
                .appendQueryParameter("token", currentToken)
                .build()
                .toString()
        } else {
            currentUrl
        }
        val req = Request.Builder().url(finalUrl).build()
        webSocket = httpClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(ws: WebSocket, response: Response) {
                if (ws !== webSocket) return
                mainHandler.post { onConnected() }
            }

            override fun onMessage(ws: WebSocket, text: String) {
                if (ws !== webSocket) return
                val obj = runCatching { JSONObject(text) }.getOrNull() ?: return
                mainHandler.post { onMessage(obj) }
            }

            override fun onFailure(ws: WebSocket, t: Throwable, response: Response?) {
                if (ws !== webSocket) return
                val reason = t.message ?: "Connection failed"
                mainHandler.post { onDisconnected(reason) }
                scheduleReconnect()
            }

            override fun onClosed(ws: WebSocket, code: Int, reason: String) {
                if (ws !== webSocket) return
                mainHandler.post { onDisconnected(reason.ifEmpty { "Closed ($code)" }) }
                if (code != 4401) {
                    scheduleReconnect()
                }
            }
        })
    }

    private fun scheduleReconnect() {
        if (!shouldReconnect) return
        mainHandler.postDelayed({
            if (shouldReconnect) openSocket()
        }, 2500L)
    }

    fun send(payload: String): Boolean = webSocket?.send(payload) ?: false

    /**
     * Send a binary video frame with backpressure protection: if the outbound
     * OkHttp queue already holds > 256 KB, drop this frame instead of building lag.
     */
    fun sendBinary(bytes: ByteArray): Boolean {
        val ws = webSocket ?: return false
        if (ws.queueSize() > 262_144L) {
            return false
        }
        return ws.send(ByteString.of(*bytes))
    }

    /** Send a binary voice utterance (`SKAU`) without dropping due to video queue traffic. */
    fun sendAudio(bytes: ByteArray): Boolean {
        val ws = webSocket ?: return false
        if (ws.queueSize() > 2_097_152L) {
            return false
        }
        return ws.send(ByteString.of(*bytes))
    }

    fun disconnect() {
        shouldReconnect = false
        mainHandler.removeCallbacksAndMessages(null)
        val ws = webSocket
        webSocket = null
        ws?.close(1000, "User stopped")
        httpClient.connectionPool.evictAll()
    }
}
