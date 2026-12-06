"""Request wrappers: method names, sent params and parsed responses."""

from typing import TYPE_CHECKING, Any

from codexed import CodexClient


if TYPE_CHECKING:
    from pydantic import BaseModel


def fake_client(responses: dict[str, Any]) -> tuple[CodexClient, list[tuple[str, dict[str, Any]]]]:
    client = CodexClient()
    sent: list[tuple[str, dict[str, Any]]] = []

    async def send_request(method: str, params: BaseModel | None = None) -> Any:
        dumped = params.model_dump(by_alias=True, exclude_none=True) if params else {}
        sent.append((method, dumped))
        return responses.get(method, {})

    client.dispatch.send_request = send_request  # type: ignore[method-assign]
    return client, sent


async def test_voice_settings_read_and_write() -> None:
    voices = {"selected": "juniper", "voices": [{"voice": "juniper", "name": "Juniper"}]}
    client, sent = fake_client({"account/voiceSettings/read": voices})
    settings = await client.account.voice_settings_read()
    assert settings.selected == "juniper"
    assert [(v.voice, v.name) for v in settings.voices] == [("juniper", "Juniper")]
    await client.account.voice_settings_write("cove")
    assert sent == [
        ("account/voiceSettings/read", {}),
        ("account/voiceSettings/write", {"voice": "cove"}),
    ]


async def test_mcp_server_status_list_filters_by_connector() -> None:
    client, sent = fake_client({"mcpServerStatus/list": {"data": []}})
    response = await client.mcp_server_status_list(connector_id="conn-1", limit=5)
    assert response.data == []
    assert sent == [("mcpServerStatus/list", {"connectorId": "conn-1", "limit": 5})]
