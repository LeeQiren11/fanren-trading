"""The AI stock-picking team (方案第 11 节“AI 选股部”): 16 AI seats and 5 program seats.

The program picks, the AI can only take names out or halve them, the gates decide what is real.

Program seats (no AI): data steward (``pit``), filter (``universe``), scorer (``scoring``), gatekeeper
(``xgates``) and portfolio builder (``portfolio``).

AI seats:
* 选股总监 1: reads everything, may only remove or halve names, never add or upgrade;
* 行业研究员 9: A 股 消费医药 / 科技成长 / 周期制造 / 金融地产公用；港股 科技互联网消费 / 金融地产高股息；
  美股 科技通信 / 医疗消费 / 金融工业能源;
* 财务排雷员 3 (one per market): accounting red flags only;
* 匿名复核员 1: sees the memo with the company's name and code removed (against name bias);
* 选股红队 1: the strongest case against the current leaning;
* 因子研究员 1: monthly, proposes factor ideas for the practice book in words; it never changes code
  or parameters (every idea has to pass the gates under its own name).

Six steps each week for the top ``top_n`` names of each market: analyst memo with cited evidence ->
forensic check -> anonymous review -> desk debate (hook for the V2 desk meeting; skipped until it is
merged) -> red team -> director. Every claim must cite evidence ids from the pack built here from the
point-in-time store; a claim without a valid id is dropped, and a veto with no valid evidence becomes
"half". Every verdict is kept with the prices of the day, scored after 20 and 60 trading days against
the index, and a seat whose 100+ vetoes did not avoid losers (t > -2) is downgraded: its vetoes count
as "half" from then on. Probabilities are scored with the Brier score.

The worker runs in its own process (like the research desk) and may write only its own tables.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from statistics import fmean, pstdev
from typing import Optional

from ..ai.client import AIClient, AIError
from . import config, forensic, pit

SCHEMA = """
CREATE TABLE IF NOT EXISTS sel_ai_verdicts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, market TEXT NOT NULL, day TEXT NOT NULL, symbol TEXT NOT NULL,
  seat TEXT NOT NULL, verdict TEXT NOT NULL, prob_up REAL, why TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL,
  px REAL, bench REAL, out20 REAL, out60 REAL
);
CREATE INDEX IF NOT EXISTS sel_ai_verdicts_seat ON sel_ai_verdicts(seat, verdict);
CREATE TABLE IF NOT EXISTS sel_ai_runs (
  market TEXT NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY (market, day, kind)
);
"""
TABLES = {"sel_ai_verdicts", "sel_ai_runs", "ai_calls", "sqlite_sequence"}
PIT_TABLES = {"sel_listing", "sel_status", "sel_tags", "sel_industry", "sel_prices", "sel_financials",
              "sel_restatements", "sel_index"}

SECTORS = {
    "cn_a": {"消费医药": ("食品", "饮料", "家电", "医药", "生物", "医疗", "商贸", "零售", "美容", "纺织", "农林", "社会服务", "轻工"),
             "科技成长": ("电子", "计算机", "通信", "传媒", "半导体", "软件", "电力设备", "国防", "军工"),
             "周期制造": ("有色", "钢铁", "煤炭", "化工", "基础化工", "石油", "建材", "建筑", "机械", "汽车", "交通", "运输"),
             "金融地产公用": ("银行", "非银", "保险", "证券", "房地产", "公用", "环保", "综合")},
    "hk": {"科技互联网消费": ("科技", "资讯", "互联网", "软件", "电子", "消费", "医疗", "零售", "汽车", "传媒"),
           "金融地产高股息": ("银行", "保险", "金融", "地产", "公用", "电讯", "能源", "工业", "原材料", "综合")},
    "us": {"科技通信": ("Information Technology", "Communication", "Software", "Semiconductor", "Technology", "Media"),
           "医疗消费": ("Health", "Consumer", "Retail", "Pharma", "Biotech", "Staples", "Discretionary"),
           "金融工业能源": ("Financ", "Industrial", "Energy", "Materials", "Utilities", "Real Estate", "Bank", "Insurance")},
}
AI_SEATS = (["选股总监"] + [f"行业研究员·{m}·{s}" for m, ss in SECTORS.items() for s in ss]
            + [f"财务排雷员·{m}" for m in SECTORS] + ["匿名复核员", "选股红队", "因子研究员"])
PROGRAM_SEATS = ("数据管家", "硬过滤", "打分员", "关卡守门人", "组合构建")
assert len(AI_SEATS) == 16

VERDICTS = ("pass", "half", "veto")
SEVERITY = {"pass": 0, "half": 1, "veto": 2}
SYSTEM = ("你是凡人修仙交易系统 AI 选股部的一员，只做模拟盘研究。只能使用给你的证据，每条判断必须写出证据编号；"
          "没有证据编号的判断会被丢弃。不得使用或猜测内幕消息，不给目标价。只回答一个 JSON 对象。")


def ensure(store) -> None:
    store.db.executescript(SCHEMA)


def seat_for(market: str, industry: Optional[str]) -> str:
    for sector, keys in SECTORS[market].items():
        if industry and any(k.lower() in industry.lower() for k in keys):
            return f"行业研究员·{market}·{sector}"
    return f"行业研究员·{market}·{next(iter(SECTORS[market]))}"


# ---- evidence ------------------------------------------------------------------------------------------

def evidence(store, market: str, symbol: str, day: date, mc: dict, score_row: Optional[dict] = None) -> dict[str, str]:
    """Numbered facts from the point-in-time store; the only things a seat may cite."""
    fin = pit.financials(store, market, symbol, day)
    ev: dict[str, str] = {}

    def add(text: str) -> None:
        ev[f"E{len(ev) + 1}"] = text
    for field, label in (("revenue", "营收"), ("net_income", "净利润"), ("cfo", "经营现金流"), ("ebit", "营业利润")):
        t = pit.ttm(fin.get(field))
        if t:
            add(f"近四季{label} {t[0]:,.0f}（截至 {t[1]}）")
    for field, label in (("total_assets", "总资产"), ("total_liabilities", "总负债"), ("equity", "净资产"), ("cash", "现金")):
        p = pit.latest(fin.get(field))
        if p:
            add(f"{label} {p.value:,.0f}（{p.period_end}{'，公告日按法定期限估算' if p.estimated else ''}）")
    bars = pit.prices(store, market, symbol, day, 253)
    if len(bars) >= 22:
        add(f"近 1 个月涨跌 {bars[-1].adj / bars[-22].adj - 1:+.1%}")
    if len(bars) >= 253:
        add(f"近 12 个月涨跌 {bars[-1].adj / bars[0].adj - 1:+.1%}")
    st = pit.status_on(store, market, symbol, day)
    if st:
        add(f"当前状态：{'、'.join(sorted(st))}")
    n = store.db.execute("SELECT COUNT(*) FROM sel_restatements WHERE market=? AND symbol=?", (market, symbol)).fetchone()[0]
    if n:
        add(f"财报数字被重述过 {n} 次")
    row = pit.listing(store, market, symbol)
    ind = pit.industry_on(store, market, symbol, day)
    kind = mc.get("altman_kind", "original" if market == "us" else "em")
    floor = float(mc.get("altman_floor", 1.81 if market == "us" else 1.1))
    m_line = float(mc.get("beneish_review", -1.78))
    chk = forensic.check(store, market, symbol, day, kind, floor, m_line, ind, bars[-1].mcap if bars else None)
    if chk.z is not None:
        add(f"Altman {'Z' if kind == 'original' else 'Z′′'} = {chk.z:.2f}（困境线 {floor}）")
    if chk.m is not None:
        add(f"Beneish M = {chk.m:.2f}（{m_line} 以上需警惕）")
    if score_row:
        fams = "，".join(f"{k} {v:+.2f}" for k, v in (score_row.get("families") or {}).items())
        add(f"程序打分：总分 {score_row.get('composite', 0):+.2f}；{fams}")
    if ind:
        add(f"行业：{ind}")
    if row and row.get("name"):
        add(f"公司名称：{row['name']}")
    return ev


def anonymize(text: str, symbol: str, name: str) -> str:
    out = text.replace(symbol, "公司X")
    if name:
        out = out.replace(name, "公司X")
    return out


# ---- AI calls with the selection budget ----------------------------------------------------------------

@dataclass
class Budget:
    per_day: int
    per_week: int
    warn_at: float

    def used(self, store, day: Optional[date] = None) -> tuple[int, int]:
        day = day or datetime.now(timezone.utc).date()      # ai_calls are logged by UTC day
        start = day - timedelta(days=day.weekday())
        d = store.db.execute("SELECT COUNT(*) FROM ai_calls WHERE role LIKE 'selection:%' AND day=?", (day.isoformat(),)).fetchone()[0]
        w = store.db.execute("SELECT COUNT(*) FROM ai_calls WHERE role LIKE 'selection:%' AND day>=? AND day<=?",
                             (start.isoformat(), day.isoformat())).fetchone()[0]
        return d, w

    def left(self, store) -> int:
        d, w = self.used(store)
        return max(0, min(self.per_day - d, self.per_week - w))

    def warning(self, store) -> str:
        d, w = self.used(store)
        if d >= self.per_day * self.warn_at or w >= self.per_week * self.warn_at:
            return f"选股 AI 调用已用今日 {d}/{self.per_day}、本周 {w}/{self.per_week}"
        return ""


def budget_of(cfg: dict) -> Budget:
    ac = cfg.get("ai", {})
    return Budget(int(ac.get("calls_per_day", 400)), int(ac.get("calls_per_week", 1500)), float(ac.get("warn_at", 0.8)))


def budget_warning(store) -> str:
    """Text for the alert list when the selection team has used 80% of its day or week (else "")."""
    if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='ai_calls'").fetchone() is None:
        return ""
    return budget_of(config.load()).warning(store)


class OutOfBudget(Exception):
    pass


def ask(client: AIClient, budget: Budget, store, market: str, seat: str, prompt: str) -> Optional[dict]:
    """The seat's answer, or None when the call failed (that seat then says nothing this week)."""
    if budget.left(store) <= 0:
        raise OutOfBudget(seat)
    try:
        return client.chat_json(SYSTEM, prompt, market, "selection:" + seat)
    except AIError:
        return None


