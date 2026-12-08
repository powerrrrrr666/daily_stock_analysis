# -*- coding: utf-8 -*-
"""A股短线复盘数据层。

替代原来的「个股决策仪表盘」，产出面向次一交易日的七段式复盘：
  一、大盘环境   二、情绪周期   三、主线与伪主线   四、锚点个股
  五、边际变化   六、次日预案   七、检查清单

设计原则：
- **能算的都算，算不了的标「未覆盖」**，不让 LLM 编。
- 判断（主线/周期/预案）走规则，每条都挂在具体数字上，可证伪。
- 任何接口失败都降级，不阻断报告。

数据源：
  涨停池 / 跌停池 —— 东财 push2ex（与 push2 不同域名，海外 IP 实测可用）
  指数 / 成交额   —— 腾讯行情
  涨跌家数        —— 东财 ulist
"""
from __future__ import annotations

import json
import logging
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0"}
_REF = {"Referer": "https://quote.eastmoney.com/"}
_TIMEOUT = 20
_UT = "7eea3edcaed734bea9cbfc24409ed989"

# 情绪周期判定阈值。数字取自 A 股近几年的常见分布，属于经验值，
# 调参数比调文案有用。
_LIMIT_STRONG = 80          # 涨停家数 >= 这个数，赚钱效应算好
_LIMIT_WEAK = 50            # 低于这个数，赚钱效应明显转差
_HEIGHT_STRONG = 5          # 最高连板 >= 5，高度打开
_ADVANCE_GOOD = 30          # 1进2 晋级率 >= 30%，接力顺畅
_ADVANCE_POOR = 15          # 低于 15%，接力困难


def _get(url: str, referer: Optional[str] = None, timeout: int = _TIMEOUT,
         encoding: str = "utf-8") -> str:
    headers = dict(_UA)
    headers["Referer"] = referer or "https://quote.eastmoney.com/"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(encoding, "replace")


def _limit_pool(date: str, kind: str = "ZT") -> List[Dict[str, Any]]:
    """取涨停(ZT)或跌停(DT)池。date 形如 20261203。"""
    # 涨停池按首封时间排，跌停池没有这个字段，要用资金排序，否则返回空
    sort = "fbt%3Aasc" if kind == "ZT" else "fund%3Aasc"
    url = (f"https://push2ex.eastmoney.com/getTopic{kind}Pool?ut={_UT}"
           f"&dpt=wz.ztzt&Pageindex=0&pagesize=300&sort={sort}&date={date}")
    try:
        data = json.loads(_get(url))
    except Exception as exc:  # noqa: BLE001
        logger.info("[复盘] %s 池获取失败（%s）：%s: %s", kind, date, type(exc).__name__, exc)
        return []
    return (data.get("data") or {}).get("pool") or []


def _tencent_indices() -> List[Dict[str, Any]]:
    url = "https://qt.gtimg.cn/q=sh000001,sz399001,sz399006,sh000688"
    try:
        text = _get(url, referer="https://gu.qq.com/", encoding="gbk")
    except Exception as exc:  # noqa: BLE001
        logger.info("[复盘] 指数获取失败：%s: %s", type(exc).__name__, exc)
        return []

    out = []
    for line in text.split(";"):
        if "=" not in line or '"' not in line:
            continue
        body = line.split('"')[1] if '"' in line else ""
        v = body.split("~")
        if len(v) < 38:
            continue
        try:
            out.append({
                "name": v[1],
                "price": float(v[3]),
                "pct": float(v[32]),
                "amount_yi": float(v[37]) / 10000,   # 腾讯给的是万元
            })
        except (ValueError, IndexError):
            continue
    return out


def _breadth() -> Dict[str, int]:
    """沪深两市涨跌家数。"""
    url = ("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2"
           "&secids=1.000001,0.399001&fields=f104,f105,f106")
    try:
        data = json.loads(_get(url))
        diff = (data.get("data") or {}).get("diff") or []
        up = sum(int(d.get("f104") or 0) for d in diff)
        dn = sum(int(d.get("f105") or 0) for d in diff)
        flat = sum(int(d.get("f106") or 0) for d in diff)
        return {"up": up, "dn": dn, "flat": flat}
    except Exception as exc:  # noqa: BLE001
        logger.info("[复盘] 涨跌家数获取失败：%s: %s", type(exc).__name__, exc)
        return {}


