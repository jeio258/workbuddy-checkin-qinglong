#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 自动化任务共用运行层。

`workbuddy_checkin.py` 和 `workbuddy_buddy_travel.py` 共用这里的：
  - WB_ACCESS_TOKENS 账号解析（含 JWT sub/exp 解析、去重）；单账号也只是这个变量里的一项
  - 固定请求头（Content-Type / Accept / X-Domain / User-Agent）全部写死；
    Authorization 和 X-User-Id 由每个账号的 token 自动生成，不需要配置
  - HTTP 请求（有 requests 用 requests，没有则回退标准库 urllib；两种方式都支持可选的 WB_PROXY）
  - 日志收集、Token 过期预警、青龙 QLAPI 通知（非青龙环境自动跳过）

同一套代码既可以在青龙面板里直接建任务运行，也可以在 GitHub Actions 里通过
仓库 Secrets / Variables 注入环境变量运行。
"""
from __future__ import annotations

import base64
import builtins
import json
import os
import time

try:
    import requests

    HAVE_REQUESTS = True
except ImportError:  # 青龙一般自带 requests；GitHub Actions 会在 workflow 里安装它
    HAVE_REQUESTS = False
    import urllib.error
    import urllib.request

# 固定请求头：不是用户配置项。官方 CLI UA 缺失/不一致时 get-user-resource 会报 10085 请求不合法
CLIENT_UA = "CLI/2.63.2 CodeBuddy/2.63.2"
DOMAIN = "www.codebuddy.cn"

_OUT: list[str] = []


def log(message: object) -> None:
    print(message, flush=True)
    _OUT.append(str(message))


def clear_log() -> None:
    _OUT.clear()


def output_text() -> str:
    return "\n".join(_OUT)


def notify(title: str, content: str) -> bool:
    """青龙面板内置 QLAPI.systemNotify 通知。

    青龙运行任务时会把 QLAPI 注入 builtins；本地/GitHub Actions 没有这个对象，
    这里直接跳过，不再打印 "通知发送失败: name 'QLAPI' is not defined"。
    """
    qlapi = globals().get("QLAPI") or getattr(builtins, "QLAPI", None)
    if qlapi is None:
        return False
    try:
        qlapi.systemNotify({"title": title, "content": content})
        print("📨 通知已推送", flush=True)
        return True
    except Exception as exc:
        print(f"⚠️ 通知发送失败: {exc}", flush=True)
        return False


def decode_jwt_payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part).decode("utf-8", "ignore"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def decode_jwt_sub(token: str) -> str:
    """无需密钥，仅 base64url 解码 payload 取 sub（Uid）。失败返回空串。"""
    value = decode_jwt_payload(token).get("sub")
    return value if isinstance(value, str) else ""


def decode_jwt_exp(token: str) -> int:
    """解码 JWT payload 的 exp（Unix 秒），用于过期预警。失败返回 0。"""
    try:
        return int(decode_jwt_payload(token).get("exp") or 0)
    except (TypeError, ValueError):
        return 0


def get_accounts() -> list[tuple[str, str, str]]:
    """从唯一必填的环境变量 WB_ACCESS_TOKENS 读取账号列表，返回 [(uid, nickname, token), ...]。

    格式（与青龙原版一致）：逗号分隔，每项可以是 纯 token / uid:token / uid:nickname:token
    （nickname 可以包含冒号，token 从最右边按冒号拆）。只有一个账号时就只填这一项，
    没有单独的“单账号变量”。
    不写 uid 的账号会自动从 JWT payload 的 sub 解析；同一个 token 重复配置只保留第一个。
    """
    tokens_raw = os.environ.get("WB_ACCESS_TOKENS", "").strip()

    raw_accounts: list[tuple[str, str, str]] = []
    if tokens_raw:
        # token 是 base64url，不含冒号，所以按最后一个冒号切出 token 是安全的。
        for item in tokens_raw.split(","):
            item = item.strip()
            if not item:
                continue
            if ":" in item and not item.startswith("eyJ"):
                head, _, tok = item.rpartition(":")
                uid, _, nickname = head.partition(":")
                raw_accounts.append((uid.strip(), nickname.strip(), tok.strip()))
            else:
                raw_accounts.append(("", "", item))

    if not raw_accounts:
        log("❌ 未检测到 Token：请设置环境变量 WB_ACCESS_TOKENS（单个账号也只填这一项）")
        return []

    unique_raw: list[tuple[str, str, str]] = []
    seen_tokens: set[str] = set()
    for uid, nickname, token in raw_accounts:
        if not token or token in seen_tokens:
            continue
        seen_tokens.add(token)
        unique_raw.append((uid, nickname, token))

    accounts: list[tuple[str, str, str]] = []
    for uid, nickname, token in unique_raw:
        if not uid:
            uid = decode_jwt_sub(token)
        accounts.append((uid, nickname, token))
    if not accounts:
        log("❌ Token 为空，请检查 WB_ACCESS_TOKENS")
    return accounts


def account_tag(nickname: str, uid: str, index: int) -> str:
    """展示名：优先昵称，其次 uid 前 8 位，都没有才用序号。"""
    return nickname or ((uid[:8] + "…") if uid else f"账号{index}")


def log_token_expiry(tag: str, token: str) -> None:
    """JWT exp 距现在 < 7 天时打印预警（不阻塞任务）。"""
    exp = decode_jwt_exp(token)
    if not exp:
        return
    remain_days = (exp - time.time()) / 86400
    if remain_days < 0:
        log(f"⚠️ [{tag}] Token 已过期（JWT exp），接口将返回 401")
    elif remain_days < 7:
        log(f"⚠️ [{tag}] Token 将于约 {int(remain_days)} 天后过期，请提前更新")


def _proxy() -> str:
    # 默认直连，避免系统 SOCKS 代理导致 "Missing dependencies for SOCKS support" 崩溃。
    # 需要代理时设置 WB_PROXY，例如 http://127.0.0.1:7897 或 socks5://127.0.0.1:7897
    return os.environ.get("WB_PROXY", "").strip()


def _headers(token: str, uid: str) -> dict:
    # 全部是固定协议头，直接写死；Authorization 和 X-User-Id 由账号 token 生成。
    # 不再提供 WB_DOMAIN / WB_USER_ID 之类的环境变量覆盖。
    return {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": "Bearer " + token,
        "X-User-Id": uid or "",
        "X-Domain": DOMAIN,
        "User-Agent": CLIENT_UA,
    }


def http(method: str, url: str, token: str, uid: str, body: str = "{}"):
    """发请求并返回 (status_code, text)；HTTP 4xx/5xx 也返回响应体。

    - requests 可用时用 requests，并用 trust_env=False 禁止读取系统代理（默认直连）；
    - 否则回退 urllib；无代理时 ProxyHandler({}) 真正关闭代理。
      （参考脚本原来传 {"http": None, "https": None} 给 urllib 会触发 TypeError，
      这里已修正。）
    """
    method = method.upper()
    headers = _headers(token, uid)
    proxy = _proxy()

    if HAVE_REQUESTS:
        session = requests.Session()
        try:
            session.trust_env = False  # 不读 HTTP_PROXY/HTTPS_PROXY，默认直连
            kwargs = {"headers": headers, "timeout": 20}
            if proxy:
                kwargs["proxies"] = {"http": proxy, "https": proxy}
            if method == "GET":
                resp = session.request(method, url, **kwargs)
            else:
                resp = session.request(method, url, data=body, **kwargs)
            return resp.status_code, resp.text
        finally:
            session.close()

    data = None if method == "GET" else body.encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    proxy_handler = urllib.request.ProxyHandler(
        {"http": proxy, "https": proxy} if proxy else {}
    )
    opener = urllib.request.build_opener(proxy_handler)
    try:
        with opener.open(req, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "ignore")


def http_post(url: str, token: str, uid: str, body: str = "{}"):
    return http("POST", url, token, uid, body)


def http_get(url: str, token: str, uid: str):
    return http("GET", url, token, uid)
