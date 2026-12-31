package os.benito.dragon

import android.view.KeyEvent

object Keys {
    val MIC_KEYS = setOf(KeyEvent.KEYCODE_SEARCH, KeyEvent.KEYCODE_VOICE_ASSIST, KeyEvent.KEYCODE_ASSIST)

    /**
     * Remote key -> page key name, or null (logged only). UP = previous queued
     * item, DOWN = next, LEFT/RIGHT = option chips, OK = talk (long-press OK = zoom, handled in
     * MainActivity), BACK = blank the screen now, star = app launch. The colour keys map if ever seen.
     * On a long card LEFT/RIGHT scroll it (RIGHT down, LEFT up); the page decides which.
     */
    fun pageName(code: Int): String? = when (code) {
        KeyEvent.KEYCODE_DPAD_LEFT -> "left"
        KeyEvent.KEYCODE_DPAD_RIGHT -> "right"
        KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> "ok"
        KeyEvent.KEYCODE_BACK -> "blank"
        KeyEvent.KEYCODE_DPAD_UP -> "up"
        KeyEvent.KEYCODE_DPAD_DOWN -> "down"
        KeyEvent.KEYCODE_BOOKMARK, KeyEvent.KEYCODE_PROG_BLUE -> "star"
        KeyEvent.KEYCODE_PROG_RED -> "blank"
        KeyEvent.KEYCODE_PROG_GREEN -> "down"
        KeyEvent.KEYCODE_PROG_YELLOW -> "zoom"
        else -> null
    }

    /**
     * Keys sent to the page on every ACTION_DOWN, key repeats included, so holding LEFT/RIGHT keeps
     * scrolling. Every other page key is sent once, on ACTION_UP.
     */
    fun repeats(code: Int): Boolean = code == KeyEvent.KEYCODE_DPAD_LEFT || code == KeyEvent.KEYCODE_DPAD_RIGHT

    /** True if this event should reach the page as ``onKey(pageName(code))``. */
    fun fires(code: Int, action: Int): Boolean =
        if (repeats(code)) action == KeyEvent.ACTION_DOWN else action == KeyEvent.ACTION_UP

    fun describe(e: KeyEvent): String {
        val act = when (e.action) {
            KeyEvent.ACTION_DOWN -> "DOWN"
            KeyEvent.ACTION_UP -> "UP"
            else -> "MULTI"
        }
        val rep = if (e.repeatCount > 0) " rep=${e.repeatCount}" else ""
        return "${KeyEvent.keyCodeToString(e.keyCode)} (${e.keyCode}) $act$rep scan=${e.scanCode} dev=${e.deviceId}"
    }
}
