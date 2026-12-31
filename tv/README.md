# TV app (Android TV / Google TV Streamer)

This app shows the desk's TV view on an Android TV. It still carries its first name: the launcher tile is called
"Dragon", and the package, log tags, artwork and signing files use `dragon`.

Package `os.benito.dragon`, minSdk 31, targetSdk 34. Two activities:

- `MainActivity`: full-screen black WebView that loads the URL saved in prefs and forwards remote input to the page's `window.dragon` API (`onKey(name)`, `onMicText(text)`, `onMicAudio(pcm16_b64, rate)`).
- `DiagActivity`: a microphone and remote-key check. It shows every key event, the path A text, the path B RMS level and the RECORD_AUDIO state. It also logs all of these with tag `DragonDiag`.

And two components without a screen:

- `BadgeService`: foreground service that draws a small "waiting items" badge over other apps (see below).
- `ConfigReceiver`: the only way to set the URL, token, badge URL and mic mode. It is guarded by `android.permission.DUMP`, which the adb shell holds and other apps cannot get (see "Owner setup").

Launcher icon and TV banner come from the web app's `dragon-head.png` (grey, brightened about 1.4x, on black): `res/drawable-xhdpi/banner.png` (640x360), `res/drawable-xxxhdpi/icon.png` (192x192), and the badge glyph `res/drawable-nodpi/badge_glyph.png` (transparent background, lines thickened so they show at 24dp).

No APK is included. `dist/` is gitignored; build the app as described under "Build" and put the APKs there. Use the signed release build on the TV: it is not debuggable and has no WebView DevTools.

## Security model

- Launch intents never change settings. `MainActivity` and `DiagActivity` are exported (launcher, star button), so any TV app can start them. `url`, `badge_url`, `mic_mode` and `token` extras on them are ignored and logged as ignored.
- Settings are written only by `ConfigReceiver` (and the `badge_url` extra on `BadgeService`). Both are guarded by `android.permission.DUMP`, so only `adb shell` can reach them.
- The WebView loads only from the exact origins `http://localhost:8770`, `http://127.0.0.1:8770` and the origin of the stored URL (`ws://` counts as `http://` on the same host and port). Everything else is blocked, https included. A stored URL must be https, or http to a host that `res/xml/network_security_config.xml` allows cleartext to (localhost, 127.0.0.1, the box address set in `UrlPolicy.kt`, `*.ts.net`). `UrlPolicy.CLEARTEXT_HOSTS` mirrors that file and `ManifestTest` fails if they drift. Any other address would be stored and then fail at the network layer, so it is refused up front.
- The token is part of the stored URL and goes only to that origin. The badge poll attaches it only when the badge URL has the same origin as the main URL.
- With no token in the stored URL, the shell shows a "Dragon is not configured" screen and the badge does not poll. The default URL is `http://localhost:8770/` with no token.
- Logs: token values are replaced with `***` (`token=`, `token%3D`, `token%253D`, `"token":"..."`, `token: ...`, `Bearer ...`), and speech transcripts are logged as a length only. Page `console.*` messages are logged as level, source and line only. The message body is logged only in debuggable builds.
- WebView: `allowFileAccess` and `allowContentAccess` are off, and mixed content is never allowed. WebSocket handshakes do not go through `shouldInterceptRequest`, so the origin rule is not enforced for `ws://` opened by the page. The page itself is trusted (it comes from the stored origin).
- The release build is `debuggable=false`. That turns off `run-as os.benito.dragon` (which could read the token from `shared_prefs/dragon.xml`) and WebView remote debugging.
- Known and accepted:
  - `BootReceiver` is exported without a permission. Any app can send it an explicit intent; the only effect is starting the badge service, which is harmless.
  - A stored https URL may point at any host, and that origin is then trusted with the token. Only adb shell (DUMP) can store it, so this is the owner's choice.
  - `DUMP` is also held by the system and by some privileged preinstalled apps. Ordinary installed apps, sideloaded apps and ad SDKs cannot get it.

## Overlay badge (BadgeService)

When the desk has items waiting, a dark translucent pill shows in the top-right corner over whatever is playing, for example `[dragon] 2 · DEMO` (count and the source of the first item). It does not take focus, touch or key input, and it does not pause playback. It fades in and out, with no sound. It is hidden when the count is 0, while MainActivity is in front, and when the poll fails (network error, non-200 or bad JSON).

