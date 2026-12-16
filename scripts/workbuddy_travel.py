#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WorkBuddy「派喵喵旅行」自动巡检脚本

状态机（由服务端驱动，脚本本身无状态）：
    idle      --depart-->  traveling
    traveling --等待到达-->  arrived
    arrived   --claim--->  idle（获得 5~10 积分）

每次运行做三件事：
    1. 查询当前状态
    2. arrived  → 领奖
    3. idle 且未达当日上限 → 派出新的一趟

幂等保证：
    - traveling 状态下不做任何写操作
    - 领奖失败不会丢奖励，状态仍保持 arrived，下一轮巡检自动补领
    - 派出前必查 daily_limit_reached

用法：
    python workbuddy_travel.py            # 只读，只看状态不动手
    python workbuddy_travel.py --auto     # 自动领奖 + 自动派出
    python workbuddy_travel.py --auto --json

环境变量：
    WB_REFRESH_TOKEN    长效令牌（必需）
    SERVERCHAN_SENDKEY  Server酱密钥（可选，失败时推送微信）
"""

import json
import os
import random
import sys
import urllib.error
import urllib.parse
import urllib.request

PLUGIN_API = "https://copilot.tencent.com"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
PLUGIN_DOMAIN = "copilot.tencent.com"

TRAVEL_BASE = (os.environ.get("WB_TRAVEL_DOMAIN") or "https://www.workbuddy.cn").rstrip("/")
TRAVEL_PREFIX = "/activity/growth/buddy/travel"

HTTP_TIMEOUT = 30
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WorkBuddy-Travel-Script/1.0"


# ── HTTP ────────────────────────────────────────────────────────────
def _parse(body):
    try:
        return json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return {"raw": (body or "")[:500]}


def http(url, method="GET", payload=None, headers=None):
    """返回 (http_status, body_dict)。非 2xx 也读响应体。"""
    data = None
    hdrs = {"Accept": "application/json", "User-Agent": UA}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return resp.status, _parse(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, _parse(e.read().decode("utf-8", "replace"))
        except Exception:
            return e.code, {}
    except Exception as e:
        return 0, {"raw": "network: %s" % e}


# ── 凭据 ────────────────────────────────────────────────────────────
def get_access_token():
    rt = (os.environ.get("WB_REFRESH_TOKEN") or "").strip()
    if not rt:
        return "", "未配置 WB_REFRESH_TOKEN"
    if rt.startswith("{"):
        return "", "WB_REFRESH_TOKEN 填的是加密信封，无法在云端解密"
    st, data = http(
        PLUGIN_API + REFRESH_PATH,
        method="POST",
        payload={"refreshToken": rt},
        headers={"X-Refresh-Token": rt, "X-Domain": PLUGIN_DOMAIN},
    )
    if st != 200:
        return "", "刷新令牌失败 HTTP %s" % st
    at = ((data or {}).get("data") or {}).get("accessToken") or ""
    if not at:
        msg = (data or {}).get("msg") or (data or {}).get("message") or "应答缺少 accessToken"
        return "", "刷新令牌失败：%s" % msg
    return at, None


# ── 业务 ────────────────────────────────────────────────────────────
def travel_api(path, token, method="GET", payload=None):
    return http(
        TRAVEL_BASE + TRAVEL_PREFIX + path,
        method=method,
        payload=payload,
        headers={"Authorization": "Bearer %s" % token},
    )


def get_status(token):
    st, data = travel_api("/status", token)
    if st != 200 or (data or {}).get("code") != 0:
        return None, "查询状态失败 HTTP %s code=%s" % (st, (data or {}).get("code"))
    return (data or {}).get("data") or {}, None


def get_locations(token):
    st, data = travel_api("/config", token)
    if st != 200 or (data or {}).get("code") != 0:
        return []
    locs = ((data or {}).get("data") or {}).get("locations") or []
    return [l.get("id") for l in locs if isinstance(l, dict) and l.get("id") is not None]


def notify_fail(title, text):
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        return None
    body = "title=%s&desp=%s" % (
        urllib.parse.quote(title),
        urllib.parse.quote(text),
    )
    req = urllib.request.Request(
        "https://sctapi.ftqq.com/%s.send" % key,
        data=body.encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = _parse(r.read().decode("utf-8", "replace"))
            return "serverchan:%s" % (r.status if d.get("code") == 0 else d.get("code"))
    except Exception as e:
        return "serverchan:error(%s)" % e


def run(auto):
    result = {
        "status": "ok",
        "action": "none",
        "state_before": None,
        "state_after": None,
        "claimed_credit": 0,
        "departed_to": None,
        "daily_limit_reached": None,
        "msg": "",
        "notify": [],
    }

    token, err = get_access_token()
    if err:
        result.update(status="failed", msg=err)
        return result, 1

    data, err = get_status(token)
    if err:
        result.update(status="failed", msg=err)
        return result, 1

    state = data.get("state")
    result["state_before"] = state
    result["state_after"] = state
    result["daily_limit_reached"] = bool(data.get("daily_limit_reached"))
    loc = data.get("location") or {}
    result["location"] = {"id": loc.get("id"), "name": loc.get("name")}

    if not auto:
        result["action"] = "query_only"
        result["msg"] = "当前状态：%s（只读模式，未执行任何操作）" % state
        return result, 0

    # 1) 已到达 → 领奖
    if state == "arrived":
        st, resp = travel_api("/claim", token, method="POST", payload={"record_id": data.get("record_id")})
        ok = st == 200 and (resp or {}).get("code") == 0
        if ok:
            cd = (resp or {}).get("data") or {}
            result["claimed_credit"] = cd.get("reward_credit") or 0
            result["action"] = "claimed"
            result["state_after"] = cd.get("state") or "idle"
            result["msg"] = "领取成功 +%s 积分" % result["claimed_credit"]
            data, _ = get_status(token)
            if data:
                state = data.get("state")
                result["state_after"] = state
                result["daily_limit_reached"] = bool(data.get("daily_limit_reached"))
        else:
            result["action"] = "claim_failed"
            result["msg"] = "领取失败 HTTP %s code=%s（下一轮会重试）" % (st, (resp or {}).get("code"))

        # 2) 领完若空出来了，顺手再派一趟
        if result["state_after"] == "idle" and not result["daily_limit_reached"]:
            ids = get_locations(token) or [loc.get("id") or 1]
            lid = random.choice(ids)
            st2, resp2 = travel_api("/depart", token, method="POST", payload={"location_id": lid})
            if st2 == 200 and (resp2 or {}).get("code") == 0:
                dd = (resp2 or {}).get("data") or {}
                result["departed_to"] = (dd.get("location") or {}).get("name") or lid
                result["state_after"] = dd.get("state") or "traveling"
                if result["action"] == "claimed":
                    result["action"] = "claimed_and_departed"
                else:
                    result["action"] = "departed"
                result["msg"] += "；已派往「%s」" % result["departed_to"]
            else:
                result["msg"] += "；派出失败 HTTP %s code=%s" % (st2, (resp2 or {}).get("code"))

    # 3) 空闲且未达上限 → 直接派出一趟
    elif state == "idle":
        if result["daily_limit_reached"]:
            result["action"] = "daily_limit"
            result["msg"] = "今日已派满，明天再来"
        else:
            ids = get_locations(token) or [loc.get("id") or 1]
            lid = random.choice(ids)
            st2, resp2 = travel_api("/depart", token, method="POST", payload={"location_id": lid})
            if st2 == 200 and (resp2 or {}).get("code") == 0:
                dd = (resp2 or {}).get("data") or {}
                result["departed_to"] = (dd.get("location") or {}).get("name") or lid
                result["state_after"] = dd.get("state") or "traveling"
                result["action"] = "departed"
                result["msg"] = "已派往「%s」" % result["departed_to"]
            else:
                result["action"] = "depart_failed"
                result["msg"] = "派出失败 HTTP %s code=%s" % (st2, (resp2 or {}).get("code"))

    # 4) 正在路上 → 什么都不做
    else:
        result["action"] = "waiting"
        hours = data.get("location", {}).get("duration_hours")
        result["msg"] = "猫咪还在路上（%s），等到达后再来" % (("约 %s 小时" % hours) if hours else "时间未定")

    if result["action"] in ("claim_failed", "depart_failed"):
        result["status"] = "failed"
        result["notify"].append(notify_fail("WorkBuddy 喵喵旅行失败", result["msg"]))
        return result, 1

    return result, 0


def main():
    auto = "--auto" in sys.argv
    as_json = "--json" in sys.argv
    result, code = run(auto)
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("[%s] %s" % (result["status"], result["msg"]))
        print("状态：%s → %s" % (result["state_before"], result["state_after"]))
    sys.exit(code)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(1)
