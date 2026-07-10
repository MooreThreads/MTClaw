import json

import pytest

from function_router import media_lifecycle


@pytest.fixture(autouse=True)
def reset_media_lifecycle() -> None:
    media_lifecycle.configure(tool="media_player")
    media_lifecycle.reset_all()
    yield
    media_lifecycle.configure(tool="media_player")
    media_lifecycle.reset_all()


def media_call(call_id: str, action: str, *, tool: str = "media_player") -> dict:
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": tool,
                    "arguments": json.dumps({"action": action}),
                },
            }
        ],
    }


def tool_result(call_id: str, content: dict, *, name: str = "media_player") -> dict:
    return {
        "role": "tool",
        "tool_call_id": call_id,
        "name": name,
        "content": json.dumps(content),
    }


def test_play_close_and_idempotence() -> None:
    transition = media_lifecycle.observe_incoming("s1", [media_call("call_play", "play")])

    assert transition.mode_changed is True
    assert transition.new_mode == "full"
    assert media_lifecycle.current_mode("s1") == "full"

    repeat = media_lifecycle.observe_incoming("s1", [media_call("call_play", "play")])

    assert repeat.mode_changed is False
    assert media_lifecycle.current_mode("s1") == "full"

    close = media_lifecycle.observe_incoming("s1", [media_call("call_close", "close")])

    assert close.mode_changed is True
    assert close.new_mode == "basic"
    assert close.close_observed is True
    assert media_lifecycle.current_mode("s1") == "basic"


def test_play_failure_rolls_back_after_optimistic_open() -> None:
    media_lifecycle.observe_incoming("s2", [media_call("call_play", "play")])

    assert media_lifecycle.current_mode("s2") == "full"

    rollback = media_lifecycle.observe_incoming(
        "s2",
        [
            media_call("call_play", "play"),
            tool_result("call_play", {"error": "failed to open"}),
        ],
    )

    assert rollback.mode_changed is True
    assert rollback.new_mode == "basic"
    assert rollback.close_observed is True
    assert media_lifecycle.current_mode("s2") == "basic"


def test_play_with_immediate_failure_does_not_open() -> None:
    transition = media_lifecycle.observe_incoming(
        "s3",
        [
            media_call("call_play", "play"),
            tool_result("call_play", {"returncode": 1}),
        ],
    )

    assert transition.mode_changed is False
    assert media_lifecycle.current_mode("s3") == "basic"


def test_exec_and_inline_detectors_observe_media_actions() -> None:
    exec_call = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "exec_play",
                "type": "function",
                "function": {
                    "name": "exec",
                    "arguments": json.dumps(
                        {"command": "python media_player.py --action play /tmp/movie.mp4"}
                    ),
                },
            }
        ],
    }
    transition = media_lifecycle.observe_incoming("s4", [exec_call])

    assert transition.new_mode == "full"
    assert media_lifecycle.current_mode("s4") == "full"

    inline_close = {
        "role": "assistant",
        "content": (
            "<minimax:tool_call><invoke name=\"media_player\">"
            "<parameter name=\"action\">close</parameter>"
            "</invoke></minimax:tool_call>"
        ),
    }
    close = media_lifecycle.observe_incoming("s4", [inline_close])

    assert close.new_mode == "basic"
    assert close.close_observed is True


def test_configured_tool_name_is_observed() -> None:
    media_lifecycle.configure(tool="vlc_control")

    ignored = media_lifecycle.observe_incoming("s5", [media_call("call_wrong", "play")])
    observed = media_lifecycle.observe_incoming(
        "s5",
        [media_call("call_right", "play", tool="vlc_control")],
    )

    assert ignored.mode_changed is False
    assert observed.new_mode == "full"
    assert media_lifecycle.current_mode("s5") == "full"


def test_async_exec_failure_rolls_back_tracked_play() -> None:
    media_lifecycle.observe_incoming(
        "s6",
        [
            media_call("call_play", "play"),
            tool_result("call_play", {"jobId": "job-123", "returncode": 0}),
        ],
    )

    assert media_lifecycle.current_mode("s6") == "full"

    transition = media_lifecycle.observe_incoming(
        "s6",
        [
            {
                "role": "user",
                "content": "System (untrusted) Exec completed (job-123, code 2)",
            }
        ],
    )

    assert transition.new_mode == "basic"
    assert transition.close_observed is True


def test_forced_control_action_whitelist() -> None:
    assert media_lifecycle.forced_control_action("暂停一下。") == "pause"
    assert media_lifecycle.forced_control_action("关闭浏览器") == "close"
    assert media_lifecycle.forced_control_action("不要暂停") is None
    assert media_lifecycle.forced_control_action("随便聊聊") is None