def _valid(ids, ev: dict) -> list[str]:
    return [e for e in (ids or []) if isinstance(e, str) and e in ev][:6]


def verdict_of(ans: dict, ev: dict) -> tuple[str, Optional[float], str, list[str]]:
    """(verdict, prob_up, why, evidence). A veto or half without a valid evidence id is softened one step;
    an answer without a verdict counts as pass (the program list stands)."""
    v = str(ans.get("verdict") or "pass").lower()
    v = v if v in VERDICTS else "pass"
    ids = _valid(ans.get("evidence"), ev)
    if v != "pass" and not ids:
        v = "half" if v == "veto" else "pass"
    p = ans.get("prob_up")
    try:
        p = None if p is None else min(max(float(p), 0.0), 1.0)
    except (TypeError, ValueError):
        p = None
    return v, p, str(ans.get("why") or "")[:300], ids


def _prompt(role: str, symbol: str, ev: dict, extra: str = "") -> str:
    facts = "\n".join(f"{k}: {v}" for k, v in ev.items())
    return (f"{role}\n股票：{symbol}\n证据：\n{facts}\n{extra}\n"
            '回答 JSON：{"verdict":"pass|half|veto","prob_up":0到1（未来60个交易日跑赢指数的概率）,'
            '"why":"一两句理由","evidence":["E1",...]}。只有证据充分的硬伤才用 veto。')


