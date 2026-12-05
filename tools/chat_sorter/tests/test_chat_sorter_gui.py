from __future__ import annotations

import json
import sys
import tkinter as tk
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import chat_sorter_core as core
import chat_sorter_gui as gui
from conversation_webview import ConversationWebViewWindow, render_html


CONTENT = "今天讨论一下孩子的复习计划，先完成数学作业再练习英语。"
SOURCE_TEXT = (
    "会话: 文件传输助手 (filehelper)\n"
    "账号: wxid_demo\n\n"
    f"[2026-07-22 20:16:11] 余井(wxid_demo): {CONTENT}\n"
)


class _ImmediateThread:
    def __init__(self, *, target, args, daemon) -> None:
        self.target = target
        self.args = args

    def start(self) -> None:
        self.target(*self.args)


class FakePipe:
    def __init__(self) -> None:
        self.sent = []

    def send(self, value) -> None:
        self.sent.append(value)

    def poll(self) -> bool:
        return False

    def close(self) -> None:
        pass


class FakeProcess:
    def __init__(self) -> None:
        self.started = False
        self.joined = False
        self.terminated = False

    def start(self) -> None:
        self.started = True

    def join(self, timeout=None) -> None:
        self.joined = True

    def terminate(self) -> None:
        self.terminated = True

    def is_alive(self) -> bool:
        return False


@pytest.fixture
def app(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(gui, "CACHE_PATH", tmp_path / "classify_cache.json")
    monkeypatch.setattr(gui, "CONFIG_PATH", tmp_path / "llm_config.json")

    def fake_webview_window(app, source, messages):
        return ConversationWebViewWindow(
            app,
            source,
            messages,
            process_factory=lambda **kwargs: FakeProcess(),
            pipe_factory=lambda: (FakePipe(), FakePipe()), background_restore=False,
        )

    monkeypatch.setattr(gui, "ConversationWebViewWindow", fake_webview_window)
    # 避免启动后的自动加载与轮询干扰测试；测试中显式驱动 _poll_queue。
    monkeypatch.setattr(gui.ChatSorterApp, "after", lambda *args, **kwargs: None)
    monkeypatch.setattr(gui.threading, "Thread", _ImmediateThread)
    instance = gui.ChatSorterApp()
    instance.withdraw()
    yield instance
    instance.destroy()


def _load_one_message(app, tmp_path: Path) -> None:
    root = tmp_path / "素材"
    root.mkdir()
    source = tmp_path / "文件传输助手.txt"
    source.write_text(SOURCE_TEXT, encoding="utf-8")
    app.src_var.set(str(source))
    app.root_var.set(str(root))
    assert app._load_data()


def test_main_analysis_button_uses_classification_label(app):
    assert str(app.analyze_btn.cget("text")) == "分类分析"


def test_source_combobox_persists_history_across_restart(app, tmp_path):
    _load_one_message(app, tmp_path)
    source = str(tmp_path / "文件传输助手.txt")
    assert gui.load_llm_config()["source_history"] == [source]
    assert app._load_data()  # 重复加载不重复记录
    assert gui.load_llm_config()["source_history"] == [source]

    older = str(tmp_path / "较早的会话.txt")
    app._remember_source(older)
    assert gui.load_llm_config()["source_history"] == [older, source]

    restarted = gui.ChatSorterApp()
    restarted.withdraw()
    try:
        assert isinstance(restarted.src_combo, tk.ttk.Combobox)
        assert list(restarted.src_combo.cget("values")) == [older, source]
        restarted.src_combo.current(1)
        restarted.src_combo.event_generate("<<ComboboxSelected>>")
        assert restarted.src_var.get() == source
    finally:
        restarted.destroy()


def test_invalid_source_is_not_added_to_history(app, tmp_path, monkeypatch):
    app.src_var.set(str(tmp_path / "不存在.txt"))
    monkeypatch.setattr(tk.messagebox, "showerror", lambda *args, **kwargs: None)
    assert not app._load_data()
    assert "source_history" not in gui.load_llm_config()


def _detail_window(app) -> tk.Toplevel:
    app._show_detail("0")
    return next(child for child in app.winfo_children() if isinstance(child, tk.Toplevel))


def _widgets(parent):
    for child in parent.winfo_children():
        yield child
        yield from _widgets(child)


def _viewpoint_frame(win):
    return next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.LabelFrame) and "核心观点" in str(child.cget("text"))
    )


