"""模型的安全策略拒答：模型服务判定这段内容有风险，拒绝回答。

拒答只说明这一轮的内容过不去，说明不了运行时和模型好坏：这一轮按失败收尾并写明原因，不改实例的
健康记录，也不自动重来（原样再发一次还是一样）。
"""

from __future__ import annotations

MODEL_REFUSED_CODE = "model_refused"
MODEL_REFUSED_MESSAGE = "被模型安全策略拒答，可以改派给用其他模型的 AI 员工"

# Codex 报错自带的类别（codexErrorInfo）：app-server 用驼峰，会话记录里是下划线。
_CODES = frozenset({"cyberPolicy", "cyber_policy"})
# 还没升级的驱动只回传报错原文。
_TEXT = "[codex error] This content was flagged for possible cybersecurity risk"


def is_refusal(code: str, text: str) -> bool:
    """驱动回传的这个错误是不是拒答：有类别按类别认，没有才看原文。"""
    return code in _CODES if code else _TEXT in text
