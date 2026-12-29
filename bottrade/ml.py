"""Estratégias descobertas por máquina (sem regra clássica escrita à mão).

Famílias:
- gp:        programação genética evolui uma FÓRMULA sobre ~15 variáveis (retornos, volatilidade, volume,
             proxies de microestrutura) que melhor ordena os ativos pelo retorno dos 5 dias seguintes.
- leadlag:   rede de liderança: aprende quem antecipa quem (correlação defasada entre pares) e prevê
             o próximo movimento de cada ativo pelo que os seus "líderes" acabaram de fazer.
- ridge:     modelo linear regularizado reaprendido em janela móvel sobre as mesmas variáveis.
- memoria:   detecta regimes do mercado por clusterização (k-médias) e, dentro de cada regime,
             lembra quais ativos foram melhores no passado.
- *_gate:    a mesma estratégia com uma "porta" aprendida: só fica exposta nos regimes em que o mercado
             historicamente subiu nos 5 dias seguintes.

Regra de ouro contra vazamento: no dia i o modelo só treina com amostras cujo resultado já era
conhecido no fechamento de i (rótulo = retorno de abertura t+1 até abertura t+6, logo t <= i-6).
Tudo que sai do backtest depois do aquecimento é fora da amostra (walk-forward).
"""
from __future__ import annotations

import math
from statistics import NormalDist

import numpy as np
import pandas as pd

from .data import MarketData

H = 5            # horizonte do rótulo (dias)
TRAIN = 240      # janela de treino (dias)


# ----------------------------------------------------------------------------- variáveis
def features(md: MarketData, cols: list[str]) -> dict[str, pd.DataFrame]:
    c, h, l, v = md.close[cols], md.high[cols], md.low[cols], md.volume_usd[cols]
    r1 = c.pct_change()
    lr = np.log(c).diff()
    btc = md.close["BTC"].pct_change()
    vol7, vol30 = lr.rolling(7).std(), lr.rolling(30).std()
    beta = r1.rolling(30).cov(btc).div(btc.rolling(30).var(), axis=0)
    lv = np.log(v.replace(0, np.nan))
    hl = np.log(h / l) ** 2
    b = hl + hl.shift(1)
    g = np.log(np.maximum(h, h.shift(1)) / np.minimum(l, l.shift(1))) ** 2
    k = 3 - 2 * math.sqrt(2)
    a = (np.sqrt(2 * b) - np.sqrt(b)) / k - np.sqrt(g / k)
    cs = (2 * (np.exp(a) - 1) / (1 + np.exp(a))).clip(lower=0)  # spread de Corwin-Schultz (proxy de microestrutura)
    above = (c > c.rolling(20).mean()).astype(float)
    F = {
        "r1": r1, "r3": c.pct_change(3), "r7": c.pct_change(7), "r14": c.pct_change(14), "r30": c.pct_change(30),
        "vol": vol30 * math.sqrt(365), "volratio": vol7 / vol30,
        "volz": (lv - lv.rolling(30).mean()) / lv.rolling(30).std(),
        "range": (h - l) / c, "clv": (2 * c - h - l) / (h - l).replace(0, np.nan),
        "dhi": c / c.rolling(30).max() - 1, "resid": r1 - beta.mul(btc, axis=0),
        "amihud": np.log((r1.abs() / v.replace(0, np.nan)).rolling(10).mean() + 1e-12),
        "spread": cs.rolling(10).mean(),
        "mkt": pd.DataFrame(np.repeat(btc.values[:, None], len(cols), 1), index=c.index, columns=cols),
        "breadth": pd.DataFrame(np.repeat(above.mean(axis=1).values[:, None], len(cols), 1), index=c.index, columns=cols),
    }
    return {k: f.replace([np.inf, -np.inf], np.nan) for k, f in F.items()}


def cs_z(x: np.ndarray) -> np.ndarray:
    m, s = np.nanmean(x, axis=1, keepdims=True), np.nanstd(x, axis=1, keepdims=True)
    return np.nan_to_num((x - m) / np.where(s > 0, s, 1))


