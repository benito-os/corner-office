package os.benito.dragon

import android.util.Log

/** All app logging goes through here so `token=` values never reach logcat (audit M1). */
object DLog {
    fun d(tag: String, msg: String) { Log.d(tag, UrlPolicy.redact(msg)) }
    fun i(tag: String, msg: String) { Log.i(tag, UrlPolicy.redact(msg)) }
    fun w(tag: String, msg: String) { Log.w(tag, UrlPolicy.redact(msg)) }
    fun w(tag: String, msg: String, t: Throwable) { Log.w(tag, UrlPolicy.redact(msg) + ": " + UrlPolicy.redact(t.toString())) }
}
