package os.benito.dragon

import java.net.URI
import java.net.URLDecoder
import java.net.URLEncoder

/**
 * Where the shell may load from and where the token may go. Pure JVM (java.net.URI, no android.net.Uri)
 * so it runs in plain unit tests.
 *
 * Origins allowed for network loads: exactly http://localhost:8770 and http://127.0.0.1:8770, plus the origin
 * of the URL the owner stored through the DUMP-guarded ConfigReceiver (and, for the badge poll only, the
 * origin of a stored badge_url override). ws/wss count as http/https of the same host:port. data:, blob:
 * and about: carry no network traffic and are allowed.
 *
 * A configured URL must itself be sane: http only to the cleartext hosts of network_security_config.xml;
 * https to any host (the owner set it over adb).
 */
object UrlPolicy {
    /** No token: MainActivity shows the "not configured" screen until the owner sets one over adb. */
    const val DEFAULT_URL = "http://localhost:8770/"
    val BUILTIN_ORIGINS = setOf("http://localhost:8770", "http://127.0.0.1:8770")
    private val LOCAL_SCHEMES = setOf("data", "blob", "about")

    /** `scheme://host:port` with ws->http, wss->https and default ports filled in; null if not http(s)/ws(s). */
    fun origin(url: String?): String? {
        val u = parse(url) ?: return null
        val scheme = when (u.scheme?.lowercase()) {
            "http", "ws" -> "http"
            "https", "wss" -> "https"
            else -> return null
        }
        val host = u.host?.lowercase() ?: return null
        val port = if (u.port != -1) u.port else if (scheme == "https") 443 else 80
        return "$scheme://$host:$port"
    }

    /** True if [url] is a local scheme, or its origin is built in or one of [extraOrigins]. */
    fun allowed(url: String?, extraOrigins: Collection<String?> = emptyList()): Boolean {
        val scheme = parse(url)?.scheme?.lowercase() ?: return false
        if (scheme in LOCAL_SCHEMES) return true
        val o = origin(url) ?: return false
        return o in BUILTIN_ORIGINS || extraOrigins.any { it != null && it == o }
    }

    /**
     * May the owner store this as the main or badge URL? https to any host (owner-only via DUMP, accepted M-7),
     * or http only to a host the network security config permits cleartext to (res/xml/network_security_config.xml,
     * kept in sync by NetworkConfigTest): [CLEARTEXT_HOSTS] exactly, or a subdomain of [CLEARTEXT_SUFFIXES].
     */
    fun configurable(url: String?): Boolean {
        val u = parse(url) ?: return false
        val scheme = u.scheme?.lowercase() ?: return false
        val host = u.host?.lowercase() ?: return false
        if (u.rawUserInfo != null) return false
        if (scheme == "https") return true
        if (scheme != "http") return false
        if (host in CLEARTEXT_HOSTS) return true
        return CLEARTEXT_SUFFIXES.any { host.endsWith(".$it") }
    }

    /** Must match the network security config's cleartext domain-config. */
    val CLEARTEXT_HOSTS = setOf("localhost", "127.0.0.1", "100.64.0.1")
    val CLEARTEXT_SUFFIXES = setOf("ts.net")

    /** The `token` query parameter, or null when absent/blank. */
    fun token(url: String?): String? {
        val q = parse(url)?.rawQuery ?: return null
        for (part in q.split('&')) {
            val i = part.indexOf('=')
            val k = if (i < 0) part else part.substring(0, i)
            if (k == "token") {
                val v = if (i < 0) "" else URLDecoder.decode(part.substring(i + 1), "UTF-8")
                return v.ifBlank { null }
            }
        }
        return null
    }

    /** [url] with its `token` parameter set to [token] (replacing any old one). */
    fun withToken(url: String, token: String): String {
        val u = parse(url) ?: return url
        val s = url.trim()
        val frag = s.indexOf('#').let { if (it < 0) "" else s.substring(it) }
        val noFrag = s.removeSuffix(frag)
        var head = noFrag.substringBefore('?')
        if (u.rawPath.isNullOrEmpty()) head += "/"
        val kept = (u.rawQuery ?: "").split('&').filter { it.isNotEmpty() && it.substringBefore('=') != "token" }
        val q = (kept + ("token=" + URLEncoder.encode(token, "UTF-8"))).joinToString("&")
        return "$head?$q$frag"
    }

    /**
     * Badge poll URL. Default `<main origin>/badge`. The token from [mainUrl] is attached only when the badge
     * URL has the same origin as the main URL; an override with a different origin never gets the token
     * (any token= already in the override is the owner's own and is left alone). Null if nothing usable.
     */
    fun badgeUrl(mainUrl: String, override: String?): String? {
        val mainOrigin = origin(mainUrl) ?: return null
        val base = override?.takeIf { configurable(it) } ?: "$mainOrigin/badge"
        if (token(base) != null) return base
        val t = token(mainUrl) ?: return base
        return if (origin(base) == mainOrigin) withToken(base, t) else base
    }

    /** Replace every `token=<value>` with `token=***` (any case, up to &, whitespace, quote or #). */
    fun redact(s: String): String = BEARER_RE.replace(TOKEN_RE.replace(s, "$1***"), "$1***")

    /**
     * `token=x`, `token%3Dx`, `token%253Dx` (double-encoded), `"token":"x"`, `"token": "x"`, `token: x`.
     * The value runs up to &, whitespace, a quote, #, <, >, comma, semicolon or }.
     */
    private val TOKEN_RE = Regex("(?i)(\"?token\"?\\s*(?:=|:|%3D|%253D)\\s*\"?)[^&\\s\"'#<>,;}]+")
    private val BEARER_RE = Regex("(?i)(Bearer\\s+)[A-Za-z0-9._~+/=-]+")

    private fun parse(url: String?): URI? = try {
        if (url.isNullOrBlank()) null else URI(url.trim())
    } catch (_: Exception) {
        null
    }
}