def rank_ic(sig: np.ndarray, fwd: np.ndarray) -> np.ndarray:
    """Correlação de Spearman por dia entre sinal e retorno futuro (entre ativos), vetorizada."""
    ok = np.isfinite(sig) & np.isfinite(fwd)
    a = pd.DataFrame(np.where(ok, sig, np.nan)).rank(axis=1).values
    b = pd.DataFrame(np.where(ok, fwd, np.nan)).rank(axis=1).values
    n = ok.sum(1)
    with np.errstate(all="ignore"):
        am = a - np.nanmean(a, 1, keepdims=True)
        bm = b - np.nanmean(b, 1, keepdims=True)
        num = np.nansum(am * bm, 1)
        den = np.sqrt(np.nansum(am * am, 1) * np.nansum(bm * bm, 1))
        ic = num / den
    ic[(n < 8) | ~np.isfinite(ic)] = np.nan
    return ic


# ----------------------------------------------------------------------------- base
class MLStrategy:
    """Interface igual à SectorMomentum (prepare/target_weights/regime/explain + atr_pct/liq)."""
    warmup = TRAIN + 2 * H + 10
    rebalance_days = H
    refit_every = 30
    name = "base"
    desc = ""

    def __init__(self, tradable: list[str], k: int = 4, gate: bool = False, seed: int = 0, min_liq: float = 100_000):
        self.tradable, self.k, self.gate, self.seed, self.min_liq = tradable, k, gate, seed, min_liq
        if gate:
            self.name += "_gate"

    def prepare(self, md: MarketData) -> None:
        import warnings
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            self._prepare(md)

    def _prepare(self, md: MarketData) -> None:
        key = (md.index[-1], md.close.shape, float(np.nansum(md.close.values[-1])))
        if getattr(self, "_key", None) == key:
            return
        self._key, self.md = key, md
        self.cols = [s for s in self.tradable if s in md.close.columns]
        c, o = md.close, md.open[self.cols]
        lr = np.log(c[self.cols]).diff()
        self.vol = lr.rolling(30, min_periods=30).std() * np.sqrt(365)
        self.liq = md.volume_usd[self.cols].rolling(30, min_periods=20).median()
        tr = pd.concat({"hl": md.high - md.low, "hc": (md.high - c.shift()).abs(),
                        "lc": (md.low - c.shift()).abs()}).groupby(level=1).max()
        self.atr_pct = (tr / c).rolling(14, min_periods=10).mean()
        self.fwd = (o.shift(-(H + 1)) / o.shift(-1) - 1).values  # sinal no fechamento t: compra na abertura t+1
        self.F = features(md, self.cols)
        self.X = {k: v.values for k, v in self.F.items()}
        self.mkt_fwd = np.nanmean(self.fwd, axis=1)
        self._fit_i, self.model = -10 ** 9, None
        self._gate_cache: dict[int, float] = {}

    def regime(self, i: int) -> float:
        return 1.0

    # --- porta de regime aprendida (k-médias) ---------------------------------------
    def _market_state(self) -> np.ndarray:
        c = self.md.close
        btc = c["BTC"]
        z = pd.DataFrame({"b7": btc.pct_change(7), "bv": np.log(btc).diff().rolling(30).std(),
                          "br": self.F["breadth"].iloc[:, 0], "x7": self.F["r7"].mean(axis=1)})
        return z.values

    def gate_value(self, i: int) -> float:
        if not self.gate:
            return 1.0
        if i in self._gate_cache:
            return self._gate_cache[i]
        S = self._market_state()
        lo, hi = max(40, i - TRAIN), i - H - 1
        idx = [t for t in range(lo, hi) if np.isfinite(S[t]).all() and np.isfinite(self.mkt_fwd[t])]
        if len(idx) < 60 or not np.isfinite(S[i]).all():
            return 1.0
        Z = S[idx]
        mu, sd = Z.mean(0), Z.std(0) + 1e-9
        cent, lab = kmeans((Z - mu) / sd, 4, self.seed)
        st = int(np.argmin(((cent - (S[i] - mu) / sd) ** 2).sum(1)))
        mret = self.mkt_fwd[idx][lab == st]
        g = 1.0 if len(mret) >= 10 and mret.mean() > 0.002 else 0.0
        self._gate_cache[i] = g
        return g

    # --- carteira -----------------------------------------------------------------
    def score(self, i: int) -> np.ndarray:
        raise NotImplementedError

    def fit(self, i: int):
        return None

    def target_weights(self, i: int) -> dict[str, float]:
        if self.model is None or i - self._fit_i >= self.refit_every:
            self.model, self._fit_i = self.fit(i), i
        g = self.gate_value(i)
        if g <= 0:
            return {}
        s = self.score(i)
        liq = self.liq.iloc[i].values
        vol = self.vol.iloc[i].values
        ok = np.isfinite(s) & (liq >= self.min_liq) & np.isfinite(vol)
        if self.need_positive:
            ok &= s > 0
        if ok.sum() == 0:
            return {}
        order = np.argsort(np.where(ok, s, -np.inf))[::-1][: min(self.k, int(ok.sum()))]
        inv = 1 / np.clip(vol[order], 0.1, None)
        w = inv / inv.sum() * g
        return {self.cols[j]: float(x) for j, x in zip(order, w)}

    need_positive = False

    def explain(self, i: int) -> dict:
        w = self.target_weights(i)
        return {"data": str(self.md.index[i].date()), "estrategia": self.name, "modelo": self.describe(),
                "porta_regime": self.gate_value(i) if self.gate else None,
                "leitura": "exposto" if w else "em caixa", "alvo": {k: round(v, 3) for k, v in w.items()}}

    def describe(self) -> str:
        return self.desc


