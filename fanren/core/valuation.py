"""Ingest one complete, common-cut portfolio file issued by a valuation provider."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from .portfolio import Mark, assess, freeze_open


def refresh(store, path, members, now, max_age, limits):
    day = now.astimezone(timezone.utc).date().isoformat()
    try:
        data = json.loads(path.read_text())
        cut = datetime.fromisoformat(data["cut"])
        if (cut.utcoffset() != timedelta(0) or cut.date().isoformat() != day or type(max_age) is not int
                or max_age <= 0 or not 0 <= (now-cut).total_seconds() <= max_age):
            raise ValueError("估值切点无效")
        def marks(items, at):
            out = []
            for r in items:
                account = r["account"]
                if account not in members or members[account] != [r["market"], r["currency"]]:
                    raise ValueError("账户清单不匹配")
                if datetime.fromisoformat(r["at"]) != at:
                    raise ValueError("账户估值切点不一致")
                out.append(Mark(account, r["market"], r["currency"], Decimal(r["equity"]), Decimal(r["rate"]),
                                at, r["source"], Decimal(r.get("external_cny","0")), Decimal(r.get("internal_cny","0"))))
            if {m.account for m in out} != set(members):
                raise ValueError("账户清单不完整")
            return out
        opening = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
        start = marks(data["opening"], opening)
        current = marks(data["current"], cut)
        from .portfolio import checked, initialize
        checked(start, opening)
        initialize(store.db)
        frozen = store.db.execute("SELECT account,market,currency,cny FROM risk_open WHERE day=?", (day,)).fetchall()
        if not frozen:
            freeze_open(store, day, opening, start)
        elif ({(a,m,c,Decimal(v)) for a,m,c,v in frozen} !=
              {(m.account,m.market,m.currency,m.equity*m.rate) for m in start}):
            raise ValueError("日初基准已变更")
        assess(store, day, cut, current, limits)
    except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as exc:
        store.put("portfolio_assessment", dict(day=day, cut=now.isoformat(), valid=False, error=type(exc).__name__))
        return False
    return True
