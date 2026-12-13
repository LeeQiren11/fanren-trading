"""Stock selection (选股体系): program picks, AI vetoes, gates verify.

Plan: 「凡人修仙选股体系与 AI 选股团队方案 V1」, confirmed by jay on 2026-12-13.

- pit:       point-in-time data (each number carries period end + announcement day; delisted names kept)
- universe:  per-market universe and hard filters (program only; AI cannot let a removed name back in)
- forensic:  Altman Z / Beneish M (financial red flags used by the filters and the forensic seat)
- factors, scoring, xgates, portfolio, team, funnel: later parts of the same plan
"""
