"""给图片转述模型补上会话文本。

## 为什么只需要一个入口

转述这件事在机器上只有一个动作：**把图片和提示词交给「图片转述模型」**。
不管这次是谁发起的，落到底都是服务商的 `text_chat(prompt=..., image_urls=[...])`。

所以这里不分类、不分路：只看这次调用是不是转述图片。是，就把同一会话里
最近的文本捞出来，拼在提示词后面交给它；不是，一个字都不动。

## 文本从哪来

三样，够用为止：

1. **这一条的正文**——`event.message_str`，永远在内存里；
2. **被引用的那条**——`Reply` 组件自己带好的文本；
3. **这一条之前几句**——本体自己那张 `platform_message_history` 表。
   它就是本体的消息本地存储，每条群消息进来当场写一行，还顺手把行号塞在
   事件的 `_current_platform_message_history_id` 里。用行号当分界取它之前的，
   不用猜时间、不用比文本。

注意表里的时间是世界时，比本地慢八小时——**但这不重要**，因为这里按行号排序，
不看时间。

本体存的结构是 `{"type": "user", "message": [{"type": "plain", "text": "…"}]}`，
正文在 `message[].text` 里，@ 和引用各有自己的字段，得拆开拼。

拼的时候按预算裁，**从最老的开始丢**，保证「这一条正文」永远活着。

任何一步取不到都跳过，绝不让拼语境这件事把转述整个搞挂。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

# 已经带过语境的标记。带过就不再补，避免两层包装叠在一起。
MARK = "<system_notice>"

# 写法跟本体自己的 system_notice 一致：英文、指令式、包在标签里。
NOTICE = (
    "\n<system_notice>\n"
    "The image was sent in the following conversation context:\n"
    "{context}\n"
    "Use this context only to decide which details are worth describing. "
    "Then describe the image as the instruction above says. "
    "Do not judge whether the image answers anything; just report what is there.\n"
    "</system_notice>"
)

# 一共给多少字。转述模型只是要「知道往哪儿看」，不是让它总结对话。
MAX_CHARS = 400
# 之前几句最多取几条
UPSTREAM_COUNT = 6
# 每条最多留多少字，防止一条长文把预算吃光
PER_MESSAGE_CHARS = 80

_STATE: dict[str, Any] = {"budget": MAX_CHARS, "enabled": True, "plugin_ctx": None}

# 诊断文件。本体的运行日志默认不落盘，翻不到；这里自己写一份小的，
# 每次转述判定发生了什么，都往 plugin_data\api_trace\caption_context.log 追加一行。
NOTE_MAX_BYTES = 512 * 1024
VERSION = "5.6.8"


def _note_path() -> str:
    import os
    import tempfile

    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        return os.path.join(
            get_astrbot_plugin_data_path(), "api_trace", "caption_context.log"
        )
    except Exception:  # noqa: BLE001
        return os.path.join(tempfile.gettempdir(), "caption_context.log")


def _note(message: str) -> None:
    """往诊断文件追加一行。写不进去就算了，绝不影响转述。"""
    try:
        import os
        import time

        path = _note_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > NOTE_MAX_BYTES:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    except Exception:  # noqa: BLE001
        pass


# 载入即记一笔：文件里出现这一行，就说明这个版本真的被导入了。
# 面板上那个版本号是读 metadata 的，靠不住。
_note("模块载入 caption_context v" + VERSION)


def configure(budget: int, enabled: bool = True) -> None:
    _STATE["budget"] = max(0, int(budget or 0))
    _STATE["enabled"] = bool(enabled)


def install(plugin_ctx: Any) -> None:
    """记下插件上下文，供取配置和查库用。真正的钩子挂在 main 的请求包装上。"""
    _STATE["plugin_ctx"] = plugin_ctx
    _note("插件安装完成 v" + VERSION + "，路径=" + _note_path())


# ---------------------------------------------------------------- 判断这次是不是转述


def _provider_id(provider: Any) -> str:
    try:
        return str(provider.meta().id or "")
    except Exception:  # noqa: BLE001
        return ""


def _caption_provider_id(plugin_ctx: Any, event: Any) -> str:
    """本体配置里那个「图片转述模型」。"""
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cfg = plugin_ctx.get_config(umo=umo) or {}
        pset = cfg.get("provider_settings", {}) or {}
        return str(pset.get("default_image_caption_provider_id") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 读转述模型配置失败：%s", exc)
        return ""


def _current_event():
    """当前正在处理的这条消息事件。转述都是在它里面发起的，所以一定拿得到。"""
    try:
        from astrbot.core.platform.astr_message_event import current_message_event

        return current_message_event.get()
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- 文本从哪来


def _clip(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if limit > 0 and len(text) > limit:
        return text[:limit].rstrip() + "……"
    return text


def _reply_text(event: Any) -> str:
    """被引用的那条消息的文本。"""
    try:
        from astrbot.core.message.components import Reply
    except Exception:  # noqa: BLE001
        return ""
    try:
        for component in getattr(event.message_obj, "message", None) or []:
            if not isinstance(component, Reply):
                continue
            text = str(getattr(component, "message_str", "") or "").strip()
            if text:
                return text
            parts = []
            for piece in getattr(component, "chain", None) or []:
                plain = getattr(piece, "text", None)
                if isinstance(plain, str) and plain.strip():
                    parts.append(plain.strip())
            return " ".join(parts)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 取引用文本失败：%s", exc)
    return ""


def _part_text(part: Any) -> str:
    """本体存的一条消息里，单个部件的文字。"""
    if not isinstance(part, dict):
        return ""
    kind = part.get("type")
    if kind == "plain":
        return str(part.get("text") or "")
    if kind == "at":
        name = str(part.get("name") or part.get("user_id") or "").strip()
        return f"@{name}" if name else ""
    if kind == "reply":
        who = str(part.get("sender_name") or "").strip()
        text = str(part.get("text") or "").strip()
        if not text:
            return ""
        return f"[引用{(' ' + who) if who else ''}]: {text}"
    return ""


def _row_text(row: Any) -> str:
    """把库里的一行拼成"[谁]: 说了什么"，跟本体群聊上下文一个写法。"""
    content = getattr(row, "content", None)
    pieces: list[str] = []
    if isinstance(content, dict):
        chain = content.get("message")
        if isinstance(chain, list):
            for part in chain:
                text = _part_text(part)
                if text.strip():
                    pieces.append(text.strip())
        else:
            text = content.get("text")
            if isinstance(text, str) and text.strip():
                pieces.append(text.strip())
    elif isinstance(content, list):
        for part in content:
            text = _part_text(part)
            if text.strip():
                pieces.append(text.strip())

    body = " ".join(pieces).strip()
    if not body:
        return ""
    who = str(getattr(row, "sender_name", "") or "").strip() or "unknown"
    return f"[{who}]: {_clip(body, PER_MESSAGE_CHARS)}"


async def _upstream_texts(event: Any, plugin_ctx: Any) -> list[str]:
    """这一条消息之前几句的原文。取不到就返回空。"""
    try:
        from sqlalchemy import select

        from astrbot.core.db.po import PlatformMessageHistory
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 拿不到数据库模型：%s", exc)
        return []

    try:
        platform_id = str(event.get_platform_id() or "")
        umo = str(event.unified_msg_origin or "")
    except Exception:  # noqa: BLE001
        return []
    if not platform_id or not umo:
        logger.debug("[转述语境] 会话标识不全：platform=%r umo=%r", platform_id, umo)
        return []

    try:
        db = plugin_ctx.get_db()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 拿不到数据库：%s", exc)
        return []

    # 本体写这条消息时，把行号留在了事件上。有它就能精确取"之前的"。
    current_id = event.get_extra("_current_platform_message_history_id", None)
    has_id = isinstance(current_id, int)
    limit = UPSTREAM_COUNT if has_id else UPSTREAM_COUNT + 1

    try:
        stmt = select(PlatformMessageHistory).where(
            PlatformMessageHistory.platform_id == platform_id,
            PlatformMessageHistory.user_id == umo,
        )
        if has_id:
            stmt = stmt.where(PlatformMessageHistory.id < current_id)
        stmt = stmt.order_by(PlatformMessageHistory.id.desc()).limit(limit)
        async with db.get_db() as session:
            result = await session.execute(stmt)
            rows = list(result.scalars().all())
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 查上文失败：%s", exc)
        return []

    # 查出来是新的在前，倒回去才是说话顺序
    rows.reverse()
    if not has_id and rows:
        # 没有行号时，最新那条可能就是当前这条，丢掉
        rows = rows[:-1]

    logger.debug(
        "[转述语境] 会话=%s 平台=%s 行号=%s 查到 %d 行",
        umo,
        platform_id,
        current_id,
        len(rows),
    )
    _note(
        "取上文 会话=%s 平台=%s 行号=%s 查到=%d 行"
        % (umo, platform_id, current_id, len(rows))
    )

    texts = []
    for row in rows:
        text = _row_text(row)
        if text:
            texts.append(text)
    return texts


async def build_hint(event: Any, plugin_ctx: Any) -> str:
    """拼出交给转述模型的语境。拼不出东西就返回空串。"""
    budget = int(_STATE.get("budget") or 0)
    if budget <= 0:
        return ""

    try:
        current = _clip(str(getattr(event, "message_str", "") or ""), budget)
    except Exception:  # noqa: BLE001
        current = ""

    pieces: list[str] = []
    for item in await _upstream_texts(event, plugin_ctx):
        text = _clip(item, PER_MESSAGE_CHARS)
        if text:
            pieces.append(text)

    quoted = _clip(_reply_text(event), PER_MESSAGE_CHARS)
    if quoted:
        pieces.append("Quoted message: " + quoted)

    if current:
        pieces.append("Current message: " + current)

    if not pieces:
        return ""

    # 超预算就从最老的开始丢，「这一条正文」永远留着
    while len(pieces) > 1 and len("\n".join(pieces)) > budget:
        pieces.pop(0)

    text = "\n".join(pieces)
    if len(text) > budget:
        text = text[:budget].rstrip() + "……"
    return text


# ---------------------------------------------------------------- 唯一入口


async def maybe_inject(provider: Any, kwargs: dict) -> None:
    """如果这次调用是在转述图片，就把语境拼进提示词。别的什么都不做。"""
    # 带图的调用很少，进来就先记一笔，免得又出现"什么都没发生、也不知道为什么"
    try:
        if kwargs.get("image_urls"):
            _note(
                "进入 服务商=%r 提示词头=%r 图数=%d 带上下文=%r 已带标记=%r"
                % (
                    _provider_id(provider),
                    str(kwargs.get("prompt") or "")[:40],
                    len(kwargs.get("image_urls") or []),
                    bool(kwargs.get("contexts")),
                    MARK in str(kwargs.get("prompt") or ""),
                )
            )
    except Exception:  # noqa: BLE001
        pass

    try:
        if not _STATE.get("enabled", True):
            return
        if int(_STATE.get("budget") or 0) <= 0:
            return

        prompt = kwargs.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            return
        image_urls = kwargs.get("image_urls")
        if not image_urls:
            return
        # 主对话请求一定带 contexts（整段会话），转述请求从来不传。
        # 这一条把「主模型恰好和转述模型是同一个服务商」那种极端情况挡在外面，
        # 比只比对服务商 id 硬得多。本体的三处转述都不传 contexts：
        # 主对话发图（astr_main_agent）、引用图片（同文件）、群聊上下文（group_chat_context）。
        if kwargs.get("contexts"):
            return
        # 已经带过了（视觉桥接或引用图片那条路先动的手）
        if MARK in prompt:
            return

        plugin_ctx = _STATE.get("plugin_ctx")
        if plugin_ctx is None:
            return

        event = _current_event()
        if event is None:
            return

        caption_id = _caption_provider_id(plugin_ctx, event)
        if not caption_id or _provider_id(provider) != caption_id:
            _note(
                "跳过 服务商不符：本次=%r 转述模型=%r"
                % (_provider_id(provider), caption_id)
            )
            return

        hint = await build_hint(event, plugin_ctx)
        if not hint:
            _note("跳过 语境为空")
            return

        kwargs["prompt"] = prompt + NOTICE.format(context=hint)
        logger.debug("[转述语境] 已补上 %d 字会话文本", len(hint))
        _note("补上 %d 字 上下文=%r" % (len(hint), hint[:160]))
    except Exception as exc:  # noqa: BLE001
        # 补语境出错绝不能把转述搞挂
        logger.debug("[转述语境] 跳过：%s", exc)
        _note("出错跳过：%r" % (exc,))
