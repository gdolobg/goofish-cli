"""扫码登录——浏览器免密记忆失效时的 auth fallback。

与 v0.2.3 `core/refresh.py` 的分工：
- refresh：遇 mtop SESSION_EXPIRED 时**自动**点"快速进入"免密登录，无需用户交互。
- qr_login：用户免密记忆彻底清空（换机 / 长期不登 / 清 cookie）时，走**扫码**
  拿一份全新 session。必须显式触发（`auth login --qr`），因为需要用户拿手机。

不把 QR 塞进 refresh 自动路径的原因：refresh 的合约是"无感续命"，扫码要用户
参与，时间不可控，违反合约。所以两条路并存，根据"浏览器是否还认识你"自动/手动选。

passport 页面（`passport.goofish.com/mini_login.htm?...&styleType=vertical`）的
vertical 布局里扫码区和密码区并排，`.qrcode-login` 容器首屏就在 DOM 里——不用切 tab。

流程：
1. 本机用 `goofish_page(cookies={})` 开干净临时 profile；沙箱复用常驻页面，
   等待新 cookie 或平台账号响应确认，不能把旧 cookie 当作新登录成功
2. goto `/login` 登录页触发 passport iframe（首页改版后不再自动弹登录框）
3. 按 URL 轮询 `page.frames` 找 passport frame，等 `.qrcode-login` 渲染 → QR 就绪
4. 观察本次扫码 CONFIRMED 的反馈分支；仅匹配服务端指定的保持确认请求
5. 等待反馈链完成和登录 Cookie 齐备，再读取最终快照返回（不以固定 2 秒判定）
6. 超时或保持登录确认失败 → 空列表，上层报 AuthRequiredError
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from goofish_cli.core.cookie_types import CookieRecord
from goofish_cli.core.qr_feedback import QRFeedback
from goofish_cli.core.session import resolve_cookie_path, write_cookies_json

HOME_URL = "https://www.goofish.com/login"

# 扫码 + 手机确认后，passport 会下发完整 session cookie。这三个齐了才算真的登上：
# _m_h5_tk 是 h5 签名、unb 是用户 id、cookie2 是 session token。
_REQUIRED_LOGIN_COOKIES = ("_m_h5_tk", "unb", "cookie2")

_DEFAULT_QR_TIMEOUT = 120


async def _accept_keep_login(page: Any, timeout_ms: int, feedback: QRFeedback) -> bool:
    """只点击本次服务端反馈指定的保持操作，不以任意 POST 作为确认。"""
    frame, target = feedback.frame, feedback.confirmation_url
    if frame is None or target is None:
        return False
    button = frame.get_by_role("button", name=re.compile(r"^保持(?:登录)?$")).and_(frame.locator(":visible")).last
    logger.info("[qr] 服务端要求保持登录，等待官方确认按钮")
    async with page.expect_response(
        lambda response: response.url == target and response.request.method == "POST"
        and response.request.frame == frame,
        timeout=timeout_ms,
    ) as pending:
        await button.click(timeout=timeout_ms)
    response = await pending.value
    await feedback.capture(response, "keep")
    if feedback.failure:
        raise RuntimeError("保持登录确认未成功；未保存本次登录态")
    if not feedback.pending_action:
        try:
            await button.wait_for(state="hidden", timeout=timeout_ms)
        except Exception:
            if not frame.is_detached():
                raise
    logger.info("[qr] 本次保持请求已确认，继续等待平台登录完成")
    return True


async def _find_passport_frame(page: Any, timeout_ms: int = 20000) -> Any:
    """按 URL 轮询 page.frames 找 passport iframe。

    不用 element_handle.content_frame()：iframe 加载中会先 about:blank 再跳到
    passport 域，期间句柄跨文档失效，报 "Unable to adopt element handle from a
    different document"。直接轮询 page.frames 按 URL 匹配没有这个问题。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for frame in page.frames:
            if urlsplit(frame.url).hostname == "passport.goofish.com":
                return frame
        await asyncio.sleep(0.5)
    return None


