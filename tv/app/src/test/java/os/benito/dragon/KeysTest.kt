package os.benito.dragon

import android.view.KeyEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class KeysTest {
    @Test fun dpadReachesThePage() {
        assertEquals("left", Keys.pageName(KeyEvent.KEYCODE_DPAD_LEFT))
        assertEquals("right", Keys.pageName(KeyEvent.KEYCODE_DPAD_RIGHT))
        assertEquals("up", Keys.pageName(KeyEvent.KEYCODE_DPAD_UP))
        assertEquals("down", Keys.pageName(KeyEvent.KEYCODE_DPAD_DOWN))
    }

    @Test fun leftRightFireOnEveryDownSoHoldingScrolls() {
        for (code in listOf(KeyEvent.KEYCODE_DPAD_LEFT, KeyEvent.KEYCODE_DPAD_RIGHT)) {
            assertTrue(Keys.fires(code, KeyEvent.ACTION_DOWN))
            assertFalse(Keys.fires(code, KeyEvent.ACTION_UP))
        }
    }

    @Test fun otherKeysFireOnceOnUp() {
        for (code in listOf(KeyEvent.KEYCODE_DPAD_UP, KeyEvent.KEYCODE_DPAD_DOWN, KeyEvent.KEYCODE_BACK)) {
            assertFalse(Keys.fires(code, KeyEvent.ACTION_DOWN))
            assertTrue(Keys.fires(code, KeyEvent.ACTION_UP))
        }
    }
}
