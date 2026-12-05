"""文件传输助手聊天记录按人分类——核心逻辑。

职责：
1. 解析微信导出的 chat_txt 会话文件（如“文件传输助手.txt”）中的消息行。
2. 扫描素材根目录（含根目录自身与递归子目录，跳过隐藏/技术目录），得到候选目录。
3. 调用 LLM（OpenAI 兼容接口）判断每条消息归属哪个目录（只做推荐，不写盘）；
   系统/附件消息（表情、文件传输记录等）自动跳过，不发给 LLM；
   用户标注的“涉及人物”会附在消息末尾一并发给 LLM 参考。
4. 用户在界面确认后，按目录分组、按时间排序、整行去重后追加写入目标 txt；
   有人物标注的消息写入时在行尾附加“（涉及人物：A、B）”。

消息行格式（由 ContextBuddy 结构化导出生成）：
    [2026-07-22 20:16:11] 余井(wxid_jzemtwvdyvml21): 消息内容
消息内容中的真实换行在导出时已展平为字面量 ``\\n``，因此一条消息只占一行。

除“涉及人物”标注外，用户还可以在详情窗口给消息打“标记”（有待确认的信息可以深挖 /
加入计划），用于后续跟进；标记随消息一起持久化，并写入目标文件行尾。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

# 消息行：[时间] 显示名(用户名): 内容
# 用户名限定为微信 ID 字符集，避免把内容里的“(xx): ”误当作发送者。
MESSAGE_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+(.+?)\(([A-Za-z0-9_\-@.]{2,64})\):\s?(.*)$"
)

# 技术性目录名（导出数据自身/公众号/群聊 ID），整棵子树跳过
_ID_NAME_RE = re.compile(r"^(wxid_|gh_)[A-Za-z0-9_-]+$|@chatroom$", re.IGNORECASE)

# 目录名命中即整棵子树不作为候选
_EXCLUDED_DIR_NAMES = {
    ".workbuddy", "structured_data", "chat_txt", "chat",
    "__pycache__", "node_modules", ".git", ".venv",
}

# 消息内容含这些标记时视为系统/附件消息，不发送给 LLM（仍可手动指定目录）
# “复制打开抖音”是抖音分享文案的固定字眼，这类推广消息自动废弃
DEFAULT_NOISE_MARKERS = (
    "<?xml", "@cdn_", "eyj", "<sysmsg", "<emoji", "<msgsource", "复制打开抖音",
)
# 当前生效的废弃关键词（界面里可编辑，通过 set_noise_markers 更新）
_noise_markers: tuple[str, ...] = DEFAULT_NOISE_MARKERS


def set_noise_markers(markers) -> None:
    """设置“内容包含即废弃”的关键词列表，完全替代默认列表（空白项自动忽略）。"""
    global _noise_markers
    _noise_markers = tuple(
        m.strip() for m in markers if isinstance(m, str) and m.strip()
    )


def is_noise_content(content: str) -> bool:
    """系统/附件消息（表情、文件传输记录、链接 XML、命中废弃关键词的文案）不发给 LLM。"""
    if not content.strip():
        return True
    low = content.lower()
    return any(marker.lower() in low for marker in _noise_markers)

# 单条消息送入 LLM 的最大字符数
_LLM_CONTENT_LIMIT = 600
# 候选目录送入 LLM 的最大条数
_LLM_DIR_LIMIT = 1000
# 写入行末尾的人物标注后缀（读取目标文件时用于还原原始行做去重）
_PEOPLE_SUFFIX_RE = re.compile(r"（涉及人物：[^）]*）$")
# 写入行末尾的消息标记后缀（同样参与去重时的原始行还原）
_TAG_SUFFIX_RE = re.compile(r"（标记：[^）]*）$")

LLM_SYSTEM_PROMPT = """你是微信聊天记录归档助手。用户给你一个候选目录列表（相对路径）和一批编号的聊天消息。
任务：为每条消息判断它最适合归档到哪个人的目录/哪个主题目录。
规则：
- 目录名多为人物（如家人、孩子、同事）或专辑主题；消息内容与某个人相关，就选对应人的目录。
- 消息末尾可能带“（涉及人物：A、B）”，这是用户标注的该消息相关人物，判断目录时优先参考。
- 只能从候选目录列表中选择，dir 字段必须与列表中的路径完全一致；没有合适目录时 dir 为空字符串。
- reason 用不超过 20 个字说明判断理由。
输出严格 JSON（不要 Markdown 代码块、不要多余文字）：
{"results":[{"index":1,"dir":"喜乐","reason":"提到孩子喜乐"}]}"""


@dataclass
class ChatMessage:
    time_str: str
    sender_display: str
    sender_username: str
    content: str
    line: str  # 消息行（内容修正后同步更新，写入目标文件时原样保留）
    original_content: str | None = None  # 源文件中的原始内容；稳定消息键与修正恢复用
    people: list[str] = field(default_factory=list)  # 用户标注的涉及人物（参与 LLM 判断与写入）
    tags: list[str] = field(default_factory=list)  # 用户打的消息标记（有待确认/加入计划，参与写入）


@dataclass
class CandidateDir:
    path: Path
    rel_display: str  # 相对根目录的显示路径；根目录自身为 "."
    depth: int


@dataclass
class ClassifyResult:
    message: ChatMessage
    candidate: CandidateDir | None = None
    reason: str = ""  # LLM 给出的判断理由；未分类时为原因说明


@dataclass
class WriteReport:
    dir_path: Path
    file_path: Path
    written: int
    skipped_existing: int
    error: str = ""


def parse_chat_txt(file_path: str | os.PathLike) -> list[ChatMessage]:
    """解析会话 txt，返回全部消息（头部元信息行自动忽略）。"""
    file_path = Path(file_path)
    text = file_path.read_text(encoding="utf-8", errors="replace")
    messages: list[ChatMessage] = []
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        match = MESSAGE_LINE_RE.match(line)
        if not match:
            continue
        messages.append(
            ChatMessage(
                time_str=match.group(1),
                sender_display=match.group(2),
                sender_username=match.group(3),
                content=match.group(4),
                line=line,
                original_content=match.group(4),
            )
        )
    return messages


# 涉及人员中固定包含的“我”（微信本人，文件传输助手消息都涉及自己）
SELF_PERSON = "我"


def ensure_self(people: list[str]) -> list[str]:
    """涉及人员固定包含“我”（放最前，去重保序）；空标注保持为空（视为未标注）。"""
    names = normalize_people(people)
    if not names:
        return []
    return [SELF_PERSON] + [p for p in names if p != SELF_PERSON]


# 消息标记类型：详情窗口里给消息打标，用于后续跟进（深挖/排期）
TAG_DIG_DEEPER = "有待确认的信息可以深挖"
TAG_ADD_PLAN = "加入计划"
MESSAGE_TAGS = (TAG_DIG_DEEPER, TAG_ADD_PLAN)


def normalize_custom_message_tags(tags) -> list[str]:
    """自定义类别规整：去重保序，过滤内置类别、超长名称及会破坏标注格式的字符。"""
    if not isinstance(tags, (list, tuple)):
        return []
    result = []
    for value in tags:
        tag = str(value).strip()
        if (not tag or len(tag) > 20 or tag in MESSAGE_TAGS or tag in result
                or re.search(r"[、；，\r\n（）]", tag)):
            continue
        result.append(tag)
    return result


def message_tag_types(custom_tags=None) -> list[str]:
    return [*MESSAGE_TAGS, *normalize_custom_message_tags(custom_tags)]


def normalize_tags(tags, custom_tags=None) -> list[str]:
    """标记列表规整：只保留内置和已登记的自定义类型，按类别列表顺序去重保序。"""
    picked = {str(t).strip() for t in tags or [] if str(t).strip()}
    return [t for t in message_tag_types(custom_tags) if t in picked]


# 汉字（CJK 统一表意文字基本区，不含中文标点）
_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")


def chinese_char_count(text: str) -> int:
    """统计文本中的汉字个数（标点、字母、数字均不计）。"""
    return len(_CHINESE_RE.findall(text or ""))


def scan_candidate_dirs(
    root: str | os.PathLike, max_depth: int | None = None
) -> list[CandidateDir]:
    """扫描素材根目录：根目录自身 + 递归子目录（跳过隐藏/技术/ID 目录）。

    max_depth 限制目录层级（根目录自身为 0 层）：候选目录过多会让每批
    LLM 提示词变得非常庞大、又慢又贵，默认建议只取 1 层（顶层目录）。
    """
    root = Path(root)
    if not root.is_dir():
        raise FileNotFoundError(f"素材根目录不存在或不是目录：{root}")

    def make(path: Path) -> CandidateDir:
        rel = path.relative_to(root)
        return CandidateDir(
            path=path,
            rel_display="." if not rel.parts else rel.as_posix(),
            depth=len(rel.parts),
        )

    out = [make(root)]
    for dirpath, dirnames, _filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        if max_depth is not None and depth >= max_depth:
            dirnames[:] = []  # 已到深度上限，不再深入
            continue
        kept = []
        for name in sorted(dirnames):
            if name.startswith(".") or name in _EXCLUDED_DIR_NAMES:
                continue
            if _ID_NAME_RE.match(name):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in kept:
            out.append(make(Path(dirpath) / name))
    out.sort(key=lambda c: (c.depth, c.rel_display))
    return out


# ---------- LLM 分类 ----------


def display_rel(cand: CandidateDir) -> str:
    """目录在界面/提示词中的显示名：根目录自身显示为“(根目录)”。"""
    return "(根目录)" if cand.rel_display == "." else cand.rel_display


def build_llm_messages(candidates: list[CandidateDir], messages: list[ChatMessage]) -> list[dict]:
    """构造单批分类请求的消息体：候选目录列表 + 编号消息。"""
    lines = ["候选目录列表："]
    for cand in candidates[:_LLM_DIR_LIMIT]:
        lines.append(f"- {display_rel(cand)}")
    if len(candidates) > _LLM_DIR_LIMIT:
        lines.append(f"（目录过多，仅列出前 {_LLM_DIR_LIMIT} 个）")
    lines.append("")
    lines.append("消息：")
    for idx, msg in enumerate(messages, start=1):
        content = msg.content
        if len(content) > _LLM_CONTENT_LIMIT:
            content = content[:_LLM_CONTENT_LIMIT] + "…"
        line = f"{idx}. [{msg.time_str}] {content}"
        if msg.people:
            line += f"（涉及人物：{'、'.join(msg.people)}）"
        lines.append(line)
    return [
        {"role": "system", "content": LLM_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def parse_llm_results(text: str) -> dict[int, tuple[str, str]]:
    """解析 LLM 返回文本中的 JSON：{编号: (目录显示名, 理由)}。

    兼容模型输出的 Markdown 代码块等包装（取首个“{”到末个“}”之间的内容）。
    """
    text = str(text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM 返回中没有 JSON 对象")
    data = json.loads(text[start : end + 1])
    out: dict[int, tuple[str, str]] = {}
    for item in data.get("results", []):
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        out[idx] = (str(item.get("dir", "")).strip(), str(item.get("reason", "")).strip())
    return out


LLM_REQUEST_TIMEOUT = 300
WEB_SEARCH_TIMEOUT = 180


def openai_chat_call(
    base_url: str, api_key: str, model: str, messages: list[dict], *,
    timeout: int = LLM_REQUEST_TIMEOUT,
) -> str:
    """调用 OpenAI 兼容的 /chat/completions，返回助手文本（仅用标准库）。"""
    url = str(base_url or "").rstrip("/") + "/chat/completions"
    payload = json.dumps(
        {"model": model, "messages": messages, "temperature": 0.1, "max_tokens": 4000},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body["choices"][0]["message"]["content"]


# ---------- 分类缓存（跨会话复用，同一消息不重复分析） ----------

CACHE_VERSION = 8
_CACHE_WRITE_LOCK = threading.RLock()
UNIFUNCS_SEARCH_URL = "https://api.unifuncs.com/api/web-search/search"


def viewpoint_key(msg: ChatMessage) -> str:
    """观点缓存的键：基于当前消息内容，纠错后旧观点自动失效。"""
    return hashlib.sha1(msg.content.encode("utf-8")).hexdigest()


def extract_viewpoint(msg: ChatMessage, *, call_llm) -> str:
    """让 LLM 用中文概括聊天内容的核心观点；返回非空文本，失败/空响应抛异常。"""
    prompt = (
        "请提取下面这段聊天内容的核心观点，用中文简洁列出 1 至 3 点。"
        "只依据原文，不要补充推测；如果只是闲聊或没有明确观点，请说明“未识别到明确观点”。"
        "直接输出观点列表，不要解释提取过程。"
    )
    response = call_llm(
        msg.time_str, msg.sender_display, msg.content,
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": msg.content.replace("\\n", "\n")},
        ],
    )
    text = str(response or "").strip()
    if not text:
        raise ValueError("LLM 返回了空观点，请重试。")
    return text


def conversation_viewpoint_key(
    source: str, messages: list[ChatMessage], *, viewpoint_count: int = 1,
    selection_keys: list[str] | None = None, people: list[str] | None = None,
) -> str:
    """会话观点缓存键：来源、范围、人物、观点数量及手动选择身份变化都会失效。"""
    parts = [str(source), str(max(1, min(10, int(viewpoint_count))))]
    if people:
        parts.append("people:" + json.dumps(sorted(set(people)), ensure_ascii=False, separators=(",", ":")))
    if selection_keys is not None:
        parts.append("selection:" + json.dumps(list(selection_keys), ensure_ascii=False, separators=(",", ":")))
    for msg in messages:
        parts.append(f"{message_key(msg)}|{msg.content}")
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _conversation_lines(messages: list[ChatMessage], *, char_limit: int = 20000) -> str:
    lines = []
    remaining = char_limit
    for index, msg in enumerate(messages, start=1):
        header = f"{index}. [{msg.time_str}] {msg.sender_display}: "
        content = msg.content.replace("\\n", "\n")
        if msg.people:
            content += f"（涉及人物：{'、'.join(msg.people)}）"
        if remaining <= 0:
            lines.append(f"（其余 {len(messages) - index + 1} 条消息因长度限制未附上）")
            break
        lines.append(header + content[:remaining])
        remaining -= len(header) + len(content)
    return "\n".join(lines)


def _conversation_viewpoint_prompt(count: int, *, merged: bool = False) -> str:
    task = (
        "下面是整段会话各批次的观点摘要，请跨消息合并去重后提炼。"
        if merged else "请从下面这批聊天消息中提炼。"
    )
    return (
        "你是一名善于从日常聊天中提炼思想观点的分析助手。"
        + task
        + f"最多 {count} 个有讨论价值的核心观点；优先选择最有价值的一个，不要为了凑数硬凑。\n"
        "观点必须是可被认同、质疑或讨论的判断，并给出完整论述，包括：核心主张、原文依据、适用条件或局限。"
        "每个观点应达到约 80 至 180 字，不能只是简短摘要。\n"
        "不要把住院、手术、吃饭、出行、寒暄等生活流水账和通知当成观点；"
        "可以从多条消息中归纳共同态度、价值取向或争议，但不编造聊天中不存在的因果关系。\n"
        "只依据原文，不补充推测；如果确实没有明确观点，直接输出“未识别到明确观点”。\n"
        "每个观点只占一行，不在观点内部换行；不要输出分析过程、标题层级或额外解释。"
    )


def extract_conversation_viewpoints(
    source: str, messages: list[ChatMessage], *, call_llm,
    batch_size: int = 30, viewpoint_count: int = 1, progress_cb=None,
) -> str:
    """整段会话提取有依据的整体观点：长会话先分批总结，再合并。"""
    if not messages:
        raise ValueError("没有可分析的消息。")
    viewpoint_count = max(1, min(10, int(viewpoint_count)))
    batch_size = max(1, int(batch_size))
    batches = [messages[i:i + batch_size] for i in range(0, len(messages), batch_size)]
    total = len(batches) + (1 if len(batches) > 1 else 0)
    summaries = []
    for index, batch in enumerate(batches, start=1):
        llm_messages = [
            {"role": "system", "content": _conversation_viewpoint_prompt(viewpoint_count)},
            {"role": "user", "content": _conversation_lines(batch, char_limit=12000)},
        ]
        summary = str(call_llm(llm_messages) or "").strip()
        if not summary:
            raise ValueError(f"第 {index} 批消息总结为空，请重试。")
        summaries.append(summary)
        if progress_cb:
            progress_cb(index, total, f"正在总结第 {index}/{len(batches)} 批")
    if len(batches) == 1:
        return summaries[0]
    llm_messages = [
        {"role": "system", "content": _conversation_viewpoint_prompt(viewpoint_count, merged=True)},
        {"role": "user", "content": "\n\n".join(
            f"第 {i} 批摘要：\n{text}" for i, text in enumerate(summaries, start=1)
        )},
    ]
    merged = str(call_llm(llm_messages) or "").strip()
    if not merged:
        raise ValueError("LLM 返回了空会话观点，请重试。")
    if progress_cb:
        progress_cb(total, total, "合并整体观点")
    return merged


def split_viewpoints(text: str) -> list[str]:
    """把观点文本按行拆成独立条目，去掉编号和项目符号。"""
    viewpoints = []
    for raw in str(text or "").splitlines():
        item = re.sub(r"^\s*(?:[-*•]|\d+\s*[.、)）])\s*", "", raw).strip()
        if item:
            viewpoints.append(item)
    return viewpoints


def unifuncs_web_search(
    query: str, api_key: str, *, count: int = 8, timeout: int = WEB_SEARCH_TIMEOUT
) -> list[dict]:
    """调用 U深搜 web-search，返回标准化网页证据列表。"""
    query = str(query or "").strip()
    if not query:
        raise ValueError("搜索关键词不能为空。")
    if not str(api_key or "").strip():
        raise ValueError("缺少 U深搜 API 密钥。")
    payload = json.dumps(
        {"query": query, "page": 1, "count": max(1, min(50, count)), "format": "json"},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        UNIFUNCS_SEARCH_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {str(api_key).strip()}",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("code") != 0:
        raise RuntimeError(str(body.get("message") or "U深搜搜索失败。"))
    pages = (body.get("data") or {}).get("webPages") or []
    return [
        {
            "title": str(page.get("name") or ""),
            "url": str(page.get("url") or ""),
            "snippet": str(page.get("snippet") or page.get("summary") or ""),
            "site_name": str(page.get("siteName") or ""),
            "date_published": str(page.get("datePublished") or ""),
        }
        for page in pages if isinstance(page, dict)
    ]


def _critical_analysis_messages(time_str, sender_display, content, viewpoint, search_results):
    evidence = [
        {
            "编号": index,
            "标题": item.get("title", ""),
            "链接": item.get("url", ""),
            "摘要": item.get("snippet", ""),
            "网站": item.get("site_name", ""),
            "发布日期": item.get("date_published", ""),
        }
        for index, item in enumerate(search_results or [], start=1)
    ]
    system_prompt = (
        "你是一名严谨的事实核查与批判性分析助手。请只依据给定聊天内容和网页搜索证据，"
        "分析指定观点，不要补充证据中没有的事实。输出中文，包含以下部分：\n"
        "1. 结论：得到支持、部分得到支持、证据不足或与证据冲突；\n"
        "2. 关键依据：逐条说明并标注来源编号，如 [1]；\n"
        "3. 反例、假设与局限：指出观点可能忽略的条件、反证和证据偏差；\n"
        "4. 下一步核验建议：列出最值得进一步确认的问题。\n"
        "如果搜索结果与观点无关或不足，请明确说明，不要强行支持或否定。"
    )
    user_prompt = (
        f"聊天内容：\n{content}\n\n"
        f"待分析观点：\n{viewpoint}\n\n"
        f"网页搜索证据：\n{json.dumps(evidence, ensure_ascii=False, indent=2)}"
    )
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


def critically_analyze_viewpoint(
    msg: ChatMessage, viewpoint: str, search_results: list[dict], *, call_llm
) -> str:
    """让 LLM 基于 U深搜证据对消息观点做批判性分析，并要求标注来源编号。"""
    llm_messages = _critical_analysis_messages(
        msg.time_str, msg.sender_display, msg.content.replace("\\n", "\n"),
        viewpoint, search_results,
    )
    response = call_llm(
        msg.time_str, msg.sender_display, msg.content, llm_messages,
    )
    report = str(response or "").strip()
    if not report:
        raise ValueError("LLM 返回了空分析报告，请重试。")
    return report


def critically_analyze_conversation_viewpoint(
    messages: list[ChatMessage], viewpoint: str, search_results: list[dict], *, call_llm
) -> str:
    """以整段会话为背景，基于 U深搜证据批判分析一个整体观点。"""
    if not messages:
        raise ValueError("没有可分析的会话内容。")
    content = _conversation_lines(messages, char_limit=30000)
    llm_messages = _critical_analysis_messages(
        messages[0].time_str, "会话整体", content, viewpoint, search_results,
    )
    llm_messages[0]["content"] = "分析对象是整段会话，不是单条消息。" + llm_messages[0]["content"]
    response = call_llm(
        messages[0].time_str, "会话整体", content, llm_messages,
    )
    report = str(response or "").strip()
    if not report:
        raise ValueError("LLM 返回了空分析报告，请重试。")
    return report


def viewpoint_analysis_key(msg: ChatMessage, viewpoint: str) -> str:
    """分析缓存键：消息当前内容与观点文本都变化时失效。"""
    normalized = str(viewpoint or "").strip()
    raw = f"{viewpoint_key(msg)}|{normalized}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def message_key(msg: ChatMessage) -> str:
    """消息的稳定键：时间+发送者+原始内容 的哈希。

    用户修正识别错别字后 content 会变化，但 original_content 不变，
    因此人物/标记/废弃/导出记录仍能继续关联到同一条消息。
    """
    original = msg.original_content if msg.original_content is not None else msg.content
    raw = f"{msg.time_str}|{msg.sender_username}|{original}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def normalize_message_content(text: str) -> str:
    """把编辑框中的真实换行还原为导出格式的字面量 ``\\n``，保证一条消息仍只占一行。"""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")


def update_message_content(msg: ChatMessage, content: str) -> bool:
    """修正消息内容并同步重建消息行，返回内容是否发生变化。

    首次修正时记下 original_content，保证 message_key 稳定；后续重复修正仍基于
    源文件原始内容。消息行只替换正则匹配到的内容段，时间/发送者前缀原样保留。
    """
    if msg.original_content is None:
        msg.original_content = msg.content
    new_content = normalize_message_content(content)
    changed = new_content != msg.content
    if not changed:
        return False
    msg.content = new_content
    match = MESSAGE_LINE_RE.match(msg.line)
    if match:
        msg.line = msg.line[:match.start(4)] + new_content
    else:
        msg.line = f"[{msg.time_str}] {msg.sender_display}({msg.sender_username}): {new_content}"
    return True


def normalize_people(people) -> list[str]:
    """人物列表规整：去空白、去重、保序。"""
    out: list[str] = []
    for p in people or []:
        name = str(p).strip()
        if name and name not in out:
            out.append(name)
    return out


def _normalize_viewpoint_analysis(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    report = str(value.get("report") or "").strip()
    if not report:
        return None
    raw_sources = value.get("sources")
    sources = []
    if isinstance(raw_sources, list):
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            source = {
                "title": str(item.get("title") or ""),
                "url": str(item.get("url") or ""),
                "snippet": str(item.get("snippet") or ""),
            }
            for key in ("site_name", "date_published"):
                if item.get(key):
                    source[key] = str(item[key])
            sources.append(source)
    return {
        "viewpoint": str(value.get("viewpoint") or "").strip(),
        "report": report,
        "sources": sources,
        "created_at": str(value.get("created_at") or ""),
    }


def _normalize_conversation_viewpoint(value) -> dict | None:
    if not isinstance(value, dict) or not str(value.get("viewpoints") or "").strip():
        return None
    raw_analyses = value.get("analyses")
    analyses = {}
    if isinstance(raw_analyses, dict):
        for key, item in raw_analyses.items():
            analysis = _normalize_viewpoint_analysis(item)
            if analysis is not None:
                analyses[str(key)] = analysis
    record = {
        "viewpoints": str(value["viewpoints"]).strip(),
        "analyses": analyses,
        "created_at": str(value.get("created_at") or ""),
    }
    if value.get("source") is not None:
        record["source"] = str(value.get("source") or "")
    for key in ("limit", "viewpoint_count"):
        if isinstance(value.get(key), int):
            record[key] = value[key]
    if value.get("mode") == "manual":
        record["mode"] = "manual"
        manual_keys = value.get("manual_keys")
        if isinstance(manual_keys, list):
            record["manual_keys"] = list(dict.fromkeys(
                key for key in manual_keys if isinstance(key, str) and key
            ))
    return record


def load_cache_data(path: str | os.PathLike) -> dict:
    """读取完整缓存（people/msg_people/msg_tags/msg_content_edits/msg_discarded/msg_exported/entries）。

    - people：用户在标注对话框里新增的列表外人物（跨会话保留）；
    - msg_people：message_key -> 人物标注，重启后恢复每条消息的标注；
    - msg_tags：message_key -> 消息标记（有待确认/加入计划），重启后恢复每条消息的打标；
    - msg_content_edits：message_key -> 修正后的内容，重启后恢复语音识别纠错；
    - msg_viewpoints：viewpoint_key -> 观点文本，重启后恢复手动提取的观点；
    - msg_viewpoint_analyses：viewpoint_analysis_key -> 批判分析报告与来源，重启后恢复；
    - msg_discarded：message_key -> 废弃标记（True=手动废弃，False=保留系统/附件行）；
    - msg_exported：message_key -> 已导出日期（人物消息导出去重，避免重复保存）；
    - entries：分类结果缓存（含 people，供判断标注变化后是否需要重新分析）。
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        data = {}
    entries = data.get("entries")
    raw_people = data.get("people")
    custom_message_tags = normalize_custom_message_tags(data.get("custom_message_tags"))
    msg_people = data.get("msg_people")
    msg_tags = data.get("msg_tags")
    msg_content_edits = data.get("msg_content_edits")
    msg_viewpoints = data.get("msg_viewpoints")
    msg_viewpoint_analyses = data.get("msg_viewpoint_analyses")
    conversation_viewpoints = data.get("conversation_viewpoints")
    msg_discarded = data.get("msg_discarded")
    msg_exported = data.get("msg_exported")
    return {
        "people": normalize_people(raw_people) if isinstance(raw_people, list) else [],
        "custom_message_tags": custom_message_tags,
        "msg_people": {
            str(k): normalize_people(v) for k, v in msg_people.items()
        } if isinstance(msg_people, dict) else {},
        "msg_tags": {
            str(k): normalize_tags(v, custom_message_tags) for k, v in msg_tags.items()
        } if isinstance(msg_tags, dict) else {},
        "msg_content_edits": {
            str(k): str(v) for k, v in msg_content_edits.items()
        } if isinstance(msg_content_edits, dict) else {},
        "msg_viewpoints": {
            str(k): str(v).strip() for k, v in msg_viewpoints.items() if str(v).strip()
        } if isinstance(msg_viewpoints, dict) else {},
        "msg_viewpoint_analyses": {
            str(k): analysis
            for k, value in (msg_viewpoint_analyses.items() if isinstance(msg_viewpoint_analyses, dict) else [])
            if (analysis := _normalize_viewpoint_analysis(value)) is not None
        },
        "conversation_viewpoints": {
            str(k): record
            for k, value in (conversation_viewpoints.items() if isinstance(conversation_viewpoints, dict) else [])
            if (record := _normalize_conversation_viewpoint(value)) is not None
        },
        "msg_discarded": {
            str(k): bool(v) for k, v in msg_discarded.items()
        } if isinstance(msg_discarded, dict) else {},
        "msg_exported": {
            str(k): str(v) for k, v in msg_exported.items()
        } if isinstance(msg_exported, dict) else {},
        "entries": entries if isinstance(entries, dict) else {},
    }


