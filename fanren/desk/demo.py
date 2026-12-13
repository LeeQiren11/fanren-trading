"""Demo data for screenshots and for checking the page before real data exists. Clearly fake."""
from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from ..core.matcher import Fill
from ..markets import load_market
from ..markets.base import Fees, Instrument
from ..research.book import Book
from ..research.gates import Gate
from ..store import Store

GATE_NAMES = ("无未来数据", "交易量", "交易成本", "最终保留集", "滚动前推", "统计显著性", "多重试验", "随机进场基准")
START = {"cn_a": 1_000_000, "hk": 1_000_000, "us": 150_000, "futures_cn": 1_000_000, "comex": 150_000}


def demo_store(today: date | None = None) -> Store:
    s = Store()
    rng = random.Random(42)
    today = today or datetime.now(timezone.utc).date()
    for mid, cap in START.items():
        eq = float(cap)
        day = today - timedelta(days=90)
        while day <= today:
            if day.weekday() < 5:
                eq *= 1 + rng.gauss(0.0006, 0.006)
                s.record_equity(mid, day, Decimal(str(round(eq, 2))))
            day += timedelta(days=1)
    examples = [("cn_a", "sh600519", "buy", 100, "1502.30", "trend"), ("cn_a", "sz300750", "sell", 200, "268.10", "rotation"),
                ("hk", "00700", "buy", 200, "418.40", "tech"), ("us", "NVDA", "buy", 30, "182.55", "momentum"),
                ("futures_cn", "au2702", "sell", 1, "612.80", "range"), ("comex", "MGCG7", "buy", 2, "2655.1", "trend")]
    for mid, sym, side, qty, px, tag in examples:
        s.record_fill(mid, Fill(Instrument(sym, mid), side, qty, Decimal(px), Fees(commission=Decimal("5"))),
                      "paper", tag)
    book = Book(s)
    for mid in START:
        for k, (name, ok) in enumerate([("trend_ma60", 3), ("vegas_tunnel", 8), ("macd_triple_div", 5)]):
            gates = [Gate(f"G{i}", GATE_NAMES[i - 1], "演示" if i <= ok else "演示·未达标", "", i <= ok)
                     for i in range(1, 9)]
            book.record(mid, name, {"n": k}, gates, "demo", today)
    p = {m: load_market(m) for m in START}
    for mid, plugin in p.items():
        local = datetime.now(timezone.utc).astimezone(plugin.tz).date().isoformat()
        for job, st in (("preflight", "ok"), ("open_buy", "ok"), ("intraday_exit", "running"), ("evening_scan", "missed")):
            s.db.execute("INSERT OR IGNORE INTO job_runs(job,run_day,status,detail) VALUES(?,?,?,?)",
                         (f"{mid}.{job}", local, st, "演示数据"))
    _demo_futures(s)
    _demo_ai(s)
    return s


