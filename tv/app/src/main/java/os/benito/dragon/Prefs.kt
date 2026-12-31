package os.benito.dragon

import android.content.Context
import android.content.Intent

/**
 * Saved settings. url / badge_url / mic_mode are written ONLY from DUMP-guarded components
 * (ConfigReceiver, BadgeService.onStartCommand), i.e. from `adb shell`, never from a launch intent.
 */
object Prefs {
    const val DEFAULT_URL = UrlPolicy.DEFAULT_URL
    private const val FILE = "dragon"

    private fun sp(c: Context) = c.getSharedPreferences(FILE, Context.MODE_PRIVATE)

    fun url(c: Context): String = sp(c).getString("url", DEFAULT_URL) ?: DEFAULT_URL

    /** "text" (SpeechRecognizer) or "audio" (raw AudioRecord PCM). */
    fun micMode(c: Context): String = sp(c).getString("mic_mode", "text") ?: "text"

    fun setMicMode(c: Context, mode: String) = sp(c).edit().putString("mic_mode", mode).apply()

    /** Badge poll URL override, or null = derive `<origin of url>/badge`. */
    fun badgeUrl(c: Context): String? = sp(c).getString("badge_url", null)

    /** Extra origins the WebView may load: the stored main URL's origin. */
    fun webOrigins(c: Context): List<String?> = listOf(UrlPolicy.origin(url(c)))

    /** Extra origins the badge poll may use: the main origin and a stored badge override's origin. */
    fun badgeOrigins(c: Context): List<String?> = listOf(UrlPolicy.origin(url(c)), UrlPolicy.origin(badgeUrl(c)))

    /**
     * `badge_url <url>` sets the badge poll override; `badge_url default` clears it. Committed synchronously.
     * Callers must be DUMP-guarded. Returns a short result for the log (never the URL itself).
     */
    fun applyBadgeExtra(c: Context, intent: Intent?): String? {
        val v = intent?.getStringExtra("badge_url")?.trim()?.takeIf { it.isNotEmpty() } ?: return null
        return when {
            v == "default" -> { sp(c).edit().remove("badge_url").commit(); "badge_url cleared" }
            UrlPolicy.configurable(v) -> { sp(c).edit().putString("badge_url", v).commit(); "badge_url set" }
            else -> "badge_url rejected (https, or http only to a cleartext host in network_security_config)"
        }
    }

    /**
     * ConfigReceiver only. Extras: `url <url>|default`, `token <token>` (sets the token on the stored url),
     * `badge_url <url>|default`, `mic_mode text|audio`. Returns log lines (redacted by the caller) and
     * whether the main url changed.
     */
    fun applyConfig(c: Context, intent: Intent): Pair<List<String>, Boolean> {
        val log = mutableListOf<String>()
        val before = url(c)
        intent.getStringExtra("url")?.trim()?.takeIf { it.isNotEmpty() }?.let { v ->
            when {
                v == "default" -> { sp(c).edit().remove("url").commit(); log += "url reset to default" }
                UrlPolicy.configurable(v) -> { sp(c).edit().putString("url", v).commit(); log += "url set" }
                else -> log += "url rejected (https, or http only to a cleartext host in network_security_config)"
            }
        }
        intent.getStringExtra("token")?.trim()?.takeIf { it.isNotEmpty() }?.let { t ->
            sp(c).edit().putString("url", UrlPolicy.withToken(url(c), t)).commit()
            log += "token set"
        }
        applyBadgeExtra(c, intent)?.let { log += it }
        intent.getStringExtra("mic_mode")?.let { m ->
            if (m == "text" || m == "audio") { setMicMode(c, m); log += "mic_mode=$m" } else log += "mic_mode rejected"
        }
        return log to (url(c) != before)
    }
}
