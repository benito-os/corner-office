package os.benito.dragon

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.os.Bundle
import android.util.Base64
import android.view.KeyEvent
import android.view.View
import android.content.pm.ApplicationInfo
import android.webkit.ConsoleMessage
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import org.json.JSONObject
import java.io.ByteArrayInputStream

/**
 * WebView shell. Loads the URL from prefs, forwards remote input to window.dragon.onKey / onMicText /
 * onMicAudio. Launching or re-launching the app = "star".
 *
 * Launch intents are never read for settings (audit I3): any TV app can start this exported activity, so
 * `url` / `badge_url` / `mic_mode` extras here are ignored. Settings come only from the DUMP-guarded
 * ConfigReceiver (adb shell). With no token configured the shell shows a "not configured" screen.
 */
class MainActivity : Activity() {
    companion object {
        private const val TAG = "Dragon"

        @Volatile private var live: java.lang.ref.WeakReference<MainActivity>? = null

        /** ConfigReceiver (main thread, same process) changed the url: reload a running shell. */
        fun reloadIfRunning() { live?.get()?.let { a -> if (!a.isDestroyed) a.load() } }
        private const val VIEWPORT_JS = """(function(){
  var m = document.querySelector('meta[name=viewport]');
  if (!m) { m = document.createElement('meta'); m.name = 'viewport'; document.head.appendChild(m); }
  if (m.content.replace(/\s/g,'') !== 'width=1920') m.content = 'width=1920';
})()"""
        private const val DIAG_JS = """(function(){
  var imgs = Array.prototype.map.call(document.images, function(i){
    return i.src.replace(location.origin,'') + ' complete=' + i.complete + ' natural=' + i.naturalWidth + 'x' + i.naturalHeight +
      ' shown=' + i.clientWidth + 'x' + i.clientHeight; });
  return 'inner=' + innerWidth + 'x' + innerHeight + ' dpr=' + devicePixelRatio +
    ' viewport=' + (document.querySelector('meta[name=viewport]')||{}).content + ' imgs=[' + imgs.join(' | ') + ']';
})()"""
    }

    private lateinit var web: WebView
    private var pageReady = false
    private var pendingStar = true
    private var micHeld = false
    private var okHeld = false
    private var okZoomed = false   // this OK hold already turned into a zoom
    private var okChip = false     // this OK press went to the page (chip select), never a zoom
    /** Extra allowed origins (the stored url's origin), refreshed on every load(); read on WebView threads. */
    @Volatile private var webOrigins: List<String?> = emptyList()
    private val debuggable get() = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0

    private val recorder = PttRecorder { }
    private lateinit var speech: SpeechPath

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        live = java.lang.ref.WeakReference(this)
        ignoreExtras(intent)

        web = WebView(this).apply {
            setBackgroundColor(Color.BLACK)
            isFocusable = true
            isFocusableInTouchMode = true
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false
            settings.allowContentAccess = false
            settings.allowFileAccess = false
            settings.mixedContentMode = android.webkit.WebSettings.MIXED_CONTENT_NEVER_ALLOW
            // Page is designed at 1920 CSS px wide; make 1920 CSS px fill the screen regardless of DPR.
            settings.useWideViewPort = true
            settings.loadWithOverviewMode = true
            // The page's shellBackUndo() reads DragonShell/<major>.<minor> (>= 0.3: Back undoes in the window).
            settings.userAgentString = settings.userAgentString + " DragonShell/" + BuildConfig.VERSION_NAME
            val screenW = windowManager.currentWindowMetrics.bounds.width()
            val scale = (100.0 * screenW / 1920).toInt()
            setInitialScale(scale)
            DLog.i(TAG, "screen width px=$screenW density=${resources.displayMetrics.density} initialScale=$scale%")
            webViewClient = ShellClient()
            webChromeClient = object : WebChromeClient() {
                override fun onConsoleMessage(m: ConsoleMessage): Boolean {
                    // Body only in debuggable builds: a page console.log could carry a transcript or secret (review I-2).
                    val body = if (debuggable) " ${m.message()}" else ""
                    DLog.i(TAG, "console ${m.messageLevel()} ${m.sourceId()}:${m.lineNumber()}$body")
                    return true
                }
            }
        }
        // Remote DevTools only in debuggable (debug) builds; the release build is debuggable=false (audit M6).
        WebView.setWebContentsDebuggingEnabled(debuggable)
        window.decorView.setBackgroundColor(Color.BLACK)
        setContentView(web)
        hideSystemUi()

