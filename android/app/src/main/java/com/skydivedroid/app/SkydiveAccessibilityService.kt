package com.skydivedroid.app

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Path
import android.graphics.Rect
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.util.Base64
import android.view.Display
import android.view.accessibility.AccessibilityEvent
import android.view.accessibility.AccessibilityNodeInfo
import org.json.JSONObject
import java.io.ByteArrayOutputStream

class SkydiveAccessibilityService : AccessibilityService() {

    companion object {
        @Volatile
        var instance: SkydiveAccessibilityService? = null
            private set

        const val PREFS_NAME = "skydive_droid_prefs"
        const val KEY_WS_URL = "ws_url"
        const val KEY_AUTH_TOKEN = "auth_token"
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var overlay: OverlayController
    private lateinit var voice: VoiceEngine
    @Volatile
    private var wsClient: AgentWebSocketClient? = null

    @Volatile
    private var activeGoal = ""
    @Volatile
    private var running = false
    @Volatile
    private var waitingConfirm = false
    @Volatile
    private var wsConnected = false
    private var captureScheduled = false
    private var lastUiPushMs: Long = 0L

    override fun onServiceConnected() {
        super.onServiceConnected()
        instance = this
        overlay = OverlayController(
            context = this,
            onToggleMic = { toggleVoice() },
            onStop = { stopSession() },
            onConfirmDecision = { cid, approved ->
                waitingConfirm = false
                wsClient?.send(Protocol.confirm(cid, approved))
                overlay.updateStatus(if (approved) "Approved, executing..." else "Cancelled")
            },
        )
        voice = VoiceEngine(
            context = this,
            onAudioUtterance = { pcmBytes, sampleRate, mediaPlaying ->
                val pkt = Protocol.encodeBinaryAudio(pcmBytes, sampleRate, mediaPlaying)
                val sent = wsClient?.sendAudio(pkt) ?: false
                if (sent) {
                    if (!mediaPlaying) {
                        overlay.updateStatus("Transcribing...", micActive = voice.isListening())
                    }
                } else {
                    overlay.updateStatus("Not connected to Mac M4", micActive = voice.isListening())
                }
            },
            onReady = {
                if (!running) {
                    overlay.updateStatus("Hands-free LIVE — speak!", micActive = true)
                }
            },
            onSpeechActive = { active ->
                if (active && !running) {
                    overlay.updateStatus("Hearing you...", micActive = true)
                }
            },
            onError = { err -> overlay.updateStatus("Voice: $err", micActive = false) },
        )
    }

    fun isGoalActive(): Boolean = running

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Only push lightweight UI node tree updates when a goal is actively running (throttled 1s).
        if (!running) return
        val now = System.currentTimeMillis()
        if (now - lastUiPushMs < 1000L) return
        lastUiPushMs = now
        val nodes = collectUiNodes()
        wsClient?.send(Protocol.uiNodes(nodes))
    }

    override fun onInterrupt() {
        if (::overlay.isInitialized && ::voice.isInitialized) {
            stopSession()
        }
    }

    override fun onDestroy() {
        if (::overlay.isInitialized && ::voice.isInitialized) {
            stopSession()
            overlay.hide()
            voice.shutdown()
        }
        wsClient?.disconnect()
        instance = null
        super.onDestroy()
    }

    /** Called continuously from StreamForegroundService's background capture thread. */
    fun onStreamBinaryFrame(packet: ByteArray) {
        wsClient?.sendBinary(packet)
    }

    fun onStreamStopped() {
        if (::overlay.isInitialized) {
            overlay.updateStatus("Live video stream stopped")
        }
    }

    /** Called by StreamForegroundService right after startForeground(..., MICROPHONE) completes. */
    fun onForegroundMicReady() {
        mainHandler.post {
            if (wsConnected && ::voice.isInitialized && !voice.isListening()) {
                voice.startListening()
            }
        }
    }

