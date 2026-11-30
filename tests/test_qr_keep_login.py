"""本次扫码反馈、准确确认匹配、完成条件和隐私回归。"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from goofish_cli.core import browser
from goofish_cli.core import qr_login as qr
from goofish_cli.core.qr_feedback import QRFeedback

BASE = "https://passport.goofish.com"
TARGET = BASE + "/synthetic-keep?ticket=private"


def response(data, *, frame=None, path="/newlogin/qrcode/query.do", ok=True):
    request = type("Request", (), {})()
    request.url, request.method, request.frame = BASE + path, "POST", frame
    return SimpleNamespace(
        request=request,
        url=request.url,
        ok=ok,
        json=AsyncMock(return_value={"content": {"data": data}}),
    )


class Page:
    def __init__(self):
        self.listeners = {"request": [], "response": []}
        self.context = SimpleNamespace(
            cookies=AsyncMock(
                return_value=[
                    {"name": n, "value": "synthetic", "domain": ".goofish.com", "path": "/"}
                    for n in ("unb", "cookie2", "_m_h5_tk")
                ]
            )
        )

    def on(self, event, handler):
        self.listeners[event].append(handler)

    def remove_listener(self, event, handler):
        self.listeners[event].remove(handler)


@pytest.mark.parametrize(
    "action", ["keepLoginConfirm", "keepLoginConfirmDialog", "keepLoginSilentNoticeDialog"]
)
async def test_keep_feedback_blocks_completion_until_exact_confirmation(action):
    f = QRFeedback(Page())
    try:
        # Older account responses cannot complete a new QR attempt.
        account = response({})
        account.json = AsyncMock(return_value={"ret": ["SUCCESS::ok"]})
        await f.capture(account, "account")
        assert not f.authenticated and not f.ready
        await f.capture(
            response(
                {
                    "qrCodeStatus": "CONFIRMED",
                    "dialogAction": action,
                    "feedbackPayload": {"dynamicUrl": {"dialogConfirmLoginUrl": TARGET}},
                }
            ),
            "qr",
        )
        assert f.confirmation_url == TARGET and not f.ready
        await f.capture(account, "account")
        assert not f.ready
        await f.capture(response({"resultCode": 100}), "keep")
        assert f.keep_confirmed and not f.ready  # 100 alone is not completion.
        await f.capture(response({"resultCode": 100, "processFinished": True}), "keep")
        assert f.ready
    finally:
        await f.aclose()


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example/keep",
        "http://passport.goofish.com/keep",
        "https://user:secret@passport.goofish.com/keep",
    ],
)
async def test_untrusted_keep_targets_fail_closed(target):
    f = QRFeedback(Page())
    try:
        await f.capture(
            response(
                {
                    "qrCodeStatus": "CONFIRMED",
                    "dialogAction": "keepLoginConfirm",
                    "feedbackPayload": {"dynamicUrl": {"dialogConfirmLoginUrl": target}},
                }
            ),
            "qr",
        )
        assert f.failure and not f.ready and f.confirmation_url is None
    finally:
        await f.aclose()


async def test_only_new_qr_generation_binds_frame():
    f = QRFeedback(Page())
    first, other = object(), object()
    try:
        early = response({}, frame=other)
        f.request(early.request)
        assert f.frame is None and not f.requests
        generate = response({}, frame=first, path="/newlogin/qrcode/generate.do")
        generate.request.method = "GET"
        f.request(generate.request)
        f.request(early.request)
        assert f.frame is first and early.request not in f.requests
    finally:
        await f.aclose()


async def test_exact_keep_response_ignores_qr_poll_and_other_frame():
    p = Page()
    button = SimpleNamespace(click=AsyncMock(), wait_for=AsyncMock())
    locator = SimpleNamespace(and_=lambda other: SimpleNamespace(last=button))
    frame = SimpleNamespace(
        get_by_role=Mock(return_value=locator), locator=Mock(), is_detached=lambda: False
    )
    f = QRFeedback(p)
    f.frame, f.confirmation_url, f.qr_confirmed, f.pending_action = frame, TARGET, True, True
    r = response({"resultCode": 100, "processFinished": True}, frame=frame)
    r.url = r.request.url = TARGET

    @asynccontextmanager
    async def expect(predicate, **kwargs):
        assert predicate(r)
        assert not predicate(response({}, frame=frame))
        wrong = response({}, frame=object())
        wrong.url = TARGET
        assert not predicate(wrong)
        future = asyncio.get_running_loop().create_future()
        future.set_result(r)
        yield SimpleNamespace(value=future)

    p.expect_response = expect
    try:
        assert await qr._accept_keep_login(p, 1000, f)
        assert f.ready and f.keep_confirmed
        button.click.assert_awaited_once()
        button.wait_for.assert_awaited_once_with(state="hidden", timeout=1000)
    finally:
        await f.aclose()


@pytest.mark.parametrize("terminal", [{"processFinished": True}, {"st": "synthetic"}])
async def test_final_qr_without_keep_prompt_can_finish(terminal):
    f = QRFeedback(Page())
    try:
        await f.capture(response({"qrCodeStatus": "CONFIRMED", **terminal}), "qr")
        assert f.ready and not f.keep_confirmed
    finally:
        await f.aclose()


async def test_bad_confirm_and_unknown_actions_do_not_finish():
    f = QRFeedback(Page())
    try:
        await f.capture(
            response({"qrCodeStatus": "CONFIRMED", "dialogAction": "manualVerification"}), "qr"
        )
        assert not f.ready and f.pending_action and f.confirmation_url is None
        await f.capture(response({"resultCode": 500}), "keep")
        assert f.failure and not f.ready
    finally:
        await f.aclose()


@pytest.mark.parametrize("complete", [False, True])
async def test_login_requires_new_qr_feedback_not_old_cookies(monkeypatch, complete):
    p = Page()
    observers = []
    now = [0.0]
    monkeypatch.setattr(qr.time, "monotonic", lambda: now[0])

    async def sleep(seconds):
        now[0] += seconds
        await original_sleep(0)

    original_sleep = asyncio.sleep
    monkeypatch.setattr(qr.asyncio, "sleep", sleep)

    class Observer(QRFeedback):
        def __init__(self, page):
            super().__init__(page)
            observers.append(self)

    async def goto(*args, **kwargs):
        if complete:
            await observers[0].capture(
                response({"qrCodeStatus": "CONFIRMED", "processFinished": True}), "qr"
            )

    p.goto = goto

    @asynccontextmanager
    async def page(**kwargs):
        yield p

    monkeypatch.setattr(browser, "goofish_page", page)
    monkeypatch.setattr(qr, "QRFeedback", Observer)
    result = await qr._login_via_qr_async(1)
    assert bool(result) == complete
    assert p.listeners == {"request": [], "response": []}
    assert not observers[0].tasks and not observers[0].requests


async def test_capture_failure_logs_no_raw_response(monkeypatch):
    messages = []
    from goofish_cli.core import qr_feedback

    monkeypatch.setattr(
        qr_feedback,
        "logger",
        SimpleNamespace(
            warning=lambda message, *args: messages.append(message.format(*args)),
            info=lambda *args: None,
        ),
    )
    f = QRFeedback(Page())
    r = response({})
    r.json = AsyncMock(side_effect=ValueError("private-token private-url"))
    try:
        await f.capture(r, "qr")
        assert f.failure and not f.ready
        assert "private" not in " ".join(messages)
    finally:
        await f.aclose()


async def test_pending_feedback_tasks_are_cancelled_and_removed():
    p = Page()
    f = QRFeedback(p)
    started = asyncio.Event()

    async def body():
        started.set()
        await asyncio.Event().wait()

    r = response({})
    r.json = body
    f.requests[r.request] = "qr"
    f.schedule(r)
    await started.wait()
    tasks = tuple(f.tasks)
    await f.aclose()
    assert all(t.cancelled() for t in tasks)
    assert not f.tasks and not f.requests and not f.processed
    assert p.listeners == {"request": [], "response": []}
