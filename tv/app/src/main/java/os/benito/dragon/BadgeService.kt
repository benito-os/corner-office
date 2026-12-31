package os.benito.dragon

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.WindowManager
import android.widget.TextView
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

/**
 * Foreground service that polls GET <badge url> every 10 s for {"count", "source", "title"} and
 * draws a small calm pill ([dragon glyph] "2 · OPS") in the top-right corner over whatever app is running.
 * The overlay is not focusable and not touchable, so it never takes input. Hidden when count is 0,
 * on any network/HTTP/JSON failure, and while MainActivity is in the foreground.
 *
 * FGS type is specialUse (Android 14): there is no standard type for "show a status overlay",
 * dataSync would fit worse and gets a 6 h/day cap on Android 15+, and specialUse may be started
 * from BOOT_COMPLETED (dataSync may not on 15+).
 */
class BadgeService : Service() {
    companion object {
        private const val TAG = "DragonBadge"
        private const val CHANNEL = "badge"
        private const val NOTIF_ID = 8771
        private const val POLL_SECONDS = 10L
        private const val FADE_MS = 300L

        @Volatile private var appForeground = false
        @Volatile private var instance: BadgeService? = null

        fun start(c: Context) {
            try {
                c.startForegroundService(Intent(c, BadgeService::class.java))
            } catch (e: Exception) {
                DLog.w(TAG, "could not start badge service: $e")
            }
        }

        /** MainActivity onResume(true) / onPause(false). No IPC: same process. */
        fun setAppForeground(fg: Boolean) {
            appForeground = fg
            instance?.let { s -> s.main.post { s.render() } }
        }

        /** DUMP-guarded ConfigReceiver changed url/token/badge_url: poll again now. */
        fun configChanged() {
            instance?.let { s -> try { s.poller?.execute { s.poll() } } catch (_: Exception) {} }
        }

        /**
         * Badge URL: `<origin of the stored main url>/badge`, or the stored override (set only over adb via the
         * DUMP-guarded ConfigReceiver or this service). The main url's token is attached only when the badge
         * URL has the main url's origin (UrlPolicy.badgeUrl). Null = nothing usable.
         */
        fun badgeUrl(c: Context): String? = UrlPolicy.badgeUrl(Prefs.url(c), Prefs.badgeUrl(c))
    }