# ----------------------------------------------------------------------------- k-médias
def kmeans(X: np.ndarray, k: int, seed: int = 0, iters: int = 50):
    rng = np.random.default_rng(seed)
    cent = X[rng.choice(len(X), k, replace=False)]
    for _ in range(iters):
        lab = np.argmin(((X[:, None, :] - cent[None]) ** 2).sum(2), 1)
        new = np.array([X[lab == j].mean(0) if (lab == j).any() else cent[j] for j in range(k)])
        if np.allclose(new, cent):
            break
        cent = new
    return cent, lab


# ----------------------------------------------------------------------------- programação genética
UN = ("neg", "abs", "sign", "rank", "tsmean", "tsdelta", "tsz")
BIN = ("add", "sub", "mul", "div", "max", "min")


def _roll_mean(x: np.ndarray, n: int) -> np.ndarray:
    x0 = np.nan_to_num(x)
    cs = np.cumsum(x0, 0)
    out = np.full_like(x0, np.nan)
    out[n - 1:] = cs[n - 1:] - np.vstack([np.zeros((1, x.shape[1])), cs[:-n]])
    return out / n


def ev(node, X: dict) -> np.ndarray:
    if isinstance(node, str):
        return X[node]
    if isinstance(node, float):
        return np.full_like(X["r1"], node)
    op, *args = node
    a = ev(args[0], X)
    with np.errstate(all="ignore"):
        if op in BIN:
            b = ev(args[1], X)
            return {"add": a + b, "sub": a - b, "mul": a * b, "max": np.fmax(a, b), "min": np.fmin(a, b),
                    "div": np.where(np.abs(b) > 1e-9, a / b, 0.0)}[op]
        if op == "neg":
            return -a
        if op == "abs":
            return np.abs(a)
        if op == "sign":
            return np.sign(a)
        if op == "rank":
            return pd.DataFrame(a).rank(axis=1, pct=True).values
        if op == "tsmean":
            return _roll_mean(a, 5)
        if op == "tsdelta":
            d = np.full_like(a, np.nan)
            d[3:] = a[3:] - a[:-3]
            return d
        if op == "tsz":
            m = _roll_mean(a, 20)
            s = np.sqrt(np.maximum(_roll_mean(a * a, 20) - m * m, 0))
            return np.where(s > 0, (a - m) / s, 0.0)
    raise ValueError(op)


