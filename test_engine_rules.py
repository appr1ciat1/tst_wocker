"""引擎規則測試：帳本、成交價、邊界、不變性、參數一致性（合成資料、離線）。

這裡的期望值都由測試自己用紙筆公式算出，不呼叫引擎的函式，否則同一個錯會兩邊一起錯。
"""
import contextlib
import io
import os
import re
import shlex
import sys

import numpy as np
import pandas as pd
import pytest

from strategies.base import ExecConfig
from strategies.optimized_v85 import GUARD_PARAMS, SURGE_PARAMS, SURGE_PRO_PARAMS, _build_engine
from strategy.ai_strategy import build_liquid_universe, engineer_features
from strategy.event_backtest import EventDrivenBacktester
from test_causality import STRATEGIES, make_panel, run

CAPITAL, SIZE, BUY, SELL = 1_000_000.0, 0.10, 0.001425, 0.004425
SIGNAL = 69        # 這天收盤出訊號 → 第 70 天開盤進場
EVENT = 73         # 這天發生事件


# ── 帳本與成交價：一檔股票、一筆交易，全部手算 ─────────────────────────

def one_trade(bar=None, slippage=0.0, hold=20, halt=()):
    """股價固定 100，只在 EVENT 那天換成 bar=(開,高,低,收)，之後維持該收盤價。"""
    idx = pd.bdate_range('2024-01-01', periods=110)
    o = pd.DataFrame({'1101': 100.0}, index=idx)
    h, l, c = o.copy(), o.copy(), o.copy()
    v = o * 1e4
    if bar:
        for df, x in zip((o, h, l, c), bar):
            df.iloc[EVENT] = x
        for df in (o, h, l, c):
            df.iloc[EVENT + 1:] = bar[3]
    for d in halt:                       # 停牌：沒有開高低量，收盤沿用前值
        for df in (o, h, l, v):
            df.iloc[d] = np.nan
    score = o * 0.0
    score.iloc[SIGNAL] = 9.0
    bt = EventDrivenBacktester(tp_pct=0.15, sl_pct=0.08, max_hold_days=hold, initial_capital=CAPITAL,
                               position_size=SIZE, tp_sl_mode='fixed', slippage=slippage,
                               buy_cost=BUY, sell_cost=SELL)
    with contextlib.redirect_stdout(io.StringIO()):
        trades, equity = bt.run(score, c.ffill(), o, h, l, o * 0.0, top_k=3, threshold=2.0, vol_df=v)
    return trades, equity['Equity'], idx


@pytest.mark.parametrize('case,bar,exit_price,reason', [
    ('盤中碰停利', (100, 120, 99, 118), 115.0, '停利'),
    ('開盤就高於停利', (121, 125, 120, 122), 121.0, '停利'),
    ('盤中碰停損', (100, 101, 90, 95), 92.0, '停損'),
    ('開盤跳空跌破停損，只能賣在開盤', (85, 88, 80, 86), 85.0, '停損'),
    ('同日碰到停利與停損，保守算停損', (100, 130, 80, 110), 92.0, '停損'),
    ('剛好等於停利價也成交', (100, 115, 99, 110), 115.0, '停利'),
    ('剛好等於停損價也成交', (100, 101, 92, 95), 92.0, '停損'),
])
def test_exit_price_and_ledger_match_hand_calculation(case, bar, exit_price, reason):
    trades, equity, idx = one_trade(bar)
    assert len(trades) == 1
    t = trades.iloc[0]
    assert (t['Entry_Date'], t['Exit_Date']) == (str(idx[SIGNAL + 1].date()), str(idx[EVENT].date()))
    assert reason in t['Reason']
    amount = CAPITAL * SIZE
    paid, received = amount * (1 + BUY), amount / 100 * exit_price * (1 - SELL)
    assert t['Exit_Price'] == pytest.approx(exit_price)
    assert t['Return_Pct'] == pytest.approx(received / paid - 1, abs=1e-4)
    assert equity.iloc[-1] == pytest.approx(CAPITAL - paid + received, abs=0.01)


def test_time_exit_happens_on_exact_day_at_close():
    trades, _, idx = one_trade((100, 104, 99, 103), hold=5)
    t = trades.iloc[0]
    assert t['Exit_Date'] == str(idx[SIGNAL + 1 + 5].date())
    assert t['Exit_Price'] == 103 and '到期' in t['Reason']


def test_slippage_hurts_on_both_sides():
    slip = 0.01
    trades, equity, _ = one_trade((100, 100, 100, 100), slippage=slip, hold=5)
    amount = CAPITAL * SIZE
    paid = amount * (1 + BUY)
    received = amount / (100 * (1 + slip)) * 100 * (1 - slip) * (1 - SELL)
    assert equity.iloc[-1] == pytest.approx(CAPITAL - paid + received, abs=0.01)


def test_suspended_stock_cannot_be_sold_until_it_trades_again():
    """到期日遇到停牌：不可用假價格賣出，要等恢復交易。"""
    due = SIGNAL + 1 + 5
    trades, equity, idx = one_trade(hold=5, halt=(due, due + 1))
    assert trades.iloc[0]['Exit_Date'] == str(idx[due + 2].date())
    assert equity.notna().all()


def test_suspended_stock_cannot_be_bought():
    trades, equity, _ = one_trade(halt=(SIGNAL + 1,))
    assert trades.empty and (equity == CAPITAL).all()


# ── 每一筆交易、每一天都要成立 ───────────────────────────────────────

