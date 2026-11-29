"""Historical tool imports and the metadata consumers exposed to callers."""

from typing import get_args, get_type_hints

import httpx
import pytest
from fastapi import FastAPI

from src.domain import tools
from src.domain.agent_loop.prompt_assemble_service import PromptAssembleService
from src.domain.agent_loop.prompt_template import PromptTemplate
from src.domain.entities import tool as public_legacy
from src.domain.entities.conversation import ToolCall as ConversationToolCall
from src.domain.entities.tool import call, definition, registered
from src.infrastructure.adapters.langchain_adapter import LangChainAdapter
from src.infrastructure.tools.register.registry import ToolRegistry
from src.presentation.routes.agents import create_tool_registry, router


async def noop(*args, **kwargs):
    raise AssertionError("Catalog reads must not execute tools")


@pytest.mark.parametrize(
    ("module", "name"),
    [
        (definition, "ToolParameter"),
        (definition, "ToolDef"),
        (call, "ToolCall"),
        (call, "ToolCallState"),
    ],
)
def test_documented_tool_types_share_their_runtime_identity(module, name):
    assert getattr(module, name) is getattr(tools, name) is getattr(public_legacy, name)


def test_execution_call_and_conversation_record_keep_their_own_contracts():
    attempt = call.ToolCall(task_id="task", name="lookup", input={"term": "hi"})
    entry = ConversationToolCall(id="event", name="lookup", arguments={"term": "hi"})
    assert attempt.state.value == "validating"
    assert entry.status == "pending"
    assert not isinstance(entry, tools.ToolCall)


def test_registered_tool_defaults_follow_the_original_import_and_explicit_policy():
    canonical = tools.RegisteredTool("lookup", "Lookup", noop)
    legacy = registered.RegisteredTool("lookup", "Lookup", noop)
    assert public_legacy.RegisteredTool is tools.RegisteredTool
    assert canonical.policy is None
    assert legacy.policy == tools.ToolPolicy()
    assert legacy.policy is not registered.RegisteredTool("another", "Another", noop).policy
    assert registered.RegisteredTool("lookup", "Lookup", noop, policy=None).policy is None
    policy = tools.ToolPolicy(timeout_ms=7)
    assert (
        registered.RegisteredTool("lookup", "Lookup", noop, [], "", "docs", policy).policy is policy
    )
    assert isinstance(legacy, tools.RegisteredTool)
    assert get_type_hints(registered.RegisteredTool)["func"] == registered.ToolFunction
    assert get_args(get_args(registered.ToolFunction)[1])[-1] is tools.ToolResult


async def test_registry_metadata_reaches_prompt_catalog_and_llm_schema():
    params = [
        definition.ToolParameter("term", "string", "Search term"),
        definition.ToolParameter("mode", "string", "Mode", False, ["short", "full"]),
        definition.ToolParameter("count", "integer", "Count", False, []),
    ]
    legacy = registered.RegisteredTool("lookup", "Lookup", noop, params, "Matches", "docs")
    registry = ToolRegistry()
    registry.register(legacy)
    registry.register(tools.RegisteredTool("clock", "Clock", noop))

    definitions = registry.get_tool_defs()
    prompt = PromptAssembleService().assemble(PromptTemplate(id="a", name="A"), tools=definitions)
    assert "# Available Tools\n\n- lookup\n- clock" in prompt.system_message
    assert prompt.layers["tools_count"] == 2
    assert LangChainAdapter.tool_defs_to_openai_functions(registry) == [
        {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "Lookup",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "term": {"type": "string", "description": "Search term"},
                        "mode": {
                            "type": "string",
                            "description": "Mode",
                            "enum": ["short", "full"],
                        },
                        "count": {"type": "integer", "description": "Count"},
                    },
                    "required": ["term"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "clock",
                "description": "Clock",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[create_tool_registry] = lambda: registry
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/agents/tools", params={"category": "docs"})
    assert response.status_code == 200
    assert response.json() == {
        "tools": [
            {
                "name": "lookup",
                "description": "Lookup",
                "category": "docs",
                "returns": "Matches",
                "parameters": [
                    {
                        "name": "term",
                        "type": "string",
                        "description": "Search term",
                        "required": True,
                        "enum": None,
                    },
                    {
                        "name": "mode",
                        "type": "string",
                        "description": "Mode",
                        "required": False,
                        "enum": ["short", "full"],
                    },
                    {
                        "name": "count",
                        "type": "integer",
                        "description": "Count",
                        "required": False,
                        "enum": [],
                    },
                ],
            }
        ],
        "total": 1,
    }
    assert definitions[0] == tools.ToolDef("lookup", "Lookup", params, "Matches", "docs")