def _yesterday_perf(codes: List[str]) -> Dict[str, Any]:
    """昨日涨停股今日表现 —— 衡量接力赚钱效应。

    用腾讯批量行情（qt.gtimg.cn），不用东财：东财 push2 的 ulist 接口
    在国内也会偶发 RemoteDisconnected，2026-12-03 实测直接 HTTP 000。
    腾讯对海外 IP 也稳定，一次能查 50 个。
    """
    if not codes:
        return {}

    vals: List[Tuple[float, str]] = []
    for i in range(0, min(len(codes), 120), 50):
        batch = codes[i:i + 50]
        qs = ",".join(("sh" if c.startswith("6") else "sz") + c for c in batch)
        try:
            text = _get(f"https://qt.gtimg.cn/q={qs}", referer="https://gu.qq.com/", encoding="gbk")
        except Exception as exc:  # noqa: BLE001
            logger.info("[复盘] 昨日涨停表现获取失败：%s: %s", type(exc).__name__, exc)
            continue
        for line in text.split(";"):
            if '"' not in line:
                continue
            v = line.split('"')[1].split("~")
            if len(v) < 33:
                continue
            try:
                vals.append((float(v[32]), v[1]))
            except (ValueError, IndexError):
                continue

    if not vals:
        return {}
    nums = [v for v, _ in vals]
    return {
        "avg": round(sum(nums) / len(nums), 2),
        "up": sum(1 for v in nums if v > 0),
        "dn": sum(1 for v in nums if v < 0),
        "limit_down": sum(1 for v in nums if v <= -9.5),
        "worst": min(vals, key=lambda x: x[0]),
        "count": len(nums),
    }


def _ladder(pool: List[Dict[str, Any]]) -> Dict[str, Any]:
    """连板梯队：最高板、分布、各梯队代表。"""
    if not pool:
        return {}
    boards = Counter(int(it.get("lbc") or 1) for it in pool)
    top = max(pool, key=lambda x: int(x.get("lbc") or 1))
    ladders = defaultdict(list)
    for it in pool:
        ladders[int(it.get("lbc") or 1)].append(it.get("n"))
    return {
        "max": int(top.get("lbc") or 1),
        "top_name": top.get("n"),
        "top_amount": round((top.get("amount") or 0) / 1e8, 1),
        "dist": dict(sorted(boards.items())),
        "ladders": dict(ladders),
    }


def _sector_clusters(pool: List[Dict[str, Any]], limit: int = 6) -> List[Dict[str, Any]]:
    """涨停股的行业分布，并标出该行业是否有连板梯队。"""
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for it in pool:
        groups[it.get("hybk") or "其他"].append(it)

    rows = []
    for name, items in groups.items():
        boards = [int(x.get("lbc") or 1) for x in items]
        rows.append({
            "name": name,
            "count": len(items),
            "max_board": max(boards),
            "multi": sum(1 for b in boards if b >= 2),
            # 分开存：names 用来看全貌，multi_names 只留二板以上，
            # 「梯队跟随」必须是连板的，把首板混进去会误导
            "names": [x.get("n") for x in items][:6],
            "multi_names": [x.get("n") for x in items if int(x.get("lbc") or 1) >= 2],
        })
    rows.sort(key=lambda r: (-r["count"], -r["max_board"]))
    return rows[:limit]


