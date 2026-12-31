package os.benito.dragon

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * The only way to set the main URL / token / badge URL / mic mode. Exported but guarded by
 * `android.permission.DUMP` (manifest), which the adb shell holds and ordinary apps cannot get, so another
 * TV app cannot repoint the WebView or the badge (audit I3). Example:
 *
 *   adb shell am broadcast -f 32 -n os.benito.dragon/.ConfigReceiver --es url "http://100.64.0.1:8770/" --es token "<token>"
 *
 * (`-f 32` = FLAG_INCLUDE_STOPPED_PACKAGES, needed right after install before the app was ever opened.)
 * Runs on the main thread in the app process, so it can poke a running MainActivity / BadgeService directly.
 */
class ConfigReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val (log, urlChanged) = Prefs.applyConfig(context, intent)
        DLog.i(TAG, "config: ${log.joinToString("; ").ifEmpty { "no recognised extras" }}; " +
            "url=${Prefs.url(context)} token ${if (UrlPolicy.token(Prefs.url(context)) != null) "present" else "MISSING"}")
        if (isOrderedBroadcast) resultData = log.joinToString("; ")   // shown by `am broadcast`
        if (urlChanged) MainActivity.reloadIfRunning()
        BadgeService.configChanged()
    }

    companion object { private const val TAG = "DragonConfig" }
}