- The service polls `GET <origin of the main url>/badge?token=<token from the main url>` every 10 s, for example `http://100.64.0.1:8780/badge?token=<token>`. The expected response is `{"count": int, "source": "DEMO"|"LAPTOP"|..., "title": "..."}`.
- It starts from MainActivity and on boot (`BOOT_COMPLETED`). The foreground service type is `specialUse`: no standard type fits a status overlay, `dataSync` gets a daily time limit on Android 15+, and `dataSync` may not be started from `BOOT_COMPLETED` on 15+.
- With no token configured, the service does not poll at all.
- Override the poll URL (saved in prefs) from adb without bringing anything to the front. The service is exported but guarded by `android.permission.DUMP`, which only the adb shell holds. An override with a different origin from the main URL never gets the token attached; put `?token=` in the override yourself if that server needs one:
  ```
  adb -s <dev> shell am start-foreground-service -n os.benito.dragon/.BadgeService --es badge_url "http://localhost:8771/badge"
  adb -s <dev> shell am start-foreground-service -n os.benito.dragon/.BadgeService --es badge_url default   # back to <main origin>/badge
  ```
  `ConfigReceiver` takes the same `--es badge_url ...` extra. MainActivity no longer accepts it.
- Logs use the tag `DragonBadge`. Check it with `adb shell dumpsys window windows | grep -i dragonbadge`.

### Owner setup (one time, and again after any uninstall)

All of these run on the laptop. `<dev>` is the `ip:port` from Wireless debugging. `<token>` is the TV's device token from the desk: `dragonos device add tv --kind tv` prints it once (with the full `url:` line) and keeps only its hash in `devices.yml` beside `config.yml`. `dragonos device revoke tv` ends it; add a new one to rotate.

1. Point the TV at the desk on the box over the tailnet. The Tailscale Android TV app must be installed and signed in to the tailnet first. One broadcast sets the URL (`?mode=tv` selects the TV view of the one page) and the token through the guarded receiver. `<tv-living token>` is the token `dragonos device add tv-living --kind tv` printed on the box. The receiver adds the token to the URL as `&token=`; the page says hello with it, then drops it from the address bar. `-f 32` (FLAG_INCLUDE_STOPPED_PACKAGES) is needed right after an install, before the app has been opened once:
   ```
   adb -s <dev> shell am broadcast -f 32 -n os.benito.dragon/.ConfigReceiver --es url "http://100.64.0.1:8780/?mode=tv" --es token "<tv-living token>"
   ```
   The stored URL is `http://100.64.0.1:8780/?mode=tv&token=<tv-living token>`. The TV reaches the desk over Tailscale, so nothing needs to be re-run after a reboot. An older setup, an `adb reverse` of port 8780 to the laptop, is retired, and so is an older server on port 8770.
   No app change is needed for the port: the shell trusts the stored URL's origin as well as the built-in `:8770` ones, and the badge polls `<that origin>/badge`, which the desk serves. If the box gets a new tailnet IP, see "Cleartext" below.
   Use a URL-safe token (hex or base64url: `A-Z a-z 0-9 - _`). `adb shell` re-parses the arguments on the device, so a token with `&`, `$`, `;`, quotes or spaces breaks the command. The adb output ends with `data="url set; token set"`. Other extras on the same receiver:
   ```
   adb -s <dev> shell am broadcast -n os.benito.dragon/.ConfigReceiver --es token "<new token>"        # rotate the token only
   adb -s <dev> shell am broadcast -n os.benito.dragon/.ConfigReceiver --es mic_mode audio            # or text (default)
   adb -s <dev> shell am broadcast -n os.benito.dragon/.ConfigReceiver --es badge_url default         # clear a badge override
   adb -s <dev> shell am broadcast -n os.benito.dragon/.ConfigReceiver --es url default               # back to the unconfigured default
   ```
   If the app is open it reloads at once. Check with `adb -s <dev> logcat -s DragonConfig` (the token shows as `***`).
2. Allow drawing over other apps. Without this the badge service only logs a warning and draws nothing:
   ```
   adb -s <dev> shell appops set os.benito.dragon SYSTEM_ALERT_WINDOW allow
   ```
3. Microphone (optional; otherwise the app asks on first launch):
   ```
   adb -s <dev> shell pm grant os.benito.dragon android.permission.RECORD_AUDIO
   ```
