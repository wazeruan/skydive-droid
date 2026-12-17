package com.skydivedroid.app

import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import java.util.Locale

class VoiceEngine(
    private val context: Context,
    private val onTranscript: (text: String, isPartial: Boolean) -> Unit,
    private val onReady: () -> Unit = {},
    private val onError: (String) -> Unit,
) {
    private val mainHandler = Handler(Looper.getMainLooper())
    private var recognizer: SpeechRecognizer? = null
    private var tts: TextToSpeech? = null
    private var listening = false
    private var ttsReady = false
    @Volatile
    private var speakingUntilMs: Long = 0L

    init {
        tts = TextToSpeech(context.applicationContext) { status ->
            if (status == TextToSpeech.SUCCESS) {
                tts?.language = Locale.US
                tts?.setSpeechRate(1.1f)
                tts?.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
                    override fun onStart(utteranceId: String?) {
                        speakingUntilMs = System.currentTimeMillis() + 6000L
                    }

                    override fun onDone(utteranceId: String?) {
                        speakingUntilMs = System.currentTimeMillis() + 750L
                    }

                    @Deprecated("Deprecated in Java")
                    override fun onError(utteranceId: String?) {
                        speakingUntilMs = System.currentTimeMillis() + 500L
                    }
                })
                ttsReady = true
            }
        }
    }

    fun isListening(): Boolean = listening

    fun startListening() {
        mainHandler.post {
            if (listening) return@post
            if (!SpeechRecognizer.isRecognitionAvailable(context)) {
                onError("Android SpeechRecognizer unavailable")
                return@post
            }
            listening = true
            ensureRecognizer()
            beginRecognitionCycle()
        }
    }

    fun stopListening() {
        mainHandler.post {
            listening = false
            recognizer?.cancel()
            recognizer?.destroy()
            recognizer = null
        }
    }

    fun speak(text: String) {
        val clean = text.trim()
        if (!ttsReady || clean.isEmpty()) return
        speakingUntilMs = System.currentTimeMillis() + 1500L + (clean.length * 60L)
        tts?.speak(clean, TextToSpeech.QUEUE_FLUSH, null, "skydive-${System.currentTimeMillis()}")
    }

    fun shutdown() {
        stopListening()
        tts?.stop()
        tts?.shutdown()
        tts = null
    }

    private fun ensureRecognizer() {
        if (recognizer != null) return
        recognizer = SpeechRecognizer.createSpeechRecognizer(context.applicationContext).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(params: Bundle?) {
                    onReady()
                }
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(rmsdB: Float) {}
                override fun onBufferReceived(buffer: ByteArray?) {}
                override fun onEndOfSpeech() {}
                override fun onEvent(eventType: Int, params: Bundle?) {}

                override fun onPartialResults(partialResults: Bundle?) {
                    if (System.currentTimeMillis() < speakingUntilMs) return
                    val text = partialResults
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                        .orEmpty()
                    if (text.isNotEmpty()) {
                        onTranscript(text, true)
                    }
                }

                override fun onResults(results: Bundle?) {
                    val text = results
                        ?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                        ?.firstOrNull()
                        ?.trim()
                        .orEmpty()
                    if (text.isNotEmpty() && System.currentTimeMillis() >= speakingUntilMs) {
                        onTranscript(text, false)
                    }
                    restartIfStillListening(500L)
                }

                override fun onError(error: Int) {
                    if (error == SpeechRecognizer.ERROR_NO_MATCH || error == SpeechRecognizer.ERROR_SPEECH_TIMEOUT) {
                        restartIfStillListening(600L)
                        return
                    }
                    if (error == SpeechRecognizer.ERROR_RECOGNIZER_BUSY) {
                        restartIfStillListening(1000L)
                        return
                    }
                    listening = false
                    val label = when (error) {
                        SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "Mic permission denied"
                        SpeechRecognizer.ERROR_AUDIO -> "Audio capture error (check mic)"
                        SpeechRecognizer.ERROR_NETWORK, SpeechRecognizer.ERROR_NETWORK_TIMEOUT -> "Speech network error"
                        SpeechRecognizer.ERROR_CLIENT -> "Speech client error"
                        else -> "Speech error ($error) — tap Mic to retry"
                    }
                    onError(label)
                }
            })
        }
    }

    private fun beginRecognitionCycle() {
        if (!listening) return
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
            putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
            putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
        }
        runCatching { recognizer?.startListening(intent) }
            .onFailure { restartIfStillListening(800L) }
    }

    private fun restartIfStillListening(delayMs: Long) {
        if (!listening) return
        mainHandler.postDelayed({
            if (listening) beginRecognitionCycle()
        }, delayMs)
    }
}
