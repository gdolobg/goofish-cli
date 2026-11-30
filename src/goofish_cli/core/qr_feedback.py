"""仅观察本次扫码的反馈；确认地址只留在内存，不写入诊断日志。"""

from __future__ import annotations

import asyncio
from urllib.parse import urljoin, urlsplit

from loguru import logger

QR_PATHS = {"/newlogin/qrcode/generate.do", "/newlogin/qrcode/query.do"}
KEEP_ACTIONS = {
    "keepLoginConfirm": "keepLoginConfirmPayload",
    "keepLoginConfirmDialog": "keepLoginConfirmDialogPayload",
    "keepLoginSilentNoticeDialog": "keepLoginConfirmSilentDialogPayload",
}


class QRFeedback:
    def __init__(self, page):
        self.page = page
        self.frame = None
        self.qr_confirmed = False
        self.authenticated = False
        self.completed = False
        self.pending_action = False
        self.confirmation_url = None
        self.keep_confirmed = False
        self.failure = False
        self.requests = {}
        self.tasks = set()
        self.processed = set()
        page.on("request", self.request)
        page.on("response", self.schedule)

    def request(self, request):
        url = urlsplit(request.url)
        if url.hostname == "passport.goofish.com":
            frame = request.frame
            if url.path in QR_PATHS:
                expected_method = "GET" if url.path.endswith("generate.do") else "POST"
                if request.method != expected_method:
                    return
                if self.frame is None and url.path == "/newlogin/qrcode/generate.do":
                    self.frame = frame
                    logger.info("[qr-feedback] 已绑定本次登录页的扫码 iframe")
                if frame == self.frame:
                    self.requests[request] = "qr"
            elif (
                request.method == "POST"
                and self.confirmation_url
                and frame == self.frame
                and request.url == self.confirmation_url
            ):
                self.requests[request] = "keep"
        elif (
            url.hostname == "h5api.m.goofish.com"
            and url.path == "/h5/mtop.taobao.idlemessage.pc.loginuser.get/1.0/"
        ):
            self.requests[request] = "account"

    def schedule(self, response):
        kind = self.requests.pop(response.request, None)
        if kind:
            task = asyncio.create_task(self.capture(response, kind))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def capture(self, response, kind):
        if response.request in self.processed:
            return
        try:
            raw = await response.json()
            if response.request in self.processed:
                return
            self.processed.add(response.request)
            if kind == "account":
                if not self.qr_confirmed or self.pending_action:
                    return
                self.authenticated = response.ok and any(
                    str(v).partition("::")[0] == "SUCCESS" for v in raw.get("ret") or []
                )
                return
            data = raw.get("content", {}).get("data", {})
            if not isinstance(data, dict):
                raise ValueError("invalid_feedback")
            status = data.get("qrCodeStatus")
            action = data.get("dialogAction")
            if kind == "qr" and status != "CONFIRMED":
                return
            self.qr_confirmed = True
            if (
                not response.ok
                or raw.get("hasError")
                or data.get("resultCode") not in (None, 100)
                or (kind == "keep" and data.get("resultCode") != 100)
            ):
                raise ValueError("feedback_rejected")
            self.pending_action = bool(action)
            self.confirmation_url = None
            payload = data.get("feedbackPayload") or {}
            if action in KEEP_ACTIONS:
                # 不同版本可能将反馈包直接下发或以反馈类型命名。
                payload = payload.get(KEEP_ACTIONS[action], payload)
                target = (payload.get("dynamicUrl") or {}).get("dialogConfirmLoginUrl")
                if not isinstance(target, str):
                    raise ValueError("confirmation_url_missing")
                target = urljoin(response.url, target)
                parsed = urlsplit(target)
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != "passport.goofish.com"
                    or parsed.username
                    or parsed.password
                ):
                    raise ValueError("untrusted_confirmation_url")
                self.confirmation_url = target
            if kind == "keep":
                self.keep_confirmed = True
            self.completed = not self.pending_action and (
                data.get("processFinished") is True
                or bool(data.get("st"))
                or any(
                    data.get(k) is True for k in ("redirect", "parentRedirect", "iframeRedirect")
                )
            )
            logger.info(
                "[qr-feedback] source={} qr_confirmed={} keep_required={} other_action={} completed={} keep_confirmed={} process_finished={} ticket_present={}",
                kind,
                self.qr_confirmed,
                bool(self.confirmation_url),
                self.pending_action and not bool(self.confirmation_url),
                self.completed,
                self.keep_confirmed,
                data.get("processFinished") is True,
                bool(data.get("st")),
            )
        except Exception as exc:
            self.failure = True
            logger.warning(
                "[qr-feedback] 响应读取或确认失败：{}；未保存本次登录态", type(exc).__name__
            )

    @property
    def ready(self):
        return (
            self.qr_confirmed
            and not self.failure
            and not self.pending_action
            and (self.completed or self.authenticated)
        )

    async def aclose(self):
        self.page.remove_listener("request", self.request)
        self.page.remove_listener("response", self.schedule)
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.requests.clear()
        self.processed.clear()
        self.confirmation_url = None
