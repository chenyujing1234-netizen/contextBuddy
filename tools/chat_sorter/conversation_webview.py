"""会话观点分析的 WebView 页面与 Tk 桥接控制器。

Tk 保持主线程；HTML 页面运行在独立 spawn 子进程中，两端通过 Pipe 交换
JSON 消息。LLM 仍在 Tk 应用现有的后台线程中执行，结果沿原队列回到主线程。
"""

from __future__ import annotations

import hashlib
import html
import json
import multiprocessing
import re
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

import chat_sorter_core as core


def _safe_url(url: str) -> str:
    return url if re.match(r"^https?://", str(url or ""), re.IGNORECASE) else ""


def _message_selection_keys(messages: list) -> list[str]:
    """消息稳定键加重复序号，保证内容相同的相邻消息也能单独勾选。"""
    occurrences = {}
    keys = []
    for msg in messages:
        base = core.message_key(msg)
        occurrence = occurrences.get(base, 0)
        occurrences[base] = occurrence + 1
        keys.append(f"{base}#{occurrence}")
    return keys


def _find_legacy_scopes(source: str, messages: list, legacy: dict) -> list[tuple]:
    """预编码消息后扫描旧缓存键，避免为每个范围重复序列化全部消息。"""
    if not legacy:
        return []
    targets = set(legacy)
    matched = {}
    items = [
        json.dumps(f"{core.message_key(msg)}|{msg.content}", ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
        for msg in messages
    ]
    for count in range(1, 11):
        prefix = json.dumps([str(source), str(count)], ensure_ascii=False,
                            separators=(",", ":"))[:-1] + ","
        prefix = prefix.encode("utf-8")
        for limit in range(1, len(items)):
            key = hashlib.sha1(prefix + b",".join(items[-limit:]) + b"]").hexdigest()
            record = legacy.get(key)
            if record is not None:
                created = str(record.get("created_at") or "")
                if key not in matched or created > matched[key][0]:
                    matched[key] = (created, "recent", limit, count, [])
        key = hashlib.sha1(prefix + b",".join(items) + b"]").hexdigest()
        record = legacy.get(key)
        if record is not None:
            created = str(record.get("created_at") or "")
            if key not in matched or created > matched[key][0]:
                matched[key] = (created, "recent", 0, count, [])
        if len(matched) == len(targets):
            break
    return list(matched.values())


def _inline_markdown(text: str) -> str:
    pattern = re.compile(r"(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]\n]+\]\([^)\s]+\)|\*[^*\n]+\*)")
    parts = []
    cursor = 0
    for match in pattern.finditer(text):
        parts.append(html.escape(text[cursor:match.start()]))
        token = match.group(0)
        if token.startswith("**"):
            parts.append(f"<strong>{html.escape(token[2:-2])}</strong>")
        elif token.startswith("`"):
            parts.append(f"<code>{html.escape(token[1:-1])}</code>")
        elif token.startswith("["):
            label, url = re.match(r"\[([^\]]+)\]\(([^)]+)\)", token).groups()
            if _safe_url(url):
                parts.append(f'<a href="{html.escape(url, quote=True)}" target="_blank" '
                             f'rel="noreferrer">{html.escape(label)}</a>')
            else:
                parts.append(html.escape(label))
        else:
            parts.append(f"<em>{html.escape(token[1:-1])}</em>")
        cursor = match.end()
    parts.append(html.escape(text[cursor:]))
    return "".join(parts)


def render_markdown(markdown: str) -> str:
    """将常用 Markdown 转为安全 HTML；所有原文与链接属性先转义。"""
    lines = str(markdown or "").replace("\r\n", "\n").split("\n")
    out = []
    paragraph = []
    list_items = []
    index = 0

    def flush_paragraph():
        if paragraph:
            out.append("<p>" + _inline_markdown("\n".join(paragraph)) + "</p>")
            paragraph.clear()

    def flush_list():
        if list_items:
            out.append("<ul>" + "".join(f"<li>{_inline_markdown(item)}</li>" for item in list_items) + "</ul>")
            list_items.clear()

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("```"):
            flush_paragraph()
            flush_list()
            index += 1
            code = []
            while index < len(lines) and not lines[index].strip().startswith("```"):
                code.append(lines[index])
                index += 1
            out.append("<pre><code>" + html.escape("\n".join(code)) + "</code></pre>")
            index += 1
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        bullet = re.match(r"^[-*+]\s+(.+)$", stripped)
        ordered = re.match(r"^(\d+)[.)]\s+(.+)$", stripped)
        if not stripped:
            flush_paragraph()
            flush_list()
        elif heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            out.append(f"<h{level}>{_inline_markdown(heading.group(2))}</h{level}>")
        elif stripped.startswith(">"):
            flush_paragraph()
            flush_list()
            out.append("<blockquote><p>" + _inline_markdown(stripped.lstrip("> ").strip()) + "</p></blockquote>")
        elif re.fullmatch(r"([-*_])(?:\s*\1){2,}", stripped):
            flush_paragraph()
            flush_list()
            out.append("<hr>")
        elif bullet or ordered:
            flush_paragraph()
            list_items.append(bullet.group(1) if bullet else ordered.group(2))
        else:
            flush_list()
            paragraph.append(line)
        index += 1
    flush_paragraph()
    flush_list()
    return "\n".join(out)


def build_state(*, source: str, total: int, selected: int, limit: int,
                viewpoint_count: int, key: str, record: dict, busy: bool,
                status: str, error: str, restored: bool, mode: str = "recent",
                manual_keys: list | None = None, messages: list | None = None,
                restoring: bool = False) -> dict:
    cards = []
    for index, point in enumerate(core.split_viewpoints(record.get("viewpoints", "")), start=1):
        analysis = (record.get("analyses") or {}).get(point) or {}
        sources = [
            {"title": str(item.get("title") or item.get("url") or "未命名来源"),
             "url": _safe_url(item.get("url", ""))}
            for item in analysis.get("sources") or []
        ]
        cards.append({
            "index": index,
            "point": point,
            "analyzed": bool(analysis),
            "report_html": render_markdown(analysis.get("report", "")),
            "sources": sources,
        })
    if mode == "manual":
        scope = f"手动选择 {selected} 条"
    else:
        scope = "全部" if not selected or selected == total else f"最近 {selected} 条"
    picker = [
        {"key": key, "time": msg.time_str, "sender": msg.sender_display, "content": msg.content}
        for key, msg in zip(_message_selection_keys(messages or []), messages or [])
    ]
    return {
        "source_name": Path(source).name,
        "mode": mode,
        "manual_keys": list(manual_keys or []),
        "messages": picker,
        "total": total,
        "selected": selected,
        "limit": limit,
        "viewpoint_count": viewpoint_count,
        "scope_text": scope,
        "busy": busy,
        "restoring": restoring,
        "status": status,
        "error": error,
        "restored": restored,
        "cards": cards,
        "created_at": str(record.get("created_at") or ""),
        "key": key,
    }


_PAGE = r'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>会话观点分析</title>
<style>
:root{--ink:#182c35;--muted:#6f8188;--teal:#167d77;--teal-dark:#0d625e;--mint:#e7f3ef;--paper:#fbfaf6;--line:#e3e7e3;--danger:#b3261e}
*{box-sizing:border-box}body{margin:0;background:#eef1ed;color:var(--ink);font:14px/1.65 "Microsoft YaHei UI","PingFang SC",sans-serif}.page{max-width:1180px;margin:24px auto;padding:0 20px 32px}.intro{display:flex;align-items:end;justify-content:space-between;margin-bottom:16px}.eyebrow{color:var(--teal);font-size:12px;font-weight:700;letter-spacing:2px}.intro h1{font-size:25px;margin:2px 0}.intro p{margin:0;color:var(--muted)}.badge{border:1px solid #cadbd5;background:#f8fcfa;color:var(--teal-dark);padding:6px 12px;border-radius:99px;font-size:12px}.app{background:var(--paper);border-radius:20px;box-shadow:0 12px 40px rgba(28,52,55,.08);overflow:hidden}.topbar{display:flex;align-items:center;justify-content:space-between;padding:18px 24px;border-bottom:1px solid var(--line);background:#fff;gap:12px}.brand{display:flex;align-items:center;gap:11px;font-weight:700;min-width:0}.logo{width:34px;height:34px;flex:0 0 34px;border-radius:11px;background:var(--teal);color:#fff;display:grid;place-items:center;font-size:18px}.file{color:var(--muted);font-size:12px;font-weight:400;margin-top:1px;overflow-wrap:anywhere}.primary,.secondary{border:0;border-radius:9px;padding:9px 15px;font:inherit;font-weight:600;cursor:pointer;white-space:nowrap}.primary{background:var(--teal);color:#fff}.primary:hover{background:var(--teal-dark)}.secondary{background:var(--mint);color:var(--teal-dark)}button:disabled{opacity:.5;cursor:default}.layout{display:grid;grid-template-columns:260px 1fr;min-height:560px}.sidebar{padding:22px;border-right:1px solid var(--line);background:#f6f7f2}.section-title{font-size:12px;font-weight:700;color:var(--muted);letter-spacing:1px;margin:0 0 14px}.control{margin-bottom:20px}.control label{display:block;font-size:13px;font-weight:600;margin-bottom:7px}.inputrow{display:flex;align-items:center;gap:8px}.inputrow input{width:88px;border:1px solid #d8dfda;border-radius:8px;padding:8px 10px;background:#fff;color:var(--ink);font:inherit}.inputrow span{color:var(--muted);font-size:12px}.hint{font-size:12px;color:var(--muted);margin:6px 0 0}.scope-card{border:1px solid var(--line);border-radius:11px;background:#fff;padding:13px;margin-top:26px}.scope-line{display:flex;justify-content:space-between;font-size:12px;color:var(--muted);padding:4px 0;gap:8px}.scope-line b{color:var(--ink);font-weight:600;text-align:right}.saved{margin-top:18px;color:var(--teal-dark);font-size:12px}.main{padding:24px;min-width:0}.summary{display:flex;justify-content:space-between;align-items:center;margin-bottom:17px;gap:10px}.summary h2{font-size:18px;margin:0}.summary span{color:var(--muted);font-size:12px}.status,.error{border-radius:9px;padding:9px 12px;font-size:12px;margin-bottom:16px;overflow-wrap:anywhere}.status{display:flex;align-items:center;gap:8px;background:var(--mint);border:1px solid #d2e6de;color:var(--teal-dark)}.dot{width:7px;height:7px;flex:0 0 7px;background:#299b7c;border-radius:50%}.error{background:#fff0ee;border:1px solid #f1c8c3;color:var(--danger)}.viewpoint{background:#fff;border:1px solid var(--line);border-radius:14px;margin-bottom:14px;overflow:hidden}.view-head{padding:17px 18px 13px;display:flex;gap:13px}.number{flex:0 0 28px;height:28px;border-radius:9px;background:var(--mint);color:var(--teal-dark);display:grid;place-items:center;font-weight:700;font-size:12px}.view-head h3{font-size:15px;margin:0;line-height:1.55;overflow-wrap:anywhere}.view-actions{display:flex;align-items:center;justify-content:space-between;padding:10px 18px 10px 59px;border-top:1px solid #f0f2ef;background:#fdfefc;gap:10px}.tag{font-size:11px;color:var(--muted)}.analyzed{color:var(--teal-dark);background:var(--mint);padding:3px 8px;border-radius:99px}.analysis{padding:16px 18px 18px 59px;border-top:1px solid var(--line);background:#fcfdfb;overflow-wrap:anywhere}.analysis h4{font-size:13px;margin:8px 0;color:var(--teal-dark)}analysis p,.analysis li{color:#455b63}.analysis ul,.analysis ol{padding-left:20px}.analysis pre{background:#f1f4f2;padding:12px;border-radius:8px;overflow:auto}.analysis code{color:#9c3c2e}.analysis a{color:var(--teal)}.sources{margin-top:12px;padding-top:10px;border-top:1px dashed var(--line);font-size:12px}.sources a{display:block;margin-top:4px}.source-title{color:var(--muted)}.empty{text-align:center;padding:70px 20px;color:var(--muted)}.mode-select{width:100%;border:1px solid #d8dfda;border-radius:8px;padding:8px;background:#fff;color:var(--ink);font:inherit}.picker{display:none}.picker-actions{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:8px 0}.picker-actions span{font-size:12px;color:var(--muted)}.link-button{border:0;background:none;color:var(--teal);font:inherit;font-size:12px;cursor:pointer;padding:2px}.message-list{border:1px solid var(--line);border-radius:11px;background:#fff;max-height:470px;overflow:auto}.message-item{display:flex;gap:9px;padding:10px;border-bottom:1px solid #edf0ec;cursor:pointer}.message-item:last-child{border-bottom:0}.message-item:hover{background:#f6faf8}.message-item input{margin-top:5px;accent-color:var(--teal);flex:0 0 auto}.message-copy{min-width:0}.message-meta{font-size:11px;color:var(--muted)}.message-content{font-size:12px;line-height:1.55;overflow-wrap:anywhere}.picker-empty{padding:18px;color:var(--muted);font-size:12px;text-align:center}.manual-mode .picker{display:block}.manual-mode .recent-only{display:none}@media(max-width:850px){.layout{grid-template-columns:1fr}.sidebar{border-right:0;border-bottom:1px solid var(--line)}.intro{align-items:start;gap:10px}.badge{display:none}.topbar{align-items:flex-start}.analysis,.view-actions{padding-left:18px}}
</style></head>
<body><div class="page">
<div class="intro"><div><div class="eyebrow">WECHAT INSIGHTS</div><h1>会话观点分析</h1><p>从聊天记录中提炼值得讨论的观点，再用搜索证据进行批判分析。</p></div><div class="badge">侧边栏 + 观点卡片</div></div>
<div class="app"><div class="topbar"><div class="brand"><div class="logo">◇</div><div>坐下吃喝，起来玩耍<div class="file" id="file"></div></div></div><button class="primary" id="extract">＋ 重新提取观点</button></div>
<div class="layout"><aside class="sidebar"><h2 class="section-title">分析设置</h2>
<div class="control"><label for="mode">消息范围</label><select class="mode-select" id="mode"><option value="recent">最近多少条消息</option><option value="manual">手动选择消息</option></select></div>
<div class="control recent-only"><label for="limit">分析最近多少条消息</label><div class="inputrow"><input id="limit" type="number" min="0" step="1"><span>条</span></div><p class="hint">0 表示全部未废弃消息</p></div>
<div class="control picker"><div class="picker-actions"><span id="selected-count">已选 0 条</span><div><button class="link-button" id="select-all" type="button">全选</button> / <button class="link-button" id="clear-selection" type="button">清空</button></div></div><div class="message-list" id="message-list"></div><p class="hint">仅分析勾选的消息，按原会话顺序提取观点。</p></div>
<div class="control"><label for="count">观点数量</label><div class="inputrow"><input id="count" type="number" min="1" max="10" step="1"><span>个</span></div><p class="hint">只提炼最有讨论价值的观点</p></div>
<div class="scope-card"><div class="section-title">本次范围</div><div class="scope-line"><span>有效消息</span><b id="total"></b></div><div class="scope-line"><span>分析范围</span><b id="scope"></b></div></div><div class="saved" id="restored"></div></aside>
<main class="main"><div class="summary"><h2>整体观点</h2><span id="meta"></span></div><div id="notices" aria-live="polite"></div><div id="cards"></div></main></div></div>
</div><script id="initial-state" type="application/json">__STATE__</script>
<script>
let state=JSON.parse(document.getElementById('initial-state').textContent);let sending=false;
const $=id=>document.getElementById(id);
function text(tag,value,className){const el=document.createElement(tag);el.textContent=value;if(className)el.className=className;return el;}
async function dispatch(action,payload={}){if(sending)return;sending=true;render();try{const response=await window.pywebview.api.dispatch(action,payload);if(response&&response.state){state=response.state;}}catch(e){state.error='页面通信失败：'+e;}finally{sending=false;render();}}
function renderPicker(){if(state.mode!=='manual')return;const list=$('message-list');const scroll=list.scrollTop;list.textContent='';const selected=new Set(state.manual_keys);$('selected-count').textContent='已选 '+selected.size+' 条';if(!state.messages.length){list.appendChild(text('div','没有可选择的未废弃消息。','picker-empty'));return;}for(const message of state.messages){const label=text('label','','message-item');const checkbox=document.createElement('input');checkbox.type='checkbox';checkbox.checked=selected.has(message.key);checkbox.disabled=state.busy||sending||state.restoring;checkbox.dataset.key=message.key;label.appendChild(checkbox);const copy=text('div','','message-copy');copy.appendChild(text('div',message.time+' · '+message.sender,'message-meta'));copy.appendChild(text('div',message.content,'message-content'));label.appendChild(copy);list.appendChild(label);}list.scrollTop=scroll;}
function render(){document.body.classList.toggle('busy',state.busy);document.body.classList.toggle('manual-mode',state.mode==='manual');$('mode').value=state.mode;$('mode').disabled=state.busy||sending||state.restoring;$('file').textContent=state.source_name+' · 已自动保存历史记录';$('extract').textContent=state.cards.length?'＋ 重新提取观点':'＋ 提取会话观点';$('extract').disabled=state.busy||sending||state.restoring||(state.mode==='manual'&&!state.selected);$('limit').value=state.limit;$('limit').disabled=state.busy||sending||state.restoring;$('count').value=state.viewpoint_count;$('count').disabled=state.busy||sending||state.restoring;$('total').textContent=state.total+' 条';$('scope').textContent=state.scope_text;$('select-all').disabled=state.busy||sending||state.restoring;$('clear-selection').disabled=state.busy||sending||state.restoring;renderPicker();$('restored').textContent=state.restored?'✓ 已恢复上次分析设置':'';$('meta').textContent=state.cards.length+' 个观点'+(state.created_at?' · 更新于 '+state.created_at:'');const notices=$('notices');notices.textContent='';if(state.error)notices.appendChild(text('div',state.error,'error'));const status=state.status||(state.cards.length?'观点已提取，可逐个进行 U深搜批判分析':'打开窗口不会自动请求；请选择消息范围后点击“提取会话观点”。');notices.appendChild(text('div',status,'status'));const dot=text('span','','dot');notices.lastChild.prepend(dot);const cards=$('cards');cards.textContent='';if(!state.cards.length){cards.appendChild(text('div','尚未提取会话观点。点击“提取会话观点”开始分析。','empty'));return;}for(const card of state.cards){const article=text('article','','viewpoint');const head=text('div','','view-head');head.appendChild(text('div',String(card.index).padStart(2,'0'),'number'));head.appendChild(text('h3',card.point));article.appendChild(head);const actions=text('div','','view-actions');actions.appendChild(text('span',card.analyzed?'已完成批判分析':'尚未分析','tag'+(card.analyzed?' analyzed':'')));const button=text('button',card.analyzed?'↻ 重新分析':'U深搜批判分析',card.analyzed?'secondary':'primary');button.disabled=state.busy||sending||state.restoring;button.onclick=()=>dispatch('analyze',{point:card.point});actions.appendChild(button);article.appendChild(actions);if(card.analyzed){const analysis=text('div','','analysis');const body=text('div','');body.innerHTML=card.report_html;analysis.appendChild(body);if(card.sources.length){const sources=text('div','','sources');sources.appendChild(text('div','搜索来源','source-title'));card.sources.forEach((source,i)=>{if(!source.url)return;const a=text('a','['+(i+1)+'] '+source.title+' ↗');a.href=source.url;a.target='_blank';a.rel='noreferrer';a.onclick=e=>{e.preventDefault();dispatch('open_source',{url:source.url});};sources.appendChild(a);});analysis.appendChild(sources);}article.appendChild(analysis);}cards.appendChild(article);}}
function selectedKeys(){return [...document.querySelectorAll('#message-list input:checked')].map(input=>input.dataset.key);}
$('extract').onclick=()=>dispatch('extract');$('limit').onchange=()=>dispatch('set_scope',{limit:$('limit').value,viewpoint_count:$('count').value});$('count').onchange=()=>dispatch(state.mode==='manual'?'set_selection':'set_scope',{keys:selectedKeys(),limit:$('limit').value,viewpoint_count:$('count').value});$('mode').onchange=()=>dispatch('set_mode',{mode:$('mode').value,viewpoint_count:$('count').value});$('message-list').onchange=event=>{if(event.target.matches('input[type=checkbox]'))dispatch('set_selection',{keys:selectedKeys(),viewpoint_count:$('count').value});};$('select-all').onclick=()=>dispatch('set_selection',{keys:state.messages.map(message=>message.key),viewpoint_count:$('count').value});$('clear-selection').onclick=()=>dispatch('set_selection',{keys:[],viewpoint_count:$('count').value});render();
</script></body></html>'''


def render_html(state: dict) -> str:
    encoded = json.dumps(state, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return _PAGE.replace("__STATE__", encoded)


def _run_webview(pipe) -> None:
    """子进程入口：pywebview 必须在自己的主线程启动。"""
    try:
        import webview

        class Bridge:
            def __init__(self):
                self._condition = threading.Condition()
                self._responses = {}
                self._request_id = 0

            def dispatch(self, action, payload=None):
                with self._condition:
                    self._request_id += 1
                    request_id = self._request_id
                pipe.send({"type": "request", "request_id": request_id,
                           "action": action, "payload": payload or {}})
                with self._condition:
                    answered = self._condition.wait_for(lambda: request_id in self._responses, timeout=600)
                    return self._responses.pop(request_id, {"ok": False, "error": "页面请求超时"}) if answered else {"ok": False, "error": "页面请求超时"}

            def receive(self, message):
                with self._condition:
                    self._responses[message["request_id"]] = message
                    self._condition.notify_all()

        bridge = Bridge()
        pipe.send({"type": "ready"})
        initial = pipe.recv()
        if initial.get("type") != "init":
            return
        window = webview.create_window("会话观点分析", html=render_html(initial["state"]),
                                       js_api=bridge, width=1100, height=780,
                                       min_size=(720, 560))

        def on_closed():
            try:
                pipe.send({"type": "closed"})
            except (OSError, EOFError):
                pass

        window.events.closed += on_closed

        def listen():
            while True:
                try:
                    message = pipe.recv()
                except (EOFError, OSError):
                    return
                if message.get("type") == "close":
                    window.destroy()
                    return
                if message.get("type") == "response":
                    bridge.receive(message)
                elif message.get("type") == "state":
                    encoded = json.dumps(message["state"], ensure_ascii=False).replace("<", "\\u003c")
                    window.evaluate_js(f"state={encoded};render();")

        threading.Thread(target=listen, daemon=True).start()
        webview.start()
    except Exception as exc:
        try:
            pipe.send({"type": "error", "error": str(exc)})
        except (OSError, EOFError):
            pass
    finally:
        try:
            pipe.close()
        except OSError:
            pass


class ConversationWebViewWindow:
    """WebView 控制器：维护范围、缓存和异步分析，并刷新 HTML 状态。"""

    def __init__(self, app, source: str, messages: list, *, process_factory=None,
                 pipe_factory=None, background_restore: bool = True) -> None:
        self.app = app
        self.source = source
        self._all_messages = list(messages)
        self.messages = list(messages)
        self.limit = 0
        self.mode = "recent"
        self._manual_keys: set[str] = set()
        self.viewpoint_count = 1
        self.busy = False
        self.status = ""
        self.error = ""
        self.restored = False
        self.restoring = False
        self.closed = False
        self.key = core.conversation_viewpoint_key(source, self.messages)
        legacy_pending = any(
            not record.get("source") for record in app._conversation_viewpoints.values()
        )
        self.restoring = legacy_pending and background_restore
        if not self.restoring:
            self._restore_last_scope()
        else:
            self._sync_scope()
        context = multiprocessing.get_context("spawn")
        self._pipe, child_pipe = (pipe_factory or context.Pipe)()
        if process_factory is None:
            def process_factory(**kwargs):
                process = context.Process(**kwargs)
                process.daemon = True
                return process
        self._process = process_factory(target=_run_webview, args=(child_pipe,))
        self._process.start()
        if self.restoring:
            self.status = "正在恢复上次分析记录…"
        self._send({"type": "init", "state": self.state()})
        if self.restoring:
            threading.Thread(target=self._restore_last_scope, daemon=True).start()
        self.app.after(100, self._poll_pipe)

    def _restore_last_scope(self) -> None:
        self._restore_last_scope_data()
        self._sync_scope()
        if self.restored:
            selection_keys = _message_selection_keys(self._all_messages)
            if self.mode == "manual":
                previous_messages = [
                    msg for key, msg in zip(selection_keys, self._all_messages)
                    if key in self._manual_keys
                ]
            else:
                previous_messages = self._all_messages[-self.limit:] if self.limit else self._all_messages
            previous_key = core.conversation_viewpoint_key(
                self.source, previous_messages, viewpoint_count=self.viewpoint_count
            )
            if previous_key != self.key and previous_key in self.app._conversation_viewpoints:
                self.app._conversation_viewpoints[self.key] = self.app._conversation_viewpoints[previous_key]
        self.restored = True
        self.restoring = False
        if not self.closed and hasattr(self, "_pipe"):
            self._push_state()

    def _restore_last_scope_data(self) -> None:
        records = self.app._conversation_viewpoints
        source = self.app.src_var.get().strip()

        def normalized(path):
            return str(Path(path).resolve()).casefold()

        candidates = []
        legacy = []
        for key, record in records.items():
            saved_source = record.get("source")
            if saved_source:
                if normalized(saved_source) == normalized(source):
                    limit, count = record.get("limit"), record.get("viewpoint_count")
                    if isinstance(limit, int) and isinstance(count, int):
                        mode = "manual" if record.get("mode") == "manual" else "recent"
                        keys = record.get("manual_keys") or []
                        candidates.append((record.get("created_at", ""), mode,
                                           limit, count, keys))
            else:
                legacy.append((key, record))
        if not candidates:
            candidates.extend(_find_legacy_scopes(
                source, self._all_messages, {key: record for key, record in legacy}
            ))
        if candidates:
            _created, self.mode, self.limit, self.viewpoint_count, keys = max(candidates)
            self._manual_keys = set(keys)
            self.restored = True

    @staticmethod
    def _integer(value, default, minimum, maximum=None):
        try:
            number = int(value)
        except (TypeError, ValueError):
            number = default
        number = max(minimum, number)
        return min(maximum, number) if maximum is not None else number

    def _sync_scope(self) -> None:
        self.limit = self._integer(self.limit, 0, 0)
        self.viewpoint_count = self._integer(self.viewpoint_count, 1, 1, 10)
        self.source = self.app.src_var.get().strip()
        messages = self.app._conversation_messages()
        self._all_messages = list(messages)
        selection_keys = _message_selection_keys(messages)
        self._manual_keys.intersection_update(selection_keys)
        if self.mode == "manual":
            self.messages = [msg for key, msg in zip(selection_keys, messages) if key in self._manual_keys]
        else:
            self.messages = messages[-self.limit:] if self.limit else list(messages)
        people = sorted({person for msg in self.messages for person in msg.people})
        manual_selection = [
            key for key, msg in zip(selection_keys, messages) if key in self._manual_keys
        ] if self.mode == "manual" else None
        self.key = core.conversation_viewpoint_key(
            self.source, self.messages, viewpoint_count=self.viewpoint_count,
            selection_keys=manual_selection, people=people,
        )

    def _record(self, key=None):
        return self.app._conversation_viewpoints.get(key or self.key, {
            "viewpoints": "", "analyses": {}, "created_at": "",
        })

    def state(self) -> dict:
        selected_ids = {id(msg) for msg in self.messages}
        return build_state(source=self.source, total=len(self._all_messages),
                           selected=len(self.messages), limit=self.limit,
                           viewpoint_count=self.viewpoint_count, key=self.key,
                           record=self._record(), busy=self.busy, restoring=self.restoring,
                           status=self.status,
                           error=self.error, restored=self.restored, mode=self.mode,
                           manual_keys=[key for key, msg in zip(
                               _message_selection_keys(self._all_messages), self._all_messages)
                               if id(msg) in selected_ids]
                           if self.mode == "manual" else [],
                           messages=self._all_messages)

    def _send(self, message) -> None:
        if not self.closed:
            try:
                self._pipe.send(message)
            except (OSError, EOFError):
                self.closed = True

    def _push_state(self) -> None:
        self._send({"type": "state", "state": self.state()})

    def handle_action(self, action: str, payload: dict | None = None) -> dict:
        payload = payload or {}
        try:
            if self.closed:
                raise RuntimeError("会话观点分析窗口已关闭")
            if action in ("set_scope", "set_mode", "set_selection"):
                if self.busy:
                    return self.state()
                self.viewpoint_count = self._integer(payload.get("viewpoint_count"), 1, 1, 10)
                if action == "set_scope":
                    self.limit = self._integer(payload.get("limit"), 0, 0)
                    self.mode = "recent"
                elif action == "set_mode":
                    self.mode = "manual" if payload.get("mode") == "manual" else "recent"
                else:
                    self.mode = "manual"
                    available = set(_message_selection_keys(self.app._conversation_messages()))
                    keys = payload.get("keys")
                    self._manual_keys = {key for key in keys or [] if isinstance(key, str)} & available
                self._sync_scope()
                self.error = ""
            elif action == "extract":
                self.extract()
            elif action == "analyze":
                self.analyze(str(payload.get("point") or ""))
            elif action == "open_source":
                url = _safe_url(payload.get("url", ""))
                if url:
                    webbrowser.open(url)
            elif action == "close":
                self.close()
            else:
                raise ValueError(f"未知页面操作：{action}")
        except Exception as exc:
            self.busy = False
            self.error = f"提取失败：{exc}" if action == "extract" else f"分析失败：{exc}"
        return self.state()

    def _request(self, action):
        if self.busy or self.closed or self.restoring:
            return None
        self._sync_scope()
        self.busy = True
        self.error = ""
        token = object()
        self.app._viewpoint_callbacks[token] = (
            self._on_extracted if action == "extract" else self._on_analyzed
        )
        self.status = "正在分析会话内容…" if action == "extract" else f"正在搜索并批判分析：{self._active_point}"
        self._push_state()
        return token

    def extract(self) -> None:
        if self.busy or self.closed:
            return
        if not self.messages:
            self.error = "请至少选择一条消息后再提取观点。"
            return
        token = self._request("extract")
        if token:
            self.app._start_conversation_extract(self.app._llm_config(), self.key, token,
                                                 self.messages, self.viewpoint_count)

    def analyze(self, point: str) -> None:
        if self.busy or self.closed:
            return
        if point not in core.split_viewpoints(self._record().get("viewpoints", "")):
            self.error = "会话内容或观点已变化，请先重新提取会话观点。"
            return
        self._active_point = point
        token = self._request("analyze")
        if token:
            self.app._start_conversation_analysis(self.app._llm_config(), self.key,
                                                  self.messages, point, token)

    def _on_extracted(self, key, text, error) -> None:
        self.busy = False
        if error:
            if not self.closed:
                self.status = ""
                self.error = f"提取失败：{error}"
                self._push_state()
            return
        previous = self.app._conversation_viewpoints.get(key, {})
        self.app._conversation_viewpoints[key] = {
            "viewpoints": text, "analyses": previous.get("analyses", {}),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "source": self.source, "limit": self.limit, "mode": self.mode,
            "manual_keys": self.state()["manual_keys"],
            "viewpoint_count": self.viewpoint_count,
        }
        self.app._save_cache_file()
        if not self.closed:
            self.status = f"已提取 {len(core.split_viewpoints(text))} 个整体观点，可逐个进行批判分析。"
            self._push_state()

    def _on_analyzed(self, key, analysis, error) -> None:
        self.busy = False
        if error:
            if not self.closed:
                self.status = ""
                self.error = f"分析失败：{error}"
                self._push_state()
            return
        record = self._record(key)
        record.setdefault("analyses", {})[analysis["viewpoint"]] = analysis
        self.app._save_cache_file()
        if not self.closed:
            self.status = "分析完成并已保存，下次打开会自动显示。"
            self._push_state()

    def set_progress(self, text: str) -> None:
        if not self.closed and self.busy:
            self.status = text
            self._push_state()

    def _poll_pipe(self) -> None:
        if self.closed:
            return
        try:
            while self._pipe.poll():
                message = self._pipe.recv()
                kind = message.get("type")
                if kind == "request":
                    state = self.handle_action(message.get("action"), message.get("payload"))
                    self._pipe.send({"type": "response", "request_id": message.get("request_id"),
                                     "ok": not state.get("error"), "state": state})
                elif kind == "state":
                    self._send(message)
                elif kind == "closed":
                    self.closed = True
                    return
                elif kind == "error":
                    self.error = f"WebView 启动失败：{message.get('error')}\n请确认已安装 Microsoft Edge WebView2 运行时。"
                    self.closed = True
                    return
        except (EOFError, OSError):
            self.closed = True
            return
        if not self.closed:
            self.app.after(100, self._poll_pipe)

    def is_alive(self) -> bool:
        return not self.closed and getattr(self._process, "is_alive", lambda: True)()

    def close(self) -> None:
        if self.closed:
            return
        self._send({"type": "close"})
        self.closed = True
        try:
            self._process.join(timeout=2)
            if getattr(self._process, "is_alive", lambda: False)():
                self._process.terminate()
                self._process.join(timeout=2)
        except (OSError, ValueError):
            pass
        try:
            self._pipe.close()
        except OSError:
            pass