def load_cache(path: str | os.PathLike) -> dict:
    """读取缓存 entries（兼容旧调用方与 v1 旧文件）；损坏返回空 dict。"""
    return load_cache_data(path)["entries"]


def save_cache(
    path: str | os.PathLike,
    cache: dict,
    *,
    people: list | None = None,
    custom_message_tags: list | None = None,
    msg_people: dict | None = None,
    msg_tags: dict | None = None,
    msg_content_edits: dict | None = None,
    msg_viewpoints: dict | None = None,
    msg_viewpoint_analyses: dict | None = None,
    conversation_viewpoints: dict | None = None,
    msg_discarded: dict | None = None,
    msg_exported: dict | None = None,
) -> None:
    """原子写入完整缓存（先写独立临时文件再整体替换）。"""
    with _CACHE_WRITE_LOCK:
        custom_message_tags = normalize_custom_message_tags(custom_message_tags)
        data = {
            "version": CACHE_VERSION,
            "people": normalize_people(people),
            "custom_message_tags": custom_message_tags,
            "msg_people": {str(k): normalize_people(v) for k, v in (msg_people or {}).items()},
            "msg_tags": {str(k): normalize_tags(v, custom_message_tags) for k, v in (msg_tags or {}).items()},
            "msg_content_edits": {str(k): str(v) for k, v in (msg_content_edits or {}).items()},
            "msg_viewpoints": {str(k): str(v).strip() for k, v in (msg_viewpoints or {}).items() if str(v).strip()},
            "msg_viewpoint_analyses": {
                str(k): analysis
                for k, value in (msg_viewpoint_analyses or {}).items()
                if (analysis := _normalize_viewpoint_analysis(value)) is not None
            },
            "conversation_viewpoints": {
                str(k): record
                for k, value in (conversation_viewpoints or {}).items()
                if (record := _normalize_conversation_viewpoint(value)) is not None
            },
            "msg_discarded": {str(k): bool(v) for k, v in (msg_discarded or {}).items()},
            "msg_exported": {str(k): str(v) for k, v in (msg_exported or {}).items()},
            "entries": cache,
        }
        fd, tmp = tempfile.mkstemp(prefix=Path(path).name + ".", suffix=".tmp", dir=Path(path).parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


def cache_lookup(cache: dict, msg: ChatMessage, cand_index: dict) -> ClassifyResult | None:
    """命中缓存则返回对应分类结果（已确认的用确认目录），失效或未命中返回 None。

    未确认的条目若人物标注与分析时不一致，视为失效重新分析（标注变了，
    需要让 LLM 把新人物考虑进来）；已确认条目不受标注变化影响。
    """
    entry = cache.get(message_key(msg))
    if not isinstance(entry, dict):
        return None
    dir_name = str(entry.get("dir") or "")
    cand = cand_index.get(dir_name) if dir_name else None
    if dir_name and cand is None:
        return None  # 上次推荐的目录已不存在，缓存失效需重新分析
    if not entry.get("confirmed") and normalize_people(entry.get("people")) != normalize_people(msg.people):
        return None  # 人物标注变了，缓存失效需重新分析
    reason = str(entry.get("reason") or "")
    if entry.get("confirmed"):
        reason = "上次已确认写入" + (f"：{reason}" if reason else "")
    else:
        reason = f"上次分析：{reason}" if reason else "上次分析：未分类"
    return ClassifyResult(message=msg, candidate=cand, reason=reason)


def classify_with_llm(
    messages: list[ChatMessage],
    candidates: list[CandidateDir],
    *,
    call_llm,
    batch_size: int = 20,
    concurrency: int = 4,
    progress_cb=None,
    cancel_event: threading.Event | None = None,
    cache: dict | None = None,
) -> list[ClassifyResult]:
    """用 LLM 批量判断每条消息的归属目录。

    - 系统/附件消息不发送 LLM，直接标“系统/附件”；
    - cache 非空时，命中缓存的消息直接沿用上次结果（用户确认过的用确认目录），不再调 LLM；
    - 其余消息按 batch_size 分批，concurrency 个线程并发调用 call_llm；
    - 每批失败自动重试 2 次，仍失败则该批消息标“LLM调用失败”（不中断整体）；
    - cancel_event 置位后，未开始的批不再调用 LLM，相关消息标“已取消”；
    - 本轮新的有效 LLM 结果会写回 cache（失败/取消/无效目录不写），由调用方负责落盘；
    - progress_cb(done, total, failed, chunk) 在每批完成后回调（在 worker 线程中执行），
      failed 为累计失败批数（重试耗尽），chunk 为本批的 ClassifyResult 列表，
      可用于把已完成的结果实时显示到界面。
    """
    cand_index = {display_rel(c): c for c in candidates}
    results: list[ClassifyResult | None] = [None] * len(messages)
    todo_idx: list[int] = []
    for i, msg in enumerate(messages):
        if is_noise_content(msg.content):
            results[i] = ClassifyResult(message=msg, reason="系统/附件消息，自动跳过")
            continue
        if cache is not None:
            hit = cache_lookup(cache, msg, cand_index)
            if hit is not None:
                results[i] = hit
                continue
        todo_idx.append(i)

    batches = [todo_idx[k : k + batch_size] for k in range(0, len(todo_idx), batch_size)]
    total = len(batches)
    done = 0
    failed_batches = 0
    lock = threading.Lock()

    def cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def run_batch(indices: list[int]) -> None:
        nonlocal done, failed_batches
        is_cancelled = cancelled()
        parsed = None
        last_error: Exception | None = None
        if not is_cancelled:
            batch_messages = [messages[i] for i in indices]
            for attempt in range(3):
                if cancelled():  # 重试等待期间被取消
                    is_cancelled = True
                    break
                try:
                    parsed = parse_llm_results(call_llm(build_llm_messages(candidates, batch_messages)))
                    break
                except Exception as exc:  # 网络/解析失败统一重试
                    last_error = exc
                    time.sleep(1.5 * (attempt + 1))
        out: list[ClassifyResult] = []
        cache_worthy: list[bool] = []  # 只有有效结果才进缓存（失败/取消/无效目录不进）
        for n, gi in enumerate(indices, start=1):
            if is_cancelled:
                out.append(ClassifyResult(message=messages[gi], reason="已取消"))
                cache_worthy.append(False)
                continue
            if parsed is None:
                out.append(
                    ClassifyResult(message=messages[gi], reason=f"LLM调用失败：{last_error}")
                )
                cache_worthy.append(False)
                continue
            dir_name, reason = parsed.get(n, ("", ""))
            cand = cand_index.get(dir_name) if dir_name else None
            invalid_dir = False
            if dir_name and cand is None:
                reason = f"LLM返回了无效目录“{dir_name}”，未采纳"
                invalid_dir = True
            elif not cand and not reason:
                reason = "LLM判断为未分类"
            out.append(ClassifyResult(message=messages[gi], candidate=cand, reason=reason))
            cache_worthy.append(not invalid_dir)
        with lock:
            for gi, res in zip(indices, out):
                results[gi] = res
            if cache is not None:
                for res, ok in zip(out, cache_worthy):
                    if ok:
                        cache[message_key(res.message)] = {
                            "dir": display_rel(res.candidate) if res.candidate else "",
                            "reason": res.reason,
                            "confirmed": False,
                            "people": list(res.message.people),
                        }
            done += 1
            if parsed is None and not is_cancelled:
                failed_batches += 1
            if progress_cb:
                try:
                    progress_cb(done, total, failed_batches, list(out))
                except Exception:
                    pass

    if batches:
        workers = max(1, min(int(concurrency or 1), total))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(run_batch, batches))
    return [r if r is not None else ClassifyResult(message=messages[i], reason="未处理") for i, r in enumerate(results)]


