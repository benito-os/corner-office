# Contract between the laptop bridge and the desk (v1)

The laptop bridge (`dragonos/bridge`) forwards a live Claude Code session's prompts to the desk and
returns the owner's answers into that session. This file is what the desk (`dragonos serve`, port 8780) implements
on its side under `/v1`. The header names keep the project's first name. `dragonos/bridge/stub_server.py` is a loopback reference implementation; the
bridge tests run against it.

## 1. Direction and transport

- **The bridge always initiates.** HTTP/1.1 to the desk's listener, the desk URL (`DRAGONOS_DESK_URL`; any address the desk binds,
  for example `http://100.64.0.1:8780` on the tailnet, or `http://127.0.0.1:8780` for a desk on the same machine). There is no TLS: the tailnet is the transport security. The desk never connects to the laptop; the laptop exposes nothing but a `127.0.0.1` daemon port for its own hooks. Every request needs the bridge token; nothing on the desk is open by address.
- Waiting is long-poll (`?wait=N`, N ≤ 60). A WebSocket variant can be added later behind the same shapes; it is not
  required for v1 (stdlib only on the laptop).
- Every bridge request carries
  `Authorization: Bearer <bridge device token>` and `X-DragonOS-Bridge: 1`. The token is per-laptop, minted by
  `dragonos device add <name> --kind bridge` (a device of kind `bridge` in `devices.yml`; the command saves it to
  `<config dir>/bridge-token` and never prints it; `DRAGONOS_BRIDGE_TOKEN` overrides), held only by the daemon
  process. 401 on a missing token or one that is not a `bridge` device.
- JSON bodies, UTF-8. Unknown fields are ignored on both sides; additive changes only.

## 2. Endpoints (desk side)

| Method | Path | Body / query | Response |
|---|---|---|---|
| `PUT` | `/v1/sessions/{session_id}` | Session (§3.1) | `200 {"ok":true}`: a laptop session is live (SessionStart) |
| `DELETE` | `/v1/sessions/{session_id}` | none | `200`: session ended |
| `POST` | `/v1/sessions/{session_id}/events` | Event (§3.4) | `202`: informational (TV state, TTS line) |
| `GET` | `/v1/sessions/{session_id}/inbox?wait=25` | none | `200 {"messages":[Message]}` or `204`: channel mode only (§5) |
| `POST` | `/v1/questions` | `{"question": Question, "session": Session, "expires_in": s}` | `202 {"id": question.id, "status":"pending"}`; `409 {"error":"tv_not_live"}` when no desk page has an open event stream; `400` bad shape |
| `GET` | `/v1/questions/{id}/answer?wait=25` | none | `200 Answer` once answered; `204` not yet; `410` expired or withdrawn; `404` unknown |
| `DELETE` | `/v1/questions/{id}?reason=timeout\|id_mismatch\|keyboard` | none | `200`: bridge withdraws (hook timed out / terminal answered first). TV must drop the card. |

The desk MUST echo the bridge's `question.id` in the 202 (the bridge refuses and withdraws otherwise) and
MUST only ever return an Answer whose `question_id` is that id. Answers arrive from the desk page, phone or TV through
the desk's own answer path (`answer_item`); the desk maps them to §3.3.

## 3. Shapes

On the desk a laptop question becomes a store item: `kind: ask`, `state: needs-owner`, `source: laptop`,
the question id as the item id, the laptop kind, expiry, tool name, cwd and session kept in the item's extra
fields. Laptop items live in the store only: they are never projected to `items/<id>.md`, never in a
`decision-queue.md` and never shown to the orchestrator or the brief. The exact mapping (options, the `_text`
reply option, withdraw and expiry as `dropped`) is `dragonos/desk/bridge_v1.py`.

### 3.1 Session
```json
{"session_id": "416437c6-…", "cwd": "C:/Users/me/repo", "label": "repo", "host": "LAPTOP-X",
 "permission_mode": "default", "mode": "hooks" | "channel"}
```

### 3.2 Question (the `dragonos.voice.protocol.Question` shape, source fixed to `"laptop"`, plus `kind`)
```json
{"id": "lq_K7…", "source": "laptop",
 "title": "repo: allow Bash?",
 "body": "echo e2e-ok > e2e.txt\n\n(Write e2e-ok to e2e.txt)",
 "options": [{"id":"allow","label":"Allow"},{"id":"deny","label":"Deny"}],
 "artifact": {"kind":"none","ref":"","text":""},
 "item_class": null, "voice_approvable": true, "nonce": null,
 "kind": "permission" | "continue" | "ask" | "relay"}
```
- `kind=permission` (PermissionRequest hook): `body` is the exact tool call: the command for Bash/PowerShell, path +
  args for Write/Edit, else the tool input JSON. Options `allow|deny`. The TV shows the body verbatim.