def _demo_futures(s: Store) -> None:
    """Futures panels: a paper position, shadow books, the decision log, main contracts."""
    from datetime import timedelta as td
    from ..data.futures import IBar
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    D = Decimal
    for mid, a, b, pa, pb in (("futures_cn", "au.c", "ag.c", 612.4, 7480.0), ("comex", "MGC.c", "SIL.c", 2655.0, 31.2)):
        for sym, px in ((a, pa), (b, pb)):
            s.upsert_ibars(mid, [IBar(sym, now, D(str(px)), D(str(px)), D(str(px)), D(str(px)), 1)], "1h", "demo")
    s.put("roll:futures_cn:au", {"main": "2702"})
    s.put("roll:futures_cn:ag", {"main": "2702"})
    s.put("roll:futures_cn:cu", {"main": "2701"})
    s.put("roll:futures_cn:IF", {"main": "2612"})
    s.upsert_ibars("futures_cn", [IBar("au2702", now, D("612.4"), D("612.4"), D("612.4"), D("612.4"), 1)], "1h", "demo")
    from ..markets import load_market as lm
    fcn = lm("futures_cn")
    au = fcn.instrument("au2702", "au")
    s.record_fill("futures_cn", Fill(au, "buy", 3, D("609.80"), Fees(commission=D("30"))), "paper", "desk", ts=now - td(hours=5))
    s.put("pos:futures_cn:paper:desk:au2702", {"symbol": "au2702", "mode": "paper", "tag": "desk", "side": 1,
          "stop": "606.20", "take": None, "setup": "donchian@4h", "team": "4H 团队",
          "opened": (now - td(hours=5)).isoformat(), "checked": now.isoformat(), "entry": "609.80"})
    s.put("equity_now:futures_cn", {"equity": "3007710", "margin": "183720", "positions": {"au2702": 3}})
    s.put("cycle:futures_cn", {"hour": now.isoformat(), "status": "ok", "detail": "演示", "at": (now + td(minutes=3)).isoformat()})
    s.put("cycle:comex", {"hour": now.isoformat(), "status": "ok", "detail": "演示", "at": (now + td(minutes=3)).isoformat()})
    for tag, px0, px1 in (("vegas@4h", "605.0", "611.2"), ("rsi_range@1h", "613.0", "610.4"), ("supertrend_chop@1h", "608.0", "606.9")):
        s.record_fill("futures_cn", Fill(au, "buy", 2, D(px0), Fees(commission=D("20"))), "shadow", tag, ts=now - td(hours=30))
        s.record_fill("futures_cn", Fill(au, "sell", 2, D(px1), Fees(commission=D("20"))), "shadow", tag, ts=now - td(hours=10))
    rows = [(5, "4H 团队", "donchian@4h", "au2702", 1, "开仓 3 手 @ 609.80", "paper", "AI 复核未接入，按规则放行"),
            (6, "4H 团队", "donchian@4h", "au2702", 1, "进场信号", "paper", ""),
            (9, "1H 团队", "rsi_range@1h", "ag2702", -1, "风控拒绝", "paper", "打到止损会亏 0.52%，超过 0.4%"),
            (12, "1H 团队", "vegas@1h", "cu2701", 1, "跳过", "shadow", "一手的止损亏损超过权益的 0.3%"),
            (20, "4H 团队", "supertrend_chop@4h", "IF2612", -1, "进场信号", "shadow", "影子观察")]
    for h, team, setup, sym, side, act, mode, why in rows:
        s.log_decision(now - td(hours=h), "futures_cn", team, setup, sym, side, act, mode, why)