def _viewpoint_visible_text(win) -> str:
    parts = []
    for child in _widgets(_viewpoint_frame(win)):
        if isinstance(child, tk.Text):
            parts.append(child.get("1.0", "end-1c"))
        elif isinstance(child, tk.ttk.Label):
            parts.append(str(child.cget("text")))
    return "\n".join(parts)


def _analysis_buttons(win) -> list[tk.ttk.Button]:
    return [
        child for child in _widgets(_viewpoint_frame(win))
        if isinstance(child, tk.ttk.Button)
        and ("U深搜批判分析" in str(child.cget("text")) or "重新分析" in str(child.cget("text")))
    ]


def _message_content_box(win) -> tk.Text:
    viewpoint_widgets = set(_widgets(_viewpoint_frame(win)))
    return next(
        child for child in _widgets(win)
        if isinstance(child, tk.Text) and child not in viewpoint_widgets
    )


def _extract_button(win) -> tk.ttk.Button:
    return next(
        child for child in _widgets(_viewpoint_frame(win))
        if isinstance(child, tk.ttk.Button) and "提取观点" in str(child.cget("text"))
    )


def test_detail_shows_cached_viewpoint_without_calling_llm(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 先完成复习计划。"

    def unexpected_call(*args, **kwargs):
        raise AssertionError("打开详情不应自动调用 LLM")

    monkeypatch.setattr(core, "openai_chat_call", unexpected_call)
    win = _detail_window(app)

    assert "1. 先完成复习计划。" in _viewpoint_visible_text(win)
    assert str(_extract_button(win).cget("text")) == "重新提取观点"


def test_extract_is_manual_persistent_and_immediate_on_reopen(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    calls = []

    def fake_call(base_url, api_key, model, messages):
        calls.append(messages)
        assert CONTENT in messages[1]["content"]
        return "1. 先完成数学作业。\n2. 再练习英语。"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _detail_window(app)
    assert calls == []
    assert "尚未提取观点" in _viewpoint_visible_text(win)

    _extract_button(win).invoke()
    app._poll_queue()

    assert len(calls) == 1
    assert "先完成数学作业" in _viewpoint_visible_text(win)
    saved = core.load_cache_data(gui.CACHE_PATH)["msg_viewpoints"]
    assert saved[core.viewpoint_key(app.assignments[0]["message"])].startswith("1. 先完成数学作业")

    win.destroy()
    assert app._load_data()  # 模拟重启后重新加载：观点从磁盘缓存恢复
    reopened = _detail_window(app)
    assert "先完成数学作业" in _viewpoint_visible_text(reopened)
    assert len(calls) == 1


def test_extract_failure_keeps_previous_viewpoint(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    key = core.viewpoint_key(msg)
    app._msg_viewpoints[key] = "1. 原来的观点。"
    app._save_cache_file()

    def failing_call(*args, **kwargs):
        raise RuntimeError("模拟网络失败")

    monkeypatch.setattr(core, "openai_chat_call", failing_call)
    app.key_var.set("test-key")
    win = _detail_window(app)
    _extract_button(win).invoke()
    app._poll_queue()

    assert "1. 原来的观点。" in _viewpoint_visible_text(win)
    assert app._msg_viewpoints[key] == "1. 原来的观点。"
    assert core.load_cache_data(gui.CACHE_PATH)["msg_viewpoints"][key] == "1. 原来的观点。"
    assert str(_extract_button(win).cget("state")) == "normal"


def test_extract_uses_currently_edited_content(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    old_key = core.viewpoint_key(msg)
    app._msg_viewpoints[old_key] = "1. 旧内容观点。"
    corrected = CONTENT.replace("数学", "语文")
    seen = []

    def fake_call(base_url, api_key, model, messages):
        seen.append(messages[1]["content"])
        return "1. 新内容观点。"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _detail_window(app)
    content_box = _message_content_box(win)
    content_box.delete("1.0", "end-1c")
    content_box.insert("1.0", corrected)
    _extract_button(win).invoke()
    app._poll_queue()

    assert seen == [corrected]
    assert msg.content == corrected
    assert "1. 新内容观点。" in _viewpoint_visible_text(win)
    assert core.viewpoint_key(msg) != old_key
    assert core.load_cache_data(gui.CACHE_PATH)["msg_viewpoints"][core.viewpoint_key(msg)] == "1. 新内容观点。"


def test_detail_shows_cached_viewpoint_analysis_without_network_calls(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 观点一\n2. 观点二"
    key = core.viewpoint_analysis_key(msg, "观点一")
    app._msg_viewpoint_analyses[key] = {
        "viewpoint": "观点一",
        "report": "结论：部分得到支持。",
        "sources": [{"title": "证据标题", "url": "https://example.com", "snippet": "证据摘要"}],
        "created_at": "2026-12-01T10:00:00",
    }
    app._save_cache_file()

    def unexpected_call(*args, **kwargs):
        raise AssertionError("打开详情不应自动发起搜索或 LLM 请求")

    monkeypatch.setattr(core, "unifuncs_web_search", unexpected_call)
    monkeypatch.setattr(core, "openai_chat_call", unexpected_call)
    win = _detail_window(app)

    visible = _viewpoint_visible_text(win)
    assert "观点一" in visible and "观点二" in visible
    assert "结论：部分得到支持。" in visible
    assert "证据标题" in visible
    buttons = _analysis_buttons(win)
    assert len(buttons) == 2
    assert str(buttons[0].cget("text")) == "重新分析"
    assert str(buttons[1].cget("text")) == "U深搜批判分析"


def test_detail_info_stays_in_left_column_so_content_starts_at_top(app, tmp_path):
    _load_one_message(app, tmp_path)
    win = _detail_window(app)
    info = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.Label) and str(child.cget("text")).startswith("时间:")
    )
    people_frame = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.LabelFrame) and "涉及人物" in str(child.cget("text"))
    )
    content = _message_content_box(win)
    assert info.master is people_frame.master
    assert content.frame.master.pack_slaves()[0].cget("text").startswith("消息内容")


def test_detail_message_content_is_packed_at_top_before_viewpoints(app, tmp_path):
    _load_one_message(app, tmp_path)
    win = _detail_window(app)
    win.update_idletasks()
    content = _message_content_box(win)
    assert content.frame.winfo_manager() == "pack"
    packed = content.frame.master.pack_slaves()
    assert packed.index(content.frame) < packed.index(_viewpoint_frame(win))
    assert content.frame.pack_info()["side"] == "top"


def test_detail_adds_custom_tag_and_reuses_it_after_restart(app, tmp_path):
    _load_one_message(app, tmp_path)
    win = _detail_window(app)
    tag_frame = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.LabelFrame) and "消息标记" in str(child.cget("text"))
    )
    tag_entry = next(child for child in _widgets(tag_frame) if isinstance(child, tk.ttk.Entry))
    tag_entry.insert(0, "待跟进")
    add_button = next(
        child for child in _widgets(tag_frame)
        if isinstance(child, tk.ttk.Button) and str(child.cget("text")) == "添加"
    )
    add_button.invoke()
    assert any(
        isinstance(child, tk.ttk.Button) and "✓ 待跟进" in str(child.cget("text"))
        for child in _widgets(tag_frame)
    )
    tag_entry.delete(0, "end")
    tag_entry.insert(0, "待跟进")
    add_button.invoke()
    assert app._custom_message_tags == ["待跟进"]

    save_button = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.Button) and str(child.cget("text")) == "保存并关闭"
    )
    save_button.invoke()
    assert app.assignments[0]["message"].tags == ["待跟进"]
    assert core.load_cache_data(gui.CACHE_PATH)["custom_message_tags"] == ["待跟进"]

    assert app._load_data()
    reopened = _detail_window(app)
    tag_frame = next(
        child for child in _widgets(reopened)
        if isinstance(child, tk.ttk.LabelFrame) and "消息标记" in str(child.cget("text"))
    )
    assert any(
        isinstance(child, tk.ttk.Button) and "✓ 待跟进" in str(child.cget("text"))
        for child in _widgets(tag_frame)
    )
    assert app.assignments[0]["message"].tags == ["待跟进"]


