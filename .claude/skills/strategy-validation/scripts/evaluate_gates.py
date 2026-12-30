#!/usr/bin/env python3
"""與策略無關的統計關卡：吃權益曲線 CSV，輸出每個節點的 PASS / WARN / FAIL。

輸入 CSV：第一欄日期，另有 Equity 欄。
  --equity    候選策略（必填）
  --baseline  基準策略；提供後才檢查「相對基準」關卡
  --trials    所有試過的配置各一個 CSV（含落選者）；至少 4 個才計算 PBO
  --n-trials  歷來總共試過幾組（含沒留檔的）；DSR 用它提高門檻
  --trades    交易 CSV（Return_Pct 欄，選填）；做額外成本壓力
  --turnover  年換手（買+賣，資金的倍數），搭配 --extra-bps；沒有交易檔時用

只依賴 numpy、pandas。結束碼：0 無 FAIL、1 有 FAIL、2 輸入不足。
"""
import argparse
import itertools
import math
import statistics
import sys

import numpy as np
import pandas as pd

N = statistics.NormalDist()
ANN = 252
ROWS = []


def add(node, status, detail):
    ROWS.append((node, status, detail))


def load(path):
    df = pd.read_csv(path, index_col=0, parse_dates=True).sort_index()
    if 'Equity' not in df:
        raise SystemExit(f'{path} 缺 Equity 欄')
    eq = df['Equity'].astype(float)
    if eq.isna().any() or (eq <= 0).any() or eq.index.duplicated().any():
        raise SystemExit(f'{path} 有缺值、非正值或重複日期，先修資料')
    return eq


def sharpe(r):
    r = np.asarray(r, float)
    s = r.std(ddof=1) if len(r) > 1 else 0
    return r.mean() / s * math.sqrt(ANN) if s > 0 else 0.0


def mdd(eq):
    return float((eq / eq.cummax() - 1).min())


def summary(eq):
    r = eq.pct_change().dropna()
    return {'ann': (eq.iloc[-1] / eq.iloc[0]) ** (ANN / len(r)) - 1, 'sharpe': sharpe(r), 'mdd': mdd(eq)}


def yearly(r):
    return {y: sharpe(g) for y, g in r.groupby(r.index.year) if len(g) >= 60}


def dsr(r, n_trials, trial_sharpes=None):
    """Bailey & López de Prado。離散度取「各 trial 的 Sharpe」與「估計誤差」較大者：
    手上的 trial 常是同一策略的近親，彼此太像會把門檻壓得過低。"""
    r = np.asarray(r, float)
    n, sr = len(r), r.mean() / r.std(ddof=1)
    z = (r - r.mean()) / r.std(ddof=1)
    se = math.sqrt(max(1 - (z ** 3).mean() * sr + ((z ** 4).mean() - 1) / 4 * sr ** 2, 1e-12) / (n - 1))
    disp = se
    if trial_sharpes is not None and len(trial_sharpes) >= 4:
        disp = max(se, np.std(trial_sharpes, ddof=1) / math.sqrt(ANN))
    hurdle = 0.0
    if n_trials > 1:
        g = 0.5772156649
        hurdle = disp * ((1 - g) * N.inv_cdf(1 - 1 / n_trials) + g * N.inv_cdf(1 - 1 / (n_trials * math.e)))
    return N.cdf((sr - hurdle) / se), hurdle * math.sqrt(ANN)