    fun startOverlayAndConnect() {
        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val url = prefs.getString(KEY_WS_URL, "ws://100.64.0.1:8765/ws/agent").orEmpty()
        val token = prefs.getString(KEY_AUTH_TOKEN, "").orEmpty()

        overlay.show()
        overlay.updateStatus("Connecting to Mac M4...", micActive = false)
        wsConnected = false
        wsClient?.disconnect()
        wsClient = AgentWebSocketClient(
            onConnected = {
                wsConnected = true
                val streamTag = if (StreamForegroundService.isStreaming) "Live stream" else "Stream starting"
                overlay.updateStatus("$streamTag ready — speak!", micActive = true)
                wsClient?.send(Protocol.uiNodes(collectUiNodes()))
                if (StreamForegroundService.isStreaming) {
                    voice.startListening()
                } else {
                    mainHandler.postDelayed({
                        if (wsConnected && !voice.isListening()) {
                            voice.startListening()
                        }
                    }, 400L)
                }
            },
            onDisconnected = { reason ->
                wsConnected = false
                running = false
                overlay.updateStatus("Disconnected: $reason", micActive = false)
            },
            onMessage = { msg -> handleServerMessage(msg) },
        ).also { it.connect(url, token) }
    }

    fun hideOverlay() {
        wsConnected = false
        stopSession()
        voice.stopListening()
        wsClient?.disconnect()
        stopService(Intent(this, StreamForegroundService::class.java).setAction(StreamForegroundService.ACTION_STOP))
        overlay.hide()
    }

    fun toggleOverlay() {
        if (overlay.isShowing()) hideOverlay() else startOverlayAndConnect()
    }

    private fun toggleVoice() {
        if (voice.isListening()) {
            overlay.updateStatus("Mic muted", micActive = false)
            voice.stopListening()
        } else {
            voice.startListening()
        }
    }

    fun stopSession() {
        running = false
        waitingConfirm = false
        activeGoal = ""
        captureScheduled = false
        overlay.hideConfirm()
        wsClient?.send(Protocol.stop())
        overlay.updateStatus("Stopped", micActive = voice.isListening())
    }

    private fun handleServerMessage(msg: JSONObject) {
        when (msg.optString("type")) {
            "transcript" -> {
                val text = msg.optString("text", "").trim()
                val intent = msg.optString("intent", "")
                when (intent) {
                    "empty", "ignored_media" -> {
                        if (!running) {
                            overlay.updateStatus("Hands-free LIVE — speak!", micActive = voice.isListening())
                        }
                    }
                    "stop" -> {
                        running = false
                        waitingConfirm = false
                        activeGoal = ""
                        captureScheduled = false
                        overlay.hideConfirm()
                        overlay.updateStatus("Stopped", micActive = voice.isListening())
                    }
                    "pause" -> {
                        running = false
                        overlay.updateStatus("Paused", micActive = voice.isListening())
                    }
                    "resume" -> {
                        running = true
                        overlay.updateStatus("Resumed", micActive = voice.isListening())
                    }
                    "steer" -> {
                        waitingConfirm = false
                        overlay.hideConfirm()
                        wsClient?.send(Protocol.uiNodes(collectUiNodes()))
                        overlay.updateStatus("Steering: $text", micActive = voice.isListening())
                    }
                    "set_goal" -> {
                        activeGoal = text
                        running = true
                        waitingConfirm = false
                        overlay.hideConfirm()
                        wsClient?.send(Protocol.uiNodes(collectUiNodes()))
                        overlay.updateStatus("Goal: $text", micActive = voice.isListening())
                        if (!StreamForegroundService.isStreaming) {
                            scheduleFallbackCapture(200L)
                        }
                    }
                }
            }
            "status" -> {
                val state = msg.optString("state")
                val text = msg.optString("message", state)
                overlay.updateStatus(text, micActive = voice.isListening())
                if (state in setOf("done", "infeasible", "stopped", "paused")) {
                    running = false
                }
            }
            "telemetry" -> {
                val step = msg.optInt("step")
                val ms = msg.optDouble("latency_ms", 0.0).toInt()
                val fps = msg.optDouble("capture_fps", 0.0)
                val act = msg.optString("action_type")
                val fpsTag = if (fps > 0.0) " | ${"%.1f".format(fps)}fps" else ""
                overlay.updateStatus("Step $step (${ms}ms$fpsTag): $act", micActive = voice.isListening())
            }
            "answer" -> {
                running = false
                val ans = msg.optString("text", "")
                overlay.updateStatus("Answer: $ans", micActive = voice.isListening())
                voice.speak(ans)
            }
            "confirm_required" -> {
                waitingConfirm = true
                val cid = msg.optString("confirm_id")
                val cat = msg.optString("category", "sensitive")
                val label = msg.optString("target_label", "action")
                overlay.showConfirm(cid, cat, label)
                voice.speak("Please confirm $cat")
            }
            "action" -> {
                val actObj = msg.optJSONObject("action") ?: return
                val act = WireAction.fromJson(actObj)
                executeAction(act)
            }
            "error" -> {
                running = false
                overlay.updateStatus("Error: ${msg.optString("message")}")
            }
        }
    }