- `kind=continue` (Stop hook): `body` is Claude's last message. Options `[done]`; the expected answer is free text.
- `kind=ask` (AskUserQuestion via PreToolUse): options are the tool's option labels; free text also accepted.
- Read-to-end lock: on the TV every option of an ask/continue card, whatever id the poster chose,
  is locked until the card's bottom has been on screen. Free text on ask/continue bypasses the lock by design:
  it is a message for the session, not a choice.
- `kind=relay` (channel permission relay): like `permission`; `relay_request_id` is the 5-letter Claude Code id.
- permission/relay `body` is NEVER clipped: the text the owner approves is exactly what executes. If it is longer than
  8,000 chars (the desk's `BODY_MAX`) the bridge posts nothing and the hook falls through to the terminal dialog.
  continue/ask bodies are clipped to 3,500 chars with an `⋯ N chars elided ⋯` marker (display only).
- permission/relay questions also carry `tool_name` (the full name; the title may be cut) and `cwd` (the session's);
  permission questions also carry the full `tool_input`. Voice-allowable is a FAIL-CLOSED ALLOWLIST
  (`bridge_api.question_allowable` / `voice_allowable`): the desk renders `tool_input` with the bridge's rules and
  requires it to equal the shown body exactly; `cwd` must match the POSTed and the registered session cwd.
  Bash: one command only (strict character allowlist; no separators, redirects, substitution, `~`, `$`,
  backslashes), command word from `SAFE_CMDS` with a per-command option allowlist, every path argument inside `cwd`
  and not sensitive; git with no option before the subcommand and a per-subcommand option list; runners only as
  `pytest`, `python|py -m pytest`, `npm test`, `npm run test|lint|build|typecheck`, `dotnet test|build`.
  Write/Edit/MultiEdit: a non-sensitive path inside `cwd` (Windows aliases such as ADS, 8.3 names, device names,
  `\\?\`, UNC and drive-relative forms rejected; VCS/agent/CI/hook dirs, secrets, manifests and scripts are
  sensitive). MCP: only exact names listed in the desk's config `voice.mcp_tools` (default empty = every MCP tool
  deny-only), each still `mcp__<server>__(get|list|...)_<words>` with no `__` in the tool and no risky word.
  Also for Bash: no env-assignment prefix; no recursive reads (diff/grep without -r; rg only as `rg --files` or on
  existing files); no `:` in git positionals; cp/mv never from cwd itself, and recursive cp only from a real
  subdirectory whose tree (<= 2000 entries, no links) has no sensitive path.
  PowerShell, NotebookEdit, relay questions (a preview is never the full input), other tools and any classifier
  error: deny-only (`options:[deny]`, `voice_approvable:false`, body 'Allow needs the keyboard; say "deny" to refuse.'). The
  bridge never gets an allow for those; unless the owner denies, the hook times out and the terminal decides.
- `item_class` is always null and `voice_approvable` true (except risky tools, above): laptop prompts never carry a card-only class;
  the gate for those classes applies to routine items, not here. The spoken confirmation phrase is the desk's job.

### 3.3 Answer
```json
{"question_id": "lq_K7…", "option_id": "allow" | "deny" | "done" | "<label>" | null,
 "text": "transcribed free text or empty", "answered_at": 1792368733.9}
```
Semantics on the bridge side (`questions.hook_output`):
- permission/relay: `option_id` must be `allow` or `deny`; anything else (free text only, unknown id) → **no decision**
  and the terminal's own dialog takes over. The desk turns "yes <phrase>" into `option_id:"allow"`; the bridge
  never parses speech for a verdict.
- continue: `option_id:"done"` or empty text → Claude stops normally; non-empty `text` → becomes Claude's next
  instruction in the same session.
- ask: `option_id` (a label) or `text`.

### 3.4 Event (informational, best-effort)
```json
{"type":"notification","notification_type":"permission_prompt|idle_prompt","message":"…","title":"…","at":…}
{"type":"say","text":"working on it","at":…}
```

### 3.5 Message (inbox, channel mode)
```json
{"id":"m_3f…","text":"what did you change?","at":…}
```

## 4. Timing

| Wait | Default | Where |
|---|---|---|
| permission question | 300 s | daemon `--permission-wait`; the hook `timeout` in settings must be larger (900) |
| continue question | 600 s | daemon `--continue-wait` |
| long-poll leg | 25 s | `?wait=`, the desk caps at 30 (`bridge_api.WAIT_CAP_S`) |
| `expires_in` | = the wait | the desk drops the item and answers `410` after it |

When the wait ends without an Answer the bridge `DELETE`s the question and prints nothing: the session behaves as
if the bridge did not exist (terminal dialog appears / Claude stops).

When a later hook event of the same session shows the terminal moved on first, the bridge `DELETE`s with
`reason=keyboard` instead, releases the waiting hook and prints nothing for it: `UserPromptSubmit`, `Stop`,
`SessionEnd`, or `PostToolUse` / `PostToolUseFailure` for the asked tool call (same `tool_use_id`, else same tool
name and input; `settings.example.json` registers `UserPromptSubmit`, PostToolUse hooks are optional).
Notification, SessionStart and other tool calls never withdraw. `UserPromptSubmit` is async, so the hook stamps
the time it fired (`dragonos_fired_at`) and it withdraws no question filed after that time. A question gets at most one
`DELETE`: whichever of the waiting hook (answer or `timeout`) and the keyboard event takes it first. The desk
ignores a `DELETE` for a question already answered.

## 5. Modes

- **hooks** (baseline): Stop + PermissionRequest (+ AskUserQuestion) hooks. No flags, works in `-p` and
  interactive. While a hook waits the terminal does not show its own dialog, so a keyboard answer is only possible
  after the wait expires (set `--permission-wait` low if the owner is often at both) or after the hook is
  interrupted; the owner's next terminal prompt then takes the card off the TV (§4, `reason=keyboard`).
- **channel** (optional, interactive only, research preview): the session is started with
  `claude --dangerously-load-development-channels server:dragonos`. The desk then also pushes unsolicited owner
  utterances via `/inbox` (they become a new turn even when Claude is idle) and permission prompts are relayed
  with the terminal dialog still live (first answer wins). Same token, same endpoints.

## 6. Security invariants

1. The desk holds no repo, GitHub or Anthropic credentials for the laptop; an Answer is just text/option.
2. A TV answer can only resolve the question id the bridge posted; stale/unknown ids are dropped on both sides.
3. The bridge daemon listens on `127.0.0.1` only; hook scripts and the channel server are its only clients. Loopback is
   not trusted on its own (a browser page can POST to it; DNS rebinding can read it): every request needs
   `Host: 127.0.0.1:<port>` or `localhost:<port>` (else 403), `X-DragonOS-Daemon: <secret>` from
   `<config dir>/daemon-secret` (created by the daemon, 0600 where supported; `DRAGONOS_DAEMON_SECRET_FILE` overrides;
   else 401) and, on POST, `Content-Type: application/json` (else 415). Bad Content-Length or `?wait` is 400.
4. 409 `tv_not_live` is the desk's switch: it means no desk page has an open event stream, and then
   every hook is a no-op. With any page streaming the question is filed; answering it by voice on the TV still
   needs a live owner session and the confirmation phrase.
5. Bodies shown on the TV are what will execute (`tool_input`), never a paraphrase.
6. Path containment for voice-allowable calls (`bridge_api.path_ok`). Every path argument (Bash
   positionals, Write/Edit/MultiEdit `file_path`, cp/mv sources and destinations, touch/mkdir) must pass both:
   - lexically: inside `cwd`, no `..` component anywhere (shells resolve `..` physically after a link, so a
     lexical `lnk/..` is never trusted), no Windows aliases (ADS, 8.3 `~`, device names, `\\?\`, UNC,
     drive-relative), not sensitive by name or directory;
   - really: `realpath(strict=True)` of the nearest existing ancestor plus the missing tail must lie inside
     `realpath(cwd)` (case-insensitive on Windows) and not be sensitive, so junctions, symlinks and linked
     parent folders cannot leave cwd; an existing regular file with `st_nlink > 1` (a hardlink, possibly to a
     file outside cwd) is refused for reads and writes; recursive cp / directory mv walk the source (<= 2000
     entries, `onerror` raises) and refuse any link, junction, hardlinked file or entry whose real path leaves
     cwd. Anything that cannot be resolved is deny-only.
   - Same-host assumption: the real-path checks look at the desk host's filesystem, which is the laptop the
     session runs on. If the session cwd does not exist on the desk host only the lexical checks apply; a
     Windows cwd judged on a POSIX desk host is deny-only. Time of check to time of use (a link created after
     classification, before the spoken confirmation) is not covered.
