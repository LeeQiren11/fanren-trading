"""Announcement / news risk words for A-shares and HK (veto-only, phase 3+ markets).

Idea source: the keyword sentiment in DR-lin-eng/stock-scanner (MIT, copyright linzefeng). We kept
the idea of weighting announcements above ordinary news and of a Chinese word list, and dropped the
rest: their "positive" words (上涨/利好/突破...) are used there to raise a buy score, which here would
let headlines open trades. News in this system may only LOWER risk, never open a trade.

Changes against the source: generic words that fire on every article (风险, 问题, 压力, 下降) are out;
words are split into severity tiers; simple negation handling, so "不存在立案调查" and "澄清" notices do
not trigger; an explicit result an order gate can use.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Tier "veto": do not open, flag any holding for the risk desk.
VETO = ("立案调查", "立案告知", "退市风险警示", "终止上市", "实施退市", "强制退市", "重大违法",
        "财务造假", "虚假记载", "欺诈发行", "无法表示意见", "否定意见", "债务违约", "未能按期兑付",
        "破产重整", "破产清算", "银行账户被冻结", "实际控制人被留置", "被采取刑事强制措施", "其他风险警示")
# Tier "half": allowed at half size only.
HALF = ("减持计划", "大股东减持", "股份质押", "质押平仓", "重大诉讼", "仲裁", "行政处罚", "监管函",
        "问询函", "警示函", "业绩预亏", "首亏", "续亏", "业绩大幅下降", "商誉减值", "解除限售", "限售股上市流通",
        "停牌", "高管辞职", "审计机构变更")
NEGATIONS = ("不存在", "未收到", "没有", "并无", "无任何", "不涉及", "否认", "澄清", "不属于", "已解除", "撤销")
SOURCE_WEIGHT = {"announcement": 1.2, "exchange": 1.2, "news": 0.7, "research": 0.9}
_ST = re.compile(r"(^|[^A-Z])\*?ST", re.I)


@dataclass
class NewsRisk:
    level: str = "clear"            # clear | half | veto
    hits: list[str] = field(default_factory=list)

    @property
    def size(self) -> float:
        return {"clear": 1.0, "half": 0.5, "veto": 0.0}[self.level]


def _negated(text: str, pos: int) -> bool:
    window = text[max(0, pos - 8):pos]
    return any(n in window for n in NEGATIONS)


def _find(text: str, words) -> list[str]:
    out = []
    for w in words:
        for m in re.finditer(re.escape(w), text):
            if not _negated(text, m.start()):
                out.append(w)
                break
    return out


def assess(items: list[dict], name: str = "") -> NewsRisk:
    """items: {"title", "content"?, "source": announcement|exchange|news|research}. A word found only in
    low-weight sources (plain news) counts one tier lower than in an announcement, so a rumour cannot
    veto by itself but can halve."""
    r = NewsRisk()
    if name and _ST.search(name):
        r.level, r.hits = "veto", [f"名称带 ST：{name}"]
    for it in items:
        text = f"{it.get('title', '')} {it.get('content', '')}"
        strong = SOURCE_WEIGHT.get(it.get("source", "news"), 0.7) >= 1.0
        for w in _find(text, VETO):
            r.hits.append(f"{w}（{it.get('source', 'news')}）")
            r.level = "veto" if strong else max(r.level, "half", key=_rank)
        for w in _find(text, HALF):
            r.hits.append(f"{w}（{it.get('source', 'news')}）")
            r.level = max(r.level, "half", key=_rank)
    return r


def _rank(level: str) -> int:
    return {"clear": 0, "half": 1, "veto": 2}[level]
