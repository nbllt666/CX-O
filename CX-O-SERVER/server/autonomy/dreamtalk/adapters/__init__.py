"""DreamTalk 适配器层：把基础设施依赖包装成核心层端口。

四个适配器模块：

- ``llm``：``MockLLMClient``（确定性离线）与 ``CXOModelRouterAdapter``（CX-O 模型路由）
- ``memory``：``CXOMemorySource``（只读记忆采集）与 ``ManualMemorySource``（测试注入）
- ``store``：``SQLiteSessionStore``（短连接 + WAL）与 ``MemorySessionStore``（测试替身）
- ``events``：``NullEventSink``（默认空实现）与 ``WSEventSink``（WebSocket 广播）
"""

from .events import NullEventSink, WSEventSink
from .llm import CXOModelRouterAdapter, MockLLMClient
from .memory import CXOMemorySource, ManualMemorySource
from .store import MemorySessionStore, SQLiteSessionStore

__all__ = [
    "CXOMemorySource",
    "CXOModelRouterAdapter",
    "ManualMemorySource",
    "MemorySessionStore",
    "MockLLMClient",
    "NullEventSink",
    "SQLiteSessionStore",
    "WSEventSink",
]