def _demo_ai(s: Store) -> None:
    """The AI-at-work panels: a research report with its debate, scores, ideas, a morning meeting,
    investment-manager reviews and council opinions, AI call counts, alerts, a thesis and the runner
    heartbeat. Every text says 演示 so nobody mistakes it for a real call."""
    import json
    from datetime import timedelta as td
    from ..ai.client import SCHEMA as AI
    from ..research import morning
    morning.ensure(s)
    s.db.execute(AI)
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    day = now.date()
    ev = {"M:futures_cn:au.c": {"label": "沪金主连 趋势统计（演示）", "source": "演示"},
          "M:us:SPY": {"label": "SPY 趋势统计（演示）", "source": "演示"},
          "M:hk:02800": {"label": "盈富基金 趋势统计（演示）", "source": "演示"},
          "F:cn_a:sh600519": {"label": "贵州茅台 财报拆解（演示）", "source": "演示"},
          "N:cn_a:sz300750": {"label": "宁德时代 公告风险词（演示）", "source": "演示"},
          "G:futures_cn": {"label": "练习簿 期货过关招式（演示）", "source": "演示"}}
    f1 = [{"claim": "演示：沪金 4H 站上唐奇安上轨，ADX 回升", "evidence": ["M:futures_cn:au.c", "G:futures_cn"]},
          {"claim": "演示：SPY 20 日动量转弱，波动放大", "evidence": ["M:us:SPY"]}]
    f2 = [{"claim": "演示：茅台毛利率稳定，经营现金流覆盖分红", "evidence": ["F:cn_a:sh600519"]},
          {"claim": "演示：宁德时代公告出现“减持”字样", "evidence": ["N:cn_a:sz300750"]}]
    bull = [[{"claim": "演示：金价趋势与招式信号同向，过关招式在 4H 有优势", "evidence": ["M:futures_cn:au.c", "G:futures_cn"]}],
            [{"claim": "演示：空方说的波动放大只在美股，不影响期货", "evidence": ["M:us:SPY"]}]]
    bear = [[{"claim": "演示：美股转弱可能拖累港股风险偏好", "evidence": ["M:us:SPY", "M:hk:02800"]}],
            [{"claim": "演示：减持公告是 A 股情绪的实在压力", "evidence": ["N:cn_a:sz300750"]}]]
    markets = [{"market": "futures_cn", "bias": "bull", "confidence": 3, "p_up_7d": 0.62,
                "claim": "演示：黄金趋势延续", "evidence": ["M:futures_cn:au.c"]},
               {"market": "us", "bias": "bear", "confidence": 2, "p_up_7d": 0.41,
                "claim": "演示：动量转弱", "evidence": ["M:us:SPY"]},
               {"market": "hk", "bias": "neutral", "confidence": 1, "p_up_7d": 0.5,
                "claim": "证据不足，按中性记", "evidence": []},
               {"market": "cn_a", "bias": "neutral", "confidence": 2, "p_up_7d": 0.48,
                "claim": "演示：白马稳，题材受减持压制", "evidence": ["F:cn_a:sh600519", "N:cn_a:sz300750"]},
               {"market": "comex", "bias": "bull", "confidence": 2, "p_up_7d": 0.57,
                "claim": "演示：跟随沪金", "evidence": ["M:futures_cn:au.c"]}]
    report = {"headline": "演示：期货偏多、美股偏弱，A 股港股中性；不构成交易指令", "markets": markets,
              "points": [{"claim": "演示：黄金趋势招式过关，可继续影子观察", "market": "futures_cn", "evidence": ["G:futures_cn"]}],
              "risks": [{"claim": "演示：美股波动放大", "market": "us", "evidence": ["M:us:SPY"]},
                        {"claim": "演示：A 股减持公告", "market": "cn_a", "evidence": ["N:cn_a:sz300750"]}],
              "bull_best": "演示：金价趋势和过关招式同向", "bear_best": "演示：美股转弱会外溢",
              "dropped_claims": 1, "record": {"scored": 12, "hit_rate": 0.58, "brier": 0.231},
              "rule_idea": "国内期货 donchian@4h {\"n\": 30}"}
    s.db.execute("INSERT OR REPLACE INTO research_reports VALUES(?,?,?,?,?,?,?,?,?)",
                 (day.isoformat(), (now - td(hours=3)).isoformat(), "演示报告正文", json.dumps(report, ensure_ascii=False),
                  json.dumps(ev, ensure_ascii=False), json.dumps({"analysts": {"market": f1, "fundamental": f2},
                                                                   "bull": bull, "bear": bear}, ensure_ascii=False),
                  "{}", "演示：期货偏多，美股偏弱。", ""))
    for k in range(1, 9):
        d = (day - td(days=k + 7)).isoformat()
        for j, (m, bias, p) in enumerate((("futures_cn", "bull", 0.6), ("us", "bear", 0.42), ("cn_a", "neutral", 0.5))):
            hit = (k + j) % 3 != 0
            s.db.execute("INSERT OR REPLACE INTO research_scores VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (d, m, bias, p, "100", "101", 0.01 if hit else -0.01, int(hit), round((p - hit) ** 2, 3), d))
    for setup, period, status, result in (("donchian", "4h", "queued", ""), ("vegas", "1h", "tested", "演示：观察级（G1-G3 过）"),
                                          ("trend_ma", "1d", "queued", "")):
        s.db.execute("INSERT OR IGNORE INTO research_ideas(day,market,setup,period,params,why,status,result) VALUES(?,?,?,?,?,?,?,?)",
                     (day.isoformat(), "futures_cn" if setup != "trend_ma" else "cn_a", setup, period, "{}",
                      "演示：辩论里提出的可检验想法", status, result))
    s.db.execute("INSERT OR REPLACE INTO meetings VALUES(?,?,?,?)", (day.isoformat(), "morning", (now - td(hours=2)).isoformat(),
                 "【演示】凡人修仙早会\n一、投研团队：期货偏多（把握 3/5），美股偏弱，A 股港股中性。\n"
                 "二、各市场：国内期货持有沪金 3 手，止损 606.20；COMEX 无持仓。\n三、练习簿：vegas_tunnel 正式，macd_triple_div 观察。\n"
                 "四、风险：美股波动放大；A 股减持公告。\n（演示数据，不是真实会议记录）"))
    for i, (role, ok, tok) in enumerate([("行情分析员", 1, 2100), ("基本面分析员", 1, 2600), ("多方研究员", 1, 1800),
                                          ("空方研究员", 1, 1750), ("多方研究员", 1, 1500), ("空方研究员", 0, None),
                                          ("研究主管", 1, 3200), ("投资经理", 1, 900), ("投资经理", 1, 870),
                                          ("主席", 1, 640)]):
        s.db.execute("INSERT INTO ai_calls(ts,day,market,role,model,ok,tokens,detail) VALUES(?,?,?,?,?,?,?,?)",
                     ((now - td(minutes=200 - i * 17)).isoformat(), day.isoformat(),
                      "futures_cn" if "经理" in role or role == "主席" else "all", role, "demo-model", ok, tok,
                      "" if ok else "演示：中转接口超时"))
    _demo_team(s, now)
    rows = [(2, "4H 团队", "vegas@4h", "au2702", 1, "进场信号", "paper",
             "论点：演示，金价沿通道上行｜反方：演示，美元走强会压金价｜反证：跌破 604 说明判断错｜信心 0.6"),
            (3, "1H 团队", "rsi_range@1h", "ag2702", -1, "AI 否决", "paper", "论点：演示，白银区间上沿做空｜反方：演示，突破概率高｜信心 0.3"),
            (4, "1H 团队", "donchian@1h", "cu2701", 1, "进场信号", "paper",
             "论点：演示，铜价突破｜反方：未写，减半｜反证：未写，减半｜信心 0.5")]
    ids = [s.log_decision(now - td(hours=h), "futures_cn", team, setup, sym, side, act, mode, why)
           for h, team, setup, sym, side, act, mode, why in rows]
    answers = {"多方研究员": ("支持", "演示：趋势和招式同向"), "反方研究员": ("反对", "演示：美元走强风险"),
               "账户风险研究员": ("支持", "演示：止损亏损 0.31%，在 0.4% 内"), "主席": ("支持", "演示：证据偏多，按规则放行")}
    for did, h in zip(ids[:2], (2, 3)):
        fp = f"demo-{did}"
        cut = now - td(hours=h)
        s.db.execute("INSERT OR IGNORE INTO council_requests VALUES(?,?,?,?,?,?,NULL,?)",
                     (fp, did, "{}", cut.isoformat(), (cut + td(minutes=30)).isoformat(), "council-v1", (cut + td(minutes=4)).isoformat()))
        for role, (view, why) in answers.items():
            if did == ids[1] and role == "主席":
                view, why = "反对", "演示：反方证据更硬"
            s.db.execute("INSERT OR IGNORE INTO council_opinions VALUES(?,?,?,?,?,?,?)",
                         (fp, role, "demo-model", "council-v1", (cut + td(minutes=3)).isoformat(), "valid",
                          json.dumps({"view": view, "reason": why, "invalidation": "演示：跌破 604"}, ensure_ascii=False)))
    from ..ai import thesis as ledger
    ledger.open_thesis(s, "futures_cn", "au2702", 1, "vegas@4h", "演示：金价沿 Vegas 通道上行", "演示：美元走强",
                       "演示：跌破 604", "604", 72, ts=now - td(hours=2))
    for k in range(5):
        s.db.execute("INSERT OR IGNORE INTO shadow_sessions VALUES(?,?,?,?,?)",
                     ("futures_cn", 1, "demo", (day - td(days=k)).isoformat(), now.isoformat()))
    for k in range(6):
        s.db.execute("INSERT INTO research_sources(fetched,provider,licence,market,symbol,kind,call,ok,rows) VALUES(?,?,?,?,?,?,?,?,?)",
                     ((now - td(hours=4, minutes=k)).isoformat(), "demo", "demo", "cn_a", "demo", "bars", "演示", int(k != 5), 120))
    s.db.execute("INSERT INTO alerts(kind,reason,opened) VALUES(?,?,?)",
                 ("feed_stale:comex", "演示：COMEX 行情 35 分钟未更新", (now - td(minutes=40)).isoformat()))
    s.db.execute("UPDATE job_runs SET started=?, finished=? WHERE status!='running'",
                 ((now - td(hours=5)).isoformat(), (now - td(hours=5, minutes=-1)).isoformat()))
    s.put("runner_heartbeat", now.isoformat())


# Mirrors the V2 staffing tables (fanren/ai/team.py) so the demo can show desk meetings before that
# work is merged. Only the in-memory demo store ever runs this.
TEAM_DDL = """
CREATE TABLE IF NOT EXISTS seat_opinions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, market TEXT NOT NULL, desk TEXT NOT NULL,
  seat TEXT NOT NULL, meeting TEXT NOT NULL, symbol TEXT NOT NULL, product TEXT NOT NULL, side INTEGER NOT NULL,
  setup TEXT NOT NULL, ref TEXT NOT NULL, p_win REAL, verdict TEXT NOT NULL, answer TEXT NOT NULL,
  px_end TEXT, hit INTEGER, brier REAL, scored TEXT
);
CREATE TABLE IF NOT EXISTS team_flags (
  id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, scope TEXT NOT NULL, target TEXT NOT NULL,
  action TEXT NOT NULL, seat TEXT NOT NULL, reason TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS team_memos (
  day TEXT NOT NULL, seat TEXT NOT NULL, created TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(day, seat)
);
"""


def _demo_team(s: Store, now: datetime) -> None:
    """Demo rows for the V2 seats: the 07:00 headquarters meeting, desk meetings with all four seats,
    some already scored a week later. Every text says 演示."""
    import json
    from datetime import timedelta as td
    s.db.executescript(TEAM_DDL)
    day = now.date().isoformat()
    for i, (market, role, ok) in enumerate([("hq", "hq_macro", 1), ("hq", "hq_redteam", 1), ("hq", "hq_cio", 1),
                                            ("futures_cn", "mpm_futures", 1), ("cn_a", "mpm_cn_a", 1),
                                            ("futures_cn", "desk_bull", 1), ("futures_cn", "desk_bear", 0)]):
        s.db.execute("INSERT INTO ai_calls(ts,day,market,role,model,ok,tokens,detail) VALUES(?,?,?,?,?,?,?,?)",
                     ((now - td(hours=9, minutes=-i * 4)).isoformat(), day, market, role, "demo-model", ok,
                      900 if ok else None, "演示：V2 编制席位" if ok else "演示：中转接口超时"))
    memos = [("macro", "演示：美元指数走弱，实际利率回落，对贵金属偏有利；铜受地产数据拖累。"),
             ("redteam", "演示：事前验尸——如果今天亏钱，最可能是周末地缘消息跳空；有色组流动性偏薄。"),
             ("cio", "演示：期货风险预算维持 1，A 股维持 0.5（股票组尚未交易）。"),
             ("pm.futures", "演示：贵金属组按计划执行；有色组今天半仓，等红队说的流动性风险核对。")]
    for seat, body in memos:
        s.db.execute("INSERT OR REPLACE INTO team_memos VALUES(?,?,?,?)", (day, seat, (now - td(hours=9)).isoformat(), body))
    s.db.execute("INSERT INTO team_flags(day,scope,target,action,seat,reason,created) VALUES(?,?,?,?,?,?,?)",
                 (day, "desk", "base_metals", "half", "redteam", "演示：夜盘成交量低于 20 日均值一半（核对：看铜主力夜盘成交量）",
                  (now - td(hours=9)).isoformat()))
    meetings = [  # desk, hours ago, symbol, side, setup, scored?, verdict, answers
        ("precious", 2, "au2702", 1, "vegas@4h", False, "放行·全仓",
         {"bull": {"case": "演示：价格沿 Vegas 通道上沿运行，4H 动量回升，过关招式同向", "p_win": 0.64},
          "bear": {"case": "演示：美元若反弹会压金价，通道上沿附近追多赔率一般", "invalidation": "演示：4H 收盘跌破 604",
                   "invalid_price": 604, "p_win": 0.44},
          "blind": {"premortem": "演示：假设亏了，最可能是周末地缘消息让周一跳空", "risk": "演示：周五夜盘持仓过周末",
                    "check": "演示：看下周一前有没有已排期的重大事件", "force_half": False, "p_win": 0.55},
          "lead": {"approve": True, "size": 1, "thesis": "演示：多方证据更硬，反方和盲点的风险已有止损覆盖",
                   "bear_case": "演示：美元反弹", "invalidation": "演示：跌破 604", "p_win": 0.6}}),
        ("precious", 3, "ag2702", -1, "rsi_range@1h", False, "否决",
         {"bull": {"case": "演示：白银在区间上沿，RSI 超买，做空有统计优势", "p_win": 0.52},
          "bear": {"case": "演示：区间已被测试三次，突破概率高，做空容易被挤", "invalidation": "演示：站上 7560", "p_win": 0.35},
          "blind": {"premortem": "演示：假设亏了，最可能是金银比修复带白银补涨", "risk": "演示：金银比处在高位",
                    "check": "演示：核对金银比是否高于 85", "force_half": True, "p_win": 0.4},
          "lead": {"approve": False, "thesis": "演示：反方和盲点员都指向突破风险，按可信度加权后不过", "p_win": 0.38}}),
        ("precious", 170, "au2702", 1, "donchian@4h", True, "放行·半仓",
         {"bull": {"case": "演示：唐奇安上轨突破", "p_win": 0.6}, "bear": {"case": "演示：假突破常见", "p_win": 0.45},
          "blind": {"premortem": "演示：央行发言", "force_half": True, "p_win": 0.5},
          "lead": {"approve": True, "size": 0.5, "thesis": "演示：盲点员提出可核对风险，半仓", "p_win": 0.56}}),
        ("base_metals", 4, "cu2701", 1, "donchian@1h", False, "放行·半仓",
         {"bull": {"case": "演示：铜价突破 1H 唐奇安上轨", "p_win": 0.58},
          "bear": {"case": "演示：地产数据偏弱，需求端没有改善", "invalidation": "演示：跌回 78200", "p_win": 0.42},
          "blind": {"premortem": "演示：假设亏了，最可能是夜盘流动性差被扫止损", "risk": "演示：夜盘成交量偏低",
                    "check": "演示：看铜主力夜盘成交量", "force_half": True, "p_win": 0.47},
          "lead": {"approve": True, "size": 0.5, "thesis": "演示：多方占优，但盲点员的流动性风险成立，半仓", "p_win": 0.53}}),
    ]
    for did, h, sym, side, setup, scored, verdict, ans in meetings:
        ts = (now - td(hours=h)).isoformat(timespec="seconds")
        mkt = "futures_cn"
        for seat, a in ans.items():
            hit = (1 if seat in ("bull", "lead") else 0) if scored else None
            p = a.get("p_win")
            s.db.execute("INSERT INTO seat_opinions(ts,market,desk,seat,meeting,symbol,product,side,setup,ref,p_win,verdict,answer,"
                         "hit,brier,scored) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (ts, mkt, did, seat, f"{mkt}:{sym}:{setup}:{ts}", sym, "".join(c for c in sym if c.isalpha()), side,
                          setup, "0", p, verdict if seat == "lead" else "意见", json.dumps(a, ensure_ascii=False),
                          hit, None if hit is None else round((p - hit) ** 2, 3), ts if scored else None))