4. Map the remote's star button to the app: Settings > Remotes & Accessories > (your remote) > Customize star button > Dragon. When the badge shows, press star to open the TV view. Opening it hides the badge. An uninstall can reset this mapping, so check it after reinstalling.
5. Launch the app once after installing (press star, or `adb -s <dev> shell am start -n os.benito.dragon/.MainActivity`). Android does not deliver `BOOT_COMPLETED` to an app that has never been opened.

### Installing the release build (replaces the debug build)

The release APK is signed with a different key from the debug APK, so Android will not install it over the debug one (`INSTALL_FAILED_UPDATE_INCOMPATIBLE`). Uninstall first. The uninstall wipes the saved URL and token, the overlay grant and the mic grant, so redo every step of "Owner setup" afterwards:
```
adb -s <dev> uninstall os.benito.dragon
adb -s <dev> install dist/dragon-<name>-release.apk
# then Owner setup steps 1-5 (ConfigReceiver URL+token, appops overlay, mic grant, star mapping, launch once)
```

### Verifying on the device (once after the first release install)

1. The guarded path works: the broadcast in Owner setup step 1 prints `Broadcast completed: result=0, data="url set; token set"`, and `adb -s <dev> logcat -d -s DragonConfig` shows `config: url set; token set; url=http://100.64.0.1:8780/?mode=tv&token=*** token present`.
2. The shell loads the page: `adb -s <dev> logcat -d -s Dragon | findstr loading` shows `loading http://100.64.0.1:8780/?mode=tv&token=***`. The TV shows the desk's TV view (the front card when something waits), not the "not configured" screen.
3. Launch extras are ignored: `adb -s <dev> shell am start -n os.benito.dragon/.MainActivity --es url "http://localhost:9999/"`. Logcat shows `ignoring launch extras [url]` and the page does not change.
4. Other apps are refused: the receiver must not be reachable without DUMP. Check that `adb -s <dev> shell dumpsys package os.benito.dragon | findstr /C:"ConfigReceiver" /C:"permission android.permission.DUMP"` lists the receiver with `permission android.permission.DUMP`. A full negative test needs a second app and has not been done (a sender without DUMP gets `Permission Denial: ... requires android.permission.DUMP` in logcat).
5. Not debuggable: `adb -s <dev> shell run-as os.benito.dragon ls` fails with `package not debuggable`.
6. Badge: with an item waiting, `adb -s <dev> logcat -d -s DragonBadge` shows `badge count=N` and the pill appears over another app. The poll URL in the log is `http://100.64.0.1:8780/badge?token=***`.

Later release builds install over it with `adb -s <dev> install -r dist/<new>-release.apk` and keep the settings, as long as they are signed with the same keystore.

## Build (Windows)

```powershell
cd tv
. .\env.ps1                 # JAVA_HOME = MS OpenJDK 17, ANDROID_HOME = %LOCALAPPDATA%\Android\Sdk (session only)
.\gradlew.bat testDebugUnitTest assembleDebug assembleRelease
copy app\build\outputs\apk\debug\app-debug.apk dist\dragon-<name>-debug.apk
copy app\build\outputs\apk\release\app-release.apk dist\dragon-<name>-release.apk
.\gradlew.bat --stop
```
`local.properties` (gitignored) must contain `sdk.dir=C:/Users/<you>/AppData/Local/Android/Sdk`.

Release signing: the keystore is outside the repo at `<path to your keystore>` (alias `dragon`, PKCS12, made with keytool). Gradle reads a `keystore.properties` file in your user folder (`storeFile`, `storePassword`, `keyAlias`, `keyPassword`) if it exists. Without that file `assembleRelease` gives an unsigned APK. Back both files up: if the keystore is lost, the next release build cannot update the installed app, so it has to be uninstalled and set up again.

Unit tests: `app/src/test/java/os/benito/dragon/UrlPolicyTest.kt` (plain JVM: origin allowlist, configurable URLs, token parsing, the badge token rule, log redaction).

## One-time setup on the TV device

1. Settings > System > About > click "Android TV OS build" 7 times to unlock Developer options.
2. Settings > System > Developer options > turn on USB debugging and Wireless debugging.
3. Wireless debugging > "Pair device with pairing code". On the laptop run `adb pair <ip>:<pairport> <code>`.
4. The Wireless debugging screen shows a separate IP:port for connecting. Run `adb connect <ip>:<port>`. You can also find it with `adb mdns services` (entry `_adb-tls-connect._tcp`).
5. Pass `-s <ip>:<port>` to every adb command, because mdns can add a second transport for the same device.