async def _wait_for_qr(page: Any, timeout_ms: int = 15000) -> bool:
    """等 passport iframe 里扫码区渲染出来（说明可扫）。

    QR 码容器是 `.qrcode-login`（内嵌 `.qrcode-img` 图片）。注意不是 canvas——
    passport 页改版后 QR 用 <img> 渲染，老选择器 `.qrcode-login canvas` 永远等不到。
    """
    frame = await _find_passport_frame(page)
    if not frame:
        logger.warning("[qr] 未检测到 passport iframe（登录页结构可能又变了）")
        return False
    try:
        await frame.wait_for_selector(".qrcode-login", timeout=timeout_ms)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[qr] QR 扫码区未渲染：{e}")
        return False


def _has_all_login_cookies(cookies_list: list[dict[str, Any]]) -> bool:
    names = {c.get("name") for c in cookies_list if c.get("value")}
    return all(k in names for k in _REQUIRED_LOGIN_COOKIES)


async def _login_via_qr_async(timeout: int) -> list[CookieRecord]:
    # 延迟 import——单测环境没装 playwright 也能 import 本模块
    from goofish_cli.core.browser import goofish_page

    async with goofish_page(cookies={}, persist_session=False) as page:
        feedback = QRFeedback(page)
        deadline = time.monotonic() + timeout
        try:
            await page.goto(HOME_URL, wait_until="domcontentloaded")
            logger.info("[qr] 请用手机闲鱼 App 扫码登录（{}s 超时）", timeout)
            while time.monotonic() < deadline:
                if feedback.failure:
                    return []
                if feedback.confirmation_url:
                    remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
                    try:
                        await _accept_keep_login(page, min(remaining_ms, 15000), feedback)
                    except Exception:
                        logger.warning("[qr] 保持登录确认失败；未保存本次登录态，请检查本次扫码页面")
                        return []
                cookies_list = await page.context.cookies()
                if _has_all_login_cookies(cookies_list) and feedback.ready:
                    logger.info(
                        "[qr] 本次扫码登录已完成，保持确认={}；长期续接能力仍需独立验证",
                        feedback.keep_confirmed,
                    )
                    return [
                        {"name": c["name"], "value": c["value"],
                         "domain": c.get("domain", ""), "path": c.get("path", "/")}
                        for c in cookies_list if c.get("name") and c.get("value")
                    ]
                await asyncio.sleep(0.2)
        finally:
            await feedback.aclose()
        logger.warning("[qr] {}s 内未观察到本次扫码流程完成，未保存本次登录态", timeout)
        return []


def _resolve_timeout(timeout: int | None) -> int:
    """timeout=None 时读 env；env 未设或非整数时回退默认值（不让 CLI 崩）。"""
    if timeout is not None:
        return timeout
    raw = os.environ.get("GOOFISH_QR_TIMEOUT")
    if not raw:
        return _DEFAULT_QR_TIMEOUT
    try:
        return int(raw)
    except ValueError:
        logger.warning(f"GOOFISH_QR_TIMEOUT={raw!r} 不是整数，回退默认 {_DEFAULT_QR_TIMEOUT}s")
        return _DEFAULT_QR_TIMEOUT


def login_via_qr(*, timeout: int | None = None, persist: bool = True) -> list[CookieRecord]:
    """阻塞：起 Playwright 让用户扫码，成功返回 CookieRecord 列表（保留 domain/path）并可选写回磁盘。

    空列表表示超时或 Playwright 异常（Chrome 未装等）。
    """
    timeout = _resolve_timeout(timeout)
    try:
        records = asyncio.run(_login_via_qr_async(timeout))
    except Exception as e:  # noqa: BLE001 — Playwright 起不来、Chrome 未装等都走这里
        logger.warning("QR 扫码登录失败：{}", type(e).__name__)
        return []

    if not records:
        return []

    if persist:
        path = resolve_cookie_path()
        try:
            write_cookies_json(path, records)
            logger.info(f"cookie 已写回 {path}")
        except OSError as e:
            logger.warning(f"写回 cookies.json 失败（内存里仍生效）：{e}")

    return records