# ---- one market's weekly review ------------------------------------------------------------------------

def review_market(store, client: AIClient, cfg: dict, market: str, day: date, debate=None) -> dict:
    """One market's weekly review of the program's top names. ``debate`` is the hook for the V2 desk
    meeting: a callable (store, market, symbol, evidence) -> list of (seat, verdict, prob, why, ids)."""
    ensure(store)
    mc, ac = cfg["markets"][market], cfg.get("ai", {})
    budget = budget_of(cfg)
    scores = store.get(f"selection:scores:{market}") or {}
    rows = (scores.get("rows") or [])[: int(mc.get("top_n", 20))]
    downgraded = downgraded_seats(store, int(ac.get("veto_review_after", 100)))
    idx = dict(pit.index_closes(store, market, str(mc.get("index", "")), day, 5))
    names: dict[str, dict] = {}
    notes: list[str] = []
    out_of_budget, failed = False, 0
    if not client.configured:
        rows, notes = [], ["AI 未配置，名单只用程序结果"]
    for row in rows:
        sym = row["symbol"]
        ev = evidence(store, market, sym, day, mc, row)
        name = (pit.listing(store, market, sym) or {}).get("name", "")
        blind = {k: anonymize(v, sym, name) for k, v in ev.items() if not v.startswith("公司名称")}
        seats = [(seat_for(market, pit.industry_on(store, market, sym, day)), sym, ev,
                  "你是行业研究员：写出买入理由和最大风险，判断是否该留在名单里。"),
                 (f"财务排雷员·{market}", sym, ev, "你是财务排雷员：只看会计和财务风险（应计、重述、现金流与利润背离、Z/M 分数）。"),
                 ("匿名复核员", "公司X", blind, "你是匿名复核员：你看不到公司名字和代码，只按证据判断。"),
                 ("选股红队", sym, ev, "你是红队：给出反对留在名单里的最强理由；没有证据就判 pass。")]
        got = []
        try:
            for seat, shown, facts, role in seats:
                ans = ask(client, budget, store, market, seat, _prompt(role, shown, facts))
                if ans is None:
                    continue
                v, p, why, ids = verdict_of(ans, facts)
                if seat in downgraded and v == "veto":
                    v = "half"
                got.append((seat, v, p, why, ids))
        except OutOfBudget:
            out_of_budget = True
            notes.append(f"从 {sym} 起 AI 次数到上限，余下名单只用程序结果")
            break
        if debate is not None:
            got.extend(g for g in debate(store, market, sym, ev) if g[1] in VERDICTS)
        if not got:
            failed += 1
            continue
        bars = pit.prices(store, market, sym, day, 1)
        px = bars[-1].adj if bars and bars[-1].day == day else None
        for seat, v, p, why, ids in got:
            store.db.execute("INSERT INTO sel_ai_verdicts(market,day,symbol,seat,verdict,prob_up,why,evidence,px,bench)"
                             " VALUES(?,?,?,?,?,?,?,?,?,?)", (market, day.isoformat(), sym, seat, v, p, why,
                                                             json.dumps(ids), px, idx.get(day)))
        worst = max(got, key=lambda g: SEVERITY[g[1]])
        names[sym] = {"verdict": worst[1], "why": worst[3], "seat": worst[0], "evidence": worst[4],
                      "cited": sorted({e for g in got for e in g[4]}),
                      "seats": {g[0]: g[1] for g in got}, "prob_up": _mean([g[2] for g in got])}
    if failed:
        notes.append(f"{failed} 只股票的 AI 调用全部失败，这几只只用程序结果")
    if names and not out_of_budget:
        names = director(store, client, budget, market, names)
    body = {"day": day.isoformat(), "names": names, "notes": notes,
            "debate": "未接入（V2 团队编制未合并）" if debate is None else "已接入",
            "downgraded": sorted(downgraded), "budget": budget.warning(store)}
    store.db.execute("INSERT OR REPLACE INTO sel_ai_runs VALUES(?,?,?,?)",
                     (market, day.isoformat(), "review", json.dumps(body, ensure_ascii=False)))
    return body


