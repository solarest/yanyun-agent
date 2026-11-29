"""测试 - LLM 工厂"""
from unittest.mock import patch, MagicMock

from src.infrastructure.llm.model_factory import create_chat_model


def test_create_chat_model_with_openai():
    """测试创建 OpenAI 模型"""
    with patch("src.infrastructure.llm.providers.registry.ProviderRegistry.get_instance") as mock_registry:
        # 配置 mock
        mock_adapter = MagicMock()
        mock_model = MagicMock()
        mock_adapter.create_model.return_value = mock_model
        mock_registry.return_value.get_adapter.return_value = mock_adapter
        
        model = create_chat_model(model="gpt-4", temperature=0.7)
        
        assert model == mock_model
        config = mock_adapter.create_model.call_args.args[0]
        assert config.max_tokens == 100000


def test_create_chat_model_with_anthropic():
    """测试创建 Anthropic 模型"""
    with patch("src.infrastructure.llm.providers.registry.ProviderRegistry.get_instance") as mock_registry:
        mock_adapter = MagicMock()
        mock_model = MagicMock()
        mock_adapter.create_model.return_value = mock_model
        mock_registry.return_value.get_adapter.return_value = mock_adapter
        
        model = create_chat_model(model="claude-3-sonnet", provider="anthropic")
        
        assert model == mock_model


def test_create_chat_model_uses_max_tokens_from_env(monkeypatch):
    """测试默认最大输出 token 可通过环境变量配置"""
    monkeypatch.setenv("LLM_DEFAULT_MAX_TOKENS", "4096")
    with patch("src.infrastructure.llm.providers.registry.ProviderRegistry.get_instance") as mock_registry:
        mock_adapter = MagicMock()
        mock_model = MagicMock()
        mock_adapter.create_model.return_value = mock_model
        mock_registry.return_value.get_adapter.return_value = mock_adapter

        model = create_chat_model(model="qwen3-max", provider="qwen")

        assert model == mock_model
        config = mock_adapter.create_model.call_args.args[0]
        assert config.max_tokens == 4096


def test_model_build_uses_one_current_settings_snapshot(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.infrastructure.llm.config import LLMSettings
    from src.infrastructure.llm.llm_provider_impl import LLMProviderImpl
    from src.infrastructure.llm.providers import anthropic_provider, openai_provider
    from src.infrastructure.llm.providers.registry import ProviderRegistry

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ProviderRegistry, "_instance", None)

    reads = []
    init_settings = LLMSettings.__init__

    def record_read(settings, *args, **kwargs):
        init_settings(settings, *args, **kwargs)
        reads.append(settings.default_model)

    monkeypatch.setattr(LLMSettings, "__init__", record_read)

    def capture(**options):
        return SimpleNamespace(options=options)

    monkeypatch.setattr(openai_provider, "ChatOpenAI", capture)
    monkeypatch.setattr(openai_provider, "ChatDeepSeek", capture)
    monkeypatch.setattr(anthropic_provider, "ChatAnthropic", capture)
    factory = LLMProviderImpl()
    monkeypatch.setenv("LLM_DEFAULT_PROVIDER", "openai")
    monkeypatch.setenv("LLM_DEFAULT_TEMPERATURE", "0.33")
    for label, budget, timeout, retries in (("first", 1200, 61, 1), ("second", 1800, 91, 8)):
        monkeypatch.setenv("LLM_DEFAULT_MODEL", f"model-{label}")
        monkeypatch.setenv("LLM_DEFAULT_MAX_TOKENS", str(budget))
        monkeypatch.setenv("LLM_DEFAULT_MAX_RETRIES", str(retries))
        monkeypatch.setenv("LLM_DEFAULT_TIMEOUT", str(timeout))
        monkeypatch.setenv("OPENAI_API_KEY", f"test-openai-{label}")
        monkeypatch.setenv("OPENAI_API_BASE", f"https://{label}.example.invalid")
        monkeypatch.setenv("ANTHROPIC_API_KEY", f"test-anthropic-{label}")
        monkeypatch.setenv("DEEPSEEK_API_KEY", f"test-deepseek-{label}")

        default = factory.create_chat_model().options
        anthropic = factory.create_chat_model("claude-local", temperature=0.21).options
        deepseek = factory.create_chat_model("deepseek-local").options
        assert default["model"] == f"model-{label}"
        assert default["temperature"] == 0.7
        assert default["api_key"] == f"test-openai-{label}"
        assert default["base_url"] == f"https://{label}.example.invalid"
        assert anthropic["temperature"] == 0.21
        assert anthropic["anthropic_api_key"] == f"test-anthropic-{label}"
        assert deepseek["api_key"] == f"test-deepseek-{label}"
        for options in (default, anthropic, deepseek):
            assert (options["timeout"], options["max_retries"], options["max_tokens"]) == (timeout, retries, budget)
    assert reads == ["model-first"] * 3 + ["model-second"] * 3


def test_factory_keeps_explicitly_registered_adapter(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.domain.value_objects.llm_config import LLMProvider
    from src.infrastructure.llm.providers.registry import ProviderRegistry

    monkeypatch.chdir(tmp_path)
    registry = ProviderRegistry()
    monkeypatch.setattr(ProviderRegistry, "_instance", registry)
    custom = MagicMock()
    custom.supports.side_effect = lambda provider: provider == LLMProvider.AZURE_OPENAI
    custom.create_model.return_value = SimpleNamespace()
    registry.register(custom)
    monkeypatch.setenv("LLM_DEFAULT_MAX_TOKENS", "1800")
    assert create_chat_model("deployment", provider="azure_openai") is custom.create_model.return_value
    assert custom.create_model.call_args.args[0].max_tokens == 1800