def _seal_quality(item: Dict[str, Any]) -> Dict[str, Any]:
    """封板质量 —— 三环里的「锁不锁」，也是唯一能自动算的一环。

    三个维度交叉（来自游资跟踪的通用做法）：
      1. 封单额 / 流通市值：绝对金额大会骗人，占比才说明锁仓力度
      2. 首封时间：越早越强（9:30 前首封 = 竞价一字或快速秒板）
      3. 炸板次数：炸一次说明有人砸，炸多次说明分歧大

    另外两环（超大单资金结构、龙虎榜席位性质）需要 Level-2 和席位标签库，
    现有数据源拿不到，如实标注「未覆盖」，不硬编。
    """
    fund = item.get("fund")            # 封单金额（元）
    ltsz = item.get("ltsz")            # 流通市值（元）
    fbt = item.get("fbt")              # 首封时间 HHMMSS
    zbc = item.get("zbc")              # 炸板次数

    ratio = None
    if fund and ltsz:
        ratio = fund / ltsz * 100

    score = 0
    if ratio is not None:
        if ratio >= 3:
            score += 2
        elif ratio >= 1.5:
            score += 1
        elif ratio < 0.8:
            score -= 2
    try:
        t = int(fbt or 0)
        if t and t <= 93500:
            score += 2
        elif t and t <= 100000:
            score += 1
        elif t and t >= 133000:
            score -= 1
    except (TypeError, ValueError):
        pass
    try:
        n = int(zbc or 0)
        if n == 0:
            score += 1
        elif n >= 2:
            score -= 2
    except (TypeError, ValueError):
        pass

    if score >= 4:
        level, tone = "强", "封单锁得实、封得早，主力没有明显出货动作"
    elif score >= 2:
        level, tone = "中", "封板成立，但锁仓力度一般"
    elif score >= 0:
        level, tone = "偏弱", "封单占比不高或封得偏晚，需要盯次日竞价"
    else:
        level, tone = "弱", "封单薄或炸板多，警惕散户封板、主力出货"

    parts = []
    if ratio is not None:
        parts.append(f"封单/流通 {ratio:.1f}%")
    if fbt:
        hhmm = str(fbt).zfill(6)
        parts.append(f"首封 {hhmm[:2]}:{hhmm[2:4]}")
    if zbc is not None:
        parts.append(f"炸板 {zbc} 次")
    return {"level": level, "tone": tone, "detail": "　｜　".join(parts), "score": score}


def _cycle_verdict(limit_up: int, limit_dn: int, height: int,
                   advance: Optional[float], y_perf: Dict[str, Any],
                   seal_score: int = 0) -> Tuple[str, str]:
    """情绪周期定位。返回 (阶段, 依据)。"""
    score = 0
    if limit_up >= _LIMIT_STRONG:
        score += 2
    elif limit_up >= _LIMIT_WEAK:
        score += 1
    if limit_dn >= 30:
        score -= 2
    elif limit_dn >= 15:
        score -= 1
    if height >= _HEIGHT_STRONG:
        score += 2
    elif height >= 3:
        score += 1
    if advance is not None:
        if advance >= _ADVANCE_GOOD:
            score += 2
        elif advance < _ADVANCE_POOR:
            score -= 1
    if y_perf.get("avg") is not None:
        if y_perf["avg"] > 2:
            score += 1
        elif y_perf["avg"] < -1:
            score -= 1
    # 高度高但封板烂，是最典型的「假强」——高标靠尾盘偷袭或反复炸板堆出来，
    # 次日大概率断板。这里直接扣分，不让连板数单独说了算。
    if seal_score <= -2:
        score -= 2
    elif seal_score < 0:
        score -= 1

    if score >= 5:
        stage = "主升"
        why = "涨停家数与连板高度同步走强，接力顺畅"
    elif score >= 3:
        stage = "修复"
        why = "赚钱效应在恢复，但高度或晋级率还没完全打开"
    elif score >= 1:
        stage = "高位震荡"
        why = "多空力量接近，涨停家数与晋级率都属中性"
    elif score >= -1:
        stage = "分歧"
        why = "赚钱效应转弱，接力开始吃力"
    else:
        stage = "退潮/冰点"
        why = "涨停缩减、跌停增加，属于情绪退潮阶段"

    detail = []
    detail.append(f"涨停 {limit_up} 家、跌停 {limit_dn} 家")
    detail.append(f"最高 {height} 板")
    if advance is not None:
        detail.append(f"1进2 晋级率 {advance:.1f}%")
    if y_perf.get("avg") is not None:
        detail.append(f"昨日涨停今日均涨 {y_perf['avg']:+.2f}%")
    return stage, f"{why}（{'、'.join(detail)}）"


def _main_line(clusters: List[Dict[str, Any]]) -> Dict[str, Any]:
    """主线判定：优先看「有连板梯队」的行业，纯首板扩散只算轮动。"""
    if not clusters:
        return {}
    with_ladder = [c for c in clusters if c["multi"] >= 2 and c["max_board"] >= 2]
    pure_first = [c for c in clusters if c["multi"] == 0]

    main = with_ladder[0] if with_ladder else None
    # 伪主线要有点规模才叫「批量扩散」。今天只有 2 家首板也叫伪主线，
    # 等于把杂毛方向抬到主线的对立面，反而误导。
    pseudo = next((c for c in pure_first if c["count"] >= 8), None)
    return {"main": main, "pseudo": pseudo, "with_ladder": with_ladder}


