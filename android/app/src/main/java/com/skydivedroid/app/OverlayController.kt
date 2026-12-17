package com.skydivedroid.app

import android.content.Context
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.Button
import android.widget.LinearLayout
import android.widget.TextView

/**
 * Floating Skydive-style top control bar + Guardian confirmation card + tap ripple indicator.
 * Uses TYPE_ACCESSIBILITY_OVERLAY directly from SkydiveAccessibilityService.
 */
class OverlayController(
    private val context: Context,
    private val onToggleMic: () -> Unit,
    private val onStop: () -> Unit,
    private val onConfirmDecision: (confirmId: String, approved: Boolean) -> Unit,
) {
    private val wm = context.getSystemService(Context.WINDOW_SERVICE) as WindowManager
    private val mainHandler = Handler(Looper.getMainLooper())

    private var rootView: LinearLayout? = null
    private var statusText: TextView? = null
    private var micBtn: Button? = null
    private var confirmRow: LinearLayout? = null
    private var confirmLabel: TextView? = null
    private var activeConfirmId: String? = null
    private var tapDot: View? = null

    fun isShowing(): Boolean = rootView != null

    fun show() {
        mainHandler.post {
            if (rootView != null) return@post
            val dp = context.resources.displayMetrics.density

            val container = LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                setPadding((12 * dp).toInt(), (8 * dp).toInt(), (12 * dp).toInt(), (8 * dp).toInt())
                background = GradientDrawable().apply {
                    setColor(Color.parseColor("#E60F172A"))
                    cornerRadius = 22 * dp
                    setStroke((1 * dp).toInt(), Color.parseColor("#334155"))
                }
            }

            val topRow = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
            }

            val status = TextView(context).apply {
                text = "SkydiveDroid ready"
                setTextColor(Color.WHITE)
                textSize = 13f
                maxLines = 2
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            }
            statusText = status

            val mic = Button(context).apply {
                text = "Mic"
                textSize = 12f
                setTextColor(Color.WHITE)
                background = pillDrawable(Color.parseColor("#2563EB"), 14 * dp)
                setPadding((10 * dp).toInt(), (4 * dp).toInt(), (10 * dp).toInt(), (4 * dp).toInt())
                setOnClickListener { onToggleMic() }
            }
            micBtn = mic

            val stop = Button(context).apply {
                text = "STOP"
                textSize = 12f
                setTextColor(Color.WHITE)
                background = pillDrawable(Color.parseColor("#DC2626"), 14 * dp)
                setPadding((10 * dp).toInt(), (4 * dp).toInt(), (10 * dp).toInt(), (4 * dp).toInt())
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { marginStart = (6 * dp).toInt() }
                setOnClickListener { onStop() }
            }

            topRow.addView(status)
            topRow.addView(mic)
            topRow.addView(stop)
            container.addView(topRow)

            // Guardian confirmation bar (hidden until sensitive action triggers)
            val cRow = LinearLayout(context).apply {
                orientation = LinearLayout.HORIZONTAL
                gravity = Gravity.CENTER_VERTICAL
                visibility = View.GONE
                setPadding(0, (8 * dp).toInt(), 0, 0)
            }
            val cLabel = TextView(context).apply {
                setTextColor(Color.parseColor("#FDE047"))
                textSize = 12f
                layoutParams = LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)
            }
            confirmLabel = cLabel

            val approveBtn = Button(context).apply {
                text = "Approve"
                textSize = 11f
                setTextColor(Color.WHITE)
                background = pillDrawable(Color.parseColor("#16A34A"), 12 * dp)
                setOnClickListener {
                    val cid = activeConfirmId ?: return@setOnClickListener
                    hideConfirm()
                    onConfirmDecision(cid, true)
                }
            }
            val cancelBtn = Button(context).apply {
                text = "Cancel"
                textSize = 11f
                setTextColor(Color.WHITE)
                background = pillDrawable(Color.parseColor("#64748B"), 12 * dp)
                layoutParams = LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                    LinearLayout.LayoutParams.WRAP_CONTENT,
                ).apply { marginStart = (6 * dp).toInt() }
                setOnClickListener {
                    val cid = activeConfirmId ?: return@setOnClickListener
                    hideConfirm()
                    onConfirmDecision(cid, false)
                }
            }
            cRow.addView(cLabel)
            cRow.addView(approveBtn)
            cRow.addView(cancelBtn)
            container.addView(cRow)
            confirmRow = cRow

            val params = WindowManager.LayoutParams(
                WindowManager.LayoutParams.MATCH_PARENT,
                WindowManager.LayoutParams.WRAP_CONTENT,
                WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT,
            ).apply {
                gravity = Gravity.TOP or Gravity.CENTER_HORIZONTAL
                y = (42 * dp).toInt()
            }

            runCatching {
                wm.addView(container, params)
                rootView = container
            }
        }
    }

    fun hide() {
        mainHandler.post {
            rootView?.let { runCatching { wm.removeView(it) } }
            rootView = null
            tapDot?.let { runCatching { wm.removeView(it) } }
            tapDot = null
        }
    }

    fun updateStatus(message: String, micActive: Boolean? = null) {
        mainHandler.post {
            statusText?.text = message
            if (micActive != null) {
                micBtn?.text = if (micActive) "Listening" else "Mic"
            }
        }
    }

    fun showConfirm(confirmId: String, category: String, label: String) {
        mainHandler.post {
            activeConfirmId = confirmId
            confirmLabel?.text = "Confirm [$category]: $label"
            confirmRow?.visibility = View.VISIBLE
        }
    }

    fun hideConfirm() {
        mainHandler.post {
            activeConfirmId = null
            confirmRow?.visibility = View.GONE
        }
    }

    fun flashTapIndicator(x: Int, y: Int) {
        mainHandler.post {
            tapDot?.let { runCatching { wm.removeView(it) } }
            val dp = context.resources.displayMetrics.density
            val size = (28 * dp).toInt()
            val dot = View(context).apply {
                background = GradientDrawable().apply {
                    shape = GradientDrawable.OVAL
                    setColor(Color.parseColor("#8838BDF8"))
                    setStroke((2 * dp).toInt(), Color.parseColor("#38BDF8"))
                }
            }
            val params = WindowManager.LayoutParams(
                size,
                size,
                WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY,
                WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                    WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                    WindowManager.LayoutParams.FLAG_LAYOUT_IN_SCREEN,
                PixelFormat.TRANSLUCENT,
            ).apply {
                gravity = Gravity.TOP or Gravity.START
                this.x = (x - size / 2).coerceAtLeast(0)
                this.y = (y - size / 2).coerceAtLeast(0)
            }
            runCatching {
                wm.addView(dot, params)
                tapDot = dot
                mainHandler.postDelayed({
                    if (tapDot === dot) {
                        runCatching { wm.removeView(dot) }
                        tapDot = null
                    }
                }, 450L)
            }
        }
    }

    private fun pillDrawable(color: Int, radiusPx: Float): GradientDrawable = GradientDrawable().apply {
        setColor(color)
        cornerRadius = radiusPx
    }
}
