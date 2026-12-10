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

from contextvars import ContextVar
from typing import Any

from astrbot.api import logger

# 本体处理"引用消息里的图"时，写死在代码里的那句提示词。
# 临时包装只认这一句——它不会出现在别的调用里。
QUOTE_CAPTION_PROMPT = "Please describe the image content."

# 这条任务正在做「引用图片转述」时，这里放着配置里那句中文提示词。
# 是"当前任务"上的标记，不是 provider 身上的属性：任务结束就没了，
# 并发时也不会互相污染。
_PENDING: ContextVar[str] = ContextVar("toolmsg_quote_caption_prompt", default="")


def apply_pending_prompt(kwargs: dict) -> None:
    """请求层调用：这条任务正在转述引用图，就把本体的那句英文换成配置里的。

    只认本体写死的那句英文；别的调用（选图、检索词、任何插件的）一个字不碰。
    """
    try:
        configured = _PENDING.get()
        if not configured:
            return
        prompt = kwargs.get("prompt")
        if not isinstance(prompt, str):
            return
        text = prompt.strip()
        if not text.startswith(QUOTE_CAPTION_PROMPT):
            return
        # 动图那类会在后面接一段附注，原样留住
        kwargs["prompt"] = configured + text[len(QUOTE_CAPTION_PROMPT) :]
    except Exception:  # noqa: BLE001
        return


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
            attributes = getattr(provider, "__dict__", None)
            hooked = getattr(provider, "_quote_vision_hooked", False)
            inner = attributes.get("text_chat") if isinstance(attributes, dict) else None
            # 认两种痕迹：带标记的，或者实例上趴着本模块闭包的（旧代码可能只留了后者）
            if not hooked and str(
                getattr(inner, "__module__", "") or ""
            ) != __name__:
                continue
            if isinstance(attributes, dict):
                attributes.pop("text_chat", None)
            try:
                delattr(provider, "_quote_vision_hooked")
            except Exception:  # noqa: BLE001
                setattr(provider, "_quote_vision_hooked", False)
            logger.info("[引用图片语境] 摘掉一个上一次遗留的临时包装")
        except Exception:  # noqa: BLE001
            continue


def _repair_context(plugin_ctx: Any) -> None:
    """把可能被旧做法改坏的「取 provider」两个方法还原回类上的实现。

    旧做法临时替换过这两个方法；两次并发时会把对方存成"原方法"，
    还原之后留在实例上的那个包装就永远不撤了——之后谁通过它取 provider，
    拿到的都带着改提示词的包装。这里认一下：实例属性里有属于本模块的闭包，
    就删掉，让它回落到类方法。
    """
    attributes = getattr(plugin_ctx, "__dict__", None)
    if not isinstance(attributes, dict):
        return
    for name in ("get_provider_by_id", "get_using_provider_async"):
        current = attributes.get(name)
        if current is None:
            continue
        if str(getattr(current, "__module__", "") or "") != __name__:
            continue
        try:
            delattr(plugin_ctx, name)
            logger.info("[引用图片语境] 还原一个上一次遗留的取模型包装：%s", name)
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
        """走原逻辑，只把转述那次调用的提示词接回配置。

        做法变了：不再给 provider 挂临时包装。
        那套包装是挂在实例上的，并发时两次包装互相把对方存成"原方法"，
        还回去就还错了，最后会留下一个永远不撤的包装——之后走这台模型的
        每一次调用都被改成转述句，表情管理器选图那次就被改成
        「请用中文描述画面」却没有图，模型只能反问要图。

        现在只在**当前这条任务**上打一个标记；请求层看见标记、又看见本体
        写死的这句英文，才换提示词。任务一结束标记自动消失，provider 上
        一个字节也不留。
        """
        configured = _configured_prompt(plugin_context, event)
        if not configured:
            return await original(
                event, req, img_cap_prov_id, plugin_context, *args, **kwargs
            )

        token = _PENDING.set(configured)
        try:
            return await original(
                event, req, img_cap_prov_id, plugin_context, *args, **kwargs
            )
        finally:
            try:
                _PENDING.reset(token)
            except Exception:  # noqa: BLE001
                _PENDING.set("")

    setattr(patched, "_quote_vision_wrapped", True)
    patched.__wrapped__ = original  # type: ignore[attr-defined]
    agent_module._process_quote_message = patched
    _STATE.update(installed=True, original=original)
    return True


def install(enabled: bool, plugin_ctx: Any = None) -> str:
    if plugin_ctx is not None:
        _clear_stale_hooks(plugin_ctx)
        _repair_context(plugin_ctx)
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