def size(n) -> int:
    return 1 if not isinstance(n, tuple) else 1 + sum(size(x) for x in n[1:])


def show(n) -> str:
    if isinstance(n, str):
        return n
    if isinstance(n, float):
        return f"{n:.2f}"
    op, *a = n
    return f"{op}({', '.join(show(x) for x in a)})"


class GPStrategy(MLStrategy):
    name = "gp"
    desc = "fórmula evoluída por programação genética"

    def __init__(self, *a, pop: int = 200, gens: int = 12, depth: int = 4, **kw):
        super().__init__(*a, **kw)
        self.pop, self.gens, self.depth = pop, gens, depth
        self.refit_every = 60

    def _rand(self, rng, d):
        if d == 0 or (d < self.depth and rng.random() < 0.3):
            return str(rng.choice(list(self.X))) if rng.random() < 0.9 else float(np.round(rng.normal(), 2))
        if rng.random() < 0.45:
            return (str(rng.choice(UN)), self._rand(rng, d - 1))
        return (str(rng.choice(BIN)), self._rand(rng, d - 1), self._rand(rng, d - 1))

    def _nodes(self, n, path=()):
        yield path, n
        if isinstance(n, tuple):
            for j, c in enumerate(n[1:], 1):
                yield from self._nodes(c, path + (j,))

    def _replace(self, n, path, new):
        if not path:
            return new
        lst = list(n)
        lst[path[0]] = self._replace(n[path[0]], path[1:], new)
        return tuple(lst)

    def _fitness(self, tree, lo, hi):
        sig = ev(tree, self.X)
        if not np.isfinite(sig[lo:hi]).any():
            return -1.0, 1
        ic = rank_ic(sig[lo:hi], self.fwd[lo:hi])
        ic = ic[np.isfinite(ic)]
        if len(ic) < 40 or ic.std() == 0:
            return -1.0, 1
        ir = ic.mean() / ic.std() * math.sqrt(len(ic) / H)  # t-stat aproximado (amostras sobrepostas)
        return abs(ir) - 0.05 * size(tree), (1 if ir > 0 else -1)

    def fit(self, i: int):
        rng = np.random.default_rng(self.seed + i)
        lo, hi = max(40, i - TRAIN), i - H  # rótulos conhecidos até i
        popl = [self._rand(rng, self.depth) for _ in range(self.pop)]
        scored = [(self._fitness(t, lo, hi), t) for t in popl]
        for _ in range(self.gens):
            scored.sort(key=lambda x: x[0][0], reverse=True)
            nxt = [t for _, t in scored[:6]]
            while len(nxt) < self.pop:
                a = max(rng.choice(len(scored), 4, replace=False))
                child = scored[a][1]
                if rng.random() < 0.7:
                    b = scored[max(rng.choice(len(scored), 4, replace=False))][1]
                    pa = list(self._nodes(child))
                    pb = list(self._nodes(b))
                    child = self._replace(child, pa[rng.integers(len(pa))][0], pb[rng.integers(len(pb))][1])
                if rng.random() < 0.3:
                    pa = list(self._nodes(child))
                    child = self._replace(child, pa[rng.integers(len(pa))][0], self._rand(rng, 2))
                if size(child) <= 25:
                    nxt.append(child)
            scored = [(self._fitness(t, lo, hi), t) for t in nxt]
        (fit, sign), best = max(scored, key=lambda x: x[0][0])
        self._sig = ev(best, self.X) * sign
        self._formula = ("" if sign > 0 else "-") + show(best)
        return best

    def score(self, i):
        return self._sig[i]

    def describe(self):
        return f"{self.desc}: {getattr(self, '_formula', '?')}"


