#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 宠物(Buddy)自动探险(派出)与积分自动领取（青龙面板 / GitHub Actions 通用版）

背景：
  在 WorkBuddy「成长空间 / 成长中心」网页里，可以把宠物派出去探险(travel)，
  一段时间后宠物归来(arrived)，需要手动点「领取积分」。本脚本把这条链路完全自动化：

    1) 查询宠物旅行状态 travel/status
       - state == "arrived"  -> 自动领取积分 (POST travel/claim)
       - state == "idle" 且 未达每日上限 -> 自动派出 (POST travel/depart)
       - state == "traveling" -> 还在路上，下一轮定时再查（不重复派出）
       - daily_limit_reached == true -> 今日已达派出上限，跳过
    2) 幂等安全：高频运行无副作用；idle 时调用 claim 返回 400 已处理，不会报错

环境变量：
  WB_ACCESS_TOKENS    唯一必填的凭证变量（和签到脚本共用）。逗号分隔，每项支持
                      "uid:nickname:token" / "uid:token" / 纯 "token"；一个账号也只填这一项。
  WB_TRAVEL_LOCATION  可选，只影响宠物任务。派出地点填数字 id(如 1) 或 code(如 coffee)；
                      不填就取配置里第一个地点。
  WB_TRAVEL_AUTO_DEPART  可选，只影响宠物任务。默认 1 自动派出；设为 0 则只领取、不派出。
  WB_PROXY            可选，代理；不填直连。GitHub Actions 托管 runner 不需要它。

固定请求头已写在 workbuddy_common.py；Authorization / X-User-Id 由 token 自动生成。

本地调试：
  WB_ACCESS_TOKENS="uid:nickname:token1" python3 workbuddy_buddy_travel.py
"""

import json
import os
import sys
import time

from workbuddy_common import (
    account_tag,
    clear_log,
    get_accounts,
    http,
    log,
    log_token_expiry,
    notify,
    output_text,
)

API_BASE = "https://copilot.tencent.com"
STATUS_EP = "/activity/growth/buddy/travel/status"
CONFIG_EP = "/activity/growth/buddy/travel/config"
DEPART_EP = "/activity/growth/buddy/travel/depart"
CLAIM_EP = "/activity/growth/buddy/travel/claim"


def _auto_depart() -> bool:
    return str(os.environ.get("WB_TRAVEL_AUTO_DEPART", "1")).lower() in (
        "1",
        "true",
        "yes",
        "",
    )


def _location_arg() -> str:
    return os.environ.get("WB_TRAVEL_LOCATION", "").strip()


def fmt_time(ts):
    """把 Unix 时间戳格式化为北京时间，便于 GitHub Actions（UTC）和青龙日志阅读。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(ts) + 8 * 3600))
    except Exception:
        return str(ts)


def pick_location(config_data):
    """根据 WB_TRAVEL_LOCATION 选择地点；未指定则取配置中第一个。"""
    locations = (config_data or {}).get("locations") or []
    if not locations:
        return None
    location_arg = _location_arg()
    if location_arg:
        for loc in locations:
            if str(loc.get("id")) == location_arg:
                return loc
            if loc.get("code") == location_arg:
                return loc
        log(f"⚠️ 指定的地点 '{location_arg}' 不在可选列表，回退到第一个地点")
    return locations[0]