    private val main = Handler(Looper.getMainLooper())
    private var poller: ScheduledExecutorService? = null
    private var view: TextView? = null
    private var count = 0
    private var source = ""
    private var overlayWarned = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Dragon badge", NotificationManager.IMPORTANCE_MIN).apply {
            setShowBadge(false); setSound(null, null); enableVibration(false)
        })
        val n = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle("Dragon")
            .setContentText("Watching for waiting items")
            .setOngoing(true)
            .build()
        try {
            if (Build.VERSION.SDK_INT >= 34) startForeground(NOTIF_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
            else startForeground(NOTIF_ID, n)
        } catch (e: Exception) {
            // e.g. a background start the OS refuses; next MainActivity launch or boot starts it again.
            DLog.w(TAG, "startForeground refused: $e")
            stopSelf()
            return
        }
        poller = Executors.newSingleThreadScheduledExecutor().also {
            it.scheduleWithFixedDelay({ poll() }, 0, POLL_SECONDS, TimeUnit.SECONDS)
        }
        DLog.i(TAG, "started, url=${badgeUrl(this)}")
    }

    /** adb (shell holds DUMP): `am start-foreground-service -n os.benito.dragon/.BadgeService --es badge_url <url>|default`. */
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.hasExtra("badge_url") == true) {
            DLog.i(TAG, "${Prefs.applyBadgeExtra(this, intent)}; badge url now ${badgeUrl(this)}")
            poller?.execute { poll() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        poller?.shutdownNow()
        instance = null
        view?.let { v -> try { getSystemService(WindowManager::class.java).removeView(v) } catch (_: Exception) {} }
        view = null
        super.onDestroy()
    }

    /** Background thread. Any failure = count 0 (fail quiet). */
    private fun poll() {
        var c = 0
        var s = ""
        val url = badgeUrl(this)
        try {
            if (url == null) throw IllegalStateException("no badge url")
            if (UrlPolicy.token(url) == null) throw IllegalStateException("no token configured")
            if (!UrlPolicy.allowed(url, Prefs.badgeOrigins(this))) throw IllegalStateException("url not allowed")
            val conn = URL(url).openConnection() as HttpURLConnection
            conn.connectTimeout = 3000
            conn.readTimeout = 3000
            conn.useCaches = false
            try {
                if (conn.responseCode == 200) {
                    val j = JSONObject(conn.inputStream.bufferedReader().use { it.readText() })
                    c = j.optInt("count", 0).coerceAtLeast(0)
                    s = j.optString("source", "").trim().uppercase()
                } else {
                    DLog.d(TAG, "http ${conn.responseCode}")
                }
            } finally {
                conn.disconnect()
            }
        } catch (e: Exception) {
            DLog.d(TAG, "poll failed: ${e.javaClass.simpleName} ${e.message}")
            c = 0
        }
        main.post {
            if (c != count || s != source) DLog.i(TAG, "badge count=$c source=$s")
            count = c; source = s
            render()
        }
    }

    /** Main thread. */
    private fun render() {
        val show = count > 0 && !appForeground
        if (show) {
            val v = ensureView() ?: return
            v.text = if (source.isEmpty()) "$count" else "$count · $source"
            if (v.visibility != View.VISIBLE) {
                v.animate().cancel()
                v.alpha = 0f
                v.visibility = View.VISIBLE
                v.animate().alpha(1f).setDuration(FADE_MS).start()
            }
        } else {
            val v = view ?: return
            if (v.visibility == View.VISIBLE) {
                v.animate().cancel()
                v.animate().alpha(0f).setDuration(FADE_MS).withEndAction { v.visibility = View.GONE }.start()
            }
        }
    }

    private fun ensureView(): TextView? {
        view?.let { return it }
        if (!Settings.canDrawOverlays(this)) {
            if (!overlayWarned) {
                DLog.w(TAG, "SYSTEM_ALERT_WINDOW not granted; badge not drawn. " +
                    "Run: adb shell appops set os.benito.dragon SYSTEM_ALERT_WINDOW allow")
                overlayWarned = true
            }
            return null
        }
        val dp = resources.displayMetrics.density
        val tv = TextView(this).apply {
            setTextColor(Color.parseColor("#D0D0D0"))
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 18f)
            val ph = (18 * dp).toInt(); val pv = (8 * dp).toInt()
            setPadding(ph, pv, ph, pv)
            // Grey dragon-head glyph (from the web app's dragon-head.png, transparent background).
            getDrawable(R.drawable.badge_glyph)?.let { d ->
                val h = (24 * dp).toInt()
                d.setBounds(0, 0, h * d.intrinsicWidth / d.intrinsicHeight.coerceAtLeast(1), h)
                setCompoundDrawables(d, null, null, null)
                compoundDrawablePadding = (8 * dp).toInt()
            }
            gravity = Gravity.CENTER_VERTICAL
            background = GradientDrawable().apply {
                setColor(Color.parseColor("#B3101010"))   // ~70% near-black
                cornerRadius = 999f
            }
            visibility = View.GONE
        }
        @Suppress("DEPRECATION")
        val lp = WindowManager.LayoutParams(
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.WRAP_CONTENT,
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or
                WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE or
                WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT
        ).apply {
            gravity = Gravity.TOP or Gravity.END
            x = 48; y = 48
            title = "DragonBadge"
        }
        return try {
            getSystemService(WindowManager::class.java).addView(tv, lp)
            view = tv
            tv
        } catch (e: Exception) {
            DLog.w(TAG, "addView failed: $e")
            null
        }
    }
}
