"""Actions the connector builder imports from an OpenAPI document can be called.

``connector_import_openapi`` read the document with a parser of its own: a
body field became the literal text ``<name>`` in every request, and a body
behind a ``$ref`` was not declared at all.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from fim_one.core.tool.builtin.connector_builder import ConnectorImportOpenAPITool
from fim_one.core.tool.connector import adapter as adapter_mod
from fim_one.core.tool.connector.adapter import ConnectorToolAdapter
from fim_one.db import create_session
from fim_one.db.models.connector import Connector, ConnectorAction
from tests.audit.harness import World, world  # noqa: F401

BASE_URL = "https://crm.example.test"
CUSTOMER = {
    "type": "object",
    "required": ["name"],
    "properties": {"name": {"type": "string"}, "phone": {"type": "string"}},
}


def _openapi_3(body_schema: dict[str, Any]) -> dict[str, Any]:
    path_id = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
    return {
        "openapi": "3.0.0",
        "components": {"schemas": {"Customer": CUSTOMER}},
        "paths": {
            "/customers/{id}": {
                "parameters": [path_id],
                "put": {
                    "operationId": "updateCustomer",
                    "requestBody": {"content": {"application/json": {"schema": body_schema}}},
                },
                "get": {"operationId": "getCustomer"},
            }
        },
    }


SWAGGER_2 = {
    "swagger": "2.0",
    "definitions": {"Customer": CUSTOMER},
    "paths": {
        "/customers/{id}": {
            "parameters": [{"name": "id", "in": "path", "required": True, "type": "integer"}],
            "put": {
                "operationId": "updateCustomer",
                "parameters": [
                    {"name": "body", "in": "body", "schema": {"$ref": "#/definitions/Customer"}}
                ],
            },
            "get": {"operationId": "getCustomer"},
        }
    },
}


async def _import(world: World, spec: dict[str, Any]) -> dict[str, ConnectorAction]:  # noqa: F811
    alice = await world.user("alice")
    await world.add(
        Connector(id="conn-1", user_id=alice.id, name="crm", base_url=BASE_URL, auth_type="none")
    )
    tool = ConnectorImportOpenAPITool(connector_id="conn-1", user_id=alice.id)
    assert json.loads(await tool.run(spec=spec))["imported"] == 2
    async with create_session() as db:
        actions = (await db.execute(select(ConnectorAction))).scalars().all()
    return {action.name: action for action in actions}


@pytest.mark.parametrize(
    "spec",
    [
        pytest.param(_openapi_3(CUSTOMER), id="inline"),
        pytest.param(_openapi_3({"$ref": "#/components/schemas/Customer"}), id="ref"),
        pytest.param(SWAGGER_2, id="swagger2"),
    ],
)
async def test_an_imported_action_sends_the_arguments_of_the_call(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    spec: dict[str, Any],
) -> None:
    sent: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(adapter_mod, "validate_url", lambda *a, **k: None)
    monkeypatch.setattr(
        adapter_mod,
        "get_safe_async_client",
        lambda **k: httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    action = (await _import(world, spec))["updateCustomer"]
    tool = ConnectorToolAdapter(
        connector_name="crm",
        connector_base_url=BASE_URL,
        connector_auth_type="none",
        connector_auth_config=None,
        action_name=action.name,
        action_description=action.description or "",
        action_method=action.method,
        action_path=action.path,
        action_parameters_schema=action.parameters_schema,
        action_request_body_template=action.request_body_template,
        action_response_extract=None,
        action_requires_confirmation=False,
        on_call_complete=None,
    )

    await tool.run(id=7, name="Wang", phone="123")

    assert str(sent[0].url) == f"{BASE_URL}/customers/7"
    assert json.loads(sent[0].content) == {"name": "Wang", "phone": "123"}
    assert tool.parameters_schema == {
        "type": "object",
        "properties": {"id": {"type": "integer"}, **CUSTOMER["properties"]},
        "required": ["id", "name"],
    }


async def test_an_imported_write_asks_for_confirmation(world: World) -> None:  # noqa: F811
    actions = await _import(world, SWAGGER_2)

    assert actions["updateCustomer"].requires_confirmation is True
    assert actions["getCustomer"].requires_confirmation is False