def test_detail_rejects_invalid_custom_tag(app, tmp_path):
    _load_one_message(app, tmp_path)
    win = _detail_window(app)
    tag_frame = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.LabelFrame) and "消息标记" in str(child.cget("text"))
    )
    tag_entry = next(child for child in _widgets(tag_frame) if isinstance(child, tk.ttk.Entry))
    add_button = next(
        child for child in _widgets(tag_frame)
        if isinstance(child, tk.ttk.Button) and str(child.cget("text")) == "添加"
    )
    for invalid in ("非法、类别", " "):
        tag_entry.delete(0, "end")
        tag_entry.insert(0, invalid)
        add_button.invoke()
        assert app._custom_message_tags == []


def test_analysis_button_searches_only_selected_viewpoint_and_persists(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 观点一\n2. 观点二"
    searches = []
    llm_calls = []

    def fake_search(query, api_key):
        searches.append((query, api_key))
        return [{"title": "证据标题", "url": "https://example.com", "snippet": "证据摘要"}]

    def fake_call(base_url, api_key, model, messages):
        llm_calls.append(messages)
        return "结论：证据不足。"

    monkeypatch.setattr(core, "unifuncs_web_search", fake_search)
    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("unifuncs-key")
    win = _detail_window(app)
    assert searches == [] and llm_calls == []

    _analysis_buttons(win)[1].invoke()
    app._poll_queue()

    assert searches == [("观点二", "unifuncs-key")]
    assert len(llm_calls) == 1
    assert "观点二" in llm_calls[0][-1]["content"]
    assert "证据标题" in llm_calls[0][-1]["content"]
    assert "结论：证据不足。" in _viewpoint_visible_text(win)
    key = core.viewpoint_analysis_key(msg, "观点二")
    assert core.load_cache_data(gui.CACHE_PATH)["msg_viewpoint_analyses"][key]["report"] == "结论：证据不足。"

    win.destroy()
    assert app._load_data()
    reopened = _detail_window(app)
    assert "结论：证据不足。" in _viewpoint_visible_text(reopened)
    assert searches == [("观点二", "unifuncs-key")]
    assert len(llm_calls) == 1


def test_analysis_failure_keeps_previous_report(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 观点一"
    key = core.viewpoint_analysis_key(msg, "观点一")
    app._msg_viewpoint_analyses[key] = {
        "viewpoint": "观点一",
        "report": "结论：原来的报告。",
        "sources": [],
        "created_at": "2026-12-01T10:00:00",
    }
    app._save_cache_file()

    def failing_search(*args, **kwargs):
        raise RuntimeError("模拟搜索失败")

    monkeypatch.setattr(core, "unifuncs_web_search", failing_search)
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("unifuncs-key")
    win = _detail_window(app)
    _analysis_buttons(win)[0].invoke()
    app._poll_queue()

    assert "结论：原来的报告。" in _viewpoint_visible_text(win)
    assert core.load_cache_data(gui.CACHE_PATH)["msg_viewpoint_analyses"][key]["report"] == "结论：原来的报告。"
    assert str(_analysis_buttons(win)[0].cget("state")) == "normal"


def test_analysis_does_not_use_stale_viewpoint_after_content_edit(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 旧内容观点"
    searches = []

    def fake_search(query, api_key):
        searches.append(query)
        return []

    monkeypatch.setattr(core, "unifuncs_web_search", fake_search)
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("unifuncs-key")
    win = _detail_window(app)
    content_box = _message_content_box(win)
    content_box.delete("1.0", "end-1c")
    content_box.insert("1.0", CONTENT.replace("数学", "语文"))
    _analysis_buttons(win)[0].invoke()
    app._poll_queue()

    assert searches == []
    assert "请先重新提取观点" in _viewpoint_visible_text(win)
    assert _analysis_buttons(win) == []


# ---------- 会话整体观点 ----------


def _conversation_button(app) -> tk.ttk.Button:
    return next(
        child for child in _widgets(app)
        if isinstance(child, tk.ttk.Button) and "会话观点分析" in str(child.cget("text"))
    )


def _conversation_window(app):
    _conversation_button(app).invoke()
    return app._conversation_window


def _conversation_text(win) -> str:
    return json.dumps(win.state(), ensure_ascii=False)


def _load_three_messages(app, tmp_path: Path) -> Path:
    root = tmp_path / "素材"
    root.mkdir()
    source = tmp_path / "文件传输助手.txt"
    source.write_text(
        SOURCE_TEXT
        + "[2026-07-22 20:20:00] 余井(wxid_demo): 第二条消息讨论另一种完全不同的家庭计划。\n"
        + "[2026-07-22 20:30:00] 余井(wxid_demo): 第三条消息讨论最新的旅行安排和预算。\n",
        encoding="utf-8",
    )
    app.src_var.set(str(source))
    app.root_var.set(str(root))
    assert app._load_data()
    return source


def test_conversation_window_shows_limit_selector_defaulting_to_all(app, tmp_path):
    _load_three_messages(app, tmp_path)
    win = _conversation_window(app)
    state = win.state()
    assert state["limit"] == 0
    assert state["selected"] == state["total"] == 3
    assert state["scope_text"] == "全部"
    assert "全部" in _conversation_text(win)


def test_conversation_viewpoint_count_defaults_to_one_and_controls_prompt_cache(app, tmp_path, monkeypatch):
    source = _load_three_messages(app, tmp_path)
    prompts = []

    def fake_call(base_url, api_key, model, messages):
        prompts.append(messages[0]["content"])
        return "1. 关于家庭规划的完整观点"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _conversation_window(app)
    assert win.state()["viewpoint_count"] == 1
    win.handle_action("set_scope", {"limit": 0, "viewpoint_count": 2})
    assert win.state()["viewpoint_count"] == 2
    win.handle_action("extract", {})
    app._poll_queue()

    assert "最多 2 个" in prompts[0]
    key = core.conversation_viewpoint_key(
        str(source), app._conversation_messages(), viewpoint_count=2,
    )
    assert core.load_cache_data(gui.CACHE_PATH)["conversation_viewpoints"][key]["viewpoints"]
    one_key = core.conversation_viewpoint_key(str(source), app._conversation_messages())
    assert one_key != key


def test_conversation_extraction_uses_latest_selected_messages(app, tmp_path, monkeypatch):
    source = _load_three_messages(app, tmp_path)
    calls = []

    def fake_call(base_url, api_key, model, messages):
        calls.append(messages[-1]["content"])
        return "1. 最新消息的观点"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _conversation_window(app)
    win.handle_action("set_scope", {"limit": 2, "viewpoint_count": 1})
    win.handle_action("extract", {})
    app._poll_queue()

    prompt = calls[0]
    assert CONTENT not in prompt
    assert "第二条消息" in prompt and "第三条消息" in prompt
    assert "最近 2 条" in _conversation_text(win)
    key = core.conversation_viewpoint_key(str(source), [item["message"] for item in app.assignments[1:]])
    assert core.load_cache_data(gui.CACHE_PATH)["conversation_viewpoints"][key]["viewpoints"] == "1. 最新消息的观点"


def test_conversation_analysis_uses_latest_selected_messages(app, tmp_path, monkeypatch):
    source = _load_three_messages(app, tmp_path)
    key = core.conversation_viewpoint_key(str(source), [item["message"] for item in app.assignments[2:]])
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. 最新消息的观点", "analyses": {}, "created_at": "",
    }
    llm_prompts = []

    def fake_call(base_url, api_key, model, messages):
        llm_prompts.append(messages[-1]["content"])
        return "结论：证据不足。"

    monkeypatch.setattr(core, "unifuncs_web_search", lambda *_args: [])
    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("search-key")
    win = _conversation_window(app)
    win.handle_action("set_scope", {"limit": 1, "viewpoint_count": 1})
    assert "最新消息的观点" in _conversation_text(win)
    point = win.state()["cards"][0]["point"]
    win.handle_action("analyze", {"point": point})
    app._poll_queue()

    assert "第三条消息" in llm_prompts[0]
    assert "第二条消息" not in llm_prompts[0]
    assert CONTENT not in llm_prompts[0]
    assert "结论：证据不足。" in win.state()["cards"][0]["report_html"]


def test_conversation_history_restores_last_scope_after_restart(app, tmp_path, monkeypatch):
    source = _load_three_messages(app, tmp_path)

    def fake_call(base_url, api_key, model, messages):
        return "1. 上次保存的完整观点"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _conversation_window(app)
    win.handle_action("set_scope", {"limit": 2, "viewpoint_count": 2})
    win.handle_action("extract", {})
    app._poll_queue()
    win.close()

    restarted = gui.ChatSorterApp()
    restarted.withdraw()
    try:
        restarted.src_var.set(str(source))
        restarted.root_var.set(str(tmp_path / "素材"))
        assert restarted._load_data()
        restored = _conversation_window(restarted)
        assert restored.state()["limit"] == 2
        assert restored.state()["viewpoint_count"] == 2
        assert "上次保存的完整观点" in _conversation_text(restored)
    finally:
        restarted.destroy()


def test_conversation_history_restores_legacy_record_without_scope_metadata(app, tmp_path):
    source = _load_three_messages(app, tmp_path)
    key = core.conversation_viewpoint_key(
        str(source), [item["message"] for item in app.assignments[1:]], viewpoint_count=2,
    )
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. 旧版本保存的观点", "analyses": {}, "created_at": "",
    }
    app._save_cache_file()

    restarted = gui.ChatSorterApp()
    restarted.withdraw()
    try:
        restarted.src_var.set(str(source))
        restarted.root_var.set(str(tmp_path / "素材"))
        assert restarted._load_data()
        restored = _conversation_window(restarted)
        assert restored.state()["limit"] == 2
        assert restored.state()["viewpoint_count"] == 2
        assert "旧版本保存的观点" in _conversation_text(restored)
    finally:
        restarted.destroy()


def test_conversation_long_viewpoint_is_complete_in_state_and_html(app, tmp_path):
    _load_one_message(app, tmp_path)
    point = "完整观点：" + "家庭支持需要尊重患者意愿并关注照护者的承受能力，" * 8
    key = core.conversation_viewpoint_key(
        str(tmp_path / "文件传输助手.txt"), [app.assignments[0]["message"]],
    )
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. " + point, "analyses": {}, "created_at": "",
    }
    win = _conversation_window(app)
    state = win.state()
    assert len(state["cards"]) == 1
    assert state["cards"][0]["point"] == point
    assert point in render_html(state)


