#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy 每日自动签到（青龙面板 / GitHub Actions 通用版）

功能：
  - 调用官方签到接口，幂等（今日已签则跳过）
  - 签到活动未开启时跳过（active=false 不算失败）
  - 回传积分/套餐数据（get-user-resource，多套餐聚合）
  - 支持多账号：用 "," 分隔多个 Token
  - Token 不写死在脚本里，全部从环境变量读取
  - 输出结构兼容青龙面板（stdout 被面板捕获并通知）；GitHub Actions 同样直接运行

环境变量：
  WB_ACCESS_TOKENS  唯一必填的凭证变量。逗号分隔，每项支持 "uid:nickname:token" / "uid:token" / 纯 "token"。
                     只签到 1 个账号时同样只填这一项，没有另一个“单账号变量”。
  WB_PROXY          可选，代理；不填就是直连。GitHub Actions 托管 runner 不需要它。

固定请求头已经写在 workbuddy_common.py 里（Content-Type/Accept/X-Domain/User-Agent），
Authorization 和 X-User-Id 由每个账号的 token 自动生成，都不需要配置。

本地调试：
  WB_ACCESS_TOKENS="uid:nickname:token1,uid2:token2" python3 workbuddy_checkin.py
  WB_ACCESS_TOKENS="uid:nickname:token1" python3 workbuddy_checkin.py   # 一个账号也这样写
