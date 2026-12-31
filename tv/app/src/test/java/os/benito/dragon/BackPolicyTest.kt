package os.benito.dragon

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class BackPolicyTest {
    @Test fun backOnAShowingScreenBlanks() {
        for (s in listOf("pending", "talking", "thinking")) {
            assertEquals(s, BackPolicy.Action.BLANK, BackPolicy.decide("\"$s\""))
        }
    }

    @Test fun backOnADarkScreenLeaves() {
        for (s in listOf("black", "mark", "clear")) {
            assertEquals(s, BackPolicy.Action.LEAVE, BackPolicy.decide("\"$s\""))
        }
    }

    @Test fun unreadableStateBlanksAndLeaves() {
        for (r in listOf(null, "null", "undefined", "", "\"weird\"")) {
            assertEquals(r.toString(), BackPolicy.Action.BLANK_AND_LEAVE, BackPolicy.decide(r))
        }
    }

    @Test fun firstPressBlanksSecondLeaves() {
        // The page sets screen = "black" on blank, so the second BACK reads a dark screen.
        assertEquals(BackPolicy.Action.BLANK, BackPolicy.decide("\"pending\""))
        assertEquals(BackPolicy.Action.LEAVE, BackPolicy.decide("\"black\""))
    }

    // 0.3.0 (Hearth B3): inside the undo window SCREEN_JS prefixes the screen with "undo:" and BACK undoes.
    @Test fun undoPrefixUndoesOnAShowingScreen() {
        assertEquals(BackPolicy.Action.UNDO, BackPolicy.decide("\"undo:pending\""))
    }

    @Test fun undoOnADarkScreenStillUndoes() {
        // undoable can stay true after the page blanks; the held strip's undo still wins.
        for (s in listOf("clear", "black")) {
            assertEquals(s, BackPolicy.Action.UNDO, BackPolicy.decide("\"undo:$s\""))
        }
    }

    @Test fun undoPrefixAloneUndoes() {
        assertEquals(BackPolicy.Action.UNDO, BackPolicy.decide("\"undo:\""))
    }

    @Test fun screenJsReadsUndoable() {
        assertTrue(BackPolicy.SCREEN_JS.contains("undoable===true"))
    }
}