def test_conversation_markdown_report_is_rendered_as_html(app, tmp_path):
    _load_one_message(app, tmp_path)
    point = "家庭支持需要尊重患者意愿。"
    report = (
        "## 分析结论\n\n"
        "这是一段**重要依据**，包含*条件限制*和`关键概念`。\n\n"
        "> 证据并不充分。\n\n"
        "- 第一条依据\n"
        "- 第二条依据\n\n"
        "1. 核对原始来源\n"
        "2. 咨询专业人士\n\n"
        "[参考来源](https://example.com)\n\n"
        "```text\n证据原文\n```\n\n"
        "---"
    )
    key = core.conversation_viewpoint_key(
        str(tmp_path / "文件传输助手.txt"), [app.assignments[0]["message"]],
    )
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. " + point,
        "analyses": {point: {"viewpoint": point, "report": report, "sources": []}},
        "created_at": "",
    }
    win = _conversation_window(app)
    report_html = win.state()["cards"][0]["report_html"]
    assert "**" not in report_html and "```" not in report_html
    assert "重要依据" in report_html and "条件限制" in report_html and "关键概念" in report_html
    assert "<li>第一条依据</li>" in report_html
    assert "<li>核对原始来源</li>" in report_html
    for tag in ("h2", "strong", "em", "code", "blockquote", "li", "a", "pre", "hr"):
        assert f"<{tag}" in report_html