@pytest.mark.parametrize('name', STRATEGIES)
def test_every_trade_is_executable(name):
    data = make_panel()
    idx = data['Close'].index
    trades, equity, _ = run(name, data)
    held = pd.Series(0, index=idx)
    for _, t in trades.iterrows():
        d0, d1 = pd.Timestamp(t['Entry_Date']), pd.Timestamp(t['Exit_Date'])
        k = t['Ticker']
        assert d0 < d1
        assert t['Entry_Price'] == pytest.approx(data['Open'].at[d0, k], abs=0.01)
        assert data['Low'].at[d1, k] - 0.01 <= t['Exit_Price'] <= data['High'].at[d1, k] + 0.01
        assert idx.get_loc(d1) - idx.get_loc(d0) <= 25      # 四策略最長持有 25 日
    # 同一檔不可重複持有；開盤時持倉不超過 10 檔（部分減碼會重複記錄同一進場，先去重）
    legs = trades.assign(a=pd.to_datetime(trades['Entry_Date']), b=pd.to_datetime(trades['Exit_Date']))
    pos = legs.groupby(['Ticker', 'a'])['b'].max().reset_index()
    for _, p in pos.iterrows():
        held.loc[p['a']:p['b']] += 1                        # 出場日開盤仍占名額
    assert held.max() <= 10
    for _, g in pos.sort_values('a').groupby('Ticker'):
        assert (g['a'].iloc[1:].values > g['b'].iloc[:-1].values).all()
    assert np.isfinite(equity['Equity']).all() and (equity['Equity'] > 0).all()


# ── 不變性：這些改動不該影響決策 ─────────────────────────────────────

def _key(trades):
    return sorted(zip(trades['Ticker'], trades['Entry_Date'], trades['Exit_Date'], trades['Return_Pct']))


@pytest.mark.parametrize('name', ['v85', 'guard', 'surge', 'surge_pro'])
def test_results_are_repeatable_and_ignore_column_order(name):
    data = make_panel()
    base = _key(run(name, data)[0])
    assert _key(run(name, data)[0]) == base
    cols = list(data['Close'].columns)[::-1]
    shuffled = {k: (v[cols] if isinstance(v, pd.DataFrame) else v) for k, v in data.items()}
    assert _key(run(name, shuffled)[0]) == base


@pytest.mark.parametrize('name', ['v85', 'guard', 'surge', 'surge_pro'])
def test_price_unit_does_not_matter(name):
    """股價全部乘 8（如分割還原基準不同），報酬與交易必須相同。"""
    data = make_panel()
    scaled = {k: (v if k in ('Volume', 'Market') else v * 8.0) for k, v in data.items()}
    a, b = run(name, data)[0], run(name, scaled)[0]
    assert list(zip(a['Ticker'], a['Entry_Date'], a['Exit_Date'])) == \
        list(zip(b['Ticker'], b['Entry_Date'], b['Exit_Date']))
    np.testing.assert_allclose(a['Return_Pct'], b['Return_Pct'], atol=1.1e-4)


# ── 評分與股池本身的因果性（test_causality 用的是簡化評分，測不到這裡）────────

def test_features_and_universe_do_not_change_when_future_arrives():
    data = make_panel()
    close, vol = data['Close'], data['Volume'].copy()
    vol.iloc[250:] *= np.linspace(0.1, 10, vol.shape[1])    # 未來成交量排名大洗牌

    def compute(n):
        c, v = close.iloc[:n], vol.iloc[:n]
        with contextlib.redirect_stdout(io.StringIO()):
            mask = build_liquid_universe(c, v, top_n=12)
            score, ma, atr, short = engineer_features(c, v, mask)
        return mask, score, ma

    full = compute(len(close))
    for n in (120, 200, 250, 280):
        for name, a, b in zip(('股池', '評分', '均線'), full, compute(n)):
            pd.testing.assert_frame_equal(a.iloc[:n], b, check_freq=False, obj=f'{name} 截至第 {n} 天')


# ── 上線參數 = 研究時驗證的參數 ───────────────────────────────────────

@pytest.mark.parametrize('label,params', [
    ('guard', GUARD_PARAMS), ('surge', SURGE_PARAMS), ('surge_pro', SURGE_PRO_PARAMS)])
def test_production_flags_equal_registered_strategy(label, params, monkeypatch):
    yaml = pytest.importorskip('yaml')
    import ai_report
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.github/workflows/update_ai_report.yml')
    steps = yaml.safe_load(open(path, encoding='utf-8'))['jobs']['generate-report']['steps']
    cmd, = [s['run'] for s in steps if f'--archive-label {label}\n' in s.get('run', '')]
    cmd = cmd.split('python ai_report.py', 1)[1].split('--fill-latest')[0].replace('\\\n', ' ')
    cmd = re.sub(r"\$\{\{.*?\|\| '([^']*)' \}\}", r'\1', cmd)
    monkeypatch.setattr(sys, 'argv', ['ai_report.py'] + shlex.split(cmd))
    args = ai_report.parse_args()
    live = vars(ai_report.build_backtester(args))
    research = vars(_build_engine(params, ExecConfig(initial_capital=args.capital)))
    if not live['corr_select_max']:      # 相關性選股關閉時，其餘 corr_select_* 沒有作用
        for k in ('corr_select_cap', 'corr_select_window'):
            live.pop(k), research.pop(k)
    assert live == research
    defaults = ExecConfig()
    assert (args.top_k, args.threshold) == (defaults.top_k, defaults.threshold)
