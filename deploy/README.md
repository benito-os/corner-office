# Running the desk on a Linux box

A generic sample for putting `dragonos serve` on a Linux machine that is on a tailnet, with a laptop as a
lane host. Nothing here is specific to one person: change the placeholders. The package, the command, the service and
the task names still use `dragonos`, the project's first name.

| File | What it is |
| --- | --- |
| `dragonos.service` | systemd unit for `dragonos serve` |
| `config.sample.yml` | the box's `config.yml` |
| `lane-host-tasks.ps1` | Windows Task Scheduler tasks for the laptop side |

## On the box

Any distribution with systemd and Python 3.11 or newer will do, under any user. The unit says
`User=dragonos` and `/home/dragonos/...`; replace both with your account and its home.

1. Install Tailscale and join the tailnet. Note the box's address with `tailscale ip -4`.
2. Install the package into `/opt/dragonos/venv` from a clone; it is not on a package index. Add the `voice` extra
   if the TV speaks and listens, and the `push` extra for phone notifications:
   `/opt/dragonos/venv/bin/pip install "<clone>[push]"`. Then run `dragonos push keys` as the service user.
3. Copy `config.sample.yml` to `~/.dragonos/config.yml`. Set `host` to the tailnet address and
   `allowed_hosts` to the box's short and MagicDNS names. Put project clones under `repos_dir`.
4. Copy `dragonos.service` to `/etc/systemd/system/`, then
   `systemctl daemon-reload && systemctl enable --now dragonos`.
5. Optional, for the phone app: enable HTTPS certificates in the Tailscale admin console (DNS tab), then
   `tailscale serve --bg --https=443 http://<tailnet address>:8780`. Set `public_url` to
   `https://<MagicDNS name>` in `config.yml` (the MagicDNS name is already in `allowed_hosts`) and restart
   the service. The desk stays plain http on the tailnet address for the TV and the laptop; tailscaled
   terminates TLS. Never bind a public address for this.

`dragonos serve` takes no `--config`; the unit points it at the file with `DRAGONOS_CONFIG`. The server
retries the bind for 60 seconds while the tailnet interface comes up, so a boot race is not a failure.

### Network

The service must be reachable only on the tailnet. Binding to the tailnet address does most of that, but a
firewall is the operator's job and this sample ships none. Do not open the port to the public interface.

### Memory

The unit sets no memory limit. A cap keeps a runaway process from taking the box down. With voice running
(whisper plus the desk), `MemoryMax=2.5G` under `[Service]` is a reasonable start; without voice, less.
Watch `systemctl status dragonos` and adjust.

### Claude login

Lanes and the talk feature run `claude`. On a headless box, use the subscription login, never an API key:
run `claude setup-token` on a machine with a browser, and put the long-lived token it prints in the token
env file the unit reads (`/home/dragonos/.cred/claude.env`), as the single variable
`CLAUDE_CODE_OAUTH_TOKEN`. Create the file with mode 0400, owned by the service user:

    install -d -m 700 -o dragonos -g dragonos /home/dragonos/.cred
    install -m 400 -o dragonos -g dragonos /dev/null /home/dragonos/.cred/claude.env
    # then add the line to it with an editor, as root or after chmod u+w, and chmod 400 again

Do not put a secret in the unit or in `config.yml`, and do not commit the env file. The unit's
`EnvironmentFile=-` has a leading dash so the service still starts when the file is absent.

Talk runs the `claude` CLI, so set `claude_cli` in `config.yml` to the Agent SDK's bundled binary (`claude_agent_sdk/_bundled/claude` in the venv) or put `claude` on the unit's PATH. Lanes fall back to that bundled binary on their own.

### Offline voice models

`voice.whisper_model: small` makes faster-whisper download the model on first use. For a box without
internet, download the model once elsewhere, copy the folder to the box and set `whisper_model` to that
folder's absolute path, for example `/opt/models/faster-whisper-small`. Piper needs both
`piper_binary` and `piper_voice` (an `.onnx` file) set to existing paths; without them the TV shows
captions only. `voice.tts: false` turns speech off.

