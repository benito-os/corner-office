package os.benito.dragon

import android.annotation.SuppressLint
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaRecorder
import java.io.ByteArrayOutputStream
import kotlin.math.sqrt

/**
 * Push-to-talk raw audio: 16 kHz mono PCM16 while held. Tries AudioSource.MIC, then VOICE_RECOGNITION.
 * onRms runs on the recorder thread (0..32767 scale). Capture is capped at MAX_SECONDS.
 */
class PttRecorder(private val onRms: (Double) -> Unit) {
    companion object {
        const val RATE = 16000
        const val MAX_SECONDS = 60
        private const val TAG = "DragonPtt"
    }

    @Volatile private var running = false
    private var thread: Thread? = null
    private var record: AudioRecord? = null
    private val buf = ByteArrayOutputStream()
    var sourceName: String = "-"
        private set

    val isRecording get() = running

    /** Returns null on success, else an error string. Caller must hold RECORD_AUDIO. */
    @SuppressLint("MissingPermission")
    fun start(): String? {
        if (running) return null
        val min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        if (min <= 0) return "getMinBufferSize=$min"
        val size = maxOf(min, RATE / 5 * 2)
        var rec: AudioRecord? = null
        val sources = listOf(
            MediaRecorder.AudioSource.MIC to "MIC",
            MediaRecorder.AudioSource.VOICE_RECOGNITION to "VOICE_RECOGNITION",
            MediaRecorder.AudioSource.UNPROCESSED to "UNPROCESSED",
        )
        for ((src, name) in sources) {
            try {
                val r = AudioRecord(src, RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, size)
                if (r.state == AudioRecord.STATE_INITIALIZED) { rec = r; sourceName = name; break }
                r.release()
            } catch (e: Exception) {
                DLog.w(TAG, "AudioRecord $name failed", e)
            }
        }
        if (rec == null) return "AudioRecord init failed (MIC, VOICE_RECOGNITION, UNPROCESSED)"
        try {
            rec.startRecording()
        } catch (e: Exception) {
            rec.release(); return "startRecording: ${e.message}"
        }
        if (rec.recordingState != AudioRecord.RECORDSTATE_RECORDING) {
            rec.release(); return "not recording (mic busy?) state=${rec.recordingState}"
        }
        record = rec
        buf.reset()
        running = true
        val r = rec
        thread = Thread({
            val chunk = ShortArray(RATE / 20) // 50 ms
            val bytes = ByteArray(chunk.size * 2)
            val maxBytes = RATE * 2 * MAX_SECONDS
            while (running) {
                val n = r.read(chunk, 0, chunk.size)
                if (n <= 0) continue
                var sum = 0.0
                for (i in 0 until n) {
                    val s = chunk[i].toInt()
                    sum += (s * s).toDouble()
                    bytes[2 * i] = (s and 0xff).toByte()
                    bytes[2 * i + 1] = ((s shr 8) and 0xff).toByte()
                }
                synchronized(buf) { if (buf.size() < maxBytes) buf.write(bytes, 0, n * 2) }
                onRms(sqrt(sum / n))
            }
        }, "ptt-rec").also { it.start() }
        return null
    }

    /** Stops and returns the little-endian PCM16 bytes captured. */
    fun stop(): ByteArray {
        if (!running) return ByteArray(0)
        running = false
        thread?.join(500)
        thread = null
        record?.let {
            try { it.stop() } catch (_: Exception) {}
            it.release()
        }
        record = null
        return synchronized(buf) { buf.toByteArray() }
    }
}