def pbo(rets, blocks=10):
    """CSCV。用 rank/(N+1)：rank/N 在候選很少時會低估 PBO（純雜訊、N=3 時只給約 0.25）。"""
    parts = np.array_split(np.arange(len(rets)), blocks)
    x = rets.to_numpy()
    lam = []
    for c in itertools.combinations(range(blocks), blocks // 2):
        tr = np.concatenate([parts[i] for i in c])
        te = np.concatenate([parts[i] for i in range(blocks) if i not in c])
        a = x[tr].mean(0) / x[tr].std(0, ddof=1)
        b = x[te].mean(0) / x[te].std(0, ddof=1)
        k = int(np.argmax(a))
        rank = 1 + (b < b[k]).sum() + 0.5 * ((b == b[k]).sum() - 1)
        lam.append(rank / (len(b) + 1))
    return float((np.array(lam) <= 0.5).mean())


def block_bootstrap(r, runs=2000, block=20, seed=42):
    """環狀區塊抽樣：頭尾日子被抽中的機率與中間相同。"""
    rng = np.random.default_rng(seed)
    r = np.asarray(r, float)
    n = len(r)
    starts = rng.integers(0, n, (runs, math.ceil(n / block)))
    idx = (starts[:, :, None] + np.arange(block)) % n
    s = r[idx.reshape(runs, -1)[:, :n]]
    eq = np.cumprod(1 + s, axis=1)
    peak = np.maximum(np.maximum.accumulate(eq, axis=1), 1.0)
    dd = (eq / peak - 1).min(axis=1)
    sh = s.mean(1) / s.std(1, ddof=1) * math.sqrt(ANN)
    return np.percentile(dd, 5), np.percentile(sh, 5), float((eq[:, -1] < 1).mean())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--equity', required=True)
    ap.add_argument('--baseline')
    ap.add_argument('--trials', nargs='*', default=[])
    ap.add_argument('--n-trials', type=int)
    ap.add_argument('--trades')
    ap.add_argument('--turnover', type=float)
    ap.add_argument('--extra-bps', type=float, default=20, help='每邊額外成本（bps）')
    ap.add_argument('--max-mdd', type=float, default=0.40, help='bootstrap 最差 5%% MDD 容忍度')
    a = ap.parse_args()

    eq = load(a.equity)
    r = eq.pct_change().dropna()
    if len(r) < 120:
        print('不足 120 個交易日，無法評估')
        return 2
    m = summary(eq)
    print(f"{eq.index[0].date()} → {eq.index[-1].date()}  年化 {m['ann']:+.1%}  Sharpe {m['sharpe']:.2f}  MDD {m['mdd']:.1%}\n")

    ys = yearly(r)
    worst = min(ys, key=ys.get) if ys else None
    neg = [y for y, s in ys.items() if s < 0]
    add('逐年穩定性', 'PASS' if not neg else ('WARN' if len(neg) <= len(ys) / 3 else 'FAIL'),
        ' '.join(f'{y}:{s:.2f}' for y, s in ys.items()) + f'；最差 {worst}')
    top = r.nlargest(max(1, len(r) // 100)).index
    rest = sharpe(r.drop(top))
    add('獲利集中度', 'PASS' if rest > 0.5 else ('WARN' if rest > 0 else 'FAIL'),
        f'拿掉最好的 1% 交易日（{len(top)} 天）後 Sharpe {rest:.2f}')

    if a.baseline:
        b = load(a.baseline)
        j = eq.index.intersection(b.index)
        if len(j) < 120:
            add('相對基準', 'FAIL', f'重疊只有 {len(j)} 日')
        else:
            e2, b2 = eq.loc[j], b.loc[j]
            me, mb = summary(e2), summary(b2)
            ye, yb = yearly(e2.pct_change().dropna()), yearly(b2.pct_change().dropna())
            lose = [y for y in ye if y in yb and ye[y] < yb[y]]
            ok = me['mdd'] >= mb['mdd'] - 0.03 and not lose
            add('相對基準', 'PASS' if ok else 'FAIL',
                f"MDD {me['mdd']:.1%} vs {mb['mdd']:.1%}（容許深 3pp）；Sharpe 輸給基準的年份 {lose or '無'}")

    sharpes, names = None, 1
    if a.trials:
        rets = pd.DataFrame({p: load(p).pct_change() for p in dict.fromkeys(a.trials)}).dropna()
        dup = rets.T.duplicated()
        rets = rets.loc[:, ~dup]              # 相同配置重複計入會扭曲 PBO
        names = rets.shape[1]
        if names < 4 or len(rets) < 200:
            add('PBO', 'WARN', f'只有 {names} 條不同的曲線、{len(rets)} 個共同交易日，樣本不足不計算')
        else:
            sharpes = [sharpe(rets[c]) for c in rets]
            p = pbo(rets)
            add('PBO', 'PASS' if p < 0.3 else ('WARN' if p < 0.5 else 'FAIL'),
                f'{p:.2f}（{names} 條不同曲線' + (f'，剔除 {int(dup.sum())} 條重複' if dup.any() else '') + '）')
    else:
        add('PBO', 'WARN', '沒有提供落選配置的曲線，無法檢查選參過擬合')
    n_trials = max(a.n_trials or 1, names)
    p, h = dsr(r, n_trials, sharpes)
    st = 'PASS' if p >= 0.95 else ('WARN' if p >= 0.80 else 'FAIL')
    if n_trials == 1 and st == 'PASS':
        st = 'WARN'
    add('Deflated Sharpe', st, f'機率 {p:.3f}，試驗數 {n_trials}，門檻 Sharpe {h:.2f}'
        + ('；未提供試驗數，結果偏樂觀' if n_trials == 1 else ''))

    dd5, sh5, loss = block_bootstrap(r)
    add('Bootstrap', 'FAIL' if sh5 < 0 else ('PASS' if -dd5 <= a.max_mdd else 'WARN'),
        f'最差 5%：MDD {dd5:.1%}、Sharpe {sh5:.2f}；期末虧損機率 {loss:.1%}')

    x = a.extra_bps / 1e4
    if a.trades:
        t = pd.read_csv(a.trades)['Return_Pct']
        if t.isna().any():
            add('交易明細', 'FAIL', f'{int(t.isna().sum())}/{len(t)} 筆報酬是 NaN（常見原因：部位為 0 的假交易）')
        t = t.dropna()
        net = t - 2 * x
        add('成本壓力', 'PASS' if net.mean() > 0.25 * abs(t.mean()) and t.mean() > 0 else 'FAIL',
            f'每筆平均 {t.mean():+.2%} → 每邊再加 {a.extra_bps:.0f}bps 後 {net.mean():+.2%}（{len(t)} 筆）')
    elif a.turnover:
        s2 = sharpe(r - a.turnover * x / ANN)
        add('成本壓力', 'PASS' if s2 > 0.5 else ('WARN' if s2 > 0 else 'FAIL'),
            f'每邊再加 {a.extra_bps:.0f}bps、年換手 {a.turnover:.0f}x → Sharpe {s2:.2f}')
    else:
        add('成本壓力', 'WARN', '沒有 --trades 或 --turnover，未檢查')

    icon = {'PASS': '✅', 'WARN': '⚠️', 'FAIL': '❌'}
    for n, s, d in ROWS:
        print(f'{icon[s]} {s:4} {n}：{d}')
    return 1 if any(s == 'FAIL' for _, s, _ in ROWS) else 0


if __name__ == '__main__':
    sys.exit(main())