## On the laptop

The laptop runs a lane host (`dragonos lane-host`) and the bridge daemon (`dragonos bridge daemon`), both
talking to the box. Install the package in a venv there, save the lane host's token once with
`dragonos lane-host --save-token`, then from a normal PowerShell:

    .\lane-host-tasks.ps1 -DeskUrl http://100.x.y.z:8780 -DragonExe C:\path\to\.venv\Scripts\dragonos.exe

This registers two tasks, `DragonOS lane-host` and `DragonOS bridge daemon`, that start hidden at logon of
the current user with limited rights. Running the script again replaces them. The bridge task is given
`DRAGONOS_DESK_URL`; the lane host reads `desk_url` from the laptop's own `config.yml`. A hidden task has no
console to read: the lane host appends its lines to `<config dir>/lane-host.log` (`~/.dragonos/lane-host.log`),
including the `prompt waiting on the laptop console` line printed while the box is away. That prompt also
shows on the desk once the box is back.

## Hub hooks (optional, not installed)

`hooks/dragon-hub-hook.py` is one Claude Code hook script for every event of a hub session (a hub is a standing Claude
Code session for one project). Nothing in this repository installs it, and the systemd unit that runs a hub, a setup
script and the policy hook named below are not in this repository either: those parts are yours to supply. Put the
hooks block below in a settings file and pass it to `claude remote-control --settings`, for example a root-owned
`/etc/dragonos-hubs/<slug>.settings.json`. The script and its example call that set-up "the hubs deploy" and its
script `hub-setup.sh`.

The script does nothing unless `DRAGON_HUB` is the hub's slug. It keeps `state.json`, `sessions.json`, an append-only
`ledger.md`, `inbox.cursor` and `hook.log` (skipped inbox files) in `~/.dragonos/hubs/<slug>/`; gives the session the
ledger tail, the head of `docs/status.md` and unread waker inbox events at SessionStart, each as a fenced, labelled
data block (an inbox `url=` only for https links to `inbox_url_hosts`, default github.com); posts strip events
(`start` as idle, `prompt`, `notify`, `answered`, `stop`, `end`); nudges once per prompt when the final message asks
the owner a question without the picker; and prints nothing on PreToolUse. A `needs you` row clears only when the
asked tool call finishes (or an elicitation is answered); a subagent's tools never clear it. Do not also install
`dragon-live-hook.py` for hubs.

The ledger keeps the last line of each final message (120 characters, redacted) and sits outside the project's repo.
Nothing here backs it up.

