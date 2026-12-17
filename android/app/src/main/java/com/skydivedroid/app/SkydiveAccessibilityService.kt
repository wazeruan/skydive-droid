package com.skydivedroid.app

import android.accessibilityservice.AccessibilityService
import android.accessibilityservice.GestureDescription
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
        private val STOP_WORDS = setOf("stop", "halt", "cancel", "abort")
        private val PAUSE_WORDS = setOf("pause", "hold", "freeze")
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private lateinit var overlay: OverlayController
    private lateinit var voice: VoiceEngine
    private var wsClient: AgentWebSocketClient? = null

    private var activeGoal = ""
    private var running = false
    private var waitingConfirm = false
    private var captureScheduled = false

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
            onTranscript = { text, isPartial -> handleTranscript(text, isPartial) },
            onError = { err -> overlay.updateStatus("Voice: $err", micActive = false) },
        )
    }

    override fun onAccessibilityEvent(event: AccessibilityEvent?) {
        // Screen frames are captured on demand after each action/goal for bounded bandwidth.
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

    fun startOverlayAndConnect() {
        val prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE)
        val url = prefs.getString(KEY_WS_URL, "ws://100.64.0.1:8765/ws/agent").orEmpty()
        val token = prefs.getString(KEY_AUTH_TOKEN, "").orEmpty()

        overlay.show()
        overlay.updateStatus("Connecting to Mac M4...", micActive = false)
        wsClient?.disconnect()
        wsClient = AgentWebSocketClient(
            onConnected = {
                overlay.updateStatus("Connected — tap Mic & speak", micActive = voice.isListening())
                voice.startListening()
                overlay.updateStatus("Listening...", micActive = true)
            },
            onDisconnected = { reason ->
                running = false
                overlay.updateStatus("Disconnected: $reason")
            },
            onMessage = { msg -> handleServerMessage(msg) },
        ).also { it.connect(url, token) }
    }

    fun hideOverlay() {
        stopSession()
        voice.stopListening()
        wsClient?.disconnect()
        overlay.hide()
    }

    fun toggleOverlay() {
        if (overlay.isShowing()) hideOverlay() else startOverlayAndConnect()
    }

    private fun toggleVoice() {
        if (voice.isListening()) {
            voice.stopListening()
            overlay.updateStatus("Mic muted", micActive = false)
        } else {
            voice.startListening()
            overlay.updateStatus("Listening...", micActive = true)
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

    private fun handleTranscript(text: String, isPartial: Boolean) {
        val low = text.lowercase().trim()
        if (low in STOP_WORDS) {
            stopSession()
            return
        }
        if (low in PAUSE_WORDS) {
            running = false
            wsClient?.send(Protocol.pause())
            overlay.updateStatus("Paused", micActive = true)
            return
        }
        if (isPartial) return

        val isSteer = running && (low.startsWith("no ") || low.startsWith("wait ") || low.startsWith("instead"))
        waitingConfirm = false
        overlay.hideConfirm()
        if (isSteer) {
            wsClient?.send(Protocol.steer(text))
            overlay.updateStatus("Steering: $text", micActive = true)
        } else {
            activeGoal = text
            running = true
            wsClient?.send(Protocol.setGoal(text))
            overlay.updateStatus("Goal: $text", micActive = true)
        }
        scheduleNextFrameCapture(200L)
    }

    private fun handleServerMessage(msg: JSONObject) {
        when (msg.optString("type")) {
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
                val act = msg.optString("action_type")
                overlay.updateStatus("Step $step ($ms ms): $act", micActive = voice.isListening())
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

    private fun scheduleNextFrameCapture(delayMs: Long) {
        if (!running || waitingConfirm || captureScheduled) return
        captureScheduled = true
        mainHandler.postDelayed({
            captureScheduled = false
            if (running && !waitingConfirm) {
                captureAndSendFrame()
            }
        }, delayMs)
    }

    private fun captureAndSendFrame() {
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
                        scheduleNextFrameCapture(500L)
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
                    scheduleNextFrameCapture(800L)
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

    private fun executeAction(act: WireAction) {
        val dm = resources.displayMetrics
        val sw = dm.widthPixels
        val sh = dm.heightPixels

        when (act.actionType) {
            "click" -> {
                val x = act.x ?: return scheduleNextFrameCapture(400L)
                val y = act.y ?: return scheduleNextFrameCapture(400L)
                overlay.flashTapIndicator(x, y)
                dispatchTap(x.toFloat(), y.toFloat(), 60L) { scheduleNextFrameCapture(750L) }
            }
            "double_tap" -> {
                val x = (act.x ?: return scheduleNextFrameCapture(400L)).toFloat()
                val y = (act.y ?: return scheduleNextFrameCapture(400L)).toFloat()
                overlay.flashTapIndicator(x.toInt(), y.toInt())
                dispatchTap(x, y, 50L) {
                    mainHandler.postDelayed({
                        dispatchTap(x, y, 50L) { scheduleNextFrameCapture(750L) }
                    }, 90L)
                }
            }
            "long_press" -> {
                val x = (act.x ?: return scheduleNextFrameCapture(400L)).toFloat()
                val y = (act.y ?: return scheduleNextFrameCapture(400L)).toFloat()
                overlay.flashTapIndicator(x.toInt(), y.toInt())
                dispatchTap(x, y, 650L) { scheduleNextFrameCapture(750L) }
            }
            "drag" -> {
                val x1 = (act.x ?: return scheduleNextFrameCapture(400L)).toFloat()
                val y1 = (act.y ?: return scheduleNextFrameCapture(400L)).toFloat()
                val x2 = (act.endX ?: return scheduleNextFrameCapture(400L)).toFloat()
                val y2 = (act.endY ?: return scheduleNextFrameCapture(400L)).toFloat()
                dispatchSwipe(x1, y1, x2, y2, 420L) { scheduleNextFrameCapture(750L) }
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
                    else -> listOf(cx, cy + dy, cx, cy - dy) // "down" -> swipe up
                }
                dispatchSwipe(x1, y1, x2, y2, 300L) { scheduleNextFrameCapture(700L) }
            }
            "input_text" -> {
                inputTextToFocusedNode(act.text)
                scheduleNextFrameCapture(650L)
            }
            "keyboard_enter" -> {
                val focused = findFocus(AccessibilityNodeInfo.FOCUS_INPUT)
                focused?.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.id)
                scheduleNextFrameCapture(700L)
            }
            "navigate_back" -> {
                performGlobalAction(GLOBAL_ACTION_BACK)
                scheduleNextFrameCapture(700L)
            }
            "navigate_home" -> {
                performGlobalAction(GLOBAL_ACTION_HOME)
                scheduleNextFrameCapture(750L)
            }
            "wait" -> scheduleNextFrameCapture(1100L)
            else -> scheduleNextFrameCapture(700L)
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
