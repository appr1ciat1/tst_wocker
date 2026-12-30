#!/usr/bin/env python3
"""動態前視測試：改寫「未來」，看「過去的決策」會不會跟著變。

靜態掃描（verify_strategy.py）只比對字串，抓不到執行順序造成的前視。這裡直接改資料重跑：
  A future    ：改掉 cut 日之後的所有資料 → 進場日 <= cut 的交易必須完全相同
  B same-day  ：另外改掉 cut 次日的 高/低/收/量（保留開盤）→ 進場日 <= cut 次日的交易必須相同
                （次日開盤下單時，不可能知道次日盤中發生什麼事）
每種各跑「崩跌」與「大漲」兩個方向，較容易觸發停損/停利路徑。

命令列（本專案 registry 內的策略，離線）：
  python causality_check.py --repo . --strategy mom_guard [--cuts 6]
其他專案：import check(run_fn, data, cuts)。
  run_fn(data) -> DataFrame，至少有 Ticker、Entry_Date
  data = {'Open','High','Low','Close','Volume': 日期×代號, 'Market': Series(大盤收盤，可省略)}
結束碼：0 通過、1 有前視、2 無法判定（交易太少或輸入不足）。
"""
import argparse
import contextlib
import io
import multiprocessing as mp
import os
import sys

import pandas as pd


KEEP_AFTER = 45   # 必須大於策略的最長持有天數


def perturb(data, cut, direction, keep_next_open):
    """回傳改寫過的資料。keep_next_open=True 時，cut 次日的開盤保持原值。"""
    # 只保留 cut 後 KEEP_AFTER 日：足以讓改寫前的部位全部出場，又省一半時間
    pos = data['Close'].index.get_indexer([cut], method='ffill')[0]
    end = data['Close'].index[min(pos + KEEP_AFTER, len(data['Close'].index) - 1)]
    out = {k: v.loc[:end].astype(float) for k, v in data.items() if v is not None}
    idx = out['Close'].index
    after = idx[idx > cut]
    if len(after) == 0:
        raise ValueError(f'{cut} 之後沒有資料可改寫')
    drift = 0.94 if direction == 'crash' else 1.06
    for n, d in enumerate(after):
        o = data['Open'].loc[d]
        if not (keep_next_open and n == 0):
            o = o * (drift ** min(n + 1, 5))
        c = o * drift
        out['Open'].loc[d] = o
        out['Close'].loc[d] = c
        out['High'].loc[d] = pd.concat([o, c], axis=1).max(axis=1) * 1.03
        out['Low'].loc[d] = pd.concat([o, c], axis=1).min(axis=1) * 0.97
        out['Volume'].loc[d] = data['Volume'].loc[d] * (3.0 if direction == 'crash' else 0.4)
    if out.get('Market') is not None:
        m = out['Market']
        m.loc[m.index > cut] = m.loc[m.index > cut] * drift
    return out


def _entries(trades, last_day):
    if trades is None or len(trades) == 0:
        return set()
    t = trades.copy()
    t['Entry_Date'] = pd.to_datetime(t['Entry_Date'])
    t = t[t['Entry_Date'] <= last_day]
    return {(d.strftime('%Y-%m-%d'), str(k)) for d, k in zip(t['Entry_Date'], t['Ticker'])}


_JOB = {}


def _run_job(job):
    cut, direction, keep = job
    return _JOB['run'](perturb(_JOB['data'], cut, direction, keep))


def check(run_fn, data, cuts, base=None, workers=None):
    """workers>1 時用 fork 平行跑（Linux/macOS）；run_fn 可以是 closure。"""
    idx = data['Close'].index
    base = run_fn(data) if base is None else base
    _JOB.update(run=run_fn, data=data)
    jobs = [(c, d, k) for c in cuts for k in (False, True) for d in ('crash', 'surge')]
    workers = min(workers or os.cpu_count() or 1, len(jobs))
    if workers > 1:
        with mp.get_context('fork').Pool(workers) as pool:
            results = dict(zip(jobs, pool.map(_run_job, jobs, chunksize=1)))
    else:
        results = {j: _run_job(j) for j in jobs}
    rows = []
    for cut in cuts:
        nxt = idx[idx > cut][0]
        for mode, last, keep in (('A future', cut, False), ('B same-day', nxt, True)):
            for direction in ('crash', 'surge'):
                got = _entries(results[(cut, direction, keep)], last)
                ref = _entries(base, last)
                rows.append({'cut': cut.date(), 'mode': mode, 'direction': direction,
                             'n_entries': len(ref), 'changed': sorted(ref ^ got)})
    return pd.DataFrame(rows), base