The hooks block (`hooks/hub-hooks.settings.example.json`):

    "SessionStart":     HUB_HOOK, timeout 10
    "UserPromptSubmit": HUB_HOOK, timeout 5
    "PreToolUse":       matcher "*", POLICY_HOOK only, timeout 45, "onFailure": "block"
    "PostToolUse":      matcher "*", HUB_HOOK, timeout 5
    "Notification":     matcher "permission_prompt|elicitation_dialog|elicitation_url_dialog|agent_needs_input|elicitation_complete|elicitation_response",
                        HUB_HOOK, timeout 5
    "Stop":             HUB_HOOK, timeout 10
    "PreCompact":       HUB_HOOK, timeout 10
    "PostCompact":      HUB_HOOK, timeout 5
    "SessionEnd":       HUB_HOOK, timeout 2
    HUB_HOOK    = /opt/dragonos/venv/bin/python -I /opt/dragonos/src/deploy/hooks/dragon-hub-hook.py
    POLICY_HOOK = /opt/dragonos/venv/bin/python -I /opt/policy/scripts/policy_hook.py
    (POLICY_HOOK's path is an example: point it at your own policy script)

No hook is async. Only the policy hook fails closed (`"onFailure": "block"`: a PreToolUse hook that times out or
crashes otherwise lets the tool call through); every hub hook entry stays fail-open and never blocks a session.

### Config

On a server, `/etc/dragonos-hubs/hub-hook.json` (root 0644, with `url` and `host`) is authoritative: while it exists
the environment may set only `DRAGON_HUB` and `DRAGON_HUB_TOKEN_FILE` (the hub's own token file), both from the hub's
unit. Without it (a laptop), `DRAGON_HUB_URL`, `DRAGON_HUB_HOST`, `DRAGON_HUB_TOKEN_FILE`, `DRAGON_HUB_INBOX_DIR`,
`DRAGON_HUB_DEBUG` and the other `DRAGON_HUB_*` variables win over `~/.dragonos/hub-hook.json`. The live hook's
`DRAGON_LIVE_*` variables are never read. Config and token files are read non-blocking, regular files only, at most
64 KiB. Without a desk url, token or host the local files are still kept and only the POST is skipped.

The live hook's UserPromptSubmit timeout (1 s in `live-hook.settings.example.json`) covers the interpreter start
and a TLS handshake to the desk as well as the POST; on a slow laptop set it to 2 s. A timeout only drops that one
`prompt` event; the session is never held.

Two `/compact` runs (or a PostCompact and a SessionStart(compact)) within 30 s count as one compaction.

If the hub's unit runs with `PrivateTmp=yes`, `/tmp/cc-socks/<pid>.sock`, which the hook records as a session's
`socket` when it exists, is in that unit's own `/tmp`, and a process outside the unit does not see it at that path.

### The hub token

The token says which hub is calling. Hubs that share one user can read each other's token files, so give each hub its
own user if that matters.

Mint a `hub` device for the hub and save its token for the user the hub runs as, without printing it. In this example
the desk runs as `dragonos`, the hub as `dragonos-sessions`, and the hub is called `demo`:

    sudo -u dragonos -H env DRAGONOS_CONFIG=/home/dragonos/.dragonos/config.yml /opt/dragonos/venv/bin/dragonos \
      device add demo-hub --kind hub --hub demo | sed -n 's/^token: //p' | sudo -u dragonos-sessions -H sh -c \
      'umask 077; mkdir -p "$HOME/.dragonos/hubs/demo"; rm -f "$HOME/.dragonos/hubs/demo/hub-token"; umask 377;
       cat > "$HOME/.dragonos/hubs/demo/hub-token"'

(`rm -f` first: the file is 0400, so `cat >` cannot overwrite an old one.) Then set `DRAGON_HUB_TOKEN_FILE` in the
hub's unit to that file and restart the hub, since the unit reads it only at start.

- **Replacing an older `hook` token:** mint the hub token, change `DRAGON_HUB_TOKEN_FILE`, restart the hub, and only
  then `dragonos device revoke demo-hook`. Revoking first leaves the running hub on a dead token.
- **Revoke:** `dragonos device revoke demo-hub` (the next call is 401).
- **Rotate:** revoke, add, and rewrite the same `hub-token` file with the command above. No restart is needed: the
  hook and the card tool read the file on every run.

### Hub cards

With a `hub` token, and the hook's own `cards` switch on, the hook also fills "== Open cards ==" at SessionStart from
`GET /api/hub/cards` (1.0 s, fail-open "(not loaded)"; a `hook` token's 403 reads "(needs the hub token)"): at most
10 open and 5 answered lines of 160 characters, sanitized again and fenced as data, and one count line; the section
is at most 2,400 UTF-16 units and kept whole (the pickup doc gives way first). The desk's switch is
`hubs.cards.enabled`.

`hooks/dragon-hub-card.py` is the hub's card tool (`check`, `file`, `list`, `withdraw`; see "Hub offload" in the main
README). Run it as `/opt/dragonos/venv/bin/python -I /opt/dragonos/src/deploy/hooks/dragon-hub-card.py`. It reads the
same config: `/etc/dragonos-hubs/hub-hook.json` for the url, `DRAGON_HUB` and `DRAGON_HUB_TOKEN_FILE` from the
environment.

### Setting it up

1. Write `/etc/dragonos-hubs/hub-hook.json` with the desk's `url` and a `host` name such as `box`.
2. Mint the hub's token and set `DRAGON_HUB` and `DRAGON_HUB_TOKEN_FILE` in the hub's unit, as above.
3. For inbox events, create `/var/lib/dragonos-hubs/inbox/<slug>/`, writable by the waker's user and readable by the
   user the hub runs as. The waker writes `<ts>-<seq6>-<kind>.json` files there, one line of JSON each. The hook puts
   their titles, fenced as data, into the hub's context.
4. Start the hub with the settings file that holds the hooks block.

### Not verified

This repository's hub hook has not been run in production or tested against a real Claude Code session. Check these
points on your version:

- whether PreCompact, PostCompact and SessionStart(compact) fire, and in which order. The count tolerates either order
  and one missing;
- that PreCompact's plain stdout is used as summary instructions, that a bare `reason` on a Stop block is followed, and
  that UserPromptSubmit `additionalContext` reaches the session under Remote Control;
- what a permission prompt's Notification carries. The hook uses `tool_use_id`, `tool_name` and `tool_input` when
  present, else the tool name after the last "permission to use" in the message. An MCP tool's display name is not
  mapped: nothing is recorded, and the next main-thread tool call, a prompt or Stop clears `needs you`;
- which Notification type the picker raises under Remote Control, and whether `elicitation_complete` and
  `elicitation_response` mean "answered";
- whether subagent events carry `agent_id`, and whether PostToolUse fires for a Bash command that exits non-zero (only
  `confirmed=` in the ledger depends on it);
- whether a hub restart delivers SessionEnd (the script stops at 1.2 s; the hook timeout is 2 s), and whether
  `claude remote-control` fires SessionStart before the first prompt;
- that `CLAUDE_PROJECT_DIR` and `CLAUDE_CODE_BRIDGE_SESSION_ID` are set for hub hooks;
- the session pid: the hook records its parent, or the parent's parent when the parent is a shell. The socket path is
  recorded only when `/tmp/cc-socks/<pid>.sock` exists as a socket.

Known limits: the inbox cursor is the name of the last event shown. Name order is write order while the box clock only
moves forward; if it steps back, an event written after the step sorts before the cursor and is never shown. Every
tool call starts two interpreters (the policy hook, then the hub hook), which counts against any memory limit you set
on the hub.

### Limits in the hook

These are fixed values in the script. They are starting points and have not been tuned in use.

| Number | Value |
|---|---|
| Ledger lines given at SessionStart | 20 |
| Context total; ledger; pickup; header | 9,000 UTF-16 code units (Claude Code's cap is 10,000); 4,000; 4,000; 800 characters |
| Inbox events shown per run; per line; per event file | 10; under 200 characters; 4 KiB |
| Inbox `url=` hosts | github.com, https only (`inbox_url_hosts`) |
| Config file; token file | at most 64 KiB each |
| Ledger line; its free text | 200; 120 characters |
| Ledger tail read; pickup read; stdin cap | 16 KiB; 64 KiB; 4 MiB |
| Run deadline; at SessionEnd | 4.0 s; 1.2 s |
| POST timeout; at SessionEnd; skipped under | 2.0 s; 0.8 s; 0.3 s left |
| Hook timeouts | 10 s; 5 s; 2 s for SessionEnd; 45 s for the policy hook |
| Live hook UserPromptSubmit | timeout 1 s, POST at most 0.8 s, not async (2 s on a slow laptop) |
| `ts` refresh during a turn | at most every 60 s |
| A running row quiet this long ranks with idle rows | 10 min |
| A session counts as stale | 2 h |
| Compaction double-count window | 30 s |
| Nudges | 1 per prompt, 8 per session (reset on startup and clear) |
| Session rows kept; ended rows kept | 8; 1 h |
| Lock wait; debug log cap; hook.log cap | 0.5 s; 1 MiB; 256 KiB |
| Ledger growth | about one 200-byte line per turn, 20 to 40 KB a day for a busy hub, no rotation (estimate) |
