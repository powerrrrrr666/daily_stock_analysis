# -*- coding: utf-8 -*-
"""主力资金流 —— 三环验证里的第一环「钱在不在」。

数据源：新浪财经（免费、无密钥、带历史）。
为什么不用东方财富：push2 域名在 GitHub runner（美国 IP）上稳定 502，
2026-12-03 起连续踩坑；新浪对海外 IP 正常。

**口径说明（重要）**
新浪返回的 netamount / r0_net 绝对值与行情软件的「主力净流入」对不上：
以四川长虹 2026-12-10 为例，新浪 netamount=16.3 亿，而当日成交额约 20 亿，
净流入不可能占到八成。推测是「流入总额」而非「净额」，口径不明。
所以这里**只信任正负号和相对趋势**，不对外报绝对金额，避免拿错数字误导判断。
"""
from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0"}
_TIMEOUT = 15


def _get(url: str, referer: str = "https://finance.sina.com.cn/") -> str:
    req = urllib.request.Request(url, headers={**_UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
        return r.read().decode("utf-8", "replace")


def fetch(code: str, days: int = 5) -> List[Dict[str, Any]]:
    """取近 N 日资金流。失败返回空列表。"""
    symbol = ("sh" if code.startswith("6") else "sz") + code
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
           f"/MoneyFlow.ssl_qsfx_zjlrqs?page=1&num={days}&sort=opendate&asc=0&daima={symbol}")
    try:
        raw = _get(url)
        data = json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        logger.info("[资金流] %s 获取失败：%s: %s", code, type(exc).__name__, exc)
        return []

    out = []
    for row in data or []:
        try:
            out.append({
                "date": row.get("opendate"),
                "net": float(row.get("netamount") or 0),
                "super": float(row.get("r0_net") or 0),     # 超大单
                "chg": float(row.get("changeratio") or 0) * 100,
            })
        except (TypeError, ValueError):
            continue
    return out


def judge(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按「超大单 vs 大单是否同向 + 连续性」给结论。

    只输出方向和连续性，不报金额（口径不可信，见模块说明）。

    2026-12-11 第一版的问题是：只看超大单和主力的符号是否一致，
    结果 6 只股票里有 5 只都输出「同向流入但连续不足 3 日」——
    等于没区分度。改成把超大单和大单拆开比：
      两者同向流入 → 一致性买入
      一进一出      → 分歧（谁在买谁在卖，比单纯方向更重要）
      两者同向流出 → 一致性卖出
    """
    if not rows:
        return {}

    today = rows[0]
    super_ = today["super"]                 # 超大单
    big = today["net"] - super_             # 大单 ≈ 主力净额 - 超大单净额

    if super_ > 0 and big > 0:
        combo = "超大单和大单一起买"
        strength = "一致买入"
    elif super_ < 0 and big < 0:
        combo = "超大单和大单一起卖"
        strength = "一致卖出"
    elif super_ > 0 >= big:
        combo = "超大单在买、大单在卖，两股力量对冲"
        strength = "分歧"
    else:
        combo = "超大单在卖、大单在接，有人在出有人接"
        strength = "分歧"

    # 5 日累计：数净流入/净流出的天数，比单日信号稳
    inflow_days = sum(1 for r in rows if r["super"] > 0)
    total = len(rows)
    recent3 = rows[:3]
    streak = sum(1 for r in recent3 if r["super"] > 0)

    if strength == "一致买入":
        if streak >= 3:
            verdict = f"{combo}，近 3 日连续——属于持续性拿货，不是脉冲"
        elif inflow_days >= 3:
            verdict = f"{combo}，近 {total} 日有 {inflow_days} 天净流入——偏持续"
        else:
            verdict = f"{combo}，但连续性不足（近 {total} 日仅 {inflow_days} 天流入）——按单日脉冲看待"
    elif strength == "一致卖出":
        if streak == 0:
            verdict = f"{combo}，近 3 日全在流出——资金在持续撤"
        else:
            verdict = f"{combo}，近 {total} 日有 {inflow_days} 天流入——卖出尚未形成一致"
    else:
        verdict = f"{combo}，方向不明，等两者同步再看"

    return {
        "latest_date": today.get("date") or "",
        "inflow": super_ > 0,
        "strength": strength,
        "verdict": verdict,
        "days": total,
        "inflow_days": inflow_days,
        "super": super_,
        "net": today["net"],
        "big": big,
    }


def line(code: str, days: int = 5) -> str:
    """给报告用的一句话。拿不到就返回空字符串。"""
    info = judge(fetch(code, days))
    return info.get("verdict", "") if info else ""
