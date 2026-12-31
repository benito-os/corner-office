package os.benito.dragon

/**
 * UX-1 (proposal): what BACK does. "BACK = blank" stays for the first press: while
 * something is on screen (a card, the dragon talking or thinking) BACK blanks it. On a screen that is
 * already dark (black, the dim mark, or the all-clear line) BACK leaves Dragon (moveTaskToBack), so the
 * show the owner came from comes back instead of a black foreground app. If the page state cannot be read
 * (page not loaded, a config message page) BACK blanks what may be there and leaves too.
 */
object BackPolicy {
    enum class Action { BLANK, LEAVE, BLANK_AND_LEAVE, UNDO }

    private val DARK = setOf("black", "mark", "clear")
    private val SHOWING = setOf("pending", "talking", "thinking")
    private const val UNDO_PREFIX = "undo:"

    /** ``jsResult`` is the raw evaluateJavascript result for [SCREEN_JS]: a JSON string such as "\"black\"",
     *  "\"undo:pending\"" while the undo window is open, or "null" / "undefined" when the page has no state.
     *  0.3.0 (Hearth B3): any "undo:" result undoes, whatever the screen under it (undoable can stay true
     *  after the page has blanked). */
    fun decide(jsResult: String?): Action {
        val screen = jsResult?.trim()?.removeSurrounding("\"")
        if (screen != null && screen.startsWith(UNDO_PREFIX)) return Action.UNDO
        return when (screen) {
            in DARK -> Action.LEAVE
            in SHOWING -> Action.BLANK
            else -> Action.BLANK_AND_LEAVE
        }
    }

    const val SCREEN_JS = "(function(){var s=window.dragon&&window.dragon.state;if(!s)return null;return (s.undoable===true?'undo:':'')+s.screen;})()"
}