# ---------- 写入 ----------


def sanitize_output_name(name: object) -> str:
    """写入文件名清洗：默认“微信聊天记录.txt”，去除非法字符。"""
    text = str(name or "").strip()
    if not text:
        text = "微信聊天记录.txt"
    if not text.lower().endswith(".txt"):
        text += ".txt"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" .")
    return cleaned or "微信聊天记录.txt"


def people_suffix(msg: ChatMessage) -> str:
    """消息写入目标文件时的人物标注后缀（未标注为空字符串）。"""
    return f"（涉及人物：{'、'.join(msg.people)}）" if msg.people else ""


def tags_suffix(msg: ChatMessage) -> str:
    """消息写入目标文件时的标记后缀（未打标为空字符串）。"""
    return f"（标记：{'、'.join(msg.tags)}）" if msg.tags else ""


def strip_annotation_suffixes(line: str) -> str:
    """去掉行尾的“涉及人物/标记”标注后缀，还原原始消息行（写入去重时比较用）。

    两种后缀可能同时存在（人物在前、标记在后），循环剥离到稳定为止。
    """
    while True:
        stripped = _TAG_SUFFIX_RE.sub("", _PEOPLE_SUFFIX_RE.sub("", line))
        if stripped == line:
            return line
        line = stripped


def apply_writes(
    assignments: list[tuple[CandidateDir, ChatMessage]],
    *,
    output_filename: str,
    source_label: str,
) -> list[WriteReport]:
    """把已确认的消息按目录分组写入目标 txt。

    - 同一目录的消息按时间排序后追加，行尾附人物标注“（涉及人物：A、B）”与
      消息标记“（标记：加入计划）”；
    - 目标文件中已存在的整行自动跳过（带标注的旧行，其原始行同样视为已存在，
      重复运行不会重复写入）；
    - 新建文件时先写入一行来源说明。
    """
    groups: dict[Path, list[ChatMessage]] = {}
    for cand, msg in assignments:
        groups.setdefault(cand.path, []).append(msg)

    out_name = sanitize_output_name(output_filename)
    reports: list[WriteReport] = []
    for dir_path, msgs in sorted(groups.items(), key=lambda kv: str(kv[0])):
        file_path = dir_path / out_name
        written = 0
        skipped = 0
        error = ""
        try:
            existing: set[str] = set()
            file_exists = file_path.exists()
            if file_exists:
                with file_path.open("r", encoding="utf-8", errors="replace") as handle:
                    for ln in handle:
                        line = ln.rstrip("\r\n")
                        existing.add(line)
                        stem = strip_annotation_suffixes(line)
                        if stem != line:
                            existing.add(stem)  # 旧行带标注时，原始行也算已存在
            new_lines: list[str] = []
            if not file_exists:
                new_lines.append(f"# 微信聊天记录（来源：{source_label}，按时间排序，重复自动跳过）")
            for msg in sorted(msgs, key=lambda m: m.time_str):
                if msg.line in existing:
                    skipped += 1
                    continue
                out_line = msg.line + people_suffix(msg) + tags_suffix(msg)
                existing.add(msg.line)
                if out_line != msg.line:
                    existing.add(out_line)
                new_lines.append(out_line)
                written += 1
            if new_lines:
                with file_path.open("a", encoding="utf-8", newline="\n") as handle:
                    for ln in new_lines:
                        handle.write(ln + "\n")
        except OSError as exc:
            error = str(exc)
        reports.append(WriteReport(dir_path, file_path, written, skipped, error))
    return reports


