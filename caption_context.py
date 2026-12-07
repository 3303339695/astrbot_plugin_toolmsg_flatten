"""给图片转述模型补上会话文本。

## 为什么只需要一个入口

转述这件事在机器上只有一个动作：**把图片和提示词交给「图片转述模型」**。
不管这次是谁发起的，落到底都是服务商的 `text_chat(prompt=..., image_urls=[...])`。

所以这里不分类、不分路：只看这次调用是不是转述图片。是，就把同一会话里
最近的文本捞出来，拼在提示词后面交给它；不是，一个字都不动。

## 文本从哪来

按可靠程度取三样，够用为止：

1. **这一条的正文**——`event.message_str`，永远在内存里，不依赖任何落盘；
2. **被引用的那条**——`Reply` 组件自己带好的文本；
3. **这一轮之前几句**——本体 `GroupChatContext` 在内存里按会话留的 `raw_records`。
   刻意不用 `platform_message_history` 那张表：它是异步落盘的，还可能滞后几小时，
   拿它拼语境等于拿旧话骗模型。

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
UPSTREAM_COUNT = 5
# 每条最多留多少字，防止一条长文把预算吃光
PER_MESSAGE_CHARS = 80

_STATE: dict[str, Any] = {"budget": MAX_CHARS, "enabled": True, "plugin_ctx": None}


def configure(budget: int, enabled: bool = True) -> None:
    _STATE["budget"] = max(0, int(budget or 0))
    _STATE["enabled"] = bool(enabled)


def install(plugin_ctx: Any) -> None:
    """记下插件上下文，供取配置用。真正的钩子挂在 main 的请求包装上。"""
    _STATE["plugin_ctx"] = plugin_ctx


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


def _group_context_module():
    """本体那个在内存里按会话留原文的 GroupChatContext 实例。

    它跟群聊上下文注入用的是同一份数据，所以永远是最新的——
    数据库那张表是异步落盘的，靠不住。
    """
    try:
        from astrbot.core.star.star import star_map

        for metadata in list(star_map.values()):
            instance = getattr(metadata, "star_cls", None)
            module = getattr(instance, "group_chat_context", None)
            if module is not None:
                return module
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 拿不到群聊上下文模块：%s", exc)
    return None


def _upstream_texts(event: Any) -> list[str]:
    """这一轮之前几句的原文。取不到就返回空。"""
    module = _group_context_module()
    if module is None:
        return []
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        records = getattr(module, "raw_records", {}).get(umo)
        if not records:
            return []
        raw = list(records)
        # 当前这条可能已经在里面了，切掉它和它之后的
        index = event.get_extra("_group_context_raw_idx", None)
        if isinstance(index, int) and 0 <= index <= len(raw):
            raw = raw[:index]
        else:
            raw = raw[:-1] if raw else raw
        return raw[-UPSTREAM_COUNT:]
    except Exception as exc:  # noqa: BLE001
        logger.debug("[转述语境] 取前几句失败：%s", exc)
        return []


def build_hint(event: Any) -> str:
    """拼出交给转述模型的语境。拼不出东西就返回空串。"""
    budget = int(_STATE.get("budget") or 0)
    if budget <= 0:
        return ""

    try:
        current = _clip(str(getattr(event, "message_str", "") or ""), budget)
    except Exception:  # noqa: BLE001
        current = ""

    pieces: list[str] = []
    for item in _upstream_texts(event):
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
            return

        hint = build_hint(event)
        if not hint:
            return

        kwargs["prompt"] = prompt + NOTICE.format(context=hint)
        logger.debug("[转述语境] 已补上 %d 字会话文本", len(hint))
    except Exception as exc:  # noqa: BLE001
        # 补语境出错绝不能把转述搞挂
        logger.debug("[转述语境] 跳过：%s", exc)
