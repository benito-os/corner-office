package os.benito.dragon

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class UrlPolicyTest {
    private val tail = "http://100.64.0.1:8770/?token=s3cret"
    private val tailOrigin = listOf(UrlPolicy.origin(tail))

    @Test fun builtinOriginsOnly() {
        assertTrue(UrlPolicy.allowed("http://localhost:8770/app.js"))
        assertTrue(UrlPolicy.allowed("ws://127.0.0.1:8770/ws"))
        assertFalse(UrlPolicy.allowed("http://localhost:8765/"))       // bridge daemon port
        assertFalse(UrlPolicy.allowed("http://localhost/"))
        assertFalse(UrlPolicy.allowed("https://attacker.example/"))    // https is no longer allowed everywhere
        assertFalse(UrlPolicy.allowed("http://100.64.0.1:8770/"))    // tailnet only once configured
        assertFalse(UrlPolicy.allowed("javascript:alert(1)"))
        assertFalse(UrlPolicy.allowed("file:///sdcard/x.html"))
        assertFalse(UrlPolicy.allowed(null))
        assertTrue(UrlPolicy.allowed("data:text/html,hi"))
        assertTrue(UrlPolicy.allowed("about:blank"))
    }

    @Test fun configuredOriginAllowedExactly() {
        assertTrue(UrlPolicy.allowed("http://100.64.0.1:8770/badge", tailOrigin))
        assertTrue(UrlPolicy.allowed("ws://100.64.0.1:8770/ws", tailOrigin))
        assertFalse(UrlPolicy.allowed("http://100.64.0.1:8771/", tailOrigin))
        assertFalse(UrlPolicy.allowed("http://100.64.0.2:8770/", tailOrigin))
        assertFalse(UrlPolicy.allowed("https://100.64.0.1:8770/", tailOrigin))
    }

    @Test fun originNormalises() {
        assertEquals("https://box.ts.net:443", UrlPolicy.origin("wss://BOX.ts.net/ws"))
        assertEquals("http://localhost:8770", UrlPolicy.origin("http://LOCALHOST:8770"))
        assertNull(UrlPolicy.origin("ftp://x/"))
    }

    @Test fun configurable() {
        assertTrue(UrlPolicy.configurable(tail))
        assertTrue(UrlPolicy.configurable("http://dragon.tail1234.ts.net:8770/"))
        assertTrue(UrlPolicy.configurable("https://anything.example/"))
        assertFalse(UrlPolicy.configurable("http://attacker.example:8770/"))
        assertFalse(UrlPolicy.configurable("http://192.168.1.5:8770/"))
        assertFalse(UrlPolicy.configurable("javascript:alert(1)"))
        assertFalse(UrlPolicy.configurable(""))
    }

    @Test fun defaultUrlHasNoTokenAndIsBuiltin() {
        assertEquals("http://localhost:8770/", UrlPolicy.DEFAULT_URL)
        assertNull(UrlPolicy.token(UrlPolicy.DEFAULT_URL))
        assertTrue(UrlPolicy.allowed(UrlPolicy.DEFAULT_URL))
    }

    @Test fun tokenParsing() {
        assertEquals("s3cret", UrlPolicy.token(tail))
        assertEquals("a b", UrlPolicy.token("http://localhost:8770/?x=1&token=a%20b"))
        assertNull(UrlPolicy.token("http://localhost:8770/?token="))
        assertNull(UrlPolicy.token("http://localhost:8770/?tokenx=1"))
    }

    @Test fun withTokenReplaces() {
        assertEquals("http://h.ts.net:8770/?token=new", UrlPolicy.withToken("http://h.ts.net:8770", "new"))
        assertEquals("http://localhost:8770/?a=1&token=new", UrlPolicy.withToken("http://localhost:8770/?token=old&a=1", "new"))
        assertEquals("http://localhost:8770/p?token=n%26x#f", UrlPolicy.withToken("http://localhost:8770/p#f", "n&x"))
    }

    @Test fun badgeDefaultGetsTokenFromSameOrigin() {
        assertEquals("http://100.64.0.1:8770/badge?token=s3cret", UrlPolicy.badgeUrl(tail, null))
        assertEquals("http://localhost:8770/badge", UrlPolicy.badgeUrl(UrlPolicy.DEFAULT_URL, null))
    }

    @Test fun badgeOverrideSameOriginGetsToken() {
        assertEquals("http://100.64.0.1:8770/b2?token=s3cret", UrlPolicy.badgeUrl(tail, "http://100.64.0.1:8770/b2"))
    }

    @Test fun badgeOverrideOtherOriginNeverGetsToken() {
        assertEquals("http://localhost:8771/badge", UrlPolicy.badgeUrl(tail, "http://localhost:8771/badge"))
        assertEquals("https://attacker.example/b", UrlPolicy.badgeUrl(tail, "https://attacker.example/b"))
    }

    @Test fun badgeOverrideNotConfigurableFallsBackToDefault() {
        assertEquals("http://100.64.0.1:8770/badge?token=s3cret", UrlPolicy.badgeUrl(tail, "http://evil.example/b"))
    }

    @Test fun redact() {
        assertEquals("loading http://h:8770/?token=***", UrlPolicy.redact("loading http://h:8770/?token=abc123"))
        assertEquals("u?a=1&token=***&b=2 and TOKEN=*** x", UrlPolicy.redact("u?a=1&token=zz&b=2 and TOKEN=yy x"))
        assertEquals("q=token%3D***", UrlPolicy.redact("q=token%3Dabc"))
        assertEquals("\"token=***\"", UrlPolicy.redact("\"token=abc\""))
        assertEquals("no secrets", UrlPolicy.redact("no secrets"))
    }

    @Test fun hostConfusionRefused() {
        assertFalse(UrlPolicy.allowed("http://localhost:8770@evil.com/"))          // userinfo, host is evil.com
        assertFalse(UrlPolicy.allowed("http://localhost:8770.evil.com/"))          // not a port
        assertFalse(UrlPolicy.allowed("http://localhost.:8770/"))                  // trailing dot is another origin
        assertFalse(UrlPolicy.allowed("http://localhost.evil.com:8770/"))
        assertFalse(UrlPolicy.allowed("http://[::1]:8770/"))                       // IPv6 loopback not built in
        assertFalse(UrlPolicy.allowed("http://evil.com\\@localhost:8770/"))
        assertFalse(UrlPolicy.allowed("http://127.0.0.1:8770@evil.com:8770/"))
        assertTrue(UrlPolicy.allowed("HTTP://LocalHost:8770/x"))                   // case-normalised, same origin
        assertFalse(UrlPolicy.configurable("http://100.64.0.1@evil.com/"))
        assertFalse(UrlPolicy.configurable("http://user@100.64.0.1:8770/"))
        assertFalse(UrlPolicy.configurable("http://100.64.0.1.evil.com/"))
        assertFalse(UrlPolicy.configurable("http://evilts.net/"))                  // suffix needs the dot
        assertFalse(UrlPolicy.configurable("http://ts.net.evil.com/"))
        assertFalse(UrlPolicy.configurable("http://[::1]:8770/"))
    }

    @Test fun tailnetBoundaryMatchesNetworkSecurityConfig() {
        // Cleartext only to the hosts the NSC lists; other CGNAT addresses would be stored then fail silently.
        assertTrue(UrlPolicy.configurable("http://100.64.0.1:8770/"))
        assertFalse(UrlPolicy.configurable("http://100.64.0.2:8770/"))
        assertFalse(UrlPolicy.configurable("http://100.63.255.255:8770/"))
        assertFalse(UrlPolicy.configurable("http://100.64.0.1:8770/"))
        assertFalse(UrlPolicy.configurable("http://100.128.0.1:8770/"))
        assertTrue(UrlPolicy.configurable("https://100.128.0.1/"))                  // https: owner choice (M-7)
    }

    @Test fun redactOtherShapes() {
        assertEquals("{\"token\":\"***\",\"n\":1}", UrlPolicy.redact("{\"token\":\"abc\",\"n\":1}"))
        assertEquals("{\"token\": \"***\"}", UrlPolicy.redact("{\"token\": \"abc\"}"))
        assertEquals("token: *** rest", UrlPolicy.redact("token: abc rest"))
        assertEquals("Authorization: Bearer ***", UrlPolicy.redact("Authorization: Bearer ab.c-d_e="))
        assertEquals("u?token%253D***&x", UrlPolicy.redact("u?token%253Dabc&x"))
        assertEquals("no token configured", UrlPolicy.redact("no token configured"))
        assertEquals("token set; token MISSING", UrlPolicy.redact("token set; token MISSING"))
    }
}