class LeadLagStrategy(MLStrategy):
    name = "leadlag"
    desc = "rede líder-seguidor aprendida por correlação defasada"
    need_positive = True

    def fit(self, i):
        r = self.X["r1"]
        lo = max(1, i - 120)
        a = np.nan_to_num(r[lo - 1:i - 1])   # líder ontem
        b = np.nan_to_num(r[lo:i])           # seguidor hoje
        a = (a - a.mean(0)) / (a.std(0) + 1e-9)
        b = (b - b.mean(0)) / (b.std(0) + 1e-9)
        C = a.T @ b / len(a)                  # C[líder, seguidor]
        C[np.abs(C) < 2 / math.sqrt(len(a))] = 0.0  # só ligações estatisticamente relevantes
        self._C = C
        n = int((C != 0).sum())
        self._links = n
        return C

    def score(self, i):
        r = np.nan_to_num(self.X["r1"])
        win = r[max(0, i - H + 1): i + 1].sum(0)
        z = (win - win.mean()) / (win.std() + 1e-9)
        return z @ self._C

    def describe(self):
        return f"{self.desc} ({getattr(self, '_links', 0)} ligações ativas)"


class RidgeStrategy(MLStrategy):
    name = "ridge"
    desc = "regressão ridge reaprendida em janela móvel"

    def fit(self, i):
        lo, hi = max(40, i - TRAIN), i - H
        names = list(self.X)
        Xs = np.stack([cs_z(self.X[k][lo:hi]) for k in names], -1).reshape(-1, len(names))
        y = cs_z(self.fwd[lo:hi]).reshape(-1)
        ok = np.isfinite(y) & np.isfinite(self.fwd[lo:hi].reshape(-1))
        Xs, y = Xs[ok], y[ok]
        beta = np.linalg.solve(Xs.T @ Xs + 50.0 * np.eye(len(names)), Xs.T @ y)
        self._beta, self._names = beta, names
        return beta

    def score(self, i):
        x = np.stack([cs_z(self.X[k][i:i + 1])[0] for k in self._names], -1)
        return x @ self._beta

    def describe(self):
        top = sorted(zip(self._names, self._beta), key=lambda x: -abs(x[1]))[:3] if hasattr(self, "_beta") else []
        return f"{self.desc}; pesos principais: " + ", ".join(f"{k} {v:+.3f}" for k, v in top)


class RegimeMemoryStrategy(MLStrategy):
    name = "memoria"
    desc = "regimes por k-médias + memória de quem rende em cada regime"
    need_positive = True

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.gate = True

    def score(self, i):
        S = self._market_state()
        lo, hi = max(40, i - TRAIN), i - H - 1
        idx = [t for t in range(lo, hi) if np.isfinite(S[t]).all()]
        if len(idx) < 60 or not np.isfinite(S[i]).all():
            return np.full(len(self.cols), np.nan)
        Z = S[idx]
        mu, sd = Z.mean(0), Z.std(0) + 1e-9
        cent, lab = kmeans((Z - mu) / sd, 4, self.seed)
        st = int(np.argmin(((cent - (S[i] - mu) / sd) ** 2).sum(1)))
        R = self.fwd[np.array(idx)[lab == st]]
        n = np.isfinite(R).sum(0)
        return np.nanmean(R, 0) * n / (n + 20)  # encolhe para zero quando há pouca memória


FAMILIES = {"gp": GPStrategy, "leadlag": LeadLagStrategy, "ridge": RidgeStrategy, "memoria": RegimeMemoryStrategy}


def variants(tradable: list[str]) -> list[MLStrategy]:
    out = []
    for name, cls in FAMILIES.items():
        out.append(cls(tradable))
        if name != "memoria":
            out.append(cls(tradable, gate=True))
    return out


def build(name: str, tradable: list[str]) -> MLStrategy:
    base, gate = (name[:-5], True) if name.endswith("_gate") else (name, False)
    return FAMILIES[base](tradable, gate=gate)


