package com.skydivedroid.app

import org.json.JSONArray
import org.json.JSONObject
import java.nio.ByteBuffer
import java.nio.ByteOrder

data class UiNodePayload(
    val text: String,
    val desc: String,
    val left: Int,
    val top: Int,
    val right: Int,
    val bottom: Int,
    val clickable: Boolean,
) {
    fun toJson(): JSONObject = JSONObject().apply {
        put("text", text)
        put("desc", desc)
        put("left", left)
        put("top", top)
        put("right", right)
        put("bottom", bottom)
        put("clickable", clickable)
    }
}

data class WireAction(
    val actionType: String,
    val x: Int? = null,
    val y: Int? = null,
    val endX: Int? = null,
    val endY: Int? = null,
    val text: String = "",
    val direction: String = "",
    val goalStatus: String = "",
    val summary: String = "",
) {
    companion object {
        fun fromJson(obj: JSONObject): WireAction = WireAction(
            actionType = obj.optString("action_type", "wait"),
            x = if (obj.has("x")) obj.optInt("x") else null,
            y = if (obj.has("y")) obj.optInt("y") else null,
            endX = if (obj.has("end_x")) obj.optInt("end_x") else null,
            endY = if (obj.has("end_y")) obj.optInt("end_y") else null,
            text = obj.optString("text", ""),
            direction = obj.optString("direction", ""),
            goalStatus = obj.optString("goal_status", ""),
            summary = obj.optString("summary", ""),
        )
    }
}

object Protocol {
    private val MAGIC = byteArrayOf('S'.code.toByte(), 'K'.code.toByte(), 'D'.code.toByte(), 'R'.code.toByte())
    private val AUDIO_MAGIC = byteArrayOf('S'.code.toByte(), 'K'.code.toByte(), 'A'.code.toByte(), 'U'.code.toByte())

    /** Pack JPEG bytes into the 16-byte big-endian `SKDR` binary WebSocket frame. */
    fun encodeBinaryFrame(
        jpegBytes: ByteArray,
        origWidth: Int,
        origHeight: Int,
        timestampMs: Long = System.currentTimeMillis(),
    ): ByteArray {
        val buf = ByteBuffer.allocate(16 + jpegBytes.size).order(ByteOrder.BIG_ENDIAN)
        buf.put(MAGIC)
        buf.putLong(timestampMs)
        buf.putShort(origWidth.coerceIn(1, 65535).toShort())
        buf.putShort(origHeight.coerceIn(1, 65535).toShort())
        buf.put(jpegBytes)
        return buf.array()
    }

    /**
     * Pack raw 16-bit LE mono PCM bytes into an 8-byte big-endian `SKAU` binary audio packet.
     * Bit 31 of the 4-byte rate header flags `mediaPlaying` (phone video/music active).
     */
    fun encodeBinaryAudio(
        pcmBytes: ByteArray,
        sampleRate: Int = 16000,
        mediaPlaying: Boolean = false,
    ): ByteArray {
        val rateField = sampleRate.coerceIn(8000, 96000) or (if (mediaPlaying) Int.MIN_VALUE else 0)
        val buf = ByteBuffer.allocate(8 + pcmBytes.size).order(ByteOrder.BIG_ENDIAN)
        buf.put(AUDIO_MAGIC)
        buf.putInt(rateField)
        buf.put(pcmBytes)
        return buf.array()
    }

    fun setGoal(goal: String): String = JSONObject().apply {
        put("type", "set_goal")
        put("goal", goal)
    }.toString()

    fun steer(text: String): String = JSONObject().apply {
        put("type", "steer")
        put("text", text)
    }.toString()

    fun stop(): String = JSONObject().put("type", "stop").toString()
    fun pause(): String = JSONObject().put("type", "pause").toString()
    fun resume(): String = JSONObject().put("type", "resume").toString()

    fun confirm(confirmId: String, approved: Boolean): String = JSONObject().apply {
        put("type", "confirm")
        put("confirm_id", confirmId)
        put("approved", approved)
    }.toString()

    fun uiNodes(nodes: List<UiNodePayload>): String = JSONObject().apply {
        put("type", "ui_nodes")
        val arr = JSONArray()
        nodes.forEach { arr.put(it.toJson()) }
        put("ui_nodes", arr)
    }.toString()

    fun frame(
        imageB64: String,
        width: Int,
        height: Int,
        uiNodes: List<UiNodePayload>,
    ): String = JSONObject().apply {
        put("type", "frame")
        put("image_b64", imageB64)
        put("format", "jpeg")
        put("width", width)
        put("height", height)
        val arr = JSONArray()
        uiNodes.forEach { arr.put(it.toJson()) }
        put("ui_nodes", arr)
    }.toString()
}
