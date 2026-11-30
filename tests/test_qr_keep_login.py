from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from goofish_cli.core import browser
from goofish_cli.core import qr_login as qr


def prompt_page(*, visible=True, result_code=100, http_ok=True):
    button = SimpleNamespace(click=AsyncMock())
    heading = SimpleNamespace(is_visible=AsyncMock(return_value=visible), wait_for=AsyncMock())
    heading.locator = Mock(return_value=SimpleNamespace(get_by_text=Mock(return_value=button)))
    title = SimpleNamespace(count=AsyncMock(return_value=1), nth=Mock(return_value=heading))
    frame = SimpleNamespace(
        url="https://passport.goofish.com/mini_login.htm", get_by_text=Mock(return_value=title)
    )
    response = SimpleNamespace(
        url="https://passport.goofish.com/synthetic-confirm",
        request=SimpleNamespace(method="POST", frame=frame),
        ok=http_ok,
        json=AsyncMock(return_value={"content": {"data": {"resultCode": result_code}}}),
    )

    @asynccontextmanager
    async def expect_response(predicate, **kwargs):
        assert predicate(response)
        assert not predicate(
            SimpleNamespace(url=response.url, request=SimpleNamespace(method="GET"))
        )
        assert not predicate(
            SimpleNamespace(
                url=response.url, request=SimpleNamespace(method="POST", frame=object())
            )
        )
        assert not predicate(
            SimpleNamespace(
                url="https://passport.goofish.com.example.test/confirm",
                request=SimpleNamespace(method="POST", frame=frame),
            )
        )
        yield SimpleNamespace(value=resolved(response))

    page = SimpleNamespace(frames=[frame], expect_response=expect_response)
    return page, button, heading


async def resolved(value):
    return value


async def test_visible_keep_login_waits_for_response_and_disappearance():
    page, button, heading = prompt_page()
    assert await qr._accept_keep_login(page, 1000)
    button.click.assert_awaited_once()
    heading.wait_for.assert_awaited_once_with(state="hidden", timeout=1000)


async def test_hidden_template_is_not_clicked():
    page, button, _ = prompt_page(visible=False)
    assert not await qr._accept_keep_login(page, 1000)
    button.click.assert_not_awaited()


@pytest.mark.parametrize("result_code,http_ok", [(500, True), (100, False)])
async def test_keep_login_server_failure_is_not_success(result_code, http_ok):
    page, _, heading = prompt_page(result_code=result_code, http_ok=http_ok)
    with pytest.raises(RuntimeError, match="未成功"):
        await qr._accept_keep_login(page, 1000)
    heading.wait_for.assert_not_awaited()


async def test_untrusted_frame_is_ignored():
    page, button, _ = prompt_page()
    page.frames[0].url = "https://passport.goofish.com.example.test/"
    assert not await qr._accept_keep_login(page, 1000)
    button.click.assert_not_awaited()


@pytest.mark.parametrize("mode", ["absent", "delayed", "failure"])
async def test_login_waits_and_reads_final_cookies(monkeypatch, mode):
    monkeypatch.setenv("GOOFISH_DESKTOP_SANDBOX", "1")
    clock = [0.0]
    monkeypatch.setattr(qr.time, "monotonic", lambda: clock[0])

    async def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(qr.asyncio, "sleep", sleep)
    accepted = [False]
    calls = []

    async def accept(page, timeout):
        calls.append(clock[0])
        if mode == "failure":
            raise TimeoutError("synthetic-private-url-must-not-be-logged")
        if mode == "delayed" and clock[0] >= 0.4 and not accepted[0]:
            accepted[0] = True
            return True
        return False

    monkeypatch.setattr(qr, "_accept_keep_login", accept)
    reads = [0]

    async def cookies():
        reads[0] += 1
        if reads[0] == 1:
            return []
        token = "final" if accepted[0] else "initial"
        return [
            {"name": name, "value": token, "domain": ".goofish.com", "path": "/"}
            for name in ("unb", "_m_h5_tk", "cookie2")
        ]

    page = SimpleNamespace(
        context=SimpleNamespace(cookies=cookies),
        goto=AsyncMock(),
        on=Mock(),
        remove_listener=Mock(),
    )

    @asynccontextmanager
    async def goofish_page(**kwargs):
        yield page

    monkeypatch.setattr(browser, "goofish_page", goofish_page)
    messages = []
    monkeypatch.setattr(
        qr, "logger", SimpleNamespace(info=messages.append, warning=messages.append)
    )
    result = await qr._login_via_qr_async(10)
    if mode == "failure":
        assert result == []
        assert "未保存" in messages[-1]
        assert "synthetic-private-url" not in " ".join(messages)
    else:
        assert clock[0] >= 2
        assert len(calls) > 2
        assert result[0]["value"] == ("final" if mode == "delayed" else "initial")
        assert ("未出现" in " ".join(messages)) == (mode == "absent")