    private fun scheduleFallbackCapture(delayMs: Long) {
        if (StreamForegroundService.isStreaming || !running || waitingConfirm || captureScheduled) return
        captureScheduled = true
        mainHandler.postDelayed({
            captureScheduled = false
            if (!StreamForegroundService.isStreaming && running && !waitingConfirm) {
                captureFallbackScreenshot()
            }
        }, delayMs)
    }

    private fun captureFallbackScreenshot() {
        val uiNodes = collectUiNodes()
        takeScreenshot(
            Display.DEFAULT_DISPLAY,
            mainExecutor,
            object : TakeScreenshotCallback {
                override fun onSuccess(screenshot: ScreenshotResult) {
                    val hw = screenshot.hardwareBuffer
                    if (!running || waitingConfirm) {
                        hw.close()
                        return
                    }
                    val swBmp = Bitmap.wrapHardwareBuffer(hw, screenshot.colorSpace)
                        ?.copy(Bitmap.Config.ARGB_8888, false)
                    hw.close()
                    if (swBmp == null) {
                        scheduleFallbackCapture(500L)
                        return
                    }
                    val origW = swBmp.width
                    val origH = swBmp.height
                    val maxH = 1280
                    val scaled = if (origH > maxH) {
                        val scale = maxH.toFloat() / origH.toFloat()
                        Bitmap.createScaledBitmap(swBmp, (origW * scale).toInt().coerceAtLeast(1), maxH, true)
                    } else {
                        swBmp
                    }
                    val baos = ByteArrayOutputStream()
                    scaled.compress(Bitmap.CompressFormat.JPEG, 75, baos)
                    if (scaled !== swBmp) scaled.recycle()
                    swBmp.recycle()

                    val b64 = Base64.encodeToString(baos.toByteArray(), Base64.NO_WRAP)
                    wsClient?.send(Protocol.frame(b64, origW, origH, uiNodes))
                }

                override fun onFailure(errorCode: Int) {
                    overlay.updateStatus("Screenshot failed (code=$errorCode)")
                    scheduleFallbackCapture(800L)
                }
            },
        )
    }

    private fun collectUiNodes(): List<UiNodePayload> {
        val out = mutableListOf<UiNodePayload>()
        val root = rootInActiveWindow ?: return out
        val stack = ArrayDeque<AccessibilityNodeInfo>()
        stack.addLast(root)
        while (stack.isNotEmpty() && out.size < 45) {
            val node = stack.removeLast()
            val pkg = node.packageName?.toString().orEmpty()
            if (pkg != packageName) {
                val txt = node.text?.toString()?.trim().orEmpty()
                val desc = node.contentDescription?.toString()?.trim().orEmpty()
                if (txt.isNotEmpty() || desc.isNotEmpty()) {
                    val rect = Rect()
                    node.getBoundsInScreen(rect)
                    if (rect.width() > 4 && rect.height() > 4) {
                        out.add(
                            UiNodePayload(
                                text = txt.take(64),
                                desc = desc.take(64),
                                left = rect.left,
                                top = rect.top,
                                right = rect.right,
                                bottom = rect.bottom,
                                clickable = node.isClickable,
                            )
                        )
                    }
                }
                for (i in (node.childCount - 1) downTo 0) {
                    node.getChild(i)?.let { stack.addLast(it) }
                }
            }
        }
        return out
    }

    private fun afterActionExecuted() {
        wsClient?.send(Protocol.uiNodes(collectUiNodes()))
        if (!StreamForegroundService.isStreaming) {
            scheduleFallbackCapture(700L)
        }
    }