Then install (see "Installing the release build" above) and do "Owner setup".

## Run

```
# main shell (uses the URL saved through ConfigReceiver; launch extras are ignored)
adb -s <dev> shell am start -n os.benito.dragon/.MainActivity
# diagnostics (it also has its own launcher tile, "Dragon Diag")
adb -s <dev> shell am start -n os.benito.dragon/.DiagActivity
adb -s <dev> logcat -s DragonDiag Dragon DragonConfig DragonBadge
```

Key mapping in MainActivity:
- OK (D-pad center) = talk: starts SpeechRecognizer (text mode), final text -> `onMicText(text)`; optional `onMicState("listening"|"heard:<partial>"|"idle"|"error:<NAME>")`. If the page sets `window.dragon.wantsOk = true` (a chip is focused), OK goes to `onKey("ok")` instead. In `mic_mode=audio`, OK held records raw PCM -> `onMicAudio`.
- Long-press OK (first key repeat, ~0.5 s) = `zoom`: the recogniser started by the press is cancelled, so nothing is sent as speech. In `mic_mode=audio` the hold is push-to-talk, so zoom there is by voice ("zoom in" / "zoom out").
- D-pad up -> `up` (previous queued item), down -> `down` (next queued item).
- The remote mic button is taken by Google Assistant and never reaches the app. The star button only launches the app.
- D-pad left/right go to `left`/`right`. On a long card they scroll it (right down, left up; at the bottom right moves to the option chips); on a card that fits they move between the chips. They are sent on every key-down, repeats included, so holding right keeps scrolling (only the first event of a held key is logged).
- Back goes to `blank`, which blanks the screen now. With app 0.3.0 or later, Back first undoes while the undo window is open. Up, down, back and the colour keys are sent once, on key-up.
- Launching or re-launching the app sends `star`. Bookmark and Prog-blue also send `star`, Prog-red sends `blank`, Prog-green sends `down` and Prog-yellow sends `zoom`, if the remote ever sends those keys.
- Every other key is only logged (tag `Dragon`).
- Back blanks the page while something is on screen. Back on a dark screen (black, the dim mark or
  "Nothing waiting") leaves the app, so the show you came from returns.
- From 0.3.0, Back undoes while the undo window is open (the held strip is up, before its 20 s deadline):
  the shell reads `window.dragon.state.undoable` and sends `onKey("back")`, and the page undoes. This
  wins even when the page is already dark. Outside the window Back works as above. The shell adds
  `DragonShell/<version>` to the WebView user agent, so the page knows the shell can do this.

Mic keys are `KEYCODE_SEARCH`, `KEYCODE_VOICE_ASSIST` and `KEYCODE_ASSIST`. They work push-to-talk: down starts capture and up stops it.

Cleartext: the network security config only allows localhost, 127.0.0.1, the box address set in `UrlPolicy.kt` and `*.ts.net`. NSC cannot express CIDR ranges. On top of that, the WebView client allows only the exact origins listed under "Security model". The box address in both files is the placeholder `100.64.0.1`: before you build, put your box's tailnet IP in `res/xml/network_security_config.xml` and `UrlPolicy.CLEARTEXT_HOSTS` (or reach the box by its MagicDNS name, which `*.ts.net` already allows). If the box gets a new tailnet IP, change both and set the new URL through ConfigReceiver.

## Checking the microphone and the remote

Open DiagActivity ("Dragon Diag"). OK is the talk key here, and D-pad up switches `mic_mode` between text and audio.

1. **Text mode.** The top line must show `mic_mode=text`. Press OK, say one sentence, and check that the `A` line shows `A FINAL TEXT: "..."` with your words.
2. **Audio mode.** Press D-pad up and check that the top line shows `mic_mode=audio`. Hold OK, talk for about 3 s and read the `B` line: the live rms should be above zero while you talk. A peak under about 100 is silence; speech goes into the thousands.
3. **Other buttons.** Press the star button and any other remote button once each and read their `KEY` lines. If star is mapped to the app, DiagActivity logs `onNewIntent` / `onResume`, or MainActivity comes up.

The same lines are in `adb logcat -s DragonDiag`, except that the log shows only the length of the recognised words.
