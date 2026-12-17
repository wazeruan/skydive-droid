package com.skydivedroid.app

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.provider.Settings
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat

class MainActivity : AppCompatActivity() {

    private lateinit var urlInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var statusView: TextView

    private val micPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { refreshStatus() }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val dp = resources.displayMetrics.density
        val prefs = getSharedPreferences(SkydiveAccessibilityService.PREFS_NAME, MODE_PRIVATE)

        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.parseColor("#0F172A"))
            setPadding((20 * dp).toInt(), (48 * dp).toInt(), (20 * dp).toInt(), (20 * dp).toInt())
        }

        val title = TextView(this).apply {
            text = "SkydiveDroid (Sico-GUI)"
            textSize = 22f
            setTextColor(Color.WHITE)
        }
        val subtitle = TextView(this).apply {
            text = "Voice-controlled Android agent backed by your Mac M4"
            textSize = 14f
            setTextColor(Color.parseColor("#94A3B8"))
            setPadding(0, (4 * dp).toInt(), 0, (18 * dp).toInt())
        }

        urlInput = EditText(this).apply {
            hint = "ws://<mac-tailscale-ip>:8765/ws/agent"
            setText(prefs.getString(SkydiveAccessibilityService.KEY_WS_URL, "ws://100.64.0.1:8765/ws/agent"))
            setTextColor(Color.WHITE)
            setHintTextColor(Color.parseColor("#64748B"))
        }

        tokenInput = EditText(this).apply {
            hint = "Optional auth token"
            setText(prefs.getString(SkydiveAccessibilityService.KEY_AUTH_TOKEN, ""))
            setTextColor(Color.WHITE)
            setHintTextColor(Color.parseColor("#64748B"))
        }

        statusView = TextView(this).apply {
            textSize = 13f
            setTextColor(Color.parseColor("#CBD5E1"))
            setPadding(0, (12 * dp).toInt(), 0, (14 * dp).toInt())
        }

        val btnMic = Button(this).apply {
            text = "1. Grant Microphone Permission"
            setOnClickListener { micPermLauncher.launch(Manifest.permission.RECORD_AUDIO) }
        }

        val btnAx = Button(this).apply {
            text = "2. Enable SkydiveDroid Accessibility Service"
            setOnClickListener { startActivity(Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)) }
        }

        val btnStart = Button(this).apply {
            text = "3. Launch Floating Skydive Pill"
            setOnClickListener {
                savePrefs()
                val svc = SkydiveAccessibilityService.instance
                if (svc == null) {
                    statusView.text = "Enable Accessibility Service first (Step 2)."
                } else {
                    svc.startOverlayAndConnect()
                    moveTaskToBack(true)
                }
            }
        }

        val btnHide = Button(this).apply {
            text = "Stop & Hide Floating Pill"
            setOnClickListener { SkydiveAccessibilityService.instance?.hideOverlay() }
        }

        root.addView(title)
        root.addView(subtitle)
        root.addView(urlInput)
        root.addView(tokenInput)
        root.addView(statusView)
        root.addView(btnMic)
        root.addView(btnAx)
        root.addView(btnStart)
        root.addView(btnHide)
        setContentView(root)
    }

    override fun onResume() {
        super.onResume()
        refreshStatus()
    }

    private fun savePrefs() {
        getSharedPreferences(SkydiveAccessibilityService.PREFS_NAME, MODE_PRIVATE).edit()
            .putString(SkydiveAccessibilityService.KEY_WS_URL, urlInput.text.toString().trim())
            .putString(SkydiveAccessibilityService.KEY_AUTH_TOKEN, tokenInput.text.toString().trim())
            .apply()
    }

    private fun refreshStatus() {
        val micOk = ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) ==
            PackageManager.PERMISSION_GRANTED
        val axOk = SkydiveAccessibilityService.instance != null
        statusView.text = buildString {
            append("Microphone: ${if (micOk) "OK" else "Not granted"}\n")
            append("Accessibility Service: ${if (axOk) "ENABLED" else "Disabled"}")
        }
    }
}
