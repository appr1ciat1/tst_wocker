#!/usr/bin/env python3
"""前向驗證：用當天就已封存、事後無法竄改的訂單，算出真實樣本外的逐筆結果。

讀 archive/YYYY/MM/DD/<策略>/orders.json 與 inputs_last5.csv，依序模擬：
  訊號日收盤出單 → 次一交易日開盤進場 → 停損優先、停利、到期收盤出場 → 扣成本與滑價
成交假設與回測引擎一致：TP/SL 距離以訊號日 ATR 計，改錨定在實際進場價。
另外回報「限價單（limit_price）是否真的買得到」，因為模型假設開盤一定成交。
這是「逐筆訂單」的期望值，不含部位上限、資金限制與跳空過濾，不等於組合報酬。

用法：python forward_orders.py --repo . [--slippage 0.001]
"""
import argparse
import glob
import json
import os

import numpy as np
import pandas as pd


def load_prices(root):
    """拼接每日的 last5。同一天以最早封存的版本為準，再用重疊日把後面的還原價接回同一尺度。"""
    panel = {}
    for f in sorted(glob.glob(os.path.join(root, '*/*/*/inputs_last5.csv'))):
        d = pd.read_csv(f, dtype={'ticker': str}, parse_dates=['date'])
        for t, g in d.groupby('ticker'):
            g = g.set_index('date')[['open', 'high', 'low', 'close', 'volume']].sort_index()
            if t not in panel:
                panel[t] = g
                continue
            old = panel[t]
            both = old.index.intersection(g.index)
            new = g.index.difference(old.index)
            if len(new) == 0:
                continue
            k = 1.0
            if len(both) and g.loc[both[-1], 'close'] > 0:
                k = old.loc[both[-1], 'close'] / g.loc[both[-1], 'close']
            add = g.loc[new].copy()
            add[['open', 'high', 'low', 'close']] *= k
            panel[t] = pd.concat([old, add])
    return panel


def simulate(order, px, buy, sell, slip):
    sig = pd.Timestamp(order['signal_date'])
    after = px[px.index > sig].dropna(subset=['open', 'close'])
    if after.empty:
        return None
    e = after.iloc[0]
    entry = e['open'] * (1 + slip)
    ref = float(order['reference_close'])
    tp = entry + float(order['tp_price']) - ref
    sl = entry - (ref - float(order['sl_price']))
    res = {'entry_date': after.index[0], 'limit_filled': bool(e['low'] <= float(order['limit_price']))}
    out, reason, n = None, 'open', 0
    for n, (d, b) in enumerate(after.iloc[1:].iterrows(), 1):     # 與引擎相同：進場當日不檢查停損
        if b['low'] <= sl:
            out, reason = min(b['open'], sl), 'SL'
        elif b['high'] >= tp:
            out, reason = max(b['open'], tp), 'TP'
        elif n >= int(order['max_hold_days']):
            out, reason = b['close'], 'TIME'
        if out is not None:
            break
    if out is None:
        out = after['close'].iloc[-1]                              # 未平倉：以最後收盤估值
    res.update(reason=reason, days=n, ret=out * (1 - slip) * (1 - sell) / (entry * (1 + buy)) - 1)
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--repo', default='.')
    ap.add_argument('--slippage', type=float, default=0.001)
    ap.add_argument('--buy-cost', type=float, default=0.001425)
    ap.add_argument('--sell-cost', type=float, default=0.004425)
    ap.add_argument('--csv', help='輸出逐筆結果')
    a = ap.parse_args()
    root = os.path.join(a.repo, 'archive')
    prices = load_prices(root)
    if not prices:
        raise SystemExit(f'{root} 沒有封存資料')
    cal = sorted({d for p in prices.values() for d in p.index})
    rows = []
    for f in sorted(glob.glob(os.path.join(root, '*/*/*/*/orders.json'))):
        label = os.path.basename(os.path.dirname(f))
        with open(f, encoding='utf-8') as fh:
            orders = json.load(fh)['orders']
        for o in orders:
            r = simulate(o, prices[o['ticker']], a.buy_cost, a.sell_cost, a.slippage) if o['ticker'] in prices else None
            if r:
                rows.append({'strategy': label, 'signal_date': o['signal_date'], 'ticker': o['ticker'], **r})
    df = pd.DataFrame(rows)
    # 持倉中不會重複買同一檔：同策略同代號，上一筆還沒出場前的訊號不計
    keep, busy = [], {}
    pos = {d: i for i, d in enumerate(cal)}
    for i, r in df.sort_values('signal_date').iterrows():
        k = (r['strategy'], r['ticker'])
        start = pos[r['entry_date']]
        if start > busy.get(k, -1):
            keep.append(i)
            busy[k] = start + r['days'] if r['reason'] != 'open' else 10**9
    df = df.loc[keep]
    if a.csv:
        df.to_csv(a.csv, index=False)
    bench = pd.DataFrame({t: p['close'] for t, p in prices.items()}).sort_index()
    ew = (bench.iloc[-1] / bench.iloc[0] - 1).mean()
    print(f'封存期間 {cal[0].date()} → {cal[-1].date()}（{len(cal)} 個交易日）；'
          f'同期股池等權買進持有 {ew:+.1%}；滑價 {a.slippage:.2%}/邊')
    out = []
    for s, g in df.groupby('strategy'):
        c = g[g['reason'] != 'open']
        # 同一天進場的訂單高度相關，用「進場日平均」當獨立觀測值才不會高估顯著性
        by_day = g.groupby('entry_date')['ret'].mean()
        t = by_day.mean() / (by_day.std(ddof=1) / np.sqrt(len(by_day))) if len(by_day) > 2 else np.nan
        out.append({'strategy': s, '訂單': len(g), '已平倉': len(c), '勝率': (c['ret'] > 0).mean(),
                    '平均報酬(已平倉)': c['ret'].mean(), '平均報酬(含未平倉)': g['ret'].mean(),
                    'TP': (g['reason'] == 'TP').sum(), 'SL': (g['reason'] == 'SL').sum(),
                    'TIME': (g['reason'] == 'TIME').sum(), '限價成交率': g['limit_filled'].mean(),
                    '未成交者平均報酬': g.loc[~g['limit_filled'], 'ret'].mean(),
                    '進場日數': len(by_day), 't(按日)': t})
    print(pd.DataFrame(out).set_index('strategy').T.to_string(float_format=lambda x: f'{x:.3f}'))
    print('樣本只有幾十天且訂單彼此重疊；|t| < 2 時不可宣稱有效或失效。')


if __name__ == '__main__':
    main()