"""

import json
import sys
import time

from workbuddy_common import (
    account_tag,
    clear_log,
    get_accounts,
    http_post,
    log,
    log_token_expiry,
    notify,
    output_text,
)

API_BASE = "https://copilot.tencent.com/v2/billing/meter"
STATUS_EP = API_BASE + "/checkin-activity-status"
CHECKIN_EP = API_BASE + "/daily-checkin"
# 积分/套餐接口走 www.codebuddy.cn（Windows 版与参考项目均在此域名实测可用）
CREDIT_EP = "https://www.codebuddy.cn/v2/billing/meter/get-user-resource"


def _bool(d, *keys):
    for k in keys:
        if k in d:
            v = d[k]
            if isinstance(v, bool):
                return v
            if isinstance(v, (int, float)):
                return v != 0
            if isinstance(v, str):
                return v.lower() in ("true", "1")
    return False


def _int(d, *keys):
    for k in keys:
        if k in d:
            try:
                return int(d[k])
            except (TypeError, ValueError):
                pass
    return 0


def _str(d, *keys):
    for k in keys:
        if k in d and isinstance(d[k], str):
            return d[k]
    return ""


def normalize_checkin_status(data):
    """归一化签到状态字段，兼容 snake_case 与 camelCase（接口两种写法都出现过）。"""
    if not isinstance(data, dict):
        return {}
    return {
        "active": _bool(data, "active", "Active"),
        "today_checked_in": _bool(data, "today_checked_in", "todayCheckedIn"),
        "streak_days": _int(data, "streak_days", "streakDays"),
        "daily_credit": _int(data, "daily_credit", "dailyCredit"),
        "today_credit": _int(data, "today_credit", "todayCredit"),
        "total_credits": _int(data, "total_credits", "totalCredits"),
        "week_checkin_days": _int(data, "week_checkin_days", "weekCheckinDays"),
        "activity_name": _str(data, "activity_name", "activityName"),
    }


def checkin_one(uid, token):
    """对单个账号执行签到，返回 (成功: bool, 消息: str)。"""
    # 1) 查状态（注意：官方接口只接受 POST，GET 会返回 404 page not found）
    st_code, st_text = http_post(STATUS_EP, token, uid)
    if st_code == 401:
        return False, "登录态失效(401)，请在 WorkBuddy 客户端重新登录后更新 Token"
    try:
        st = json.loads(st_text)
    except Exception:
        return False, f"状态接口返回异常({st_code}): {st_text[:120]}"
    if st.get("code") != 0:
        return False, f"状态查询失败 code={st.get('code')} msg={st.get('msg','')}"
    data = normalize_checkin_status(st.get("data") or {})
    if not data.get("active"):
        return True, "签到活动未开启（跳过）"
    if data.get("today_checked_in"):
        return True, fmt_status(data, "今日已签到")
    # 2) 执行签到
    ck_code, ck_text = http_post(CHECKIN_EP, token, uid)
    if ck_code == 401:
        return False, "登录态失效(401)，请在 WorkBuddy 客户端重新登录后更新 Token"
    try:
        ck = json.loads(ck_text)
    except Exception:
        return False, f"签到接口返回异常({ck_code}): {ck_text[:120]}"
    code = ck.get("code")
    if code == 0:
        d = ck.get("data") or {}
        credit = d.get("credit", 0)
        streak = d.get("streak_days", 0)
        return True, f"签到成功 +{credit} 积分（连续 {streak} 天）"
    if code == 10001 or "已签" in (ck.get("msg") or ""):
        return True, "今日已签到（接口确认）"
    return False, f"签到失败 code={code} msg={ck.get('msg','')}"


def fmt_status(data, head):
    """把状态富字段拼成可读串：head（连续 N 天 | 本周 N 次 | 今日 N | 累计 N）。"""
    bits = []
    if data.get("streak_days"):
        bits.append(f"连续 {data['streak_days']} 天")
    if data.get("week_checkin_days"):
        bits.append(f"本周 {data['week_checkin_days']} 次")
    if data.get("today_credit"):
        bits.append(f"今日 {data['today_credit']}")
    if data.get("total_credits"):
        bits.append(f"累计 {data['total_credits']}")
    return f"{head}（{' | '.join(bits)}）" if bits else head


def fetch_user_resource(token, uid):
    """查询积分/套餐（多套餐包聚合）。返回 (summary_dict, 错误消息)。"""
    # 计费数据以北京时区计；容器默认 UTC，手动偏移 8 小时避免范围偏差
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))
    body = json.dumps(
        {
            "PageNumber": 1,
            "PageSize": 100,
            "ProductCode": "p_tcaca",
            "Status": [0, 3],
            "PackageEndTimeRangeBegin": now,
            "PackageEndTimeRangeEnd": "2126-12-31 23:59:59",
        }
    )
    code, text = http_post(CREDIT_EP, token, uid, body)
    if code == 401:
        return None, "鉴权失败(401)"
    try:
        data = json.loads(text)
    except Exception:
        return None, f"积分接口返回异常({code}): {text[:120]}"
    if data.get("code") != 0:
        return None, f"积分查询失败 code={data.get('code')} msg={data.get('msg','')}"
    d = data.get("data") or {}
    resp = d.get("Response", d) if isinstance(d, dict) else {}
    resp_data = resp.get("Data", {}) if isinstance(resp, dict) else {}
    accounts = resp_data.get("Accounts", []) if isinstance(resp_data, dict) else []
    if not isinstance(accounts, list):
        accounts = []
    total_remain = total_used = total_size = 0
    packages = []
    for pkg in accounts:
        if not isinstance(pkg, dict):
            continue
        remain, used, size = _package_remain_used(pkg)
        total_remain += remain
        total_used += used
        total_size += size
        packages.append(
            {
                "name": pkg.get("PackageName", ""),
                "remain": remain,
                "used": used,
                "size": size,
            }
        )
    # 补全 used（无显式 used 时用 总量-剩余 推算）
    if total_size > 0:
        derived = total_size - total_remain
        if derived < 0:
            derived = 0
        if derived > total_used:
            total_used = derived
    dosage = resp_data.get("TotalDosage", 0)
    if dosage and dosage > total_size:
        total_size = dosage
        derived = total_size - total_remain
        if derived > total_used:
            total_used = max(derived, 0)
    return (
        {
            "total_remain": total_remain,
            "total_used": total_used,
            "total_size": total_size,
            "pack_count": len(packages),
            "packages": packages,
        },
        None,
    )


def _package_remain_used(pkg):
    """提取单个套餐包的 remain/used/size（逻辑来自参考项目 billing.go 移植）。"""
    cycle_size = pkg.get("CycleCapacitySize", 0)
    if cycle_size and cycle_size > 0:
        remain = max(pkg.get("CycleCapacityRemain", 0), 0)
        if remain > cycle_size:
            remain = cycle_size
        used = cycle_size - remain
        explicit_used = pkg.get("CycleCapacityUsed", 0)
        if explicit_used > used:
            used = explicit_used
            if cycle_size >= used:
                remain = cycle_size - used
        return remain, used, cycle_size
    cycle_remain = pkg.get("CycleCapacityRemain", 0)
    cycle_used = pkg.get("CycleCapacityUsed", 0)
    if cycle_remain > 0 or cycle_used > 0:
        remain = max(cycle_remain, 0)
        used = max(cycle_used, 0)
        size = remain + used
        cap_size = pkg.get("CapacitySize", 0)
        if cap_size > size:
            size = cap_size
            if size >= remain:
                used = size - remain
        return remain, used, size
    remain = max(pkg.get("CapacityRemain", 0), 0)
    used = max(pkg.get("CapacityUsed", 0), 0)
    size = pkg.get("CapacitySize", 0)
    if size <= 0:
        size = remain + used
    if used == 0 and size > remain:
        used = size - remain
    return remain, used, size


def run() -> int:
    clear_log()
    accounts = get_accounts()
    if not accounts:
        return 2
    log(f"🔰 WorkBuddy 自动签到开始，共 {len(accounts)} 个账号")
    ok, fail = 0, 0
    for idx, (uid, nickname, token) in enumerate(accounts, 1):
        tag = account_tag(nickname, uid, idx)
        log_token_expiry(tag, token)
        try:
            success, msg = checkin_one(uid, token)
        except Exception as e:
            success, msg = False, f"异常: {e}"
        if success:
            ok += 1
            log(f"✅ [{tag}] {msg}")
        else:
            fail += 1
            log(f"❌ [{tag}] {msg}")
        # 积分/套餐回传：失败不阻塞签到，仅打日志
        try:
            credits, cerr = fetch_user_resource(token, uid)
        except Exception as e:
            credits, cerr = None, f"异常: {e}"
        if credits:
            log(
                f"📦 [{tag}] 总积分 {credits['total_size']} | 剩余 {credits['total_remain']} "
                f"| 已用 {credits['total_used']}（{credits['pack_count']} 个套餐）"
            )
        elif cerr:
            log(f"ℹ️ [{tag}] 积分查询未回传: {cerr}")
        time.sleep(1)  # 多账号之间稍作间隔，避免触发风控
    log(f"🏁 完成：成功 {ok} / 失败 {fail} / 共 {len(accounts)}")
    notify(f"WorkBuddy 自动签到：成功 {ok} / 失败 {fail}", output_text())
    return 1 if fail > 0 else 0


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