def scan_existing_message_lines(directory: str | os.PathLike) -> set[str]:
    """扫描目录下的全部 txt 文件，收集出现过的整行（含去掉标注后缀的原始行）。

    用于人物消息导出前的去重：导出目录里之前保存的 txt 中已存在的消息，
    这次不再重复保存。目录不存在或个别文件读取失败（被占用等）时安静跳过。
    """
    directory = Path(directory)
    lines: set[str] = set()
    if not directory.is_dir():
        return lines
    for txt in sorted(directory.glob("*.txt")):
        try:
            with txt.open("r", encoding="utf-8", errors="replace") as handle:
                for ln in handle:
                    line = ln.rstrip("\r\n")
                    lines.add(line)
                    stem = strip_annotation_suffixes(line)
                    if stem != line:
                        lines.add(stem)  # 旧行带标注时，原始行也算已存在
        except OSError:
            continue
    return lines


def summarize(results: list[ClassifyResult]) -> str:
    """生成一行统计摘要。"""
    total = len(results)
    classified = sum(1 for r in results if r.candidate is not None)
    noise = sum(1 for r in results if is_noise_content(r.message.content))
    annotated = sum(1 for r in results if r.message.people)
    failed = sum(1 for r in results if r.reason.startswith("LLM调用失败"))
    cancelled = sum(1 for r in results if r.reason == "已取消")
    text = (
        f"共 {total} 条消息：LLM 已推荐 {classified} 条，"
        f"未分类 {total - classified} 条（其中系统/附件 {noise} 条）"
    )
    if annotated:
        text += f"，已标注人物 {annotated} 条"
    if failed:
        text += f"，LLM 调用失败 {failed} 条（可重新分析或手动指定目录）"
    if cancelled:
        text += f"，已取消 {cancelled} 条"
    return text