def pick_cuts(base, index, n, min_after=KEEP_AFTER + 1, sample_on_exits=True):
    """優先選「出場日的前一天」：同日前視多半發生在有部位出場的那一天。"""
    ok = index[80:len(index) - min_after]
    if sample_on_exits and len(base) and 'Exit_Date' in base:
        ex = pd.DatetimeIndex(sorted(set(pd.to_datetime(base['Exit_Date']))))
        prev = [index[index.get_loc(d) - 1] for d in ex if d in index and index.get_loc(d) > 0]
        prev = [d for d in prev if d in ok]
        if prev:
            step = max(1, len(prev) // n)
            return prev[::step][:n]
    return list(ok[::max(1, len(ok) // n)][:n])


def load_repo_panel(repo):
    """data/<代號>.csv 是 5 分 K；合成日線。未還原除權息，只能用於機制測試，不可用來報績效。"""
    from ai_report import EXTENDED_TICKERS
    cols = {k: {} for k in ('Open', 'High', 'Low', 'Close', 'Volume')}
    how = {'Open': 'first', 'High': 'max', 'Low': 'min', 'Close': 'last', 'Volume': 'sum'}
    missing = []
    for t in EXTENDED_TICKERS + ['0050']:
        p = os.path.join(repo, 'data', f'{t}.csv')
        if not os.path.exists(p):
            missing.append(t)
            continue
        d = pd.read_csv(p)
        ts = pd.to_datetime(d['Datetime'], utc=True, format='mixed').dt.tz_convert('Asia/Taipei')
        d['day'] = ts.dt.tz_localize(None).dt.normalize()
        d['ts'] = ts
        g = d.sort_values('ts').drop_duplicates('ts').groupby('day')
        for k, f in how.items():
            cols[k][t] = getattr(g[k], f)()
    panel = {k: pd.DataFrame(v).sort_index() for k, v in cols.items()}
    if '0050' not in panel['Close']:
        raise SystemExit('缺少 data/0050.csv，無法建立大盤序列')
    market = panel['Close']['0050'].dropna()
    panel = {k: v.drop(columns='0050') for k, v in panel.items()}
    panel['Market'] = market
    return panel, missing


def repo_runner(name, vix=16.0):
    import yfinance as yf
    from strategies.base import ExecConfig, MarketData
    from strategies.registry import get_strategy
    from strategy.ai_strategy import build_liquid_universe

    def fake_download(symbol, start=None, end=None, **kw):   # 固定 VIX，讓加碼分支也會執行到
        if symbol != '^VIX':
            raise RuntimeError(f'離線測試不下載 {symbol}')
        return pd.DataFrame({'Close': vix}, index=pd.bdate_range(start, end))

    def run(data):
        close = data['Close'].ffill()
        old, yf.download = yf.download, fake_download
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                md = MarketData(close=close, open=data['Open'], high=data['High'], low=data['Low'],
                                volume=data['Volume'], market_close=data['Market'],
                                universe_mask=build_liquid_universe(close, data['Volume'], top_n=60))
                trades, _ = get_strategy(name).run_engine(md, ExecConfig(initial_capital=200_000))
        finally:
            yf.download = old
        return trades
    return run


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--repo', default='.')
    ap.add_argument('--strategy', required=True)
    ap.add_argument('--cuts', type=int, default=6)
    a = ap.parse_args()
    repo = os.path.abspath(a.repo)
    sys.path.insert(0, repo)
    data, missing = load_repo_panel(repo)
    idx = data['Close'].index
    print(f"面板 {data['Close'].shape[0]} 日 × {data['Close'].shape[1]} 檔 "
          f"({idx[0].date()} → {idx[-1].date()})；缺檔 {missing or '無'}")
    run = repo_runner(a.strategy)
    base = run(data)
    print(f'{a.strategy}: 基準 {len(base)} 筆交易')
    if len(base) < 20:
        print('交易太少，無法判定')
        return 2
    res, _ = check(run, data, pick_cuts(base, idx, a.cuts), base=base)
    bad = res[res['changed'].map(len) > 0]
    for mode, g in res.groupby('mode'):
        n = int((g['changed'].map(len) > 0).sum())
        print(f"{'❌' if n else '✅'} {mode}: {n}/{len(g)} 次擾動改變了不該改變的進場")
    for _, r in bad.iterrows():
        print(f"   cut {r['cut']} {r['mode']} {r['direction']}: {r['changed'][:6]}")
    return 1 if len(bad) else 0


if __name__ == '__main__':
    sys.exit(main())
