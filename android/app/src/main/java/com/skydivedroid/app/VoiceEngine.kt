package com.skydivedroid.app

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.os.Handler
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import androidx.core.content.ContextCompat
import java.io.ByteArrayOutputStream
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.sqrt

/**
 * Hands-free continuous `AudioRecord` (16 kHz mono 16-bit PCM) + adaptive VAD.
 *
 * Designed for zero-touch daily use even while videos/music play on the phone:
 * 1. Uses `VOICE_COMMUNICATION` + hardware `AcousticEchoCanceler` & `NoiseSuppressor`
 *    to suppress phone speaker playback without pausing your video.
 * 2. Tracks `AudioManager.isMusicActive` and raises the adaptive noise-floor ceiling when
 *    media is playing, tagging each `SKAU` audio packet with `mediaPlaying = true`.
 * 3. On the Mac M4 server, utterances captured while `mediaPlaying == true` require the
 *    wake word ("Skydive ...") so dialogue from YouTube/TikTok videos is ignored.
 */
class VoiceEngine(
    private val context: Context,
    private val onAudioUtterance: (pcmBytes: ByteArray, sampleRate: Int, mediaPlaying: Boolean) -> Unit,
    private val onReady: () -> Unit = {},
    private val onSpeechActive: (Boolean) -> Unit = {},
    private val onError: (String) -> Unit,
) {
    companion object {
        const val SAMPLE_RATE = 16000
        private const val CHUNK_SAMPLES = 800 // 50 ms at 16 kHz
        private const val PRE_ROLL_CHUNKS = 8 // 400 ms pre-roll so first syllable is never clipped
        private const val SILENCE_END_CHUNKS = 10 // ~500 ms silence ends utterance (low latency)
        private const val MIN_UTTERANCE_BYTES = SAMPLE_RATE * 2 * 35 / 100 // 0.35 s
        private const val MAX_UTTERANCE_BYTES = SAMPLE_RATE * 2 * 8 // 8 s max utterance
        private const val ALL_ZERO_LIMIT_CHUNKS = 35 // ~1.75 s of literal zero samples -> OS muted mic
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val audioManager = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
    private var tts: TextToSpeech? = null
    private var ttsReady = false

    @Volatile
    private var listening = false

    @Volatile
    private var speakingUntilMs: Long = 0L

    @Volatile
    private var recordThread: Thread? = null

    @Volatile
    private var audioRecord: AudioRecord? = null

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

    @Synchronized
    fun startListening() {
        if (listening) return
        val granted = ContextCompat.checkSelfPermission(
            context,
            Manifest.permission.RECORD_AUDIO,
        ) == PackageManager.PERMISSION_GRANTED
        if (!granted) {
            mainHandler.post { onError("Grant Mic permission in SkydiveDroid app") }
            return
        }

        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
        )
        if (minBuf <= 0) {
            mainHandler.post { onError("AudioRecord unsupported on device") }
            return
        }
        val bufBytes = max(minBuf * 2, SAMPLE_RATE * 2)

        // Prefer VOICE_COMMUNICATION for Samsung S24+ hardware AEC + beamforming + noise suppression.
        val recorder = buildRecorder(MediaRecorder.AudioSource.VOICE_COMMUNICATION, bufBytes)
            ?: buildRecorder(MediaRecorder.AudioSource.VOICE_RECOGNITION, bufBytes)
            ?: buildRecorder(MediaRecorder.AudioSource.MIC, bufBytes)
        if (recorder == null) {
            mainHandler.post { onError("Mic init failed — check permissions") }
            return
        }

        val ns = if (NoiseSuppressor.isAvailable()) {
            val created = runCatching { NoiseSuppressor.create(recorder.audioSessionId) }.getOrNull()
            if (created != null && runCatching { created.enabled = true }.isFailure) {
                runCatching { created.release() }
                null
            } else {
                created
            }
        } else {
            null
        }
        val aec = if (AcousticEchoCanceler.isAvailable()) {
            val created = runCatching { AcousticEchoCanceler.create(recorder.audioSessionId) }.getOrNull()
            if (created != null && runCatching { created.enabled = true }.isFailure) {
                runCatching { created.release() }
                null
            } else {
                created
            }
        } else {
            null
        }

        try {
            recorder.startRecording()
        } catch (e: Exception) {
            runCatching { ns?.release() }
            runCatching { aec?.release() }
            runCatching { recorder.release() }
            mainHandler.post { onError("Mic start failed: ${e.message ?: "security"}") }
            return
        }

        audioRecord = recorder
        listening = true
        mainHandler.post { onReady() }

        val t = Thread({ captureLoop(recorder, ns, aec) }, "skydive-mic-handsfree").apply {
            isDaemon = true
            start()
        }
        recordThread = t
    }

    private fun buildRecorder(source: Int, bufBytes: Int): AudioRecord? {
        return try {
            val rec = AudioRecord(
                source,
                SAMPLE_RATE,
                AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT,
                bufBytes,
            )
            if (rec.state == AudioRecord.STATE_INITIALIZED) {
                rec
            } else {
                rec.release()
                null
            }
        } catch (_: SecurityException) {
            null
        } catch (_: Exception) {
            null
        }
    }

    @Synchronized
    fun stopListening() {
        listening = false
        val rec = audioRecord
        audioRecord = null
        runCatching { rec?.stop() }
        val t = recordThread
        recordThread = null
        if (t != null && t !== Thread.currentThread()) {
            runCatching { t.join(250L) }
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

    private fun captureLoop(
        recorder: AudioRecord,
        ns: NoiseSuppressor?,
        aec: AcousticEchoCanceler?,
    ) {
        val shorts = ShortArray(CHUNK_SAMPLES)
        val preRoll = ArrayDeque<ByteArray>(PRE_ROLL_CHUNKS + 1)
        val utterance = ByteArrayOutputStream(SAMPLE_RATE * 4)

        var noiseFloor = 220.0
        var calibCount = 0
        var inSpeech = false
        var utteranceHadMedia = false
        var silentChunks = 0
        var consecutiveZeroChunks = 0
        var zeroWarned = false

        try {
            while (listening && audioRecord === recorder) {
                val read = recorder.read(shorts, 0, shorts.size)
                if (read < 0) {
                    if (listening && audioRecord === recorder) {
                        listening = false
                        mainHandler.post { onError("Mic read error ($read) — tap Mic to retry") }
                    }
                    break
                }
                if (read == 0) {
                    if (!listening) break
                    runCatching { Thread.sleep(15L) }
                    continue
                }

                // Ignore mic audio while our own TTS is speaking
                if (System.currentTimeMillis() < speakingUntilMs) {
                    if (inSpeech) {
                        inSpeech = false
                        utterance.reset()
                        mainHandler.post { onSpeechActive(false) }
                    }
                    preRoll.clear()
                    continue
                }

                var sumSq = 0.0
                var maxAbs = 0
                val chunkBytes = ByteArray(read * 2)
                for (i in 0 until read) {
                    val s = shorts[i].toInt()
                    val a = abs(s)
                    if (a > maxAbs) maxAbs = a
                    sumSq += s.toDouble() * s.toDouble()
                    chunkBytes[i * 2] = (s and 0xFF).toByte()
                    chunkBytes[i * 2 + 1] = ((s ushr 8) and 0xFF).toByte()
                }
                val rms = sqrt(sumSq / read.toDouble())

                // Detect Android 14+ background-silenced mic (all literal zeros)
                if (maxAbs == 0) {
                    consecutiveZeroChunks++
                    if (consecutiveZeroChunks == ALL_ZERO_LIMIT_CHUNKS && !zeroWarned) {
                        zeroWarned = true
                        mainHandler.post {
                            onError("Mic silenced by Android — restart Live Stream from app")
                        }
                    }
                    continue
                } else {
                    consecutiveZeroChunks = 0
                    zeroWarned = false
                }

                val mediaNow = runCatching { audioManager.isMusicActive }.getOrDefault(false)
                val floorCap = if (mediaNow) 3500.0 else 1200.0

                if (calibCount < 6) {
                    calibCount++
                    noiseFloor = ((noiseFloor * (calibCount - 1)) + rms) / calibCount
                    noiseFloor = noiseFloor.coerceIn(120.0, floorCap)
                    pushPreRoll(preRoll, chunkBytes)
                    continue
                }

                // Require stronger SNR over background when phone media/video is playing
                val speechThreshold = if (mediaNow) {
                    max(900.0, noiseFloor * 2.8)
                } else {
                    max(460.0, noiseFloor * 2.5)
                }
                val silenceThreshold = if (mediaNow) {
                    max(600.0, noiseFloor * 1.8)
                } else {
                    max(290.0, noiseFloor * 1.65)
                }

                if (!inSpeech) {
                    if (rms >= speechThreshold) {
                        inSpeech = true
                        utteranceHadMedia = mediaNow
                        silentChunks = 0
                        utterance.reset()
                        for (p in preRoll) utterance.write(p)
                        preRoll.clear()
                        utterance.write(chunkBytes)
                        mainHandler.post { onSpeechActive(true) }
                    } else {
                        val alpha = if (mediaNow) 0.10 else 0.04
                        noiseFloor = (noiseFloor * (1.0 - alpha) + rms * alpha).coerceIn(120.0, floorCap)
                        pushPreRoll(preRoll, chunkBytes)
                    }
                } else {
                    if (mediaNow) utteranceHadMedia = true
                    utterance.write(chunkBytes)
                    if (rms < silenceThreshold) {
                        silentChunks++
                    } else {
                        silentChunks = 0
                    }

                    val reachedSilence = silentChunks >= SILENCE_END_CHUNKS
                    val reachedMaxLen = utterance.size() >= MAX_UTTERANCE_BYTES
                    if (reachedSilence || reachedMaxLen) {
                        val pcm = utterance.toByteArray()
                        val hadMedia = utteranceHadMedia
                        utterance.reset()
                        inSpeech = false
                        utteranceHadMedia = false
                        silentChunks = 0
                        mainHandler.post { onSpeechActive(false) }
                        if (pcm.size >= MIN_UTTERANCE_BYTES) {
                            onAudioUtterance(pcm, SAMPLE_RATE, hadMedia)
                        }
                    }
                }
            }

            if (inSpeech && utterance.size() >= MIN_UTTERANCE_BYTES) {
                val pcm = utterance.toByteArray()
                val hadMedia = utteranceHadMedia
                mainHandler.post { onSpeechActive(false) }
                onAudioUtterance(pcm, SAMPLE_RATE, hadMedia)
            }
        } finally {
            if (audioRecord === recorder) {
                listening = false
                audioRecord = null
            }
            runCatching { ns?.release() }
            runCatching { aec?.release() }
            runCatching { recorder.stop() }
            runCatching { recorder.release() }
        }
    }

    private fun pushPreRoll(queue: ArrayDeque<ByteArray>, chunk: ByteArray) {
        if (queue.size >= PRE_ROLL_CHUNKS) {
            queue.removeFirst()
        }
        queue.addLast(chunk)
    }
}
