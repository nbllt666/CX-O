"""CX-O-Autonomy 安全层——ContentGate 内容闸门。

对外输出进入发布通道前做内容安全检查，采取 fail-closed（异常即拒绝）策略：
- 若注入防火墙对象，调用其 filter_message(content, user_id, username, source="autonomy")
  得到 FilterResult（allowed/reason/decision/risk），allowed=False 则拒绝；
  source 为统一审核管线的来源标记（签名不支持的旧实现回退三参调用）；
- 可选人设一致性轻校验 persona_check(content) -> bool，支持同步或异步回调；
- 未注入防火墙时，仅做基础长度/空内容检查（此时基础检查是唯一防线）；
- enabled=False 时闸门关闭，直接放行（允许绕过）。

模型层（D4 口径对齐）：规则层放行后可**尽力调度**一次模型复核
`moderation_hook(user_id, content)`（由接线层注入，复用统一审核服务
`firewall_v3.judge_many`）。该调度不改变闸门结论（规则层仍为唯一同步防线），
无运行事件循环时跳过并累加 `hook_skipped`，异常同样只跳过不阻断。

返回结构：{"allowed": bool, "reason": str, "checks": {...}}
其中 `checks["moderation"]` 为 `{"scheduled": bool}`（只增字段，不放宽拒绝条件）。
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable, Dict, Optional

# 未注入防火墙时的基础内容长度上限（字符数）
MAX_CONTENT_LENGTH = 10000

# 模块级模型复核钩子默认值：由接线层（`server/services/live_client.py::
# _wire_firewall_services`）注入，使三入口复用同一审核服务；实例可覆盖。
_default_moderation_hook: Optional[Callable[[str, str], Any]] = None


def set_default_moderation_hook(hook: Optional[Callable[[str, str], Any]]) -> None:
    """注册 / 清空进程级模型复核钩子（签名 `hook(user_id, content)`）。"""
    global _default_moderation_hook
    _default_moderation_hook = hook


def get_default_moderation_hook() -> Optional[Callable[[str, str], Any]]:
    """返回当前进程级模型复核钩子（未注入时为 None）。"""
    return _default_moderation_hook


def _get_running_loop() -> Any:
    """返回当前运行事件循环（无循环时抛 `RuntimeError`）；单点封装便于测试替身。"""
    return asyncio.get_running_loop()


class ContentGate:
    """内容闸门：防火墙 + 人设校验 + 基础检查，fail-closed 拒绝。"""

    def __init__(
        self,
        firewall: Optional[object] = None,
        persona_check: Optional[Callable[..., Any]] = None,
        enabled: bool = True,
        moderation_hook: Optional[Callable[[str, str], Any]] = None,
    ) -> None:
        # 防火墙对象需暴露 filter_message(content, user_id, username) 返回 FilterResult
        self.firewall = firewall
        # 人设校验回调：persona_check(content) -> bool，可同步或异步
        self.persona_check = persona_check
        self.enabled = enabled
        # 模型复核钩子：moderation_hook(user_id, content)，返回 awaitable 或 None
        self.moderation_hook = moderation_hook
        # 因无运行事件循环 / 调度失败而跳过的模型复核次数（可观测，不阻断）
        self.hook_skipped = 0

    def set_moderation_hook(
        self, hook: Optional[Callable[[str, str], Any]]
    ) -> None:
        """覆盖本实例的模型复核钩子（`None` 表示回落到进程级默认钩子）。"""
        self.moderation_hook = hook

    def _resolve_hook(self) -> Optional[Callable[[str, str], Any]]:
        """实例钩子优先，其次进程级默认钩子。"""
        return self.moderation_hook or _default_moderation_hook

    def _schedule_moderation(self, content: str, user_id: str) -> Dict[str, Any]:
        """尽力调度模型层复核，返回 `{"scheduled": bool}`（绝不抛异常）。

        无运行事件循环（同步上下文）时跳过并累加 `hook_skipped`；钩子返回
        awaitable 才创建任务，同步实现直接就地执行完毕。
        """
        hook = self._resolve_hook()
        if hook is None:
            return {"scheduled": False}
        try:
            loop = _get_running_loop()
        except RuntimeError:
            self.hook_skipped += 1
            return {"scheduled": False}
        try:
            outcome = hook(user_id, content)
            if inspect.isawaitable(outcome):
                loop.create_task(outcome)
            return {"scheduled": True}
        except Exception as exc:  # 调度失败只跳过（规则层结论不变）
            self.hook_skipped += 1
            return {"scheduled": False, "error": str(exc)}

    def _basic_check(self, content: str) -> Optional[str]:
        """基础检查：空内容/超长内容命中时返回 reason，否则 None。"""
        if not content or not content.strip():
            return "empty_content"
        if len(content) > MAX_CONTENT_LENGTH:
            return "content_too_long"
        return None

    async def check(
        self,
        content: str,
        user_id: str = "autonomy",
        username: str = "autonomy",
    ) -> Dict[str, Any]:
        """执行内容安全检查，返回 {"allowed": bool, "reason": str, "checks": {...}}。"""
        checks: Dict[str, Any] = {"enabled": self.enabled}

        # 闸门关闭：直接放行
        if not self.enabled:
            return {"allowed": True, "reason": "gate_disabled", "checks": checks}

        # 1) 防火墙（注入时）：allowed=False 则拒绝
        if self.firewall is not None:
            filter_method = getattr(self.firewall, "filter_message", None)
            if filter_method is None:
                return {
                    "allowed": False,
                    "reason": "firewall_missing_filter_message",
                    "checks": checks,
                }
            try:
                # Task 3（D3）：统一审核入口标记来源；旧实现（测试替身等）签名
                # 不接受 source 时回退到三参调用，保持既有断言零改动。
                try:
                    result = filter_method(
                        content, user_id, username, source="autonomy"
                    )
                except TypeError:
                    result = filter_method(content, user_id, username)
                checks["firewall"] = {
                    "applied": True,
                    "allowed": bool(result.allowed),
                    "reason": str(getattr(result, "reason", "")),
                    # 三档判定与风险分透传（只增字段，不放宽任何拒绝条件）
                    "decision": str(getattr(result, "decision", "")),
                    "risk": getattr(result, "risk", 0),
                }
                if not result.allowed:
                    reason = getattr(result, "reason", "") or "content_rejected"
                    return {"allowed": False, "reason": reason, "checks": checks}
            except Exception as exc:  # fail-closed：防火墙异常视为拒绝
                checks["firewall"] = {"applied": True, "error": str(exc)}
                return {"allowed": False, "reason": "firewall_error", "checks": checks}
        else:
            # 2) 未注入防火墙：仅做基础长度/空内容检查
            basic = self._basic_check(content)
            checks["basic"] = {
                "applied": True,
                "empty": basic == "empty_content",
                "too_long": basic == "content_too_long",
            }
            if basic is not None:
                return {"allowed": False, "reason": basic, "checks": checks}

        # 3) 模型层复核（可选，D4 口径对齐）：规则层已放行 → 尽力调度一次统一审核
        #    服务的模型复核；调度与否都不改变本闸门的同步结论（不放宽任何拒绝条件）。
        checks["moderation"] = self._schedule_moderation(content, user_id)

        # 4) 人设一致性校验（可选，同步/异步均可）
        if self.persona_check is not None:
            try:
                if inspect.iscoroutinefunction(self.persona_check):
                    ok = await self.persona_check(content)
                else:
                    ok = self.persona_check(content)
                checks["persona"] = {"applied": True, "allowed": bool(ok)}
                if not ok:
                    return {"allowed": False, "reason": "persona_mismatch", "checks": checks}
            except Exception as exc:  # fail-closed：校验异常视为拒绝
                checks["persona"] = {"applied": True, "error": str(exc)}
                return {"allowed": False, "reason": "persona_error", "checks": checks}

        return {"allowed": True, "reason": "ok", "checks": checks}
