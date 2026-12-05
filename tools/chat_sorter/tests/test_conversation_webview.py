import json
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chat_sorter_core as core
import chat_sorter_gui as gui
import conversation_webview as webview_module
from conversation_webview import ConversationWebViewWindow, _find_legacy_scopes, _message_selection_keys, build_state, render_html, render_markdown


class FakePipe:
    def __init__(self):
        self.sent = []

    def send(self, value):
        self.sent.append(value)

    def poll(self):
        return False

    def close(self):
        pass


class FakeProcess:
    def __init__(self):
        self.started = False
        self.terminated = False
        self.joined = False
        self.daemon = False

    def start(self):
        self.started = True

    def join(self, timeout=None):
        self.joined = True

    def terminate(self):
        self.terminated = True

    def is_alive(self):
        return False


class FakeApp:
    def __init__(self, source, messages, records=None):
        self.src_var = type("Var", (), {"get": lambda self: source})()
        self._conversation_messages = lambda: messages
        self._conversation_viewpoints = records or {}
        self._viewpoint_callbacks = {}
        self.after_calls = []
        self.saved = 0

    def _llm_config(self):
        return {"base_url": "https://example.com", "api_key": "key", "model": "model",
                "unifuncs_api_key": "search-key"}

    def _save_cache_file(self):
        self.saved += 1

    def _start_conversation_extract(self, cfg, key, token, messages, viewpoint_count):
        self.extract_args = (key, list(messages), viewpoint_count)
        self._viewpoint_callbacks[token](key, "1. 新观点", None)

    def _start_conversation_analysis(self, cfg, key, messages, viewpoint, token):
        self.analysis_args = (key, list(messages), viewpoint)
        self._viewpoint_callbacks[token](key, {"viewpoint": viewpoint, "report": "结论", "sources": []}, None)

    def after(self, delay, callback):
        self.after_calls.append((delay, callback))


def make_window(tmp_path, count=1):
    source = str(tmp_path / "文件传输助手.txt")
    messages = [core.ChatMessage("2026-07-22 20:16:11", "我", "wxid_demo", f"消息{i}", f"消息{i}")
                for i in range(3)]
    app = FakeApp(source, messages)
    process = FakeProcess()
    window = ConversationWebViewWindow(
        app, source, messages, process_factory=lambda **kwargs: process,
        pipe_factory=lambda: (FakePipe(), FakePipe()), background_restore=False,
    )
    return window, app, process, source, messages


def test_legacy_scope_search_matches_keys_and_restores_latest_record():
    source = "会话.txt"
    messages = [core.ChatMessage(f"2026-07-22 20:16:{i:02d}", "我", "wxid", f"消息{i}", f"消息{i}") for i in range(20)]
    records = {
        core.conversation_viewpoint_key(source, messages[-7:], viewpoint_count=3):
            {"created_at": "2026-01-01", "viewpoints": "旧观点"},
        core.conversation_viewpoint_key(source, messages, viewpoint_count=2):
            {"created_at": "2026-02-01", "viewpoints": "较新观点"},
    }
    assert sorted(_find_legacy_scopes(source, messages, records)) == sorted([
        ("2026-01-01", "recent", 7, 3, []),
        ("2026-02-01", "recent", 0, 2, []),
    ])


def test_legacy_scope_search_is_fast_for_large_conversations():
    source = "会话.txt"
    messages = [core.ChatMessage(f"2026-07-22 20:16:{i % 60:02d}", "我", "wxid", f"消息{i}" * 20, f"消息{i}" * 20) for i in range(800)]
    key = core.conversation_viewpoint_key(source, messages[-400:], viewpoint_count=4)
    started = time.perf_counter()
    assert _find_legacy_scopes(source, messages, {key: {"created_at": "2026-01-01"}}) == [
        ("2026-01-01", "recent", 400, 4, [])
    ]
    assert time.perf_counter() - started < 5


