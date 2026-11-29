"""基础设施层 - 提供商注册表"""

from __future__ import annotations

from threading import Lock
from typing import Callable, Optional

from src.domain.value_objects.llm_config import LLMConfig, LLMProvider
from src.infrastructure.llm.config import LLMSettings
from src.infrastructure.llm.providers.base import ProviderAdapter


class ProviderRegistry:
    """提供商注册表（单例）

    管理和查找 LLM 提供商适配器。
    """

    _instance: Optional["ProviderRegistry"] = None
    _instance_lock = Lock()

    def __init__(self):
        self._default_adapters: tuple[Callable[[LLMSettings], ProviderAdapter], ...] = ()
        self._providers: list[ProviderAdapter] = []

    @classmethod
    def get_instance(cls) -> "ProviderRegistry":
        """获取单例实例"""
        with cls._instance_lock:
            if cls._instance is None:
                from src.infrastructure.llm.providers.openai_provider import OpenAICompatibleProvider
                from src.infrastructure.llm.providers.anthropic_provider import AnthropicProvider

                registry = cls()
                registry._default_adapters = (OpenAICompatibleProvider, AnthropicProvider)
                cls._instance = registry
            return cls._instance

    def register(self, adapter: ProviderAdapter) -> None:
        """注册提供商适配器"""
        self._providers.append(adapter)

    def get_adapter(self, config: LLMConfig, *, settings: LLMSettings | None = None) -> ProviderAdapter:
        """获取提供商适配器

        Args:
            config: LLM 配置
            settings: 本次构造使用的配置，供内置适配器读取凭据和地址

        Returns:
            提供商适配器实例

        Raises:
            LLMProviderNotSupportedError: 当没有适配器支持该提供商时
        """
        from src.domain.exceptions import LLMProviderNotSupportedError

        for factory in self._default_adapters:
            if settings is None:
                settings = LLMSettings()
            adapter = factory(settings)
            if adapter.supports(config.provider):
                return adapter

        for adapter in self._providers:
            if adapter.supports(config.provider):
                return adapter

        raise LLMProviderNotSupportedError(f"不支持的 LLM 提供商: {config.provider}")

    def list_available_providers(self) -> list[str]:
        """列出所有可用的提供商"""
        return [p.value for p in LLMProvider]
