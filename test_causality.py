"""進場因果性與「訂單＝引擎」回歸測試（合成資料、離線）。

1. 改寫未來或當日盤中資料，不可影響更早就決定好的進場。
2. 今晚的次日計畫，必須等於引擎隔天開盤真正買進的股票。
3. 風控擋下新倉時，不可有任何訂單。
"""
import contextlib
import io
import multiprocessing as mp
import os
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, '.claude', 'skills', 'strategy-validation', 'scripts'))

from ai_report import split_by_plan  # noqa: E402
from causality_check import check, pick_cuts  # noqa: E402
from strategies.base import ExecConfig  # noqa: E402
from strategies.optimized_v85 import (GUARD_PARAMS, SURGE_PARAMS, SURGE_PRO_PARAMS,  # noqa: E402
                                      _build_engine)
from strategy.event_backtest import EventDrivenBacktester  # noqa: E402

N_DAYS = 330


def make_panel(seed=7, n_tickers=24):
    """多頭 → 空頭 → 多頭，讓各種 regime 與停損/停利/到期路徑都會走到。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range('2023-01-02', periods=N_DAYS)
    drift = np.where(np.arange(N_DAYS) < 150, 0.0035, np.where(np.arange(N_DAYS) < 200, -0.006, 0.004))
    mkt = drift + rng.normal(0, 0.007, N_DAYS)
    names = [str(1101 + 97 * k) for k in range(n_tickers)]
    ret = mkt[:, None] + rng.normal(0, 0.02, (N_DAYS, n_tickers))
    close = 100 * np.exp(np.cumsum(ret, axis=0))
    open_ = np.vstack([close[:1], close[:-1]]) * (1 + rng.normal(0, 0.006, close.shape))
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.015, close.shape))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.015, close.shape))
    f = lambda a: pd.DataFrame(a, index=idx, columns=names)  # noqa: E731
    return {'Open': f(open_), 'High': f(high), 'Low': f(low), 'Close': f(close),
            'Volume': f(rng.uniform(1e6, 5e6, close.shape)),
            'Market': pd.Series(100 * np.exp(np.cumsum(mkt)), index=idx)}


def engine(name):
    cfg = ExecConfig(initial_capital=200_000)
    if name == 'v9':
        # 門檻調低，確保合成資料會觸發輪動賣出
        return EventDrivenBacktester(
            tp_sl_mode='atr', tp_atr_mult=4.0, sl_atr_mult=3.0, max_hold_days=20, position_size=0.10,
            initial_capital=200_000, regime_filter=True, regime_graduated=True, regime_floor=0.3,
            breadth_regime=True, hybrid_tiered=True, core_tickers=['1101', '1198', '1295', '1392'],
            rotation_trigger_vol=0.10)
    if name == 'all_gates':
        # 預設關閉、但同樣會讀持倉/出場狀態的功能，一起鎖住
        return EventDrivenBacktester(
            tp_sl_mode='atr', tp_atr_mult=4.0, sl_atr_mult=3.0, max_hold_days=20, position_size=0.10,
            initial_capital=200_000, regime_filter=True, regime_graduated=True, regime_floor=0.3,
            trailing_stop=True, regime_deleverage=True, max_portfolio_heat=0.06, blacklist_lookback=3,
            cluster_penalty=True, corr_filter=0.7, sector_max_pct=0.4, dynamic_sector_cap=True,
            futures_hedge=True)
    return _build_engine({'v85': {}, 'guard': GUARD_PARAMS, 'surge': SURGE_PARAMS,
                          'surge_pro': SURGE_PRO_PARAMS}[name], cfg)


def run(name, data, vix=16.0, plan=False):
    close = data['Close'].ffill()
    bt = engine(name)
    with contextlib.redirect_stdout(io.StringIO()):
        trades, equity = bt.run(
            (close / close.shift(20) - 1) * 100, close, data['Open'], data['High'], data['Low'],
            close.rolling(60).mean(), top_k=7, threshold=2.0, market_close=data['Market'],
            vol_df=data['Volume'], universe_mask=close.notna(),
            vix_series=pd.Series(vix, index=close.index), plan_next_session=plan)
    return trades, equity, bt.next_session_plan


STRATEGIES = ['v85', 'guard', 'surge', 'surge_pro', 'v9', 'all_gates']


@pytest.mark.parametrize('name', STRATEGIES)
def test_entries_do_not_see_the_future(name):
    data = make_panel()
    runner = lambda d: run(name, d)[0]  # noqa: E731
    base = runner(data)
    assert len(base) >= 20
    res, _ = check(runner, data, pick_cuts(base, data['Close'].index, 8), base=base)
    bad = res[res['changed'].map(len) > 0]
    assert bad.empty, bad.to_string()


def _plan_vs_next_open(job):
    name, pos = job
    full = make_panel()
    today, nxt = full['Close'].index[pos], full['Close'].index[pos + 1]
    # 計畫以今日收盤代替未知的明日開盤；比對時讓明日真的開在今日收盤。
    # 保留後 40 日（> 最長持有天數），讓明日買進的部位都有出場紀錄可查。
    data = {k: v.iloc[:pos + 41].copy() for k, v in full.items()}
    data['Open'].loc[nxt] = data['Close'].loc[today]
    data['High'].loc[nxt] = data['High'].loc[nxt].clip(lower=data['Open'].loc[nxt])
    data['Low'].loc[nxt] = data['Low'].loc[nxt].clip(upper=data['Open'].loc[nxt])
    trades = run(name, data)[0]
    bought = set()
    if len(trades):
        bought = set(trades.loc[pd.to_datetime(trades['Entry_Date']) == nxt, 'Ticker'])
    plan = run(name, {k: v.loc[:today] for k, v in full.items()}, plan=True)[2]
    return today, bought, plan


@pytest.mark.parametrize('name', STRATEGIES)
def test_plan_equals_what_engine_buys_next_open(name):
    jobs = [(name, pos) for pos in range(70, N_DAYS - 45, 9)]
    with mp.get_context('fork').Pool(min(4, os.cpu_count() or 1)) as pool:
        results = pool.map(_plan_vs_next_open, jobs, chunksize=1)
    for today, bought, plan in results:
        assert plan['signal_date'] == today
        assert {o['ticker'] for o in plan['orders']} == bought, (today, plan['block_reason'])
        assert not bought & set(plan['held'])
        assert len(bought) + len(plan['held']) <= plan['max_positions']
        assert (plan['block_reason'] is None) == bool(bought)
    # 有買單、沒買單兩種情況都要真的測到
    assert {bool(b) for _, b, _ in results} == {True, False}


def test_plan_does_not_change_backtest_result():
    data = make_panel()
    t0, e0, p0 = run('surge_pro', data)
    t1, e1, p1 = run('surge_pro', data, plan=True)
    pd.testing.assert_frame_equal(t0, t1)
    pd.testing.assert_frame_equal(e0, e1)
    assert p0 is None and p1 is not None


@pytest.mark.parametrize('name', ['guard', 'surge', 'surge_pro'])
def test_bear_market_produces_no_orders(name):
    data = make_panel()
    bear = {k: v.iloc[:198] for k, v in data.items()}
    m = bear['Market']
    assert m.iloc[-1] < m.tail(60).mean() and m.iloc[-1] < m.tail(20).mean()
    # 讓個股分數與均線條件仍然成立：確認擋下訂單的是大盤風控，不是剛好沒有候選股
    up = pd.Series(np.linspace(1, 3, 198), index=m.index)
    for k in ('Open', 'High', 'Low', 'Close'):
        bear[k] = pd.DataFrame({t: 100 * up * (1 + 0.001 * n) for n, t in enumerate(bear[k].columns)})
    bear['High'], bear['Low'] = bear['High'] * 1.01, bear['Low'] * 0.99
    plan = run(name, bear, plan=True)[2]
    assert plan['orders'] == []
    if len(plan['held']) < plan['max_positions']:
        assert plan['block_reason'] == 'regime_off'


def test_zero_size_is_never_an_order():
    """VIX 28~33 時部位乘數為 0：不可輸出部位 0% 的買單。"""
    data = make_panel()
    plans = [run('surge_pro', {k: v.iloc[:n] for k, v in data.items()}, vix=30.0, plan=True)[2]
             for n in (72, 90, 110)]
    assert all(p['orders'] == [] for p in plans)


@pytest.mark.parametrize('name', ['v85', 'guard', 'surge', 'surge_pro'])
def test_no_phantom_positions_when_vix_blocks_entries(name):
    """VIX 28~33 時部位乘數為 0：回測不可建立金額 0 的部位（會占名額、報酬變成 NaN）。"""
    data = make_panel()
    idx = data['Close'].index
    vix = pd.Series(16.0, index=idx)
    vix.iloc[70:100] = 30.0
    trades = run(name, data, vix=vix)[0]
    assert trades['Return_Pct'].notna().all()
    entry = pd.to_datetime(trades['Entry_Date'])
    # 進場看前一日 VIX，所以被擋的是 71~100
    assert not entry.isin(idx[71:101]).any()
    assert entry.isin(idx[101:112]).any()   # 解除後要恢復進場，確認不是整段都沒交易


def test_untraded_signal_day_is_not_ordered():
    data = {k: v.iloc[:120].copy() for k, v in make_panel().items()}
    first = run('v85', data, plan=True)[2]
    base = {o['ticker'] for o in first['orders']}
    if not base:
        pytest.skip('此合成資料當日沒有買單')
    t = sorted(base)[0]
    for k in ('High', 'Low', 'Volume'):
        data[k].loc[data[k].index[-1], t] = np.nan
    assert t not in {o['ticker'] for o in run('v85', data, plan=True)[2]['orders']}


def test_split_by_plan_only_orders_what_engine_plans():
    cands = [('1101', 9.0, 10.0), ('1198', 8.0, 20.0), ('1295', 7.0, 30.0)]
    plan = {'orders': [{'ticker': '1295', 'score': 7.0, 'reference_close': 30.0}], 'held': ['1101'],
            'block_reason': None, 'skipped': {'1198': 'no_cash'}}
    selected, rest = split_by_plan(cands, plan)
    assert [s[0] for s in selected] == ['1295']
    assert [(c[0], c[3]) for c in rest] == [('1101', '策略已持有'), ('1198', '可用現金不足')]
    empty = dict(plan, orders=[], held=[], block_reason='regime_off', skipped={})
    assert split_by_plan(cands, empty)[0] == []
    with pytest.raises(RuntimeError):
        split_by_plan(cands, None)
