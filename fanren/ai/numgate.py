"""数字闸门：AI 写出来的每个数字都要在它引用的资料里找得到，否则换成「（略※）」。

移植自 simonlin1212/Vibe-Research（MIT，v2.2.8，orchestrator/src/number_gate.ts 与 arithmetic.ts 的思路），
用 Python 标准库重写并简化，见 NOTICE。规则：

- 一个数字算「有出处」：它在给定资料里出现过（按写出来的单位换算：写了「亿」才乘 1 亿，写了「%」
  才同时按比例比），或者是句子里写出来、算对了、运算数也有出处的算式（A ÷ B = C）的结果；
- 不算数字主张：日期、年份、钟点、编号（RSI14、G8 这类紧挨字母的）、行首序号、时间窗口（近 30 天）、
  括号里的参数组（(12,26,9)）、不带单位的 10 以内小整数、不带单位的 5–6 位整数（证券代码）；
- 写明「假设 / 假如」的那一小句，数字是举例，算进出处；
- 容差：相对 0.2%，或写到的那一位的一半（「33 亿」容许 ±0.5 亿）；
- 只抹掉那一个数字（连同紧跟的单位），不整句拒绝。

它只核对「这个数在资料里出现过」，不核对「用在了对的地方」。所以研究台把每条结论只和它自己引用的
那几条证据比，而不是和整份资料比，资料越少越难碰巧对上。
"""
from __future__ import annotations

import bisect
import json
import re
from dataclasses import dataclass

MARK = "（略※）"
RULE = "结论里的数字会被逐个核对：必须能在你引用的证据里找到；自己算的数写出算式（如 A ÷ B = C）；举例的数写明「假设」。否则会被略去。"

NUM = re.compile(r"(?<![A-Za-z_\d.])-?\d[\d,]*(?:\.\d+)?(?![A-Za-z_\d])")
UNIT_AT = re.compile(r"^\s*(万亿|千万|百万|亿|万|%|百分点)")
UNIT_AFTER = re.compile(r"^\s*(?:%|倍|百分点|万亿元|亿元|万元|万亿|亿|万|元/股|美元|港元|元|点|x(?![A-Za-z0-9]))")
CLAIM_UNIT = re.compile(r"^\s*(?:%|倍|百分点|万亿|千万|百万|亿|万|元|美元|港元|点|股|手|x(?![A-Za-z0-9]))")
MULT = {"万亿": 1e12, "千万": 1e7, "百万": 1e6, "亿": 1e8, "万": 1e4}

PRE_MASK = [
    re.compile(r"\[[^\]\n]*\]"),                                                   # 证据编号 [M:cn_a:600519]
    re.compile(r"(?:19|20)\d{2}[-/年.]\d{1,2}(?:[-/月.]\d{1,2}[日号]?)?"),           # 日期
    re.compile(r"^\s*\d+[.、)）]\s"),                                               # 行首序号
    re.compile(r"(?<![\d.:])(?:[01]?\d|2[0-3]):[0-5]\d(?![\d:])"),                 # 钟点
    re.compile(r"(?<![\d.])(?:0?[1-9]|1[0-2])\s*月\s*(?:0?[1-9]|[12]\d|3[01])\s*[日号]?"),
    re.compile(r"(?:近|过去|最近|未来|前|后|每)\s*\d+\s*(?:个\s*)?(?:交易日|日|天|周|星期|月|年|小时|分钟|秒|根)"),
    re.compile(r"[(（]\s*\d{1,3}(?:\s*[,，、]\s*\d{1,3}){1,5}\s*[)）]"),             # 参数组
    re.compile(r"第\s*\d+\s*[条项根次轮个关位名天日]"),
    re.compile(r"\d+\s*(?:日|周)(?:均线|线|均量|新高|新低)"),                       # 20 日均线
]
YEAR = re.compile(r"^(?:19|20)\d{2}$")
HYPO = re.compile(r"假设|假如|假定|打个比方|举例")
CLAUSE = re.compile(r"(?<=[。！？!?；;，])|(?<=,)(?!\d)")
ARITH = re.compile(r"(-?\d[\d,]*(?:\.\d+)?)\s*([+\-−×x*÷/])\s*(-?\d[\d,]*(?:\.\d+)?)\s*(?:[-−]\s*1\s*)?[=≈约]\s*(-?\d[\d,]*(?:\.\d+)?)\s*(%)?")


def _num(raw: str) -> float:
    return float(raw.replace(",", ""))


def source_pool(texts) -> tuple[list[float], list[float]]:
    """资料里出现过的数，升序去重。返回 (全部读法, 只收后面没跟「万 / 亿」的原数)：
    回答写了数量级（「2 亿」）时，原样那一读只和第二池比，资料里的「2 万」不能替「2 亿」作证。"""
    pool: set[float] = set()
    plain: set[float] = set()
    for t in texts:
        text = t if isinstance(t, str) else json.dumps(t, ensure_ascii=False, default=str)
        for m in re.finditer(r"-?\d[\d,]*(?:\.\d+)?(?:e[+-]?\d+)?", text, re.I):
            raw = m.group(0)
            try:
                vals = [_num(raw)] + ([_num(p) for p in raw.split(",") if p] if "," in raw else [])
            except ValueError:
                continue
            u = UNIT_AT.match(text[m.end():m.end() + 6])
            scaled = bool(u and u.group(1) in MULT)
            for v in vals:
                pool.update((v, abs(v)))
                if scaled:
                    pool.update((v * MULT[u.group(1)], abs(v) * MULT[u.group(1)]))
                else:
                    plain.update((v, abs(v)))
    return sorted(pool), sorted(plain)


