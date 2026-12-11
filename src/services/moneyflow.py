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
    """按「超大单与主力是否同向 + 连续性」给结论。

    只输出方向和连续性，不报金额（口径不可信，见模块说明）。
    """
    if not rows:
        return {}

    today = rows[0]
    big = today["net"] - today["super"]        # 大单 ≈ 主力净额 - 超大单净额
    same_dir = (today["super"] > 0) == (today["net"] > 0)
    inflow = today["super"] > 0

    # 近 3 日连续性
    recent = rows[:3]
    same_sign = all((r["super"] > 0) == inflow for r in recent) if len(recent) >= 3 else None

    if inflow:
        if same_dir and same_sign:
            verdict = "超大单与主力同向流入，且近 3 日连续——不是单日脉冲，属于持续性拿货"
        elif same_dir:
            verdict = "超大单与主力同向流入，但连续不足 3 日，先按单日脉冲看待"
        else:
            verdict = "超大单在买、大单在卖，两股力量对冲，方向不明"
    else:
        if same_dir and same_sign:
            verdict = "超大单与主力同向流出，且近 3 日连续——资金在持续撤"
        elif same_dir:
            verdict = "超大单与主力同向流出，尚属单日行为"
        else:
            verdict = "超大单在卖、大单在接，有人在出货有人接盘"

    return {
        "latest_date": today.get("date") or "",
        "inflow": inflow,
        "same_dir": same_dir,
        "continuous": same_sign,
        "verdict": verdict,
        "days": len(rows),
        # 只在内部用于排名/排序，不对外展示
        "super": today["super"],
        "net": today["net"],
        "big": big,
    }


def line(code: str, days: int = 5) -> str:
    """给报告用的一句话。拿不到就返回空字符串。"""
    info = judge(fetch(code, days))
    return info.get("verdict", "") if info else ""
