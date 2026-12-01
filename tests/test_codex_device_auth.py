import httpx
import pytest

from custom_components.codex_assist.codex_auth import (
    CodexAuthClient,
    CodexAuthorizationCode,
)


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeHttpClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("no fake response queued")
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_request_device_code_posts_codex_json_request_and_returns_pairing_data():
    http = FakeHttpClient(
        [
            FakeResponse(
                200,
                {
                    "user_code": "ABCD-EFGH",
                    "device_auth_id": "device-auth-1",
                    "interval": 7,
                },
            )
        ]
    )
    client = CodexAuthClient(http_client=http)

    code = await client.request_device_code()

    assert code.user_code == "ABCD-EFGH"
    assert code.device_auth_id == "device-auth-1"
    assert code.verification_uri == "https://auth.openai.com/codex/device"
    assert code.interval == 7
    assert http.calls == [
        (
            "https://auth.openai.com/api/accounts/deviceauth/usercode",
            {
                "json": {"client_id": "app_EMoamEEZ73f0CkXaXp7hrann"},
                "headers": {"Content-Type": "application/json"},
                "timeout": httpx.Timeout(30.0, connect=15.0),
            },
        )
    ]


@pytest.mark.asyncio
async def test_request_device_code_raises_when_required_fields_are_missing():
    http = FakeHttpClient([FakeResponse(200, {"user_code": "ABCD-EFGH"})])
    client = CodexAuthClient(http_client=http)

    with pytest.raises(RuntimeError, match="missing device_auth_id"):
        await client.request_device_code()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [403, 404])
async def test_poll_device_code_returns_none_while_authorization_is_pending(status_code):
    http = FakeHttpClient([FakeResponse(status_code, {"error": "pending"})])
    client = CodexAuthClient(http_client=http)

    result = await client.poll_device_code(
        device_auth_id="device-auth-1",
        user_code="ABCD-EFGH",
    )

    assert result is None
    assert http.calls == [
        (
            "https://auth.openai.com/api/accounts/deviceauth/token",
            {
                "json": {
                    "device_auth_id": "device-auth-1",
                    "user_code": "ABCD-EFGH",
                },
                "headers": {"Content-Type": "application/json"},
                "timeout": httpx.Timeout(30.0, connect=15.0),
            },
        )
    ]


@pytest.mark.asyncio
async def test_poll_device_code_returns_authorization_code_after_user_approves():
    http = FakeHttpClient(
        [
            FakeResponse(
                200,
                {
                    "authorization_code": "authorization-1",
                    "code_verifier": "verifier-1",
                },
            )
        ]
    )
    client = CodexAuthClient(http_client=http)

    result = await client.poll_device_code(
        device_auth_id="device-auth-1",
        user_code="ABCD-EFGH",
    )

    assert result == CodexAuthorizationCode(
        authorization_code="authorization-1",
        code_verifier="verifier-1",
    )


@pytest.mark.asyncio
async def test_exchange_authorization_code_posts_form_and_returns_tokens():
    http = FakeHttpClient(
        [FakeResponse(200, {"access_token": "access-1", "refresh_token": "refresh-1"})]
    )
    client = CodexAuthClient(http_client=http)

    tokens = await client.exchange_authorization_code(
        CodexAuthorizationCode(
            authorization_code="authorization-1",
            code_verifier="verifier-1",
        )
    )

    assert tokens.access_token == "access-1"
    assert tokens.refresh_token == "refresh-1"
    assert http.calls == [
        (
            "https://auth.openai.com/oauth/token",
            {
                "data": {
                    "grant_type": "authorization_code",
                    "code": "authorization-1",
                    "redirect_uri": "https://auth.openai.com/deviceauth/callback",
                    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
                    "code_verifier": "verifier-1",
                },
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
                "timeout": httpx.Timeout(30.0, connect=15.0),
            },
        )
    ]


@pytest.mark.asyncio
async def test_exchange_authorization_code_requires_refresh_token():
    http = FakeHttpClient([FakeResponse(200, {"access_token": "access-1"})])
    client = CodexAuthClient(http_client=http)

    with pytest.raises(RuntimeError, match="missing refresh_token"):
        await client.exchange_authorization_code(
            CodexAuthorizationCode(
                authorization_code="authorization-1",
                code_verifier="verifier-1",
            )
        )


@pytest.mark.parametrize("status", [403, 404])
async def test_pending_poll_does_not_decode_response(status):
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, content=b"not json"))
    ) as http:
        assert await CodexAuthClient(http).poll_device_code(
            device_auth_id="test-device", user_code="TEST-CODE"
        ) is None
