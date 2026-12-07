"""引用消息里的图片，转述时也带上语境。

本体处理"引用一条消息"时，如果被引用的是图片、而主模型看不了图，会调一次
图片转述模型，把图换成文字塞进 <Quoted Message> 里。

问题在于：那次转述用的提示词是写死的一句英文（"Please describe the image
content."），完全不知道用户正问什么。于是描述泛泛，抓不住重点。

这个模块只改一件事：转述时把那句话的语境带上。别的分支（主模型能看图、
没配转述模型、动图）全部按原样走本体逻辑。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

_STATE: dict[str, Any] = {
    "installed": False,
    "original": None,
    "context_chars": 200,
}

# 带语境的说明。跟主路径的写法保持一致：先说这是哪句话的语境，再说该看哪儿。
CONTEXT_TEMPLATE = (
    "这张图是在下面这句话的语境里被引用的：\n"
    "{context}\n"
    "请结合这句话，重点描述它关心的部分；如果话里问的东西在图中看不到，"
    "也要说明没看到。"
)


async def _hint(event: Any, plugin_ctx: Any = None) -> str:
    """拼出语境：被引用的那条 + 之前几句 + 用户这一句，总长压在预算以内。"""
    limit = int(_STATE.get("context_chars") or 0)
    if limit <= 0:
        return ""
    try:
        from . import vision_context

        built = await vision_context.build(event, plugin_ctx)
        if built:
            return built
    except Exception as exc:  # noqa: BLE001
        logger.debug("[引用图片语境] 拼上下文失败，退回本条消息：%s", exc)

    try:
        text = str(getattr(event, "message_str", "") or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    if not text:
        return ""
    if len(text) > limit:
        text = text[:limit].rstrip() + "……"
    return text


def _build_caption_prompt(base: str, hint: str) -> str:
    if not hint:
        return base
    return base + "\n\n" + CONTEXT_TEMPLATE.format(context=hint)


def _install_patch() -> bool:
    try:
        import astrbot.core.astr_main_agent as agent_module
    except Exception as exc:  # noqa: BLE001
        logger.debug("[引用图片语境] 拿不到主模块：%s", exc)
        return False

    original = getattr(agent_module, "_process_quote_message", None)
    if original is None:
        logger.debug("[引用图片语境] 找不到引用消息处理函数")
        return False
    if getattr(original, "_quote_vision_wrapped", False):
        return True

    async def patched(event, req, img_cap_prov_id, plugin_context, *args, **kwargs):
        """走原逻辑，只把转述那次调用的提示词换成带语境的。

        做法：临时给"转述模型"包一层，让它在被调用时换成带语境的提示词，
        调完立刻还原。这样原函数内部一行都不用复制。
        """
        hint = await _hint(event, plugin_context)
        if not hint:
            return await original(
                event, req, img_cap_prov_id, plugin_context, *args, **kwargs
            )

        wrapped: list[tuple[Any, Any]] = []

        def _wrap_provider(provider):
            if provider is None or getattr(provider, "_quote_vision_hooked", False):
                return provider
            try:
                real = provider.text_chat

                async def text_chat_with_hint(*a, **kw):
                    prompt = kw.get("prompt")
                    if isinstance(prompt, str) and prompt.strip():
                        kw["prompt"] = _build_caption_prompt(prompt, hint)
                    return await real(*a, **kw)

                provider.text_chat = text_chat_with_hint
                setattr(provider, "_quote_vision_hooked", True)
                # 记下原方法，事后显式放回去，不用删除属性的方式
                wrapped.append((provider, real))
            except Exception:  # noqa: BLE001
                pass
            return provider

        try:
            # 原函数内部自己会去取 provider，所以这里把"取"这一步也包一层
            real_get_by_id = getattr(plugin_context, "get_provider_by_id", None)
            real_get_using = getattr(plugin_context, "get_using_provider_async", None)

            if callable(real_get_by_id):
                def get_by_id(pid):
                    return _wrap_provider(real_get_by_id(pid))

                plugin_context.get_provider_by_id = get_by_id

            if callable(real_get_using):
                async def get_using(umo):
                    return _wrap_provider(await real_get_using(umo))

                plugin_context.get_using_provider_async = get_using

            return await original(
                event, req, img_cap_prov_id, plugin_context, *args, **kwargs
            )
        finally:
            # 无论成败都把临时改动还回去，绝不能把本体那条路留下副作用
            try:
                if callable(real_get_by_id):
                    plugin_context.get_provider_by_id = real_get_by_id
                if callable(real_get_using):
                    plugin_context.get_using_provider_async = real_get_using
            except Exception:  # noqa: BLE001
                pass
            for provider, real in wrapped:
                try:
                    provider.text_chat = real
                    if hasattr(provider, "_quote_vision_hooked"):
                        try:
                            delattr(provider, "_quote_vision_hooked")
                        except Exception:  # noqa: BLE001
                            setattr(provider, "_quote_vision_hooked", False)
                except Exception:  # noqa: BLE001
                    pass

    setattr(patched, "_quote_vision_wrapped", True)
    patched.__wrapped__ = original  # type: ignore[attr-defined]
    agent_module._process_quote_message = patched
    _STATE.update(installed=True, original=original)
    return True


def install(enabled: bool, context_chars: int = 200) -> str:
    _STATE["context_chars"] = max(0, int(context_chars or 0))
    if not enabled:
        return _restore()
    if _STATE["installed"]:
        return "已在生效"
    if not _install_patch():
        return "没装上（找不到引用消息处理）"
    return "已接管引用图片转述"


def _restore() -> str:
    if not _STATE["installed"]:
        return "关闭"
    try:
        import astrbot.core.astr_main_agent as agent_module

        original = _STATE.get("original")
        if original is not None:
            agent_module._process_quote_message = original
    except Exception as exc:  # noqa: BLE001
        return f"关闭（没还干净：{exc}）"
    _STATE.update(installed=False, original=None)
    return "关闭（已还回本体）"


def uninstall() -> str:
    return _restore()
