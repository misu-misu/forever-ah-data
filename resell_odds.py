"""Price table for VendorSnipe's "Fast resells" mode: for every item that sells here, how good a buy it is at each price.
Usage: python resell_odds.py  -> writes ResellOdds.lua next to this file (built online after each price list; see prices.yml).

For each item and each of 8 prices (80% down to 10% of its middle real-sale price over 7 days) two learned models
(resell_odds_model.pkl, gradient boosting on 240k past bargains) say: the profit share to expect after the cut and lost
listing fees, and the hours until it resells. The add-on looks up the live price of what it sees and buys only what pays.
The same 28 facts as in the backtest (WOW/ah/visit_strategy/tab.py on the PC); test_resell_odds.py compares the two.
Nothing after the last hourly record is used. resell_odds_static.npz: item ids, listing fees, TSM's region numbers.
"""
import gzip, json, pickle, sys, time
from pathlib import Path
import numpy as np
from resale import drop_reposts, REAL_OVER, REAL_ROW_CAP

HERE = Path(__file__).parent
OUT = HERE / "ResellOdds.lua"
GRID = np.array([.8, .7, .6, .5, .4, .3, .2, .1])   # the add-on has the same list (ODDS.GRID)
W = 168                                             # records looked back on (one an hour)
MIN_SHARE, MIN_GAIN = .2, 15000                     # the add-on's rule: 20%+ and 1g 50s+ expected; other rows are left out

def dense(recs):
    """ids, and per item x record: cheapest price, units at it, units within 5%, units listed; real sales (record, item, units, price)"""
    ids = {}
    for r in recs:
        for b in r["book"]: ids.setdefault(b[0], len(ids))
    n, H, M = len(ids), len(recs), 2**31 - 1
    low, atl, w5, cnt = (np.zeros((n, H), np.int64) for _ in range(4))
    ev = []
    for k, r in enumerate(recs):
        ix = np.fromiter((ids[x[0]] for x in r["book"]), np.int64, len(r["book"]))
        a = np.array([x[1:5] for x in r["book"]], np.int64).reshape(-1, 4).clip(0, M)
        low[ix, k], atl[ix, k], w5[ix, k], cnt[ix, k] = a.T
        if k and r["prev_t"] is not None:
            for item, units, price in r["sold"]:
                i = ids.get(item)
                if i is not None and 0 < low[i, k - 1] and price <= low[i, k - 1] * REAL_OVER: ev.append((k, i, min(units, REAL_ROW_CAP), price))
    return list(ids), low, atl, w5, cnt, np.array(ev, np.int64).reshape(-1, 4)

