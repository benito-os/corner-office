package os.benito.dragon

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Bundle
import android.util.TypedValue
import android.view.KeyEvent
import android.widget.LinearLayout
import android.widget.TextView
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Task 0 mic spike. Shows every KeyEvent, path A text, path B live RMS, RECORD_AUDIO state.
 * Everything shown is also logged with tag "DragonDiag" (adb logcat -s DragonDiag).
 * OK / D-pad center toggles mic mode (text <-> audio). Mic keys = push-to-talk.
 */
class DiagActivity : Activity() {
    companion object { private const val TAG = "DragonDiag" }

    private lateinit var status: TextView
    private lateinit var speechView: TextView
    private lateinit var rmsView: TextView
    private lateinit var keyLog: TextView
    private val keyLines = ArrayDeque<String>()
    private val fmt = SimpleDateFormat("HH:mm:ss.SSS", Locale.US)

    private var micHeld = false
    private var peakRms = 0.0
    @Volatile private var maxRmsDb = -100f
    private var lastRmsLog = 0L
    private lateinit var speech: SpeechPath
    private val recorder = PttRecorder { rms -> onRms(rms) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Launch extras are ignored (audit I3); settings come only from the DUMP-guarded ConfigReceiver.
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(Color.BLACK)
            setPadding(64, 40, 64, 40)
        }
        fun tv(sp: Float) = TextView(this).apply {
            setTextColor(Color.parseColor("#AAAAAA"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, sp)
            root.addView(this)
        }
        status = tv(26f)
        speechView = tv(30f).apply { text = "A text: -" }
        rmsView = tv(30f).apply { text = "B rms: -" }
        keyLog = tv(22f).apply { setTextColor(Color.parseColor("#888888")) }
        setContentView(root)
        window.decorView.setBackgroundColor(Color.BLACK)

        speech = SpeechPath(this,
            onStatus = {
                val tail = if (it.startsWith("error") || it == "final" || it == "end of speech") " (max rmsdB %.1f)".format(maxRmsDb) else ""
                setSpeech("A status: $it$tail")
            },
            onPartial = { setSpeech("A partial: $it", "A partial: ${it.length} chars") },
            onFinal = { setSpeech("A FINAL TEXT: \"$it\"", "A FINAL TEXT: ${it.length} chars") },
            onRms = { db -> if (db > maxRmsDb) maxRmsDb = db })

        if (!granted()) requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 1)
        logEvent("DiagActivity created")
        logInputDevices()
        refreshStatus()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        logEvent("onNewIntent (relaunch, e.g. star button) extras=${intent.extras?.keySet()}")
        refreshStatus()
    }

    override fun onResume() { super.onResume(); logEvent("onResume"); refreshStatus() }

    override fun onPause() {
        super.onPause()
        logEvent("onPause (something took the foreground)")
        if (micHeld) micUp()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        logEvent("window focus=$hasFocus" + if (!hasFocus) " (overlay? e.g. Google Assistant)" else "")
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        logEvent("permission result RECORD_AUDIO granted=${granted()}")
        refreshStatus()
    }

    override fun onDestroy() { speech.destroy(); recorder.stop(); super.onDestroy() }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        logEvent("KEY " + Keys.describe(event) + (Keys.pageName(event.keyCode)?.let { " -> $it" } ?: ""))
        val code = event.keyCode
        if (code in Keys.MIC_KEYS) {
            if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) micDown()
            else if (event.action == KeyEvent.ACTION_UP) micUp()
            return true
        }
        if (code == KeyEvent.KEYCODE_DPAD_UP) {
            if (event.action == KeyEvent.ACTION_UP) {
                if (micHeld) micUp()
                Prefs.setMicMode(this, if (Prefs.micMode(this) == "text") "audio" else "text")
                logEvent("mic_mode -> ${Prefs.micMode(this)}")
                refreshStatus()
            }
            return true
        }
        if (code == KeyEvent.KEYCODE_DPAD_CENTER || code == KeyEvent.KEYCODE_ENTER) {
            if (Prefs.micMode(this) == "text") {
                // OK press starts recognition; it ends by its own endpointing.
                if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) {
                    maxRmsDb = -100f
                    speech.start()
                }
            } else {
                // OK held = record.
                if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) micDown()
                else if (event.action == KeyEvent.ACTION_UP) micUp()
            }
            return true
        }
        if (code == KeyEvent.KEYCODE_BACK) return super.dispatchKeyEvent(event)
        return true // swallow everything else so we see it without side effects
    }

    private fun micDown() {
        if (micHeld) return
        micHeld = true
        if (Prefs.micMode(this) == "audio") {
            if (!granted()) { setRms("B: RECORD_AUDIO not granted"); requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 1); return }
            peakRms = 0.0
            val err = recorder.start()
            if (err != null) setRms("B ERROR: $err") else setRms("B recording via ${recorder.sourceName}...")
        } else {
            speech.start()
        }
    }

    private fun micUp() {
        if (!micHeld) return
        micHeld = false
        if (Prefs.micMode(this) == "audio") {
            val pcm = recorder.stop()
            val secs = pcm.size / 2.0 / PttRecorder.RATE
            setRms("B released: %.1f s captured via %s, peak rms %.0f".format(secs, recorder.sourceName, peakRms))
        } else {
            speech.stop()
        }
    }

    private fun onRms(rms: Double) {
        if (rms > peakRms) peakRms = rms
        val now = System.currentTimeMillis()
        if (now - lastRmsLog > 250) {
            lastRmsLog = now
            val bar = "#".repeat((rms / 500).toInt().coerceIn(0, 40))
            runOnUiThread { rmsView.text = "B rms: %5.0f  peak %5.0f  %s".format(rms, peakRms, bar) }
            DLog.i(TAG, "rms %.0f peak %.0f".format(rms, peakRms))
        }
    }

    private fun logInputDevices() {
        val am = getSystemService(AudioManager::class.java)
        val devs = am.getDevices(AudioManager.GET_DEVICES_INPUTS)
        logEvent("input devices: ${devs.size}")
        for (d in devs) {
            logEvent("  in id=${d.id} type=${d.type} (${typeName(d.type)}) name=\"${d.productName}\" addr=\"${d.address}\"")
        }
    }

    private fun typeName(t: Int) = when (t) {
        AudioDeviceInfo.TYPE_BUILTIN_MIC -> "BUILTIN_MIC"
        AudioDeviceInfo.TYPE_BLUETOOTH_SCO -> "BT_SCO"
        AudioDeviceInfo.TYPE_BLUETOOTH_A2DP -> "BT_A2DP"
        AudioDeviceInfo.TYPE_BLE_HEADSET -> "BLE_HEADSET"
        AudioDeviceInfo.TYPE_USB_DEVICE -> "USB_DEVICE"
        AudioDeviceInfo.TYPE_USB_HEADSET -> "USB_HEADSET"
        AudioDeviceInfo.TYPE_WIRED_HEADSET -> "WIRED_HEADSET"
        AudioDeviceInfo.TYPE_HDMI -> "HDMI"
        AudioDeviceInfo.TYPE_REMOTE_SUBMIX -> "REMOTE_SUBMIX"
        AudioDeviceInfo.TYPE_TELEPHONY -> "TELEPHONY"
        AudioDeviceInfo.TYPE_FM_TUNER -> "FM_TUNER"
        AudioDeviceInfo.TYPE_TV_TUNER -> "TV_TUNER"
        AudioDeviceInfo.TYPE_IP -> "IP"
        AudioDeviceInfo.TYPE_BUS -> "BUS"
        else -> "?"
    }

    private fun granted() = checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    private fun refreshStatus() {
        val s = "mic_mode=${Prefs.micMode(this)} (UP toggles; OK = talk)   RECORD_AUDIO=${if (granted()) "GRANTED" else "DENIED"}   " +
            "SpeechRecognizer=${if (speech.available) "available" else "UNAVAILABLE"}"
        status.text = s
        DLog.i(TAG, "status $s")
    }

    /** Screen shows [s]; the log gets [logged] (transcript length only, never the words; audit M1). */
    private fun setSpeech(s: String, logged: String = s) { runOnUiThread { speechView.text = s }; DLog.i(TAG, logged) }
    private fun setRms(s: String) { runOnUiThread { rmsView.text = s }; DLog.i(TAG, s) }

    private fun logEvent(s: String) {
        DLog.i(TAG, s)
        runOnUiThread {
            keyLines.addFirst("${fmt.format(Date())}  $s")
            while (keyLines.size > 14) keyLines.removeLast()
            keyLog.text = keyLines.joinToString("\n")
        }
    }
}
