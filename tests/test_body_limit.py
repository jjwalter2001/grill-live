"""The body limit holds for declared and for chunked bodies."""

import httpx
import pytest
from fastapi import FastAPI, Request

from grill_live.auth import make_session_cookie, token_matches, verify_session_cookie
from grill_live.body_limit import BodySizeLimit


async def _post(content) -> httpx.Response:
    app = FastAPI()
    app.add_middleware(BodySizeLimit, max_bytes=100)

    @app.post("/")
    async def echo(request: Request):
        return {"size": len(await request.body())}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post("/", content=content)


async def _chunks(count: int):
    for _ in range(count):
        yield b"x" * 25


async def test_body_up_to_the_limit_reaches_the_app():
    assert (await _post(b"x" * 100)).json() == {"size": 100}
    assert (await _post(_chunks(4))).json() == {"size": 100}


async def test_larger_body_is_refused_with_or_without_a_declared_length():
    assert (await _post(b"x" * 101)).status_code == 413
    assert (await _post(_chunks(5))).status_code == 413


@pytest.mark.parametrize("candidate", ["sécret", "geheim\u00a0", ""])
def test_token_with_other_characters_is_wrong_and_not_an_error(candidate):
    assert not token_matches(candidate, "secret")
    assert token_matches("sécret", "sécret")
    stamp = make_session_cookie("secret").split(".")[0]
    assert not verify_session_cookie(f"{stamp}.{candidate}", "secret")