def travel_one(uid, token):
    """对单个账号执行宠物旅行自动化，返回 (是否成功动作: bool, 消息: str)。"""
    # 1) 查状态
    st_code, st_text = http("GET", API_BASE + STATUS_EP, token, uid)
    if st_code == 401:
        return False, "登录态失效(401)，请在 WorkBuddy 客户端重新登录后更新 Token"
    try:
        st = json.loads(st_text)
    except Exception:
        return False, f"状态接口返回异常({st_code}): {st_text[:120]}"
    if st.get("code") != 0:
        return False, f"状态查询失败 code={st.get('code')} msg={st.get('msg','')}"
    data = st.get("data") or {}
    state = data.get("state")
    limit_reached = bool(data.get("daily_limit_reached"))

    if state == "arrived":
        # 2a) 已归来 -> 领取积分
        ck_code, ck_text = http("POST", API_BASE + CLAIM_EP, token, uid, "{}")
        if ck_code == 401:
            return False, "登录态失效(401)，请重新登录后更新 Token"
        try:
            ck = json.loads(ck_text)
        except Exception:
            return False, f"领取接口返回异常({ck_code}): {ck_text[:120]}"
        if ck.get("code") == 0:
            d = ck.get("data") or {}
            credit = (
                d.get("credit") or d.get("reward_credit") or data.get("reward_credit") or 0
            )
            return True, f"🎉 宠物已归来，自动领取积分 +{credit}"
        if ck.get("code") == 400 and "no unclaimed" in (ck.get("msg") or ""):
            return True, "宠物已归来，但本次无可领取奖励（可能已领取过）"
        return False, f"领取失败 code={ck.get('code')} msg={ck.get('msg','')}"

    if state == "traveling":
        arrive = data.get("arrive_at") or 0
        loc = data.get("location") or {}
        remain = max(0, int(arrive) - int(data.get("server_now") or int(time.time())))
        return (
            True,
            f"🚀 宠物正在探险中（{loc.get('name','')}），预计 {fmt_time(arrive)} 归来"
            f"（约 {remain//60} 分钟后），本轮不重复派出",
        )

    if state == "idle":
        if limit_reached:
            return True, "😴 宠物空闲，但今日派出次数已达上限，明天再派"
        if not _auto_depart():
            return True, "😴 宠物空闲（WB_TRAVEL_AUTO_DEPART=0，仅领取模式，未自动派出）"
        # 2b) 空闲且未达上限 -> 自动派出
        cfg_code, cfg_text = http("GET", API_BASE + CONFIG_EP, token, uid)
        try:
            cfg = json.loads(cfg_text) if cfg_code == 200 else {}
        except Exception:
            cfg = {}
        loc = pick_location(cfg.get("data") if isinstance(cfg, dict) else {})
        if not loc:
            return False, "未获取到可选的探险地点配置"
        dp_code, dp_text = http(
            "POST",
            API_BASE + DEPART_EP,
            token,
            uid,
            json.dumps({"location_id": loc.get("id")}),
        )
        if dp_code == 401:
            return False, "登录态失效(401)，请重新登录后更新 Token"
        try:
            dp = json.loads(dp_text)
        except Exception:
            return False, f"派出接口返回异常({dp_code}): {dp_text[:120]}"
        if dp.get("code") == 0:
            dur = loc.get("duration_hours_max") or loc.get("duration_hours_min") or "?"
            return (
                True,
                f"🐾 已自动派出宠物前往「{loc.get('name','')}」，约 {dur} 小时后归来并自动领取积分",
            )
        return False, f"派出失败 code={dp.get('code')} msg={dp.get('msg','')}"

    return True, f"宠物状态未知: {state}"


def run() -> int:
    clear_log()
    accounts = get_accounts()
    if not accounts:
        return 2
    log(f"🐱 WorkBuddy 宠物自动探险开始，共 {len(accounts)} 个账号")
    ok, fail = 0, 0
    for idx, (uid, nickname, token) in enumerate(accounts, 1):
        tag = account_tag(nickname, uid, idx)
        log_token_expiry(tag, token)
        try:
            success, msg = travel_one(uid, token)
        except Exception as e:
            success, msg = False, f"异常: {e}"
        if success:
            ok += 1
            log(f"✅ [{tag}] {msg}")
        else:
            fail += 1
            log(f"❌ [{tag}] {msg}")
        time.sleep(1)
    log(f"🏁 完成：成功 {ok} / 失败 {fail} / 共 {len(accounts)}")
    notify(f"WorkBuddy 自动探险：成功 {ok} / 失败 {fail}", output_text())
    return 1 if fail > 0 else 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