def test_conversation_window_does_not_call_llm_automatically(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    calls = []

    def unexpected_call(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("打开会话观点窗口不应自动调用 LLM")

    monkeypatch.setattr(core, "openai_chat_call", unexpected_call)
    win = _conversation_window(app)
    state = win.state()
    assert calls == []
    assert state["cards"] == []
    assert state["busy"] is False
    assert "尚未提取会话观点" in render_html(state)


def test_conversation_extraction_excludes_discarded_and_persists(app, tmp_path, monkeypatch):
    root = tmp_path / "素材"
    root.mkdir()
    source = tmp_path / "文件传输助手.txt"
    source.write_text(
        SOURCE_TEXT + "[2026-07-22 20:20:00] 余井(wxid_demo): 这是已经废弃不应进入会话分析的消息。\n",
        encoding="utf-8",
    )
    app.src_var.set(str(source))
    app.root_var.set(str(root))
    assert app._load_data()
    app.assignments[1]["discarded"] = True
    calls = []

    def fake_call(base_url, api_key, model, messages):
        calls.append(messages)
        return "1. 会话整体观点一\n2. 会话整体观点二"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _conversation_window(app)
    win.handle_action("extract", {})
    app._poll_queue()

    assert len(calls) == 1
    assert CONTENT in calls[0][-1]["content"]
    assert "已经废弃" not in calls[0][-1]["content"]
    assert "会话整体观点一" in _conversation_text(win)
    key = core.conversation_viewpoint_key(str(source), [app.assignments[0]["message"]])
    assert core.load_cache_data(gui.CACHE_PATH)["conversation_viewpoints"][key]["viewpoints"].startswith("1. 会话整体观点一")

    win.close()
    reopened = _conversation_window(app)
    assert "会话整体观点一" in _conversation_text(reopened)
    assert len(calls) == 1


def test_conversation_analysis_searches_selected_viewpoint_and_persists(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    app._conversation_viewpoints[core.conversation_viewpoint_key(
        str(tmp_path / "文件传输助手.txt"), [app.assignments[0]["message"]]
    )] = {
        "viewpoints": "1. 整体观点一\n2. 整体观点二", "analyses": {}, "created_at": "",
    }
    searches = []

    def fake_search(query, api_key):
        searches.append(query)
        return [{"title": "会话证据", "url": "https://example.com", "snippet": "证据摘要"}]

    def fake_call(base_url, api_key, model, messages):
        assert CONTENT in messages[-1]["content"]
        return "结论：会话观点得到部分支持。"

    monkeypatch.setattr(core, "unifuncs_web_search", fake_search)
    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("search-key")
    win = _conversation_window(app)
    assert searches == []
    point = win.state()["cards"][1]["point"]
    win.handle_action("analyze", {"point": point})
    app._poll_queue()

    assert searches == ["整体观点二"]
    assert "结论：会话观点得到部分支持。" in _conversation_text(win)
    key = core.conversation_viewpoint_key(str(tmp_path / "文件传输助手.txt"), [app.assignments[0]["message"]])
    saved = core.load_cache_data(gui.CACHE_PATH)["conversation_viewpoints"][key]
    assert saved["analyses"]["整体观点二"]["report"] == "结论：会话观点得到部分支持。"
    assert win.state()["cards"][1]["sources"][0]["title"] == "会话证据"


def test_conversation_extraction_failure_keeps_previous_result(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    key = core.conversation_viewpoint_key(
        str(tmp_path / "文件传输助手.txt"), [app.assignments[0]["message"]]
    )
    app._conversation_viewpoints[key] = {
        "viewpoints": "1. 原来的会话观点", "analyses": {}, "created_at": "",
    }
    app._save_cache_file()

    monkeypatch.setattr(core, "openai_chat_call", lambda *_args: (_ for _ in ()).throw(RuntimeError("模拟失败")))
    app.key_var.set("test-key")
    win = _conversation_window(app)
    win.handle_action("extract", {})
    app._poll_queue()

    state = win.state()
    assert "原来的会话观点" in _conversation_text(win)
    assert "模拟失败" in state["error"]
    assert state["busy"] is False
    assert core.load_cache_data(gui.CACHE_PATH)["conversation_viewpoints"][key]["viewpoints"] == "1. 原来的会话观点"


def _row_value(app, index: int, row: str = "0") -> str:
    return str(app.tree.item(row, "values")[index])


def test_home_row_shows_viewpoint_and_analysis_progress_from_cache(app, tmp_path):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    assert _row_value(app, 5) == "观点：未提取；批判分析：—"

    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 观点一\n2. 观点二"
    app._msg_viewpoint_analyses[core.viewpoint_analysis_key(msg, "观点一")] = {
        "viewpoint": "观点一", "report": "报告一", "sources": [], "created_at": "",
    }
    app._save_cache_file()
    assert app._load_data()
    assert _row_value(app, 5) == "观点：已提取；批判分析：部分分析 1/2"

    app._msg_viewpoint_analyses[core.viewpoint_analysis_key(msg, "观点二")] = {
        "viewpoint": "观点二", "report": "报告二", "sources": [], "created_at": "",
    }
    app._save_cache_file()
    assert app._load_data()
    assert _row_value(app, 5) == "观点：已提取；批判分析：全部分析 2/2"


def test_home_row_refreshes_immediately_after_viewpoint_extraction(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)

    def fake_call(*args, **kwargs):
        return "1. 观点一\n2. 观点二"

    monkeypatch.setattr(core, "openai_chat_call", fake_call)
    app.key_var.set("test-key")
    win = _detail_window(app)
    _extract_button(win).invoke()
    app._poll_queue()

    assert _row_value(app, 5) == "观点：已提取；批判分析：未分析"


def test_home_row_refreshes_immediately_after_viewpoint_analysis(app, tmp_path, monkeypatch):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 观点一\n2. 观点二"

    monkeypatch.setattr(core, "unifuncs_web_search", lambda *_args: [])
    monkeypatch.setattr(core, "openai_chat_call", lambda *_args: "结论：证据不足。")
    app.key_var.set("llm-key")
    app.unifuncs_key_var.set("unifuncs-key")
    win = _detail_window(app)
    _analysis_buttons(win)[0].invoke()
    app._poll_queue()

    assert _row_value(app, 5) == "观点：已提取；批判分析：部分分析 1/2"


def test_home_row_status_resets_after_message_content_changes(app, tmp_path):
    _load_one_message(app, tmp_path)
    msg = app.assignments[0]["message"]
    app._msg_viewpoints[core.viewpoint_key(msg)] = "1. 旧观点"
    app._msg_viewpoint_analyses[core.viewpoint_analysis_key(msg, "旧观点")] = {
        "viewpoint": "旧观点", "report": "旧报告", "sources": [], "created_at": "",
    }
    app._save_cache_file()
    assert app._load_data()
    assert "全部分析 1/1" in _row_value(app, 5)

    win = _detail_window(app)
    content_box = _message_content_box(win)
    content_box.delete("1.0", "end-1c")
    content_box.insert("1.0", CONTENT.replace("数学", "语文"))
    save_button = next(
        child for child in _widgets(win)
        if isinstance(child, tk.ttk.Button) and str(child.cget("text")) == "保存并关闭"
    )
    save_button.invoke()

    assert _row_value(app, 5) == "观点：未提取；批判分析：—"