def test_state_exposes_scope_and_cached_cards(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    point = "需要关注照护者边界"
    key = core.conversation_viewpoint_key(source, messages[-2:])
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. " + point, "analyses": {point: {
            "viewpoint": point, "report": "## 结论\n**支持**", "sources": [
                {"title": "证据 <一>", "url": "https://example.com"}
            ],
        }}, "created_at": "2026-07-22 20:00:00",
    }
    window.handle_action("set_scope", {"limit": 2, "viewpoint_count": 1})
    state = window.state()
    assert state["limit"] == 2
    assert state["selected"] == 2
    assert state["total"] == 3
    assert state["cards"][0]["point"] == point
    assert "结论" in state["cards"][0]["report_html"]
    assert state["cards"][0]["sources"][0]["title"] == "证据 <一>"
    assert process.started


def test_scope_values_are_normalized_and_key_changes(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    all_key = window.key
    window.handle_action("set_scope", {"limit": "-4", "viewpoint_count": "99"})
    assert window.state()["limit"] == 0
    assert window.state()["viewpoint_count"] == 10
    window.handle_action("set_scope", {"limit": "bad", "viewpoint_count": "bad"})
    assert window.state()["limit"] == 0
    assert window.state()["viewpoint_count"] == 1
    window.handle_action("set_scope", {"limit": 1, "viewpoint_count": 2})
    assert window.key != all_key
    assert window.messages == messages[-1:]
    assert window.state()["scope_text"] == "最近 1 条"


def test_extract_and_analyze_use_selected_messages_and_persist(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    window.handle_action("set_scope", {"limit": 2, "viewpoint_count": 2})
    response = window.handle_action("extract", {})
    assert app.extract_args[1:] == (messages[-2:], 2)
    assert app.saved == 1
    assert response["cards"][0]["point"] == "新观点"
    response = window.handle_action("analyze", {"point": "新观点"})
    assert app.analysis_args[1:] == (messages[-2:], "新观点")
    assert response["cards"][0]["report_html"] == "<p>结论</p>"


def test_failed_requests_preserve_results_and_report_error(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    app._conversation_viewpoints[window.key] = {
        "viewpoints": "1. 原观点", "analyses": {}, "created_at": "",
    }

    def fail(*args):
        raise RuntimeError("模拟失败")

    app._start_conversation_extract = fail
    response = window.handle_action("extract", {})
    assert response["cards"][0]["point"] == "原观点"
    assert response["busy"] is False
    assert response["error"] == "提取失败：模拟失败"


def test_stale_viewpoint_is_rejected_without_searching(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    app._conversation_viewpoints[window.key] = {
        "viewpoints": "1. 当前观点", "analyses": {}, "created_at": "",
    }
    response = window.handle_action("analyze", {"point": "旧观点"})
    assert not hasattr(app, "analysis_args")
    assert response["error"] == "会话内容或观点已变化，请先重新提取会话观点。"


def test_last_scope_and_legacy_cache_are_restored(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    key = core.conversation_viewpoint_key(source, messages[-2:], viewpoint_count=3)
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. 旧缓存", "analyses": {}, "created_at": "2026-07-22",
        "source": source, "limit": 2, "viewpoint_count": 3,
    }
    restored, app2, process2, source2, messages2 = make_window(tmp_path)
    app2._conversation_viewpoints = app._conversation_viewpoints
    # 重新构造以触发恢复逻辑。
    restored = ConversationWebViewWindow(
        app2, source, messages, process_factory=lambda **kwargs: process2,
        pipe_factory=lambda: (FakePipe(), FakePipe()), background_restore=False,
    )
    assert restored.state()["limit"] == 2
    assert restored.state()["viewpoint_count"] == 3
    assert restored.state()["cards"][0]["point"] == "旧缓存"

    app2._conversation_viewpoints[key].pop("source")
    app2._conversation_viewpoints[key].pop("limit")
    app2._conversation_viewpoints[key].pop("viewpoint_count")
    legacy = ConversationWebViewWindow(
        app2, source, messages, process_factory=lambda **kwargs: FakeProcess(),
        pipe_factory=lambda: (FakePipe(), FakePipe()), background_restore=False,
    )
    assert legacy.state()["limit"] == 2
    assert legacy.state()["viewpoint_count"] == 3


def test_manual_selection_extracts_only_checked_messages_and_persists(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    selected_keys = [_message_selection_keys(messages)[0], _message_selection_keys(messages)[2]]
    response = window.handle_action("set_mode", {"mode": "manual"})
    assert response["mode"] == "manual"
    assert response["selected"] == 0
    response = window.handle_action("extract", {})
    assert response["error"] == "请至少选择一条消息后再提取观点。"
    assert not hasattr(app, "extract_args")

    response = window.handle_action(
        "set_selection", {"keys": selected_keys, "viewpoint_count": 2}
    )
    assert window.messages == [messages[0], messages[2]]
    assert response["scope_text"] == "手动选择 2 条"
    response = window.handle_action("extract", {})
    assert app.extract_args[1:] == ([messages[0], messages[2]], 2)
    record = app._conversation_viewpoints[window.key]
    assert record["mode"] == "manual"
    assert record["manual_keys"] == selected_keys

    response = window.handle_action("analyze", {"point": "新观点"})
    assert app.analysis_args[1:] == ([messages[0], messages[2]], "新观点")
    assert response["cards"][0]["point"] == "新观点"


def test_manual_selection_ignores_unknown_keys_and_restores_latest_scope(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    selected_keys = [_message_selection_keys(messages)[1]]
    window.handle_action("set_mode", {"mode": "manual"})
    window.handle_action("set_selection", {"keys": ["unknown", *selected_keys]})
    assert window.messages == [messages[1]]
    window.handle_action("extract", {})

    restored, app2, process2, source2, messages2 = make_window(tmp_path)
    app2._conversation_viewpoints = app._conversation_viewpoints
    restored = ConversationWebViewWindow(
        app2, source, messages, process_factory=lambda **kwargs: process2,
        pipe_factory=lambda: (FakePipe(), FakePipe()), background_restore=False,
    )
    state = restored.state()
    assert state["mode"] == "manual"
    assert state["manual_keys"] == selected_keys
    assert state["restored"] is True
    assert state["cards"][0]["point"] == "新观点"


def test_legacy_restore_does_not_delay_window_startup(tmp_path, monkeypatch):
    source = str(tmp_path / "会话.txt")
    messages = [core.ChatMessage("2026-07-22 20:16:11", "我", "wxid", "内容", "内容")]
    key = core.conversation_viewpoint_key(source, messages, viewpoint_count=2)
    app = FakeApp(source, messages, {key: {"viewpoints": "1. 旧观点", "created_at": "2026-01-01"}})
    started = threading.Event()
    release = threading.Event()
    original = webview_module._find_legacy_scopes

    def slow_restore(*args):
        started.set()
        release.wait(2)
        return original(*args)

    monkeypatch.setattr(webview_module, "_find_legacy_scopes", slow_restore)
    process = FakeProcess()
    window = ConversationWebViewWindow(
        app, source, messages, process_factory=lambda **kwargs: process,
        pipe_factory=lambda: (FakePipe(), FakePipe()),
    )
    assert started.wait(1)
    assert process.started
    assert window._pipe.sent[0]["type"] == "init"
    assert window.state()["restoring"] is True
    release.set()
    deadline = time.perf_counter() + 2
    while not window.restored and time.perf_counter() < deadline:
        time.sleep(0.01)
    assert window.restored
    assert window.state()["viewpoint_count"] == 2


def test_completed_results_are_saved_after_window_closes(tmp_path):
    window, app, _, source, messages = make_window(tmp_path)
    window.closed = True
    window._on_extracted(window.key, "1. 已提取观点", None)
    assert app._conversation_viewpoints[window.key]["viewpoints"] == "1. 已提取观点"
    window._on_analyzed(window.key, {"viewpoint": "1. 已提取观点", "report": "结论", "sources": []}, None)
    assert app._conversation_viewpoints[window.key]["analyses"]
    assert app.saved == 2


def test_identical_messages_can_be_selected_individually(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    core.update_message_content(messages[1], messages[0].content)
    keys = _message_selection_keys(messages)
    assert keys[0] != keys[1]
    window.handle_action("set_mode", {"mode": "manual"})
    window.handle_action("set_selection", {"keys": [keys[1]]})
    assert len(window.messages) == 1
    assert window.messages[0] is messages[1]
    assert window.state()["manual_keys"] == [keys[1]]


def test_switching_modes_keeps_recent_limit_and_rejects_changes_while_busy(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    window.handle_action("set_scope", {"limit": 2, "viewpoint_count": 1})
    window.handle_action("set_mode", {"mode": "manual"})
    window.handle_action("set_selection", {"keys": [_message_selection_keys(messages)[0]]})
    window.handle_action("set_mode", {"mode": "recent"})
    assert window.messages == messages[-2:]
    assert window.state()["limit"] == 2

    def delayed_extract(*args):
        app.extract_args = args

    app._start_conversation_extract = delayed_extract
    window.extract()
    assert window.busy
    response = window.handle_action("set_mode", {"mode": "manual"})
    assert response["mode"] == "recent"
    response = window.handle_action(
        "set_selection", {"keys": [_message_selection_keys(messages)[0]]}
    )
    assert response["mode"] == "recent"
    assert window.messages == messages[-2:]


def test_manual_selection_drops_discarded_messages_and_content_changes_invalidate(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    window.handle_action("set_mode", {"mode": "manual"})
    window.handle_action("set_selection", {"keys": [_message_selection_keys(messages)[1]]})
    original_key = window.key
    core.update_message_content(messages[1], "修正后的内容")
    window.handle_action("set_selection", {"keys": window.state()["manual_keys"]})
    assert window.key != original_key
    app._conversation_messages = lambda: messages[:1]
    window.handle_action("set_selection", {"keys": window.state()["manual_keys"]})
    assert window.state()["selected"] == 0
    assert window.state()["manual_keys"] == []


def test_manual_cache_metadata_roundtrips():
    record = {
        "viewpoints": "1. 手动观点", "analyses": {}, "created_at": "2026-12-02",
        "source": "会话.txt", "mode": "manual", "manual_keys": ["abc", "def"],
        "limit": 0, "viewpoint_count": 2,
    }
    normalized = core._normalize_conversation_viewpoint(record)
    assert normalized == record
    assert "mode" not in core._normalize_conversation_viewpoint({"viewpoints": "旧缓存"})


def test_html_escapes_embedded_state_and_supports_layout():
    html = render_html({"source_name": "</script><script>alert(1)</script>", "cards": []})
    assert "侧边栏" in html and "整体观点" in html
    assert 'id="mode"' in html and 'id="message-list"' in html
    assert 'id="select-all"' in html and 'id="clear-selection"' in html
    assert "</script><script>alert(1)</script>" not in html
    assert "\\u003c/script\\u003e" in html
    state = json.loads(html.split('id="initial-state"', 1)[1].split(">", 1)[1].split("</script>", 1)[0])
    assert state["source_name"] == "</script><script>alert(1)</script>"


def test_markdown_renderer_escapes_html_and_unsafe_links():
    html = render_markdown("## 结论\n**依据**和`代码`\n\n> 引用\n\n- 项目\n\n[危险](javascript:alert(1))")
    assert "<h2>结论</h2>" in html
    assert "<strong>依据</strong>" in html and "<code>代码</code>" in html
    assert "<blockquote><p>引用</p></blockquote>" in html
    assert "<li>项目</li>" in html
    assert "javascript:alert" not in html
    assert render_markdown("<img src=x onerror=alert(1)>").startswith("<p>&lt;img")


def test_pipe_requests_receive_state_and_close_stops_process(tmp_path):
    window, app, process, source, messages = make_window(tmp_path)
    parent = window._pipe
    incoming = [{"type": "request", "request_id": 7, "action": "set_scope",
                 "payload": {"limit": 1, "viewpoint_count": 1}}]
    parent.poll = lambda: bool(incoming)
    parent.recv = lambda: incoming.pop(0)
    window._poll_pipe()
    assert parent.sent[-1]["request_id"] == 7
    assert parent.sent[-1]["ok"] is True
    assert parent.sent[-1]["state"]["limit"] == 1
    window.close()
    assert parent.sent[-1] == {"type": "close"}
    assert process.joined
    assert window.is_alive() is False
