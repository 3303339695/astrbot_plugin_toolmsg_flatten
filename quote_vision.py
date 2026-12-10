"""引用消息里的图片，转述时用回配置里那句提示词。

本体处理"引用一条消息"时，如果被引用的是图片、而主模型看不了图，会调一次
图片转述模型，把图换成文字塞进 <Quoted Message> 里。

问题在于：那次转述用的提示词是写死的一句英文（"Please describe the image
content."），跟其他几条路不统一。

这个模块只改一件事：把那次调用的提示词接回配置。语境不在这里拼——统一由
caption_context 在请求包装那一层补，出口只能有一个。别的分支（主模型能看图、
没配转述模型、动图）全部按原样走本体逻辑。
"""

from __future__ import annotations

from typing import Any

from astrbot.api import logger

# 本体处理"引用消息里的图"时，写死在代码里的那句提示词。
# 临时包装只认这一句——它不会出现在别的调用里。
QUOTE_CAPTION_PROMPT = "Please describe the image content."

_STATE: dict[str, Any] = {
    "installed": False,
    "original": None,
}


def _clear_stale_hooks(plugin_ctx: Any) -> None:
    """把上一次可能没还干净的临时包装摘掉。

    包装是挂在 provider 实例上的；万一插件重载时正赶上它在用，
    旧闭包就留在了那个实例上，之后所有调用都会被它改提示词。
    实例上有这个标记的，直接把 text_chat 这一层摘掉，退回类上的实现。
    """
    try:
        providers = list(plugin_ctx.get_all_providers())
    except Exception:  # noqa: BLE001
        return
    for provider in providers:
        try:
            if not getattr(provider, "_quote_vision_hooked", False):
                continue
            provider.__dict__.pop("text_chat", None)
            try:
                delattr(provider, "_quote_vision_hooked")
            except Exception:  # noqa: BLE001
                setattr(provider, "_quote_vision_hooked", False)
            logger.info("[引用图片语境] 摘掉一个上一次遗留的临时包装")
        except Exception:  # noqa: BLE001
            continue


def _configured_prompt(plugin_ctx: Any, event: Any) -> str:
    """取本体配置里那个图片描述提示词。

    引用图片这条路的提示词是写死在代码里的，跟其他三条路不统一。
    这里把它接回配置：只要配置里填了，就用配置的，让四条路口径一致。
    语境不在这里拼——统一由 caption_context 在请求包装那一层补。
    """
    try:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cfg = plugin_ctx.get_config(umo=umo) or {}
        pset = cfg.get("provider_settings", {}) or {}
        return str(pset.get("image_caption_prompt") or "").strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[引用图片语境] 读配置里的提示词失败：%s", exc)
        return ""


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
        configured = _configured_prompt(plugin_context, event)

        def _base_prompt(original: str) -> str:
            """优先用配置里的提示词，让这条路跟其他三条口径一致。"""
            return configured or original

        if not configured:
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
                    # 只认本体引用图片那一次：它写死的提示词就是这句英文。
                    # 不加这道门，包着的那几秒里，同一台转述模型上的任何别的
                    # 调用（表情管理器选图、检索词生成……）都会被顺手改成转述句，
                    # 于是模型收到一句「描述图片」却没有图，只能反问要图。
                    if isinstance(prompt, str) and prompt.strip().startswith(
                        QUOTE_CAPTION_PROMPT
                    ):
                        kw["prompt"] = _base_prompt(prompt)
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


def install(enabled: bool, plugin_ctx: Any = None) -> str:
    if plugin_ctx is not None:
        _clear_stale_hooks(plugin_ctx)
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
