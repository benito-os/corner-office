package os.benito.dragon

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import org.w3c.dom.Element
import java.io.File
import javax.xml.parsers.DocumentBuilderFactory

/** Static checks on the source manifest and network security config (review I-1 / M-5 / M-8). */
class ManifestTest {
    private val android = "http://schemas.android.com/apk/res/android"

    private fun src(rel: String): File {
        // Gradle runs unit tests with the module dir as cwd; also allow the project root.
        return listOf(File("src/main/$rel"), File("app/src/main/$rel")).firstOrNull { it.isFile }
            ?: error("cannot find src/main/$rel from ${File(".").absolutePath}")
    }

    private fun parse(rel: String) = DocumentBuilderFactory.newInstance().apply { isNamespaceAware = true }
        .newDocumentBuilder().parse(src(rel)).documentElement

    private fun component(tag: String, name: String): Element {
        val nodes = parse("AndroidManifest.xml").getElementsByTagName(tag)
        for (i in 0 until nodes.length) {
            val e = nodes.item(i) as Element
            if (e.getAttributeNS(android, "name") == name) return e
        }
        error("no <$tag android:name=\"$name\">")
    }

    @Test fun configReceiverIsDumpGuarded() {
        val r = component("receiver", ".ConfigReceiver")
        assertEquals("android.permission.DUMP", r.getAttributeNS(android, "permission"))
    }

    @Test fun badgeServiceIsDumpGuarded() {
        val s = component("service", ".BadgeService")
        assertEquals("android.permission.DUMP", s.getAttributeNS(android, "permission"))
    }

    @Test fun everyExportedComponentIsKnown() {
        // A new exported component must be reviewed for untrusted input; add it here deliberately.
        val known = mapOf(
            ".ConfigReceiver" to "android.permission.DUMP",
            ".BadgeService" to "android.permission.DUMP",
            ".BootReceiver" to "",          // BOOT_COMPLETED only starts the badge (accepted, review M-1)
            ".MainActivity" to "",          // launcher; ignores extras
            ".DiagActivity" to "",          // launcher; ignores extras
        )
        val root = parse("AndroidManifest.xml")
        for (tag in listOf("activity", "activity-alias", "receiver", "service", "provider")) {
            val nodes = root.getElementsByTagName(tag)
            for (i in 0 until nodes.length) {
                val e = nodes.item(i) as Element
                if (e.getAttributeNS(android, "exported") != "true") continue
                val name = e.getAttributeNS(android, "name")
                assertTrue("unexpected exported $tag $name", name in known)
                assertEquals("permission on $name", known[name], e.getAttributeNS(android, "permission"))
            }
        }
    }

    @Test fun cleartextHostsMatchNetworkSecurityConfig() {
        val root = parse("res/xml/network_security_config.xml")
        val exact = mutableSetOf<String>()
        val suffixes = mutableSetOf<String>()
        val dcs = root.getElementsByTagName("domain-config")
        for (i in 0 until dcs.length) {
            val dc = dcs.item(i) as Element
            if (dc.getAttribute("cleartextTrafficPermitted") != "true") continue
            val ds = dc.getElementsByTagName("domain")
            for (j in 0 until ds.length) {
                val d = ds.item(j) as Element
                val host = d.textContent.trim().lowercase()
                // includeSubdomains also covers the bare domain; configurable() deliberately takes subdomains only.
                if (d.getAttribute("includeSubdomains") == "true") suffixes += host else exact += host
            }
        }
        assertNotNull(root)
        assertEquals(exact, UrlPolicy.CLEARTEXT_HOSTS)
        assertEquals(suffixes, UrlPolicy.CLEARTEXT_SUFFIXES)
    }
}