def _near(v: float, tol: float, pool: list[float]) -> bool:
    i = bisect.bisect_left(pool, v - tol)
    return i < len(pool) and pool[i] <= v + tol


def bound(raw: str, unit: str | None, pools) -> bool:
    """pools: (全部, 原数)，或只给一个列表（两池相同）。"""
    full, plain = pools if isinstance(pools, tuple) else (pools, pools)
    n = abs(_num(raw))
    dec = len(raw.split(".")[1]) if "." in raw else 0
    half = 0.5 * 10 ** -dec
    tries = [(n, half, plain if unit in MULT else full)]
    if unit in MULT:
        tries.append((n * MULT[unit], half * MULT[unit], full))
    if unit in ("%", "百分点"):
        tries.append((n / 100, half / 100, full))
    return any(_near(v, max(abs(v) * 2e-3, step) + 1e-12, p) for v, step, p in tries)


def _masked(line: str) -> str:
    for rx in PRE_MASK:
        line = rx.sub(lambda m: " " * len(m.group(0)), line)
    return line


def _growth(raw: str, pool) -> bool:
    """「× 1.12」这种增长系数：1.12 - 1 = 12% 在资料或假设里就算有出处。"""
    v = _num(raw)
    if not 0 < v < 3 or v == 1:
        return False
    dec = len(raw.split(".")[1]) if "." in raw else 0
    pct = round((v - 1) * 100, max(dec - 2, 0))
    return bound(f"{abs(pct)}", None, pool) or bound(f"{abs(v - 1):.{dec}f}", None, pool)


def _derived(probe: str, pool) -> set[float]:
    """写出来且算对、运算数都有出处的算式结果。"""
    out: set[float] = set()
    for m in ARITH.finditer(probe.replace("（", "(").replace("）", ")")):
        a, op, b, c, pct = m.groups()
        try:
            x, y, z = _num(a), _num(b), _num(c)
        except ValueError:
            continue
        minus_one = bool(re.search(r"[-−]\s*1\s*[=≈约]", m.group(0)))
        val = {"+": x + y, "-": x - y, "−": x - y, "×": x * y, "x": x * y, "*": x * y,
               "÷": x / y if y else None, "/": x / y if y else None}[op]
        if val is None:
            continue
        if minus_one:
            val -= 1
        if pct:
            val *= 100
        dec = len(c.split(".")[1]) if "." in c else 0
        if abs(val - z) > max(abs(z) * 2e-3, 0.5 * 10 ** -dec) + 1e-12:
            continue
        ok = all(abs(_num(r)) in out or bound(r, None, pool) or _growth(r, pool) for r in (a, b))
        if ok:
            out.update((abs(z), abs(x), abs(y)))
    return out


@dataclass
class Gated:
    text: str
    masked: int


def gate(text: str, sources) -> Gated:
    """核对一段文字。sources：本条结论能看到的资料（字符串或可 JSON 化的对象）。"""
    if not text or not text.strip():
        return Gated(text, 0)
    assumed = [seg for seg in CLAUSE.split(text) if HYPO.search(seg)]
    pool = source_pool(list(sources) + assumed)
    total = 0
    lines = []
    for line in text.split("\n"):
        probe = _masked(line)
        derived = _derived(probe, pool)
        loose = []
        for m in NUM.finditer(probe):
            raw = m.group(0).rstrip(",")
            if not raw or raw in ("-",):
                continue
            after = probe[m.end():m.end() + 6]
            has_unit = bool(CLAIM_UNIT.match(after))
            digits = raw.lstrip("-").replace(",", "")
            if YEAR.match(digits) and not has_unit:
                continue
            if "." not in digits and not has_unit and int(digits or 0) <= 10:
                continue
            if "." not in digits and "," not in raw and not has_unit and len(digits) in (5, 6) and not raw.startswith("-"):
                continue                                       # 证券代码（600519 / 00700），不是数字主张
            u = UNIT_AT.match(after)
            if abs(_num(raw)) in derived or bound(raw, u.group(1) if u else None, pool):
                continue
            loose.append((m.start(), raw))
        out = line
        for start, raw in sorted(loose, reverse=True):
            if raw.startswith("-") and start > 0 and out[start - 1].isdigit():
                start, raw = start + 1, raw[1:]                       # 区间号，不是负号
            end = start + len(raw)
            ua = UNIT_AFTER.match(out[end:])
            end += len(ua.group(0)) if ua else 0
            out = out[:start] + MARK + out[end:]
            total += 1
        lines.append(out)
    return Gated("\n".join(lines) if total else text, total)