    private fun executeAction(act: WireAction) {
        val dm = resources.displayMetrics
        val sw = dm.widthPixels
        val sh = dm.heightPixels

        when (act.actionType) {
            "click" -> {
                val x = act.x ?: return afterActionExecuted()
                val y = act.y ?: return afterActionExecuted()
                overlay.flashTapIndicator(x, y)
                dispatchTap(x.toFloat(), y.toFloat(), 60L) { afterActionExecuted() }
            }
            "double_tap" -> {
                val x = (act.x ?: return afterActionExecuted()).toFloat()
                val y = (act.y ?: return afterActionExecuted()).toFloat()
                overlay.flashTapIndicator(x.toInt(), y.toInt())
                dispatchTap(x, y, 50L) {
                    mainHandler.postDelayed({
                        dispatchTap(x, y, 50L) { afterActionExecuted() }
                    }, 90L)
                }
            }
            "long_press" -> {
                val x = (act.x ?: return afterActionExecuted()).toFloat()
                val y = (act.y ?: return afterActionExecuted()).toFloat()
                overlay.flashTapIndicator(x.toInt(), y.toInt())
                dispatchTap(x, y, 650L) { afterActionExecuted() }
            }
            "drag" -> {
                val x1 = (act.x ?: return afterActionExecuted()).toFloat()
                val y1 = (act.y ?: return afterActionExecuted()).toFloat()
                val x2 = (act.endX ?: return afterActionExecuted()).toFloat()
                val y2 = (act.endY ?: return afterActionExecuted()).toFloat()
                dispatchSwipe(x1, y1, x2, y2, 420L) { afterActionExecuted() }
            }
            "scroll" -> {
                val cx = sw / 2f
                val cy = sh / 2f
                val dy = sh * 0.28f
                val dx = sw * 0.30f
                val (x1, y1, x2, y2) = when (act.direction) {
                    "up" -> listOf(cx, cy - dy, cx, cy + dy)
                    "left" -> listOf(cx - dx, cy, cx + dx, cy)
                    "right" -> listOf(cx + dx, cy, cx - dx, cy)
                    else -> listOf(cx, cy + dy, cx, cy - dy)
                }
                dispatchSwipe(x1, y1, x2, y2, 300L) { afterActionExecuted() }
            }
            "input_text" -> {
                inputTextToFocusedNode(act.text)
                afterActionExecuted()
            }
            "keyboard_enter" -> {
                val focused = findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
                focused?.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)
                afterActionExecuted()
            }
            "navigate_back" -> {
                performGlobalAction(GLOBAL_ACTION_BACK)
                afterActionExecuted()
            }
            "navigate_home" -> {
                performGlobalAction(GLOBAL_ACTION_HOME)
                afterActionExecuted()
            }
            "wait" -> {
                if (!StreamForegroundService.isStreaming) {
                    scheduleFallbackCapture(1000L)
                }
            }
            else -> afterActionExecuted()
        }
    }

    private fun dispatchTap(x: Float, y: Float, durationMs: Long, onDone: () -> Unit) {
        val path = Path().apply { moveTo(x, y) }
        val gesture = GestureDescription.Builder()
            .addStroke(GestureDescription.StrokeDescription(path, 0L, durationMs))
            .build()
        dispatchGesture(gesture, object : GestureResultCallback() {
            override fun onCompleted(gestureDescription: GestureDescription?) = onDone()
            override fun onCancelled(gestureDescription: GestureDescription?) = onDone()
        }, null)
    }

    private fun dispatchSwipe(x1: Float, y1: Float, x2: Float, y2: Float, durationMs: Long, onDone: () -> Unit) {
        val path = Path().apply {
            moveTo(x1, y1)
            lineTo(x2, y2)
        }
        val gesture = GestureDescription.Builder()
            .addStroke(GestureDescription.StrokeDescription(path, 0L, durationMs))
            .build()
        dispatchGesture(gesture, object : GestureResultCallback() {
            override fun onCompleted(gestureDescription: GestureDescription?) = onDone()
            override fun onCancelled(gestureDescription: GestureDescription?) = onDone()
        }, null)
    }

    private fun inputTextToFocusedNode(text: String) {
        val focused = findFocus(AccessibilityNodeInfo.FOCUS_INPUT) ?: return
        val args = Bundle().apply {
            putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text)
        }
        focused.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)
    }
}