def director(store, client, budget, market: str, names: dict) -> dict:
    """The director may make a name stricter (pass -> half -> veto), citing evidence ids the seats cited
    for that name; it can never add a name or soften one."""
    lines = "\n".join(f"{s}: 结论 {n['verdict']}；各席 {n['seats']}；理由 {n['why']}；可引用证据 {n['cited']}"
                      for s, n in names.items())
    try:
        ans = ask(client, budget, store, market, "选股总监",
                  "你是选股总监。下面是本周名单和各席结论。你只能把某只股票改得更严（pass→half→veto），不能加股票、不能放宽。\n"
                  f"{lines}\n"
                  '回答 JSON：{"changes":[{"symbol":"...","verdict":"half|veto","why":"...","evidence":["E1"]}]}')
    except OutOfBudget:
        return names
    for ch in (ans or {}).get("changes") or []:
        if not isinstance(ch, dict) or ch.get("symbol") not in names:
            continue
        n = names[ch["symbol"]]
        v = str(ch.get("verdict") or "").lower()
        cited = [e for e in (ch.get("evidence") or []) if e in n["cited"]]
        if v in VERDICTS and SEVERITY[v] > SEVERITY[n["verdict"]] and cited:
            n.update(verdict=v, why=f"总监：{str(ch.get('why') or '')[:200]}", seat="选股总监", evidence=cited)
    return names


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return round(fmean(xs), 3) if xs else None


# ---- accounting of verdicts ----------------------------------------------------------------------------

