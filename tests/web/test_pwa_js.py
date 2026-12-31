"""The phone PWA's scripts under node (skips without node).

Each harness in tests/web/js/ takes the path of the script it drives and prints one JSON line mapping a case
name to true or false. To add a harness, add one entry to HARNESSES: its .mjs, the web file it loads and the
case names it must report true. Each harness runs once per session.
"""
from __future__ import annotations

import functools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
JS = HERE / "js"
WEB = HERE.parents[1] / "dragonos" / "desk" / "web"
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

# harness -> (the web file it loads, the cases it must report true)
HARNESSES = {
    "sw_push.mjs": ("sw.js", (
        "install_caches_shell",
        "activate_claims_and_prunes",
        "push_shows_one_tagged_notice",
        "push_bad_payload_fallback",
        "click_focuses_and_navigates_open_client",
        "click_navigate_rejects_opens_window",
        "click_opens_window_when_none",
        "fetch_passes_other_requests",
        "fetch_serves_shell_from_cache",
        "navigate_network_first",
        "navigate_offline_page_on_failure",
        "navigate_offline_page_on_proxy_down",   # v0.14.6
    )),
    "client_watchdog.mjs": ("client.js", (   # v0.14.4: timeouts, the stream watchdog, poke on resume
        "get_times_out",
        "answered_clears_its_timer",
        "post_times_out_slow_routes_wait",
        "slow_route_times_out_later",
        "no_watchdog_no_timer",
        "poke_leaves_fresh_stream",
        "watchdog_reopens_silent_stream",
        "messages_still_flow",
        "poke_reopens_stale_stream",
        "close_clears_timers",
        "poke_twice_opens_one",
        # v0.14.6: a restarting box (proxy 502) retried quietly, the fast stream backoff, the connect timeout
        "post_retries_while_restarting",
        "post_restart_budget_ends",
        "restart_retry_not_for_other_errors",
        "stream_fast_while_restarting",
        "connect_timeout_reopens",
        "connect_timeout_spares_open",
        "close_clears_connect_timer",
        "unsafe_post_sent_once",           # review 0.14.6 I-3
        "slow_502_not_retried",
        "browser_retry_connect_timeout",   # review 0.14.6 I-2
    )),
    "boot_sw.mjs": ("boot.js", (
        "boot_registers_sw_secure_only",
    )),
    "phone_push.mjs": ("desk.js", (
        "notify_hidden_without_key",
        "notify_hidden_insecure",
        "notify_on_subscribes_and_posts",
        "notify_denied_shows_blocked",
        "notify_existing_shows_on_and_reposts",
        "notify_off_unsubscribes",
        "hash_item_opens_card",
        "hash_item_missing",
        "notify_visible_rereads_subscription",
        "notify_visible_rereads_permission",
        "quiet_line",
    )),
    "phone_speech.mjs": ("desk.js", (
        "speech_hidden_without_api",
        "speech_on_desk_not_embedded",
        "speech_fills_answer_box",
        "speech_second_tap_stops",
        "speech_error_resets_label",
        "speech_late_result_dropped_after_card_change",
        "speech_result_same_card_fills",
        "list_talk_opens_top_card_and_listens",
        "list_talk_disabled_with_reason",
    )),
}
CASES = [(script, case) for script, (_, cases) in HARNESSES.items() for case in cases]


@functools.cache
def run_harness(script: str) -> dict:
    target = WEB / HARNESSES[script][0]
    out = subprocess.run([NODE, str(JS / script), str(target)], capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@needs_node
@pytest.mark.parametrize("script,case", CASES, ids=[f"{s}::{c}" for s, c in CASES])
def test_case(script, case):
    assert run_harness(script).get(case) is True, run_harness(script)


@needs_node
@pytest.mark.parametrize("script", list(HARNESSES))
def test_harness_reports_only_known_cases(script):
    assert set(run_harness(script)) == set(HARNESSES[script][1])