def _env_verdict(indices: List[Dict[str, Any]], limit_up: int, limit_dn: int,
                 breadth: Dict[str, int]) -> str:
    """大盘环境定性。四选一，每条都挂数字。"""
    if not indices:
        return "数据未覆盖，不做定性"
    ups = sum(1 for i in indices[:3] if i["pct"] > 0)
    downs = sum(1 for i in indices[:3] if i["pct"] < 0)
    ratio = ""
    if breadth:
        total = breadth.get("up", 0) + breadth.get("dn", 0)
        if total:
            ratio = f"，个股{round(breadth.get('up', 0) / total * 100)}%上涨"

    if limit_dn >= 30:
        return f"观望——跌停 {limit_dn} 家，亏钱效应占主导{ratio}"
    if ups >= 2 and limit_up >= _LIMIT_STRONG:
        return f"主动进攻——指数普涨、涨停 {limit_up} 家，赚钱效应明确{ratio}"
    if downs >= 2 and limit_up < _LIMIT_WEAK:
        return f"控制仓位——指数全线走弱、涨停仅 {limit_up} 家{ratio}"
    if downs >= 2 and limit_up >= _LIMIT_STRONG:
        return f"精选参与——指数翻绿但涨停 {limit_up} 家，赚钱效应集中在题材端{ratio}"
    return f"精选参与——指数分化、涨停 {limit_up} 家 / 跌停 {limit_dn} 家{ratio}"


def _changes(today_up: int, yest_up: int, today_max: int, yest_max: int,
             main: Optional[Dict[str, Any]], pseudo: Optional[Dict[str, Any]]) -> List[str]:
    """今日最重要的边际变化。只写和昨天比真正变了的。"""
    out: List[str] = []
    if today_max != yest_max:
        direction = "打开" if today_max > yest_max else "压缩"
        out.append(f"**连板高度{direction}**：{yest_max} 板 → {today_max} 板")
    if yest_up:
        delta = today_up - yest_up
        if abs(delta) >= 10:
            word = "放大" if delta > 0 else "收缩"
            out.append(f"**赚钱效应{word}**：涨停家数 {yest_up} → {today_up}（{delta:+d}）")
        else:
            out.append(f"涨停家数 {yest_up} → {today_up}，基本持平")
    if main and main.get("max_board", 0) >= 4:
        out.append(f"**{main['name']}形成梯队**：最高 {main['max_board']} 板，{main.get('multi', 0)} 只有连板承接")
    if pseudo and pseudo.get("count", 0) >= 15:
        out.append(f"**{pseudo['name']}首板批量扩散**：{pseudo['count']} 家涨停但无连板——资金在做低位补涨而非接力")
    return out[:2]


def _plan(main: Optional[Dict[str, Any]], pseudo: Optional[Dict[str, Any]],
          ladder: Dict[str, Any], limit_up: int = 60) -> Tuple[List[str], str]:
    """次日条件化预案。必须是「如果……则……」句式。"""
    plan: List[str] = []
    top = ladder.get("top_name")
    if main and top:
        plan.append(f"若 {top} 竞价未低开超 3%、且 {main['name']} 出现新首板，"
                    f"则关注该方向二板回踩机会")
        plan.append(f"若 {top} 竞价低开超 5%，则当日不参与 {main['name']} 方向")
    elif top:
        plan.append(f"若 {top} 竞价维持红盘，可留观察仓；低开超 5% 则空仓等待")
    if pseudo:
        plan.append(f"{pseudo['name']}首板不加仓——没有连板承接的方向，第二天通常不给溢价")
    guard = max(20, int(limit_up * 0.7))
    plan.append(f"一票否决：昨日连板股出现跌停，或涨停家数跌破 {guard} 家，当天不做新开仓")

    stage = ""
    return plan, stage


def _position_rule(stage: str, limit_up: int, limit_dn: int) -> str:
    base = {"主升": "7 成", "修复": "5 成", "高位震荡": "3 成",
            "分歧": "3 成", "退潮/冰点": "2 成"}.get(stage, "3 成")
    # 警戒线跟着当日实际水平走。写死 60 家的话，涨停只有 27 家时这句话
    # 永远成立，等于没给条件。
    guard = max(20, int(limit_up * 0.7))
    return (f"总仓位不超过 {base}；若涨停家数再跌破 {guard} 家，"
            f"或跌停增至 {max(30, limit_dn * 2)} 家以上，再降一半")


