"""给图片转述模型拼一小段真实上下文。

背景：转述模型只看得到图，不知道用户正问什么，描述容易抓不住重点。

这里拼三样东西，总共不超过一个字数预算：

1. **被引用的那条消息**——优先取它自带的文本（引用组件里已经解析好了）；
2. **上文消息**——从数据库里取当前会话最近的几条，倒序拼回去；
3. **用户这一句**。

数据库里那张表没有存平台自己的消息编号，所以没法按"引用编号"精确回查。
但引用组件本身就带着被引用消息的文本，够用了；纯图片引用那种情况，
就靠上文把语境补上。

任何一步取不到都跳过，绝不让拼上下文这件事把转述整个搞挂。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

# 上文最多取几条
UPSTREAM_COUNT = 3

# 每条消息最多留多少字，防止一条长文就把预算吃光
PER_MESSAGE_CHARS = 80

# 语境提示词的写法刻意跟本体保持一致：包在 system_notice 里、英文、指令式。
# 这样转述模型收到的是一段"系统说明"，而不是插件额外塞的东西。
#
# 刻意不让它说"看不到就明说"：转述模型看不出来，不等于图里没有。
# 它只负责客观描述，看懂看不懂是主模型的事。
CONTEXT_NOTICE = (
    "\n<system_notice>\n"
    "The image was sent in the following conversation context:\n"
    "{context}\n"
    "Use this context only to decide which details are worth describing. "
    "Then describe the image as the instruction above says. "
    "Do not judge whether the image answers the question; "
    "just report what is actually there.\n"
    "</system_notice>"
)

_STATE: dict[str, Any] = {"budget": 200, "enabled": True}


def configure(budget: int, enabled: bool = True) -> None:
    _STATE["budget"] = max(0, int(budget or 0))
    _STATE["enabled"] = bool(enabled)


def wrap_prompt(base: str, hint: str) -> str:
    """把语境并进提示词，写法跟本体的 system_notice 一致。"""
    if not hint:
        return base
    return base + CONTEXT_NOTICE.format(context=hint)


def _clip(text: str, limit: int) -> str:
    text = str(text or "").strip()
    if limit > 0 and len(text) > limit:
        return text[:limit].rstrip() + "……"
    return text


def _quoted_text(event: Any) -> str:
    """被引用消息的文本。"""
    try:
        from astrbot.core.message.components import Reply

        for component in event.message_obj.message or []:
            if not isinstance(component, Reply):
                continue
            # 优先用它自己解析好的纯文本
            text = str(getattr(component, "message_str", "") or "").strip()
            if text:
                return _clip(text, PER_MESSAGE_CHARS)
            # 退一步：从它带的消息链里把文字拼出来
            parts = []
            for piece in getattr(component, "chain", None) or []:
                plain = getattr(piece, "text", None)
                if isinstance(plain, str) and plain.strip():
                    parts.append(plain.strip())
            return _clip(" ".join(parts), PER_MESSAGE_CHARS)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[图片语境] 取被引用文本失败：%s", exc)
    return ""


def _row_text(row: Any) -> str:
    """把库里的一行拼成"[谁]: 说了什么"，跟本体群聊上下文一个写法。"""
    who = str(getattr(row, "sender_name", "") or "").strip() or "unknown"
    content = getattr(row, "content", None)
    pieces = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            data = item.get("data") if isinstance(item.get("data"), dict) else {}
            text = data.get("text") if isinstance(data, dict) else ""
            if isinstance(text, str) and text.strip():
                pieces.append(text.strip())
    elif isinstance(content, dict):
        text = content.get("text")
        if isinstance(text, str) and text.strip():
            pieces.append(text.strip())
    body = " ".join(pieces).strip()
    if not body:
        return ""
    return f"[{who}]: {_clip(body, PER_MESSAGE_CHARS)}"


async def _upstream_texts(event: Any, plugin_ctx: Any) -> list[str]:
    """从数据库取当前会话最近的几条消息。"""
    try:
        from sqlalchemy import select

        from astrbot.core.db.po import PlatformMessageHistory
    except Exception as exc:  # noqa: BLE001
        logger.debug("[图片语境] 拿不到数据库模型：%s", exc)
        return []

    platform_id = ""
    umo = ""
    try:
        platform_id = str(event.get_platform_id() or "")
        umo = str(event.unified_msg_origin or "")
    except Exception:  # noqa: BLE001
        return []
    if not platform_id or not umo:
        return []

    try:
        db = plugin_ctx.get_db()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[图片语境] 拿不到数据库：%s", exc)
        return []

    try:
        stmt = (
            select(PlatformMessageHistory)
            .where(
                PlatformMessageHistory.platform_id == platform_id,
                PlatformMessageHistory.user_id == umo,
            )
            .order_by(PlatformMessageHistory.id.desc())
            .limit(UPSTREAM_COUNT)
        )
        async with db.get_db() as session:
            result = await session.execute(stmt)
            rows = list(result.scalars().all())
    except Exception as exc:  # noqa: BLE001
        logger.debug("[图片语境] 查上文失败：%s", exc)
        return []

    # 查出来是新的在前，倒回去才是说话顺序
    texts = []
    for row in reversed(rows):
        text = _row_text(row)
        if text:
            texts.append(text)
    return texts


async def build(event: Any, plugin_ctx: Any) -> str:
    """拼出交给转述模型的语境。拼不出东西就返回空串。"""
    budget = int(_STATE.get("budget") or 0)
    if budget <= 0 or not _STATE.get("enabled", True):
        return ""

    pieces: list[str] = []

    quoted = _quoted_text(event)
    if quoted:
        who = ""
        try:
            from astrbot.core.message.components import Reply

            for component in event.message_obj.message or []:
                if isinstance(component, Reply):
                    who = str(getattr(component, "sender_nickname", "") or "").strip()
                    break
        except Exception:  # noqa: BLE001
            pass
        pieces.append(
            "Quoted message" + (f" [{who}]" if who else "") + ": " + quoted
        )

    upstream = await _upstream_texts(event, plugin_ctx)
    if upstream:
        pieces.append("Earlier messages:\n" + "\n".join(upstream))

    try:
        current = str(getattr(event, "message_str", "") or "").strip()
    except Exception:  # noqa: BLE001
        current = ""
    if current:
        pieces.append("Current message: " + _clip(current, PER_MESSAGE_CHARS))

    if not pieces:
        return ""

    text = "\n".join(pieces)
    if len(text) > budget:
        text = text[:budget].rstrip() + "……"
    return text