# ----------------------------------------------------------------------------- validação
def sharpe_stats(daily: np.ndarray) -> dict:
    r = daily[np.isfinite(daily)]
    sd = r.std(ddof=1)
    sr = r.mean() / sd if sd > 0 else 0.0
    m3 = ((r - r.mean()) ** 3).mean() / (sd ** 3) if sd > 0 else 0.0
    m4 = ((r - r.mean()) ** 4).mean() / (sd ** 4) if sd > 0 else 3.0
    return {"sr": sr, "skew": m3, "kurt": m4, "n": len(r)}


def deflated_sharpe(st: dict, sr_trials: list[float]) -> float:
    """Probabilidade (0-1) de o Sharpe verdadeiro ser > 0 descontando quantas estratégias foram testadas
    (Bailey & López de Prado, 2014). Abaixo de 0,95 = sem evidência convincente."""
    N = max(len(sr_trials), 2)
    var = float(np.var(sr_trials, ddof=1)) if len(sr_trials) > 1 else 0.0
    g = 0.5772156649
    nd = NormalDist()
    sr0 = math.sqrt(var) * ((1 - g) * nd.inv_cdf(1 - 1 / N) + g * nd.inv_cdf(1 - 1 / (N * math.e)))
    den = math.sqrt(max(1e-12, 1 - st["skew"] * st["sr"] + (st["kurt"] - 1) / 4 * st["sr"] ** 2))
    return nd.cdf((st["sr"] - sr0) * math.sqrt(st["n"] - 1) / den)


def research(md: MarketData, cfg, capital: float = 1000.0) -> dict:
    """Roda todas as variantes no mesmo período fora da amostra, com custos, e aplica o Sharpe deflacionado."""
    import copy

    from . import backtest
    from .strategy import SectorMomentum
    tradable = [s for s in md.symbols if not cfg.symbols or s in cfg.symbols]
    cfg = copy.deepcopy(cfg)
    cfg.risk.max_drawdown = 0.99  # sem a parada definitiva: mede a habilidade do modelo no período todo
    cands = variants(tradable)
    start = max(st.warmup for st in cands) + 1
    runs = {}
    for st in cands:
        c = copy.deepcopy(cfg)
        c.strategy.rebalance_days = st.rebalance_days
        runs[st.name] = (backtest.run(md, c, capital, start=start, strategy=st), st.describe())
    runs["setores_classica"] = (backtest.run(md, cfg, capital, start=start, strategy=SectorMomentum(cfg.strategy, tradable)),
                                "estratégia clássica do bot (referência)")
    stats = {k: sharpe_stats(r.equity.pct_change().values[1:]) for k, (r, _) in runs.items()}
    trials = [v["sr"] for v in stats.values()]
    out = []
    for k, (r, d) in runs.items():
        halves = backtest.split_halves(r)
        dsr = deflated_sharpe(stats[k], trials)
        out.append({"nome": k, "modelo": d, "retorno": r.metrics["retorno_total"], "sharpe": r.metrics["sharpe"],
                    "max_drawdown": r.metrics["max_drawdown"], "operacoes": r.metrics.get("operacoes", 0),
                    "taxas_usd": r.metrics.get("taxas_usd", 0), "1a_metade": halves["1a_metade"]["retorno_total"],
                    "2a_metade": halves["2a_metade"]["retorno_total"], "sharpe_deflacionado": round(dsr, 3),
                    "evidencia": "forte" if dsr >= 0.95 else "fraca" if dsr >= 0.75 else "nenhuma"})
    out.sort(key=lambda x: x["sharpe_deflacionado"], reverse=True)
    w = md.close.iloc[start:]
    bench = {s: round(float(w[s].iloc[-1] / w[s].iloc[0] - 1), 4) for s in ("BTC", "ETH", "SOL") if s in w}
    return {"periodo_fora_da_amostra": f"{w.index[0].date()} a {w.index[-1].date()}", "dias": len(w),
            "variantes_testadas": len(runs), "segurar": bench, "ranking": out}