def table(recs, models, static, hour):
    """rows for every item worth asking about: ids, sell price, units a buy takes at most, share and hours at each GRID price"""
    recs = recs[-(W + 2):]                          # one more than used: a real sale needs the hour before it
    ids, low, atl, w5, cnt, ev = dense(recs)
    k0, n = len(recs) - 1, len(ids)
    kk, i, u, p = ev[ev[:, 0] >= k0 - W].T
    o = np.lexsort((p, i)); i, u, p, kk = i[o], u[o], p[o], kk[o]
    s = np.searchsorted(i, np.arange(n + 1)); cu = np.concatenate([[0], np.cumsum(u)]); tot = cu[s[1:]] - cu[s[:-1]]
    def q(f):
        j = np.clip(np.searchsorted(cu, cu[s[:-1]] + tot * f, side="right") - 1, 0, max(0, len(p) - 1))
        return np.where(tot > 0, p[j], 0)
    med, q25, q75, days = q(.5), q(.25), q(.75), min(W, k0) / 24
    r = kk > k0 - 48; r48 = np.bincount(i[r], u[r], n) / 2
    hi = p >= .9 * med[i]; dh = np.bincount(i[hi], u[hi], n) / days; perday = tot / days
    ad = np.bincount(np.unique(i * 4096 + (static["phase"] + kk) // 24) // 4096, minlength=n)   # days it sold on
    base = np.array([int(str(x).split(":")[0]) for x in ids]); ver = np.array([":" in str(x) for x in ids])
    at = np.clip(np.searchsorted(static["base"], base), 0, len(static["base"]) - 1); known = static["base"][at] == base
    fee = np.where(known, static["fee"][at], 1500.); ban = known & static["ban"][at]
    tm, tr, tp = (np.where(known, static[x][at], d) for x, d in (("tsm", 0.), ("rate", -1.), ("pd", -1.)))
    qd = np.maximum(1, (dh * .25).astype(int))
    J = np.nonzero(~ban & (med > 0) & (dh >= .4) & (ad >= 2) & (med * .95 * qd >= MIN_GAIN))[0]
    L = low[J][:, max(0, k0 - 166):k0 + 1].astype(float); L[L == 0] = np.nan; m = med[J].astype(float); seen = ~np.isnan(L)
    m24, m72, m168, mn = np.nanmedian(L[:, -23:], 1), np.nanmedian(L[:, -71:], 1), np.nanmedian(L, 1), np.nanmin(L, 1)
    pv, lo0, P, Hh = np.nan_to_num(L[:, -1], nan=-1), low[J, k0], [], []
    for g in GRID:                                  # as if a listing at this price went up in the next hour
        l = np.maximum(1, np.floor(m * g)); new = (lo0 == 0) | (l < lo0); c = cnt[J, k0] + new
        a = np.where(new, np.where(ver[J], 1, np.maximum(1, atl[J, k0])), atl[J, k0]); w = np.where(new, a, w5[J, k0])
        share = lambda h, x: (np.nansum(L[:, -(h - 1):] <= l[:, None] * x, 1) + 1) / (seen[:, -(h - 1):].sum(1) + 1)
        fx = lambda z: np.where(np.isnan(z), l, z)
        F = np.c_[l / m, l / q25[J], q75[J] / m, q25[J] / m, np.log(m), np.log1p(perday[J]), np.log1p(dh[J]), ad[J], r48[J] / np.maximum(.1, perday[J]),
                  np.log1p(c), c / np.maximum(.1, perday[J]), a, w, fee[J] / m, fx(m24) / m, fx(m72) / m, fx(m168) / m, l / fx(mn), share(48, 1.05), share(168, 1.1),
                  (seen.sum(1) + 1) / (L.shape[1] + 1), pv / m, ver[J], np.full(len(J), hour), tm[J] / m, tr[J], tp[J], l / np.where(tm[J] > 0, tm[J], np.nan)]
        P.append(models[0].predict(F)); Hh.append(np.expm1(models[1].predict(F)))
    return [ids[j] for j in J], m.astype(int), qd[J], np.array(P).T, np.array(Hh).T

DECKS = {19228: (19227, 19230, 19231, 19232, 19233, 19234, 19235, 19236), 19257: tuple(range(19258, 19266)),   # deck: its 8 cards
         19277: (19276, 19278, 19279, 19280, 19281, 19282, 19283, 19284), 19267: tuple(range(19268, 19276))}
def decks(recs):
    """per Darkmoon deck: what buyers paid (middle of the week's real sales), how many sold, each card's middle cheapest price of the week.
    Real sale = at most 2% over the cheapest an hour before, as in the backtest (WOW/ah/visit_strategy/decks.py)"""
    recs, ids = recs[-(W + 1):], set(DECKS) | {c for cs in DECKS.values() for c in cs}
    low = [{b[0]: b[1] for b in r["book"] if b[0] in ids} for r in recs]; out = {}
    for d, cs in DECKS.items():
        paid = [p for k in range(1, len(recs)) for i, u, p in recs[k]["sold"] if i == d and 0 < p <= 1.02 * low[k - 1].get(d, 0) for _ in range(u)]
        week = {c: [x[c] for x in low[1:] if x.get(c)] for c in cs}
        if paid and all(week.values()): out[d] = (int(np.median(paid)), len(paid), {c: int(np.median(v)) for c, v in week.items()})
    return out

def lua(rows, t, suffix, dk=None):
    key = lambda i: f'["{i}"]' if isinstance(i, str) else f"[{i}]"
    out = []
    for i, m, q, p, h in zip(*rows):
        if not any(x >= MIN_SHARE * .9 and x * m * g * q >= MIN_GAIN * .9 for x, g in zip(p, GRID)): continue
        out.append(f"{key(i)}={{{m},{q},{','.join(str(round(x * 1000)) for x in p)},{','.join(str(round(x * 10)) for x in h)}}}")
    return (f"-- made by resell_odds.py {time.strftime('%Y-%m-%d %H:%M')}: [item] or [\"item:version\"] = {{sell price, units a buy takes at most, "
            "profit share x1000 when bought at 80,70,...,10% of the sell price, hours to resell x10 at the same prices}\n"
            f"VendorSnipeOdds = {{t = {t}, items = {{\n" + ",\n".join(out) + "\n},\n-- the auction list's suffix number -> the version numbers it can be\nsuffix = {"
            + ",".join(f"[{s}]={{{','.join(str(b) for b in bs)}}}" for s, bs in sorted(suffix.items())) + "},\n-- deck = {what buyers paid, sales in 7 days, {[card] = its usual price}}\ndecks = {"
            + ",".join(f"[{d}]={{{p},{n},{{{','.join(f'[{c}]={v}' for c, v in cs.items())}}}}}" for d, (p, n, cs) in (dk or {}).items()) + "}}\nVendorSnipeOddsWhole = true\n"), len(out)

def load(n=W + 12):
    recs = []
    for f in sorted((HERE / "data").glob("*/*.json.gz"))[-n:]:
        with gzip.open(f, "rt") as fh: recs.append(json.load(fh))
    return drop_reposts(recs)

if __name__ == "__main__":
    z = dict(np.load(HERE / "resell_odds_static.npz")); st = {k: z[k] for k in z if not k.startswith("sfx")}; st["phase"] = 0
    suffix = {}
    for s, b in zip(z["sfx"], z["sfxb"]): suffix.setdefault(int(s), []).append(int(b))
    recs = load(); t = recs[-1]["t"]
    rows = table(recs, pickle.loads((HERE / "resell_odds_model.pkl").read_bytes()), st, time.gmtime(t + 3600).tm_hour)
    dk = decks(recs); text, n = lua(rows, t, suffix, dk)
    if n < 300: sys.exit(f"only {n} items: something is wrong, nothing written")
    OUT.write_text(text, encoding="utf-8"); print(f"decks: {len(dk)}; resell odds: {n} items of {len(rows[0])}, record {time.strftime('%m-%d %H:%M', time.gmtime(t))} UTC, {len(text) // 1024} KB")