        speech = SpeechPath(this,
            onStatus = {
                DLog.i(TAG, "speech: $it")
                if (it == "listening...") micState("listening")
            },
            onPartial = { micState("heard:$it") },
            onFinal = { text ->
                DLog.i(TAG, "speech final: ${text.length} chars")   // never the transcript (audit M1)
                if (text.isNotBlank()) callJs("onMicText", JSONObject.quote(text))
                micState("idle")
            },
            onError = { name -> micState("error:$name") })

        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 1)
        }
        load()
        BadgeService.start(this)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        ignoreExtras(intent)
        sendStar()
    }

    private fun ignoreExtras(i: Intent?) {
        val keys = i?.extras?.keySet()?.filter { it in setOf("url", "badge_url", "mic_mode", "token") }.orEmpty()
        if (keys.isNotEmpty()) DLog.w(TAG, "ignoring launch extras $keys; configure with the adb ConfigReceiver broadcast (README)")
    }

    override fun onResume() {
        super.onResume()
        // The page's document.visibilityState goes back to "visible", so it may play speech again.
        if (::web.isInitialized) web.onResume()
        hideSystemUi()
        BadgeService.setAppForeground(true)
    }

    override fun onPause() {
        super.onPause()
        // Backgrounded: the page sees visibilityState "hidden" and shows captions only (no speech over
        // another app). Never pauseTimers(): the WebSocket and the page's timers must keep running.
        if (::web.isInitialized) web.onPause()
        BadgeService.setAppForeground(false)
        releaseMic()
    }

    override fun onDestroy() {
        speech.destroy()
        recorder.stop()
        web.destroy()
        if (live?.get() === this) live = null
        super.onDestroy()
    }

    private fun load() {
        val url = Prefs.url(this)
        pageReady = false
        pendingStar = true
        webOrigins = Prefs.webOrigins(this)
        if (!UrlPolicy.configurable(url) || !UrlPolicy.allowed(url, webOrigins)) {
            DLog.w(TAG, "refusing url (not https, and not http to a cleartext host in network_security_config): $url")
            showMessage("Blocked URL", android.text.Html.escapeHtml(UrlPolicy.redact(url)))
            return
        }
        if (UrlPolicy.token(url) == null) {
            DLog.w(TAG, "not configured: no token in $url")
            showMessage("Dragon is not configured",
                "No token is set. From the laptop run:<br><br><code>adb shell am broadcast -f 32 " +
                "-n os.benito.dragon/.ConfigReceiver --es url \"http://&lt;laptop&gt;:8770/\" --es token &lt;token&gt;</code>" +
                "<br><br>Current URL: " + android.text.Html.escapeHtml(url))
            return
        }
        DLog.i(TAG, "loading $url")
        web.loadUrl(url)
    }

    private fun showMessage(title: String, bodyHtml: String) {
        web.loadDataWithBaseURL(null,
            "<body style='background:#000;color:#999;font:28px sans-serif;padding:80px'>" +
            "<h1 style='color:#ccc;font-weight:400'>" + android.text.Html.escapeHtml(title) + "</h1>" +
            "<p>" + bodyHtml + "</p></body>", "text/html", "utf-8", null)
    }

    private fun sendStar() {
        if (pageReady) callJs("onKey", JSONObject.quote("star")) else pendingStar = true
    }

    private fun callJs(fn: String, args: String) {
        web.evaluateJavascript(
            "window.dragon && typeof window.dragon.$fn === 'function' && window.dragon.$fn($args)", null)
    }

    /** Optional page hook: "listening" | "heard:<partial>" | "idle" | "error:<NAME>". */
    private fun micState(s: String) = callJs("onMicState", JSONObject.quote(s))

    /**
     * OK = talk, unless the page set window.dragon.wantsOk === true (e.g. a chip is focused),
     * in which case OK goes to the page as onKey("ok"). The check is async, so act on DOWN.
     * Long-press OK (the first key repeat, ~0.5 s) = zoom: in text mode the recogniser that the
     * press started is stopped and its result dropped; in audio mode the hold is push-to-talk,
     * so a long press keeps recording and zoom is left to voice ("zoom in").
     */
    private fun onOk(event: KeyEvent) {
        if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) {
            okHeld = true
            okZoomed = false
            web.evaluateJavascript("!!(window.dragon && window.dragon.wantsOk === true)") { r ->
                if (r == "true") { okChip = true; callJs("onKey", JSONObject.quote("ok")) }
                else if (Prefs.micMode(this) == "audio") { if (okHeld) micDown() }
                else speech.start()
            }
        } else if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount > 0) {
            if (!okZoomed && !okChip && Prefs.micMode(this) != "audio") {
                okZoomed = true
                speech.cancel()
                micState("idle")
                callJs("onKey", JSONObject.quote("zoom"))
            }
        } else if (event.action == KeyEvent.ACTION_UP) {
            okHeld = false
            okChip = false
            if (Prefs.micMode(this) == "audio") micUp()
        }
    }

    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        val code = event.keyCode
        if (event.repeatCount == 0) DLog.i(TAG, "key ${Keys.describe(event)}")  // held keys: log the first only
        if (code == KeyEvent.KEYCODE_DPAD_CENTER || code == KeyEvent.KEYCODE_ENTER || code == KeyEvent.KEYCODE_NUMPAD_ENTER) {
            onOk(event)
            return true
        }
        if (code == KeyEvent.KEYCODE_BACK) {
            if (event.action == KeyEvent.ACTION_UP) onBack()
            return true
        }
        if (code in Keys.MIC_KEYS) {
            if (event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) micDown()
            else if (event.action == KeyEvent.ACTION_UP) micUp()
            return true
        }
        val name = Keys.pageName(code)
        if (name != null) {
            if (Keys.fires(code, event.action)) callJs("onKey", JSONObject.quote(name))
            return true
        }
        return super.dispatchKeyEvent(event)
    }

    /** UX-1 (proposal): BACK blanks a showing screen (§9b); on an already-dark screen it leaves Dragon.
     *  0.3.0 (Hearth B3): inside the undo window BACK sends the page key "back", which undoes. */
    private fun onBack() {
        web.evaluateJavascript(BackPolicy.SCREEN_JS) { r ->
            when (BackPolicy.decide(r)) {
                BackPolicy.Action.UNDO -> { DLog.i(TAG, "back inside the undo window: undo"); callJs("onKey", JSONObject.quote("back")) }
                BackPolicy.Action.BLANK -> callJs("onKey", JSONObject.quote("blank"))
                BackPolicy.Action.LEAVE -> { DLog.i(TAG, "back on a dark screen: leaving"); moveTaskToBack(true) }
                BackPolicy.Action.BLANK_AND_LEAVE -> {
                    callJs("onKey", JSONObject.quote("blank"))
                    moveTaskToBack(true)
                }
            }
        }
    }

    private fun micDown() {
        if (micHeld) return
        micHeld = true
        if (Prefs.micMode(this) == "audio") {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                DLog.w(TAG, "RECORD_AUDIO not granted"); requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), 1); return
            }
            recorder.start()?.let { DLog.w(TAG, "recorder: $it") }
        } else {
            speech.start()
        }
    }

    private fun micUp() {
        if (!micHeld) return
        micHeld = false
        if (Prefs.micMode(this) == "audio") {
            val pcm = recorder.stop()
            if (pcm.isNotEmpty()) {
                val b64 = Base64.encodeToString(pcm, Base64.NO_WRAP)
                DLog.i(TAG, "audio ${pcm.size} bytes via ${recorder.sourceName}")
                callJs("onMicAudio", "${JSONObject.quote(b64)}, ${PttRecorder.RATE}")
            }
        } else {
            speech.stop()
        }
    }

    private fun releaseMic() {
        if (micHeld) micUp()
    }

    @Suppress("DEPRECATION")
    private fun hideSystemUi() {
        window.decorView.systemUiVisibility = (View.SYSTEM_UI_FLAG_FULLSCREEN or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY)
    }

    private inner class ShellClient : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val ok = UrlPolicy.allowed(request.url.toString(), webOrigins)
            if (!ok) DLog.w(TAG, "blocked navigation ${request.url}")
            return !ok
        }

        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
            if (UrlPolicy.allowed(request.url.toString(), webOrigins)) return null
            DLog.w(TAG, "blocked request ${request.url}")
            return WebResourceResponse("text/plain", "utf-8", 403, "Blocked", emptyMap(),
                ByteArrayInputStream(ByteArray(0)))
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            DLog.w(TAG, "load error ${error.errorCode} ${error.description} ${request.url}")
        }

        override fun onReceivedHttpError(view: WebView, request: WebResourceRequest, response: WebResourceResponse) {
            DLog.w(TAG, "http ${response.statusCode} ${request.url}")
        }

        override fun onPageFinished(view: WebView, url: String) {
            // Force a 1920-CSS-px layout even if the page ships width=device-width (DPR 2 on the Streamer).
            view.evaluateJavascript(VIEWPORT_JS, null)
            view.postDelayed({ view.evaluateJavascript(DIAG_JS) { DLog.i(TAG, "layout $it") } }, 2500)
            pageReady = true
            if (pendingStar) { pendingStar = false; callJs("onKey", JSONObject.quote("star")) }
        }
    }
}