def settle(store, market: str, day: date, bench_code: str) -> int:
    """Fill the 20- and 60-trading-day excess returns of past verdicts once those days have passed."""
    ensure(store)
    days = pit.days(store, market, None, day)
    pos = {d.isoformat(): i for i, d in enumerate(days)}
    idx = dict(pit.index_closes(store, market, bench_code, day))
    n = 0
    for vid, sym, vday, px, bench, o20, o60 in store.db.execute(
            "SELECT id,symbol,day,px,bench,out20,out60 FROM sel_ai_verdicts WHERE market=? AND (out20 IS NULL OR out60 IS NULL)"
            " AND px IS NOT NULL AND bench IS NOT NULL", (market,)).fetchall():
        i = pos.get(vday)
        if i is None:
            continue
        for h, col, cur in ((20, "out20", o20), (60, "out60", o60)):
            if cur is not None or i + h >= len(days):
                continue
            d = days[i + h]
            p = pit.prices(store, market, sym, d, 1)
            if not p or d not in idx:
                continue
            ex = (p[-1].adj / px - 1) - (idx[d] / bench - 1)
            store.db.execute(f"UPDATE sel_ai_verdicts SET {col}=? WHERE id=?", (ex, vid))
            n += 1
    return n


def seat_report(store, min_vetoes: int = 100) -> dict[str, dict]:
    """Per seat: vetoes scored, mean 60-day excess of vetoed names and its t, Brier score, downgrade."""
    ensure(store)
    out: dict[str, dict] = {}
    for (seat,) in store.db.execute("SELECT DISTINCT seat FROM sel_ai_verdicts").fetchall():
        vet = [r[0] for r in store.db.execute("SELECT out60 FROM sel_ai_verdicts WHERE seat=? AND verdict='veto' AND out60 IS NOT NULL", (seat,))]
        probs = store.db.execute("SELECT prob_up, out60 FROM sel_ai_verdicts WHERE seat=? AND prob_up IS NOT NULL AND out60 IS NOT NULL",
                                 (seat,)).fetchall()
        t = None
        if len(vet) >= 2 and pstdev(vet) > 0:
            t = fmean(vet) / (pstdev(vet) / math.sqrt(len(vet)))
        brier = fmean((p - (1.0 if o > 0 else 0.0)) ** 2 for p, o in probs) if probs else None
        out[seat] = {"vetoes": len(vet), "veto_excess": fmean(vet) if vet else None, "t": t, "brier": brier,
                     "downgrade": len(vet) >= min_vetoes and (t is None or t > -2.0)}
    return out


def downgraded_seats(store, min_vetoes: int) -> set[str]:
    return {s for s, r in seat_report(store, min_vetoes).items() if r["downgrade"]}


def latest(store, market: str) -> dict:
    ensure(store)
    r = store.db.execute("SELECT body FROM sel_ai_runs WHERE market=? AND kind='review' ORDER BY day DESC LIMIT 1", (market,)).fetchone()
    return json.loads(r[0]) if r else {}


# ---- the worker process --------------------------------------------------------------------------------

def restrict_worker(db: sqlite3.Connection) -> None:
    """The team process may read everything but write only its own tables and the AI call log."""
    def guard(action, first, second, schema, trigger):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_FUNCTION,
                      sqlite3.SQLITE_SAVEPOINT, sqlite3.SQLITE_PRAGMA):
            return sqlite3.SQLITE_OK
        if first in TABLES and action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            return sqlite3.SQLITE_OK
        # "CREATE ... IF NOT EXISTS" of tables made before the guard (ours and the point-in-time store)
        # is a no-op; nothing else may be created
        own = TABLES | PIT_TABLES
        if (action == sqlite3.SQLITE_CREATE_TABLE and first in own) or (
                action == sqlite3.SQLITE_CREATE_INDEX and second in own) or (
                action == sqlite3.SQLITE_INSERT and first == "sqlite_master"):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY
    db.set_authorizer(guard)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/opt/fanren/data/fanren.db")
    ap.add_argument("--day", required=True)
    ap.add_argument("--market", choices=config.MARKETS, required=True)
    a = ap.parse_args()
    from ..store import Store
    store = Store(a.db)
    ensure(store)
    pit.ensure(store)
    client = AIClient(store)
    restrict_worker(store.db)
    cfg, day = config.load(), date.fromisoformat(a.day)
    settle(store, a.market, day, str(cfg["markets"][a.market].get("index", "")))
    out = review_market(store, client, cfg, a.market, day)
    print(json.dumps({"names": len(out["names"]), "notes": out["notes"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()