def _checklist(ladder: Dict[str, Any], main: Optional[Dict[str, Any]],
               pseudo: Optional[Dict[str, Any]], limit_up: int) -> List[str]:
    top = ladder.get("top_name") or "高标"
    items = [f"{top} 竞价未低开超过 3%"]
    if main:
        items.append(f"{main['name']} 开盘半小时内出现新首板")
    items.append(f"涨停家数维持在 {max(20, int(limit_up * 0.8))} 家以上")
    items.append("昨日连板股无跌停")
    if pseudo:
        items.append(f"{pseudo['name']} 未出现集体炸板")
    return items[:5]


def build_debrief(today: Optional[str] = None) -> Dict[str, Any]:
    """产出短线复盘的全部数据。任何一块失败都只是少一段，不抛异常。"""
    t = today or datetime.now().strftime("%Y%m%d")
    y = (datetime.strptime(t, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d")

    indices = _tencent_indices()
    breadth = _breadth()
    zt_today = _limit_pool(t, "ZT")
    dt_today = _limit_pool(t, "DT")
    zt_yest = _limit_pool(y, "ZT")

    ladder = _ladder(zt_today)
    clusters = _sector_clusters(zt_today) if zt_today else []

    # 晋级率用「昨日各梯队人数」和「今日各梯队人数」估算：
    # 昨日 N 板的人，今天要么晋级到 N+1，要么断板。用今日 N+1 板人数 / 昨日 N 板人数。
    advance = None
    if zt_yest and ladder:
        y_dist = Counter(int(it.get("lbc") or 1) for it in zt_yest)
        d_dist = ladder["dist"]
        base = y_dist.get(1, 0)
        if base >= 10:
            advance = round(d_dist.get(2, 0) / base * 100, 1)

    y_perf = _yesterday_perf([it.get("c") for it in zt_yest]) if zt_yest else {}

    top_item = max(zt_today, key=lambda x: int(x.get("lbc") or 1)) if zt_today else {}
    seal = _seal_quality(top_item) if top_item else {}

    stage, stage_why = _cycle_verdict(
        len(zt_today), len(dt_today), ladder.get("max", 0), advance, y_perf,
        seal.get("score", 0),
    )
    lines = _main_line(clusters)

    main = lines.get("main")
    pseudo = lines.get("pseudo")
    plan, _ = _plan(main, pseudo, ladder, len(zt_today))

    return {
        "date": t,
        "indices": indices,
        # 创业板指属于深市子集，科创50属于沪市子集，都不能重复计
        "amount_yi": round(sum(i.get("amount_yi", 0) for i in indices
                               if i["name"] in ("上证指数", "深证成指")), 0),
        "breadth": breadth,
        "limit_up": len(zt_today),
        "limit_dn": len(dt_today),
        "ladder": ladder,
        "advance": advance,
        "yesterday": y_perf,
        "clusters": clusters,
        "main_line": lines,
        "stage": stage,
        "stage_why": stage_why,
        "seal": seal,
        "env_verdict": _env_verdict(indices, len(zt_today), len(dt_today), breadth),
        "changes": _changes(len(zt_today), len(zt_yest), ladder.get("max", 0),
                            max([int(it.get("lbc") or 1) for it in zt_yest] or [0]),
                            main, pseudo),
        "plan": plan,
        "position_rule": _position_rule(stage, len(zt_today), len(dt_today)),
        "checklist": _checklist(ladder, main, pseudo, len(zt_today)),
    }


def render_debrief_markdown(today: Optional[str] = None) -> str:
    """把复盘数据渲染成 markdown，用来替换原来的「大盘复盘」。

    格式约定跟自选股简报一致：不用表格（微信不渲染），列表 + 全角空格分隔，
    每条判断都挂数字，可证伪。
    """
    d = build_debrief(today)
    if not d.get("indices"):
        return ""

    L: List[str] = []
    L.append("# 🎯 短线复盘")
    L.append("")
    L.append(f"## {d['date'][:4]}-{d['date'][4:6]}-{d['date'][6:]} 复盘")
    L.append("")

    # 一、大盘环境
    L.append("### 一、大盘环境（能不能做）")
    idx = d["indices"]
    L.append("- 指数：" + "　｜　".join(
        f"{i['name']} **{i['price']:.2f}**（{i['pct']:+.2f}%）" for i in idx))
    L.append(f"- 成交额：**{d['amount_yi'] / 10000:.2f} 万亿**")
    br = d.get("breadth") or {}
    width = f"涨 {br.get('up')} / 跌 {br.get('dn')}" if br else "涨跌家数未覆盖"
    L.append(f"- 市场宽度：{width}　｜　涨停 **{d['limit_up']}** 家 / 跌停 **{d['limit_dn']}** 家")
    L.append(f"- **定性**：{d['env_verdict']}")
    L.append("")

    # 二、情绪周期
    L.append("### 二、情绪周期（在什么位置）")
    ld = d.get("ladder") or {}
    if ld:
        L.append(f"- 连板高度：**{ld['max']} 板**（{ld['top_name']}，成交 {ld['top_amount']} 亿）")
        dist = "　｜　".join(f"{k}板 {v}" for k, v in ld["dist"].items())
        L.append(f"- 梯队分布：{dist}")
    if d.get("advance") is not None:
        L.append(f"- 1进2 晋级率：**{d['advance']}%**")
    y = d.get("yesterday") or {}
    if y:
        tail = ""
        if y.get("limit_down"):
            tail = f"，{y['limit_down']} 只跌停（{y['worst'][1]} {y['worst'][0]:+.2f}%）"
        L.append(f"- 昨日涨停今日：均涨 **{y['avg']:+.2f}%**，{y['up']} 涨 {y['dn']} 跌{tail}")
    seal = d.get("seal") or {}
    if seal:
        L.append(f"- 龙头封板：{seal.get('detail')} → **封板质量：{seal.get('level')}**")
    L.append(f"- **周期判断**：**{d['stage']}**——{d['stage_why']}")
    L.append("")

    # 三、主线与伪主线
    L.append("### 三、主线与伪主线（资金在交易什么）")
    ml = d.get("main_line") or {}
    main, pseudo = ml.get("main"), ml.get("pseudo")
    if main:
        L.append(f"- **主线：{main['name']}**　{main['count']} 家涨停，最高 {main['max_board']} 板，"
                 f"{main['multi']} 只有连板")
        if main.get("multi_names"):
            L.append(f"  - 连板梯队：{'、'.join(main['multi_names'])}")
    if pseudo:
        L.append(f"- **伪主线：{pseudo['name']}**　{pseudo['count']} 家涨停但**全是首板**，"
                 f"无连板梯队承接——**不参与**")
    if not main and not pseudo:
        L.append("- **今日无明确主线**——涨停分散在多个方向，没有任何板块形成连板梯队，属于无主线状态")
    others = [c for c in (d.get("clusters") or []) if c["name"] not in
              {(main or {}).get("name"), (pseudo or {}).get("name")}][:3]
    if others:
        L.append("- 其他涨停集中方向：" + "　｜　".join(
            f"{c['name']} {c['count']}" for c in others))
    L.append("")

    # 四、锚点个股
    L.append("### 四、锚点个股（谁在引领）")
    if ld:
        L.append(f"- **情绪龙头**：{ld['top_name']}（{ld['max']} 板，成交 {ld['top_amount']} 亿）"
                 f"——它的次日表现决定整个方向的情绪")
        seal = d.get("seal") or {}
        if seal:
            L.append(f"  - 封板质量：**{seal['level']}**（{seal['detail']}）——{seal['tone']}")
    if main and main.get("multi_names"):
        L.append(f"- **梯队跟随**：{'、'.join(main['multi_names'])}（二板及以上）")
    if pseudo:
        L.append(f"- **跟风不接力**：{pseudo['name']}的 {pseudo['count']} 只首板，仅观察")
    L.append("")

    # 五、边际变化
    L.append("### 五、今日边际变化")
    for ch in d.get("changes") or ["无显著变化"]:
        L.append(f"- {ch}")
    L.append("")

    # 六、次日预案
    L.append("### 六、次日预案（明天怎么做）")
    for p in d.get("plan") or []:
        L.append(f"- {p}")
    L.append(f"- **仓位**：{d['position_rule']}")
    L.append("")

    # 七、检查清单
    L.append("### 七、检查清单")
    for c in d.get("checklist") or []:
        L.append(f"- □ {c}")
    L.append("")
    L.append("> **免责声明**：以上内容基于公开数据和量化统计，仅供参考，不构成投资建议。"
             "市场有风险，投资需谨慎。")
    return "\n".join(L)
