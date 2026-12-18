#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
銘柄診断ツール v1（日本株）
====================================================================
証券コードを1つ渡すと、その銘柄を「業績・財務・キャッシュフロー・配当・
期待（バリュエーション）・指標（テクニカル）」の分野別に自動評価し、
投資先としての要件充足度／割安・割高／成長性・安定性を判定して
HTMLレポート（＋Markdown）を書き出す。

使い方:
    python analyze.py 9433
    python analyze.py 9433 --cost 3000        # 取得単価を入れるとYOCも計算
    python analyze.py 8058 --name 三菱商事
    python analyze.py 8306 --irbank           # IR BANK補助を使う（既定は使わない＝夜間バッチと同じ結果になる）

データ源:
    - 主軸 = yfinance（無料・キー不要・遅延なし）
    - 補助 = IR BANK（irbank.net）を best-effort でスクレイプし、配当の
      長期推移（連続増配年数・5年増配率）を補う。失敗しても yfinance に
      フォールバックする。

前提:
    - 東証33業種の平均・判定しきい値は 2026年8月時点のスナップショット
      （sector_averages.json / sector_rules.json）。
    - 銀行・保険・証券・REIT は財務・CFが構造的に別基準のため簡易判定。
    - 教育目的の一般情報。投資助言ではない。最終判断は自己責任で。
"""

import sys
import os
import re
import json
import math
import time
import html
import argparse
import datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "out")
TODAY = dt.date.today()

try:
    import yfinance as yf
except ImportError:
    sys.exit("yfinance が未導入です。  python -m pip install yfinance  を実行してください。")

try:
    import requests
except ImportError:
    requests = None


# ====================================================================
# 小物
# ====================================================================
def load_json(name):
    with open(os.path.join(HERE, name), "r", encoding="utf-8") as f:
        return json.load(f)


def g(d, *keys, default=None):
    """dict から最初に見つかった非 None の値を返す。"""
    for k in keys:
        if d is None:
            break
        v = d.get(k)
        if v is not None and not (isinstance(v, float) and math.isnan(v)):
            return v
    return default


def is_num(x):
    return isinstance(x, (int, float)) and not (isinstance(x, float) and math.isnan(x))


def safe_div(a, b):
    if not is_num(a) or not is_num(b) or b == 0:
        return None
    return a / b


def cagr(first, last, periods):
    """first→last を periods 期でならした年率（％）。符号反転・ゼロは None。"""
    if not is_num(first) or not is_num(last) or periods <= 0:
        return None
    if first <= 0 or last <= 0:
        return None
    return ((last / first) ** (1.0 / periods) - 1.0) * 100.0


def fmt_num(v, d=1):
    if not is_num(v):
        return "―"
    return f"{v:,.{d}f}"


def fmt_pct(v, d=1):
    if not is_num(v):
        return "―"
    return f"{v:,.{d}f}%"


def fmt_yen(v):
    """円の大きな金額を 兆／億 表記に。"""
    if not is_num(v):
        return "―"
    a = abs(v)
    sign = "-" if v < 0 else ""
    if a >= 1e12:
        return f"{sign}{a/1e12:.2f}兆円"
    if a >= 1e8:
        return f"{sign}{a/1e8:,.0f}億円"
    if a >= 1e4:
        return f"{sign}{a/1e4:,.0f}万円"
    return f"{sign}{a:,.0f}円"


# ====================================================================
# データ取得（yfinance）
# ====================================================================
def stmt_to_rows(df):
    """yfinance の財務諸表 DataFrame を {行ラベル: [新しい順の値]} に。"""
    rows = {}
    if df is None or getattr(df, "empty", True):
        return rows, []
    cols = list(df.columns)  # Timestamp（新しい順）
    for label in df.index:
        vals = []
        for c in cols:
            try:
                x = df.loc[label, c]
                x = float(x) if x is not None and not (isinstance(x, float) and math.isnan(x)) else None
            except Exception:
                x = None
            vals.append(x)
        rows[str(label)] = vals
    years = [c.year for c in cols]
    return rows, years


def row(rows, *labels):
    for lb in labels:
        if lb in rows:
            return rows[lb]
    return None


def fetch_yf(code, suffix=".T"):
    """suffix='.T' は東証。米国株版（analyze_us）は suffix='' で呼ぶ。
    環境変数 YF_CACHE_DIR を設定したときだけ、取得結果を共有キャッシュ（yf_cache.py）経由にする（未設定なら従来どおり毎回取得）。"""
    import yf_cache
    return yf_cache.cached_fetch(_fetch_yf_uncached, code, suffix)


def _fetch_yf_uncached(code, suffix=".T"):
    tkr = f"{code}{suffix}"
    tk = yf.Ticker(tkr)
    d = {"code": code, "ticker": tkr,
         "fetched_at": dt.datetime.now().isoformat(timespec="seconds")}   # このデータをYahooから取得した時刻（ランキングの『データ取得』表示用）

    try:
        d["info"] = tk.info or {}
    except Exception:
        d["info"] = {}

    # 価格
    d["price"] = None
    d["price_date"] = None
    d["ohlc"] = None
    try:
        h6 = tk.history(period="6mo", auto_adjust=False)
        cl = h6["Close"].dropna()
        if len(cl):
            d["price"] = float(cl.iloc[-1])
            d["price_date"] = cl.index[-1].date()
            lb = h6.dropna(subset=["Close"]).iloc[-1]
            try:
                d["ohlc"] = {"open": float(lb["Open"]), "high": float(lb["High"]),
                             "low": float(lb["Low"]), "close": float(lb["Close"])}
            except Exception:
                d["ohlc"] = None
    except Exception:
        pass

    # 月足5年（チャート＋利回りバンド用）
    try:
        d["hist_m"] = tk.history(period="6y", interval="1mo", auto_adjust=False)
    except Exception:
        d["hist_m"] = None

    # 日足10年（テクニカル指標は直近部分だけ使うので後方互換。ポートフォリオ機能の
    # 「購入日の終値」ルックアップ用に長期分を保持。上場が浅い銘柄はyfinanceが
    # 取得できる範囲だけ返す＝エラーにはならない）
    try:
        d["hist_d"] = tk.history(period="10y", interval="1d", auto_adjust=False)
    except Exception:
        d["hist_d"] = None

    # 株式分割の履歴（配当側の apply_split_day_fix が使う。取得専用の工程で一緒に取っておけば、分析側はYahooへ取りに行かなくて済む）
    try:
        d["splits"] = [(i.date(), float(v)) for i, v in tk.splits.items() if is_num(float(v))]
    except Exception:
        d["splits"] = None

    # 配当（ex-date ベースの実額）
    try:
        divs = tk.dividends
        d["divs"] = [(idx.to_pydatetime().date(), float(v)) for idx, v in divs.items() if is_num(float(v))]
    except Exception:
        d["divs"] = []

    # 財務3表（年次）
    try:
        d["is_rows"], d["is_years"] = stmt_to_rows(tk.income_stmt)
    except Exception:
        d["is_rows"], d["is_years"] = {}, []
    try:
        d["bs_rows"], d["bs_years"] = stmt_to_rows(tk.balance_sheet)
    except Exception:
        d["bs_rows"], d["bs_years"] = {}, []
    try:
        d["cf_rows"], d["cf_years"] = stmt_to_rows(tk.cashflow)
    except Exception:
        d["cf_rows"], d["cf_years"] = {}, []

    # 四半期損益（直近決算の前年同期比用）
    d["q_rows"], d["q_dates"] = {}, []
    try:
        qdf = tk.quarterly_income_stmt
        if qdf is not None and not getattr(qdf, "empty", True):
            d["q_rows"], _ = stmt_to_rows(qdf)
            d["q_dates"] = [c.date().isoformat() for c in qdf.columns]
    except Exception:
        d["q_rows"], d["q_dates"] = {}, []

    # アナリスト予想・目標株価・決算日
    d["price_targets"] = {}
    d["earn_est"] = {}
    d["rev_est"] = {}
    d["earn_dates"] = []
    d["next_earn"] = None
    try:
        pt = tk.analyst_price_targets
        if isinstance(pt, dict):
            d["price_targets"] = pt
    except Exception:
        pass

    def _est_to_dict(df):
        out = {}
        if df is None or getattr(df, "empty", True):
            return out
        for p in df.index:
            row = df.loc[p]
            out[str(p)] = {k: (float(row[k]) if k in row and is_num(_f(row[k])) else None)
                           for k in ("avg", "low", "high", "growth", "yearAgoEps", "yearAgoRevenue")}
            out[str(p)]["n"] = int(row["numberOfAnalysts"]) if ("numberOfAnalysts" in row and is_num(_f(row["numberOfAnalysts"]))) else None
        return out
    try:
        d["earn_est"] = _est_to_dict(tk.earnings_estimate)
    except Exception:
        pass
    try:
        d["rev_est"] = _est_to_dict(tk.revenue_estimate)
    except Exception:
        pass
    try:
        ed = tk.earnings_dates
        if ed is not None and not ed.empty:
            for idx, r in ed.iterrows():
                rep = _f(r.get("Reported EPS"))
                est = _f(r.get("EPS Estimate"))
                sp = _f(r.get("Surprise(%)"))
                dd = idx.date()
                if is_num(rep):
                    d["earn_dates"].append({"date": dd, "est": est, "reported": rep, "surprise": sp})
                elif d["next_earn"] is None and dd >= TODAY:
                    d["next_earn"] = dd
            d["earn_dates"].sort(key=lambda x: x["date"], reverse=True)
    except Exception:
        pass
    if d["next_earn"] is None:
        try:
            cal = tk.calendar or {}
            ded = cal.get("Earnings Date")
            if isinstance(ded, list) and ded:
                d["next_earn"] = ded[0]
            elif ded:
                d["next_earn"] = ded
        except Exception:
            pass

    return d


def _f(x):
    try:
        v = float(x)
        return None if v != v else v
    except (TypeError, ValueError):
        return None


# ====================================================================
# IR BANK 補助（best-effort。失敗したら黙って None）
# ====================================================================
def fetch_irbank_dps(code):
    """irbank.net/<code>/dividend から 決算期→1株配当 を拾う。取れたら
    [(fiscal_year:int, dps:float), ...]（古い順）、無理なら None。"""
    if requests is None:
        return None
    url = f"https://irbank.net/{code}/dividend"
    try:
        r = requests.get(url, timeout=10, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept-Language": "ja,en;q=0.8",
        })
        if r.status_code != 200 or not r.text:
            return None
        html = r.text
    except Exception:
        return None

    pairs = {}
    # 「2015年3月期 … 55円」「2015/03 … 55.00円」等のゆらぎを吸収
    for m in re.finditer(r"(20\d{2})\s*[年/./-]\s*0?\d{1,2}\s*月?期?[^0-9%＋+\-]{0,40}?(\d{1,4}(?:\.\d{1,2})?)\s*円", html):
        y = int(m.group(1))
        try:
            v = float(m.group(2))
        except ValueError:
            continue
        if 0 < v < 100000 and 2000 <= y <= TODAY.year:
            pairs.setdefault(y, v)  # 最初の出現を採用
    if len(pairs) < 6:
        return None
    return sorted(pairs.items())


def parse_yahoojp_dividend(html):
    """Yahoo!ファイナンス（日本）の配当ページ（/quote/<code>.T/dividend）のHTMLから、
    会社予想の年間配当と、決算期ごとの年間配当（実績・株式分割調整後）を取り出す。
    ページには {"settlementDate":"202703","valueType":"forecast","annualForecastValue":117,
    "annualCorrectedActualValue":"$undefined"} 形式のデータが埋め込まれている。
    戻り値: {"forecast": (決算年月YYYYMM, 年間配当) または None,
             "actual": [(決算年月YYYYMM, 年間配当), ...]（古い順）} ／ 読めなければ None。"""
    if not html:
        return None
    t = html.replace('\\"', '"')
    seen, fc, act = set(), [], []
    for m in re.finditer(r'"settlementDate":"(\d{6})","valueType":"(forecast|actual)",'
                         r'"annualForecastValue":([^,}]+),"annualCorrectedActualValue":([^,}]+)\}', t):
        settle, vt = m.group(1), m.group(2)
        if (settle, vt) in seen:
            continue
        seen.add((settle, vt))
        raw = (m.group(3) if vt == "forecast" else m.group(4)).strip().strip('"')
        try:
            v = float(raw)
        except ValueError:
            continue
        if v != v or v < 0 or v > 1e6:
            continue
        (fc if vt == "forecast" else act).append((settle, v))
    if not fc and not act:
        return None
    return {"forecast": max(fc) if fc else None, "actual": sorted(act)}


def fetch_yahoojp_dividend(code):
    """Yahoo!ファイナンス（日本）の配当ページを1回取得して parse_yahoojp_dividend の結果を返す。
    取れなければ None（呼び出し側は従来の計算にフォールバックする）。失敗は黙って None。"""
    if requests is None:
        return None
    url = f"https://finance.yahoo.co.jp/quote/{code}.T/dividend"
    for _ in (0, 1):
        try:
            r = requests.get(url, timeout=15, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept-Language": "ja,en;q=0.8",
            })
            if r.status_code == 200 and r.text:
                return parse_yahoojp_dividend(r.text)
            if r.status_code in (404, 403):
                return None
        except Exception:
            pass
        time.sleep(1.0)
    return None


def fetch_jgb10():
    """10年国債利回り(％)を stooq から best-effort 取得。失敗したら None。"""
    if requests is None:
        return None
    try:
        r = requests.get("https://stooq.com/q/l/?s=10jpy.b&f=sd2t2c&h&e=csv",
                         timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        lines = (r.text or "").strip().splitlines()
        if len(lines) < 2:
            return None
        val = float(lines[1].split(",")[-1])
        return val if 0 < val < 10 else None
    except Exception:
        return None


# ====================================================================
# 業種の特定
# ====================================================================
def classify_sector(info, smap):
    industry = (info.get("industry") or "").strip()
    sector = (info.get("sector") or "").strip()
    jp = smap["industry_map"].get(industry)
    src = "industry"
    if not jp:
        jp = smap["sector_fallback"].get(sector)
        src = "sector（industry未対応）"
    if not jp:
        jp = "サービス業"
        src = "既定（分類不明）"
    is_reit = industry.startswith("REIT")
    return jp, industry, sector, src, is_reit


# ---------------------------------------------------------------- 金融品質スコア
# 銀行・保険・証券（is_simple業種）向け。従来は業績・財務・CFを構造的に採点できず
# 「配当の持続力」のみでsel_scoreが決まっていた＝事業の健全性を一切見ない盲点が
# あったため追加。米国株版（analyze_us.py）・10年保有ツール（long_common.py）の
# 同名スコアと設計思想は同じだが、このファイル内で完結する独立実装（import・共有
# なし）。DOMAIN_KEYS・build_metrics・score_allには一切手を入れず、generate() が
# score_all() の結果を受け取った後に別途合成する（10年保有ツール自身が採用して
# いるのと同じ「呼び出し側で後から合成」方式）。
_FQ_JP_CACHE = None
_LQ_JP_CACHE = None


def load_lq_cfg_jp():
    global _LQ_JP_CACHE
    if _LQ_JP_CACHE is None:
        _LQ_JP_CACHE = load_json("lease_quality_jp.json")
    return _LQ_JP_CACHE


def raw_lease_quality_jp(yd, info):
    """リース・信販の専用品質スコアの生の値。ROA(%)・総資産成長率(CAGR %)・利払い余力(倍)と、事業の型（資金調達型／非調達型）。"""
    cfg = load_lq_cfg_jp()
    isr, bsr = yd.get("is_rows") or {}, yd.get("bs_rows") or {}
    ni = row(isr, "Net Income", "Net Income Common Stockholders") or []
    ta = row(bsr, "Total Assets") or []
    eq = row(bsr, "Stockholders Equity", "Common Stock Equity") or []
    ie = row(isr, "Interest Expense", "Interest Expense Non Operating") or []
    pt = row(isr, "Pretax Income") or []

    def g0(L):
        return L[0] if L and is_num(L[0]) else None
    n0, t0, e0, i0, p0 = g0(ni), g0(ta), g0(eq), g0(ie), g0(pt)
    roa = (n0 / t0 * 100.0) if (n0 is not None and t0 and t0 > 0) else None
    eq_ratio = (e0 / t0 * 100.0) if (e0 is not None and t0 and t0 > 0) else None
    cover = None
    if p0 is not None and i0 is not None and abs(i0) > 0:
        cover = min((p0 + abs(i0)) / abs(i0), cfg.get("int_cover_cap", 500.0))
    lender = (eq_ratio is not None and eq_ratio < cfg.get("equity_ratio_lender_max", 30.0))
    return {"roa": roa, "asset_growth": (cagr_of(ta) if lender else None), "int_cover": cover,
            "lender": lender, "eq_ratio": eq_ratio}


def lease_quality_score_jp(raw_vals):
    """raw_vals: raw_lease_quality_jp() の返り値。取得できた指標だけを均等ウェイトで合成（欠損は埋めず再正規化）。
    返り値: (score 0..110|None, {key: (raw, score)}, 取得できた指標数, 対象の指標数)"""
    cfg = load_lq_cfg_jp()
    rules, w = cfg["rules"], cfg["weights"]
    lender = bool(raw_vals.get("lender"))
    parts, num, den, got, possible = {}, 0.0, 0.0, 0, 0
    for k, wt in w.items():
        if k == "asset_growth" and not lender:
            continue            # 非調達型には使わない
        rk = ("roa_lender" if lender else "roa_light") if k == "roa" else k
        v = raw_vals.get(k)
        sc = score_metric(k, v, rules.get(rk))
        parts[k] = (v, sc)
        possible += 1
        if is_num(sc):
            got += 1
            num += wt * sc
            den += wt
    total = round(num / den, 1) if den > 0 else None
    return total, parts, got, possible


_LQ_JP_LABELS = {
    "roa": ("ROA（純利益÷総資産）", "%"),
    "asset_growth": ("総資産の成長率（CAGR）", "%"),
    "int_cover": ("利払い余力（（税引前利益＋支払利息）÷支払利息）", "倍"),
}


def _lease_quality_html_jp(lq_score, lq_parts, lender):
    rows = []
    for k, (label, unit) in _LQ_JP_LABELS.items():
        if k not in (lq_parts or {}):
            continue
        raw_v, sc = lq_parts[k]
        raw_s = (f"{raw_v:.1f}{unit}" if k != "int_cover" else f"{raw_v:.1f}倍") if is_num(raw_v) else "―"
        sc_s = f"{sc:.0f} / 110" if is_num(sc) else "―"
        rows.append(f'<div class="plain"><span class="mn">{label}</span>'
                    f'<span class="mv2">{raw_s}（点数 {sc_s}）</span></div>')
    typ = ("資金調達型（自己資本比率30%未満。借入で資産を積む事業。ROAの基準は資金調達型向け）" if lender
           else "非調達型（自己資本比率30%以上。保証・レンタル・サービスなど。ROAの基準は非調達型向け、総資産成長率は使わない）")
    note = ('<p class="rule">リース・信販などは、リース資産・貸付債権の積み増しが営業キャッシュフローに含まれ、成長するほど営業CFが赤字になる'
            f'ため、キャッシュフローの代わりにこの品質スコアを使います。この銘柄の型：{typ}。取得できた指標を均等ウェイトで合成し、'
            '「業績」「財務」「配当の持続力」と合わせて銘柄選定スコアを算出します。貸倒費用・延滞率・調達構成などはYahoo Financeで取れないため、'
            '決算短信・有価証券報告書で確認してください。</p>')
    return (f'<div class="domhead"><b>リース・信販品質</b> {bar(lq_score)}</div>'
            f'<div class="plain" style="grid-template-columns:1fr">{note}</div>' + "".join(rows))


def _lease_quality_md_jp(lq_score, lq_parts, lender):
    lines = [f"### リース・信販品質（{lq_score:.0f} / 110）" if is_num(lq_score) else "### リース・信販品質（―）",
             "キャッシュフローの代役として、ROA・総資産成長率（資金調達型のみ）・利払い余力を均等ウェイトで合成。"
             + ("この銘柄は資金調達型。" if lender else "この銘柄は非調達型。"), ""]
    for k, (label, unit) in _LQ_JP_LABELS.items():
        if k not in (lq_parts or {}):
            continue
        raw_v, sc = lq_parts[k]
        raw_s = f"{raw_v:.1f}{unit}" if is_num(raw_v) else "―"
        sc_s = f"{sc:.0f}/110" if is_num(sc) else "―"
        lines.append(f"- {label}：{raw_s}（点数 {sc_s}）")
    return "\n".join(lines) + "\n"


def load_fq_cfg_jp():
    global _FQ_JP_CACHE
    if _FQ_JP_CACHE is None:
        _FQ_JP_CACHE = load_json("financial_quality_jp.json")
    return _FQ_JP_CACHE


def worst_yoy_decline_pct(series):
    """新しい年→古い年の順の系列（row()と同じ並び）から、前年比の最大下落率(%)を返す。
    一度も減益していなければ 0.0。前年がゼロ/符号違いの年は比較から除く。2点未満なら None。"""
    xs = [v for v in series if is_num(v)]
    if len(xs) < 2:
        return None
    worst = 0.0
    for newer, older in zip(xs, xs[1:]):
        if not (is_num(older) and older > 0):
            continue
        yoy = (newer - older) / older * 100.0
        if yoy < worst:
            worst = yoy
    return round(worst, 1)


def raw_financial_quality_jp(yd, info, bank=False):
    """ROE・増収率(売上高CAGR)・EPS成長率(CAGR)・利益の安定度(純利益の最大下落率)。
    bank=True（銀行業）のときは、経費率（営業経費÷総収益）と貸出金の成長率（Net Loan のCAGR）も足す（financial_quality_jp.json の bank_extra）。"""
    isr = yd.get("is_rows") or {}
    rev = row(isr, "Total Revenue", "Operating Revenue") or []
    ni = row(isr, "Net Income", "Net Income Common Stockholders",
            "Net Income Continuous Operations") or []
    eps = row(isr, "Basic EPS", "Diluted EPS") or []
    roe = info.get("returnOnEquity")
    out = {
        "roe": (roe * 100.0 if is_num(roe) else None),
        "rev_growth": cagr_of(rev),
        "eps_growth": cagr_of(eps),
        "profit_stability": worst_yoy_decline_pct(ni),
    }
    if bank:
        opx = row(isr, "Operating Expense") or []
        loan = row(yd.get("bs_rows") or {}, "Net Loan") or []
        o0 = opx[0] if opx and is_num(opx[0]) else None
        r0 = rev[0] if rev and is_num(rev[0]) and rev[0] > 0 else None
        out["cost_ratio"] = (abs(o0) / r0 * 100.0) if (o0 is not None and r0) else None
        out["loan_growth"] = cagr_of(loan) if len([x for x in loan if is_num(x)]) >= 3 else None
        out["_bank"] = True
    return out


def financial_quality_score_jp(raw_vals):
    """raw_vals: {"roe":%, "rev_growth":%, "eps_growth":%, "profit_stability":%}（Noneも可）。
    financial_quality_jp.json の均等ウェイトで合成。
    返り値: (score 0..110|None, {key: (raw, score)})"""
    cfg = load_fq_cfg_jp()
    rules, w, fill = cfg["rules"], cfg["weights"], cfg.get("missing_fill", 60)
    if raw_vals.get("_bank") and cfg.get("bank_extra"):          # 銀行業だけ指標を足す（保険・証券は従来の4指標）
        rules = {**rules, **cfg["bank_extra"]["rules"]}
        w = {**w, **cfg["bank_extra"]["weights"]}
    parts = {}
    num = den = 0.0
    for k, wt in w.items():
        v = raw_vals.get(k)
        s = score_metric(k, v, rules.get(k))
        parts[k] = (v, s)
        num += wt * (s if is_num(s) else fill)
        den += wt
    total = round(num / den, 1) if den > 0 else None
    return total, parts


_FQ_JP_METRIC_LABELS = {
    "roe": "ROE（自己資本利益率）",
    "rev_growth": "増収率（売上高CAGR）",
    "eps_growth": "EPS成長率（CAGR）",
    "profit_stability": "利益の安定度（純利益の最大下落率）",
    "cost_ratio": "経費率（営業経費÷総収益。低いほど良い）",
    "loan_growth": "貸出金の成長率（CAGR）",
}


def _financial_quality_html_jp(fq_score, fq_parts):
    rows = []
    for k, label in _FQ_JP_METRIC_LABELS.items():
        if k not in (fq_parts or {}):
            continue                       # 銀行業だけの指標（経費率・貸出金の成長率）は、銀行以外では出さない
        raw, sc = (fq_parts or {}).get(k, (None, None))
        raw_s = f"{raw:.1f}%" if is_num(raw) else "―"
        sc_s = f"{sc:.0f} / 110" if is_num(sc) else "―"
        rows.append(f'<div class="plain"><span class="mn">{label}</span>'
                    f'<span class="mv2">{raw_s}（点数 {sc_s}）</span></div>')
    note = ('<p class="rule">銀行・保険・証券は業績・財務・キャッシュフローの構造がバランスシートの'
            '性質上ほかの業種と根本的に異なり採点できないため、代わりにROE・増収率・EPS成長率・'
            + ('利益の安定度・経費率・貸出金の成長率の6指標' if "cost_ratio" in (fq_parts or {}) else '利益の安定度')
            + 'を均等ウェイトで合成した品質スコアを使用しています。「配当の持続力」と'
            '合わせて銘柄選定スコアを算出します。'
            + ('貸倒費用・不良債権・自己資本比率の規制値（CET1）はYahoo Financeで取れないため、決算短信で確認してください。'
               if "cost_ratio" in (fq_parts or {}) else '') + '</p>')
    return (f'<div class="domhead"><b>金融品質</b> {bar(fq_score)}</div>'
            f'<div class="plain" style="grid-template-columns:1fr">{note}</div>' + "".join(rows))


def _financial_quality_md_jp(fq_score, fq_parts):
    lines = [f"### 金融品質（{fq_score:.0f} / 110）" if is_num(fq_score) else "### 金融品質（―）",
             "業績・財務・CFの代役として、ROE・増収率・EPS成長率・利益の安定度を均等ウェイトで合成。", ""]
    for k, label in _FQ_JP_METRIC_LABELS.items():
        if k not in (fq_parts or {}):
            continue
        raw, sc = (fq_parts or {}).get(k, (None, None))
        raw_s = f"{raw:.1f}%" if is_num(raw) else "―"
        sc_s = f"{sc:.0f}/110" if is_num(sc) else "―"
        lines.append(f"- {label}：{raw_s}（点数 {sc_s}）")
    return "\n".join(lines) + "\n"


def portfolio_data(yd):
    """ポートフォリオ機能用に持ち出す軽量データ：
    prices = [[日付, 終値], ...]（直近10年・日次）／divs = [[権利落ち日, 1株配当], ...]。
    site/portfolio_data/<code>.json として銘柄ごとに書き出す想定（保有銘柄だけを
    クライアント側で都度フェッチするので ranking.json 等は肥大化させない）。"""
    prices = []
    hd = yd.get("hist_d")
    if hd is not None and not getattr(hd, "empty", True):
        for idx, r in hd.iterrows():
            c = r.get("Close")
            if is_num(c):
                prices.append([idx.date().isoformat(), round(float(c), 2)])
    divs = [[d0.isoformat(), round(float(v), 4)] for d0, v in (yd.get("divs") or [])]
    return {"prices": prices, "divs": divs}


def portfolio_data_with_open(yd):
    """配当株ツール専用。portfolio_data() に始値 opens を足したもの。
    opens は prices と同じ並び・同じ長さ（欠損は None）。portfolio_data() は10年保有側
    （analyze_long.py）も共有しているため、そちらは変更せずこの別関数を使う。"""
    prices, opens = [], []
    hd = yd.get("hist_d")
    if hd is not None and not getattr(hd, "empty", True):
        for idx, r in hd.iterrows():
            c = r.get("Close")
            if is_num(c):
                prices.append([idx.date().isoformat(), round(float(c), 2)])
                o = r.get("Open")
                opens.append(round(float(o), 2) if is_num(o) else None)
    divs = [[d0.isoformat(), round(float(v), 4)] for d0, v in (yd.get("divs") or [])]
    return {"prices": prices, "opens": opens, "divs": divs}


# ====================================================================
# 指標の計算
# ====================================================================
def annual_dps_from_divs(divs, fye_month=3, drop_in_progress=False):
    """ex-date 実額を会計年度でまとめる。JP は 4月始まりが既定。
    返り値: [(fy:int, dps:float, n_pay:int)]（古い順、直近の未完了年は除外）。
    drop_in_progress=True のときは、今日をふくむ会計年度（まだ終わっていない年）の合計が前年の
    通期より少ないとき（＝減配に見えてしまうとき）に、その年を除く。年1回払いの会社が中間配当を
    新設した直後などに、支払回数だけでは「完了した年」と誤判定され、通期の配当と比べて減配に見える
    （連続非減配が0年になる）のを防ぐ。前年以上のときは除かない（途中でも増配が確認できているため）。
    既定はFalse（10年保有ツール analyze_long など、従来の計算を前提にする呼び出しは変えない）。"""
    if not divs:
        return []
    cutoff = (fye_month % 12) + 1  # 3月決算→4
    buckets = {}
    for dd, v in divs:
        fy = dd.year if dd.month >= cutoff else dd.year - 1
        buckets.setdefault(fy, []).append((dd, v))
    items = sorted(buckets.items())
    if not items:
        return []
    # 直近年の完了判定：過去3年の支払回数の中央値以上あれば完了とみなす
    counts = [len(v) for _, v in items]
    prior = counts[:-1][-3:] or counts
    prior_sorted = sorted(prior)
    med = prior_sorted[len(prior_sorted) // 2]
    out = []
    for i, (fy, lst) in enumerate(items):
        n = len(lst)
        if i == len(items) - 1 and n < max(1, med):
            continue  # 未完了年は捨てる
        out.append((fy, round(sum(x[1] for x in lst), 4), n))
    if drop_in_progress and out:
        today = dt.date.today()
        cur_fy = today.year if today.month >= cutoff else today.year - 1
        # 今期の途中の年は、前年の通期より少なく見えるとき（＝減配に見えてしまうとき）だけ除く。
        # 前年以上なら、そのまま使う（途中でも増配が確認できているため）。
        if out[-1][0] == cur_fy and len(out) >= 2 and out[-1][1] < out[-2][1]:
            out.pop()
    return out


def clean_dps_series(yf_fy):
    """会計年度DPS列から、支払回数が異常に多い年（特殊配当で金額が膨らむ）を
    落として連続増配カウントを安定させる。返り値: [(fy, dps)]（古い順）。"""
    if not yf_fy:
        return []
    counts = [n for _, _, n in yf_fy]
    mode = max(set(counts), key=counts.count)
    return [(fy, v) for fy, v, n in yf_fy if n <= mode]


def clean_dps_series_persistent(yf_fy, notes=None, override=None):
    """clean_dps_series の改良版（配当株の日本株の generate() だけが使う）。支払回数が最頻値を超える年を、
    ①前後の年も同じ回数以上なら「払い方が変わった（年1回→年2回など）」とみなして残す、
    ②孤立していても、前年の1.3倍以内なら（回数が増えただけで金額は急増していない）残す、
    ③それ以外（孤立していて金額が急増＝記念配当・特別配当の疑い）は、従来どおり落とす。
    従来の clean_dps_series は、払い方を変えた会社の最近の年をすべて落とし、連続増配などが短く出ていた。
    ②は判定に迷う年なので、③の落とした年とあわせて notes（[{"fy","kind","n","v"}]）に記録する（個別レポートの注記用）。
    kind: "kept_isolated"＝②で残した／"dropped_special"＝③で落とした／"forced_regular"・"forced_special"＝手動の上書き。
    override（dps_overrides.json のその銘柄の分）: {"special":[落とす年度],"regular":[残す年度]}。IR BANKの備考欄・
    決算短信で確認した誤判定だけをここで直す。返り値: [(fy, dps)]（古い順）。"""
    if not yf_fy:
        return []
    ov_sp = set((override or {}).get("special") or [])
    ov_rg = set((override or {}).get("regular") or [])
    counts = [n for _, _, n in yf_fy]
    mode = max(set(counts), key=counts.count)
    out = []
    for i, (fy, v, n) in enumerate(yf_fy):
        def note(kind):
            if notes is not None:
                notes.append({"fy": fy, "kind": kind, "n": n, "v": v, "mode": mode})
        if fy in ov_sp:
            note("forced_special")
            continue
        if fy in ov_rg:
            note("forced_regular")
            out.append((fy, v))
            continue
        if n <= mode:
            out.append((fy, v))
            continue
        pn = yf_fy[i - 1][2] if i > 0 else None
        nn = yf_fy[i + 1][2] if i + 1 < len(yf_fy) else None
        if (pn is not None and pn >= n) or (nn is not None and nn >= n):
            out.append((fy, v))
            continue
        pv = yf_fy[i - 1][1] if i > 0 else None
        if pv and v <= pv * 1.3:
            note("kept_isolated")
            out.append((fy, v))
        else:
            note("dropped_special")
    return out


def load_dps_overrides():
    """dps_overrides.json（銘柄ごとの手動上書き）。無い・壊れているときは空。"""
    try:
        d = load_json("dps_overrides.json")
    except Exception:
        return {}
    return {k: v for k, v in d.items() if not k.startswith("_") and isinstance(v, dict)}


def load_fin_overrides():
    """fin_overrides.json（財務データの自動チェックで外した銘柄の、手動確認の結果）。無い・壊れているときは空。
    {コード: {"per"|"pbr"|"eps": {"status": "ok"|"error"|"unclear", "note": 説明, "date": 確認日}}}
      ok＝IR BANK・決算短信で、Yahooの値が正しいと確認（自動チェックの誤検出）→ 外さない（採点に使う）
      error＝Yahooの値が誤りと確認 → 外したまま。手動欄に『確認済み』と明記する
      unclear＝確認したが判定できなかった → 外したまま。手動欄に『確認したが判定できず』と明記
    fy（任意・確認した時点のYahooの最新の決算期の西暦）：Yahooの最新の決算期がこの年と違う（新しい決算が出た）と、その確認は期限切れとして無視する（build_metrics）。"""
    try:
        d = load_json("fin_overrides.json")
    except Exception:
        return {}
    return {k: v for k, v in d.items() if not k.startswith("_") and isinstance(v, dict)}


def _confirm_fin(item, fo):
    """手動欄の項目に、手動確認の結果（fin_overrides.json）を書き足す。error／unclear のときだけ。"""
    st = (fo or {}).get("status")
    if st not in ("error", "unclear"):
        return
    head = "【確認済み】" if st == "error" else "【確認したが判定できず】"
    item["why"] = f"{head}{fo.get('note', '')}（{fo.get('date', '')}）。" + item["why"]
    item["how"] = ("IR BANK・決算短信で確認済み。Yahooの値が直るまで「―」のままにします（直ったかは夜間更新で自動判定）"
                   if st == "error" else "IR BANK・決算短信を確認しましたが、どちらが正しいか判定できませんでした。引き続き「―」にしています")
    item["confirmed"] = st


def dps_notes_text(notes, last_fy):
    """clean_dps_series_persistent の notes から、個別レポート用の注記（直近12年度ぶん）を作る。無ければ None。"""
    items = [x for x in (notes or []) if x["fy"] >= last_fy - 11]
    if not items:
        return None
    parts = []
    for x in items:
        y, n, v = x["fy"], x["n"], x["v"]
        if x["kind"] == "kept_isolated":
            parts.append(f"{y}年度：支払いが{n}回に増えました（通常{x['mode']}回）。払い方の変更とみなして計算に含めています"
                         "（普通配当に記念配当などが加わっている場合は、連続増配が実際より長く出ることがあります）")
        elif x["kind"] == "dropped_special":
            parts.append(f"{y}年度：支払いが{n}回で金額が急増（{_fmt_dps(v)}円）。記念配当・特別配当の可能性があるため、"
                         "連続増配などの計算から除いています")
        elif x["kind"] == "forced_special":
            parts.append(f"{y}年度：記念配当・特別配当を含むと確認したため、連続増配などの計算から除いています（手動確認）")
        elif x["kind"] == "forced_regular":
            parts.append(f"{y}年度：普通配当と確認したため、連続増配などの計算に含めています（手動確認）")
    return "／".join(parts)


def review_items_dps(notes, last_fy, code):
    """「手動で調べる必要がある銘柄」欄用の項目（配当の年別データ）。notes は clean_dps_series_persistent の記録。
    手動で確認済み（dps_overrides.json に登録済み）の年は含めない。
    返り値: [{"k","where","why","how"}]（where＝どこが怪しいか／how＝改善方法）"""
    out = []
    for x in notes or []:
        if x["fy"] < last_fy - 11 or x["kind"] not in ("kept_isolated", "dropped_special"):
            continue
        y, n, v = x["fy"], x["n"], x["v"]
        where = f"{y}年度の年間配当（{n}回払い・{_fmt_dps(v)}円）"
        if x["kind"] == "dropped_special":
            why = (f"通常は年{x['mode']}回払いなのに{n}回払いで、前年から金額も急に増えています。記念配当・特別配当の可能性があるため、"
                   "連続増配などの計算から除いています。普通配当だった場合は、連続増配が実際より短く出ます")
        else:
            why = (f"通常は年{x['mode']}回払いなのに{n}回払いです。払い方の変更とみなして計算に含めています。"
                   "記念配当・特別配当だった場合は、連続増配が実際より長く出ます")
        how = (f"IR BANK（irbank.net/{code}/dividend）の備考欄か決算短信で、{y}年度の配当に記念・特別配当が含まれるかを確認し、"
               "dps_overrides.json に登録（含まれる→special／普通配当→regular）")
        out.append({"k": "dps", "where": where, "why": why, "how": how,
                    "keys": ["streak_up", "streak_flat", "dgr5"], "names": ["配当の年別データの整理（注記）"]})
    return out


def _fmt_dps(v, usd=False):
    t = f"{v:,.2f}".rstrip("0").rstrip(".")
    return f"${t}" if usd else t


def fix_split_day_dividends(divs, splits):
    """株式分割と同じ日（権利落ち日）の配当が、Yahooで分割後の株数に調整されないまま残る問題を補正する。
    divs: [(ex-date, 1株配当)]、splits: [(分割日, 分割比率)]（1株→5株なら5.0）。
    その配当を直前の配当と比べ、比率が『調整済みなら1倍前後・未調整なら分割比率前後』のうち、
    分割比率のほうに近い（かつ0.5〜2倍の範囲内）ときだけ、分割比率で割る（すでに調整済みなら何もしない）。
    比率が2倍未満と0.5倍超の分割（1.5分割など）は、判定があいまいなので扱わない。
    戻り値: (補正後のdivs, [(ex-date, 補正前, 補正後, 比率)])。"""
    divs = sorted(divs or [])
    fixes = []
    out = list(divs)
    for sd, r in splits or []:
        if not is_num(r) or r <= 0 or (0.5 < r < 2.0):
            continue
        for i, (d0, v) in enumerate(out):
            if d0 != sd or i == 0:
                continue
            prev = out[i - 1][1]
            if not (is_num(prev) and prev > 0 and is_num(v) and v > 0):
                continue
            obs = v / prev
            if not (0.5 * r <= obs <= 2.0 * r):
                continue
            if abs(math.log(obs / r)) < abs(math.log(obs)):       # 1倍より分割比率に近い＝未調整
                new = round(v / r, 4)
                fixes.append((d0, v, new, r))
                out[i] = (d0, new)
    return out, fixes


def apply_split_day_fix(yd, years=2):
    """診断用に取得した yd["divs"]（と、それを合計しただけの info["dividendRate"]）に、
    fix_split_day_dividends の補正をかける（配当側の generate() / generate_us() だけが呼ぶ。
    fetch_yf 自体は変えない＝10年保有ツールの取得・計算には影響しない）。補正した内容は yd["div_fix"] に残す。
    分割履歴を取れない・補正対象が無いときは、何も変えない。"""
    yd["div_fix"] = []
    try:
        cut = TODAY - dt.timedelta(days=365 * years)
        if yd.get("splits") is not None:        # 取得時に一緒に取った分割履歴があれば、それを使う（Yahooへ取りに行かない）
            splits = [(d0, v) for d0, v in yd["splits"] if d0 >= cut]
        else:
            tk = yf.Ticker(yd["ticker"])
            sp = tk.splits
            splits = [(i.date(), float(v)) for i, v in sp.items() if i.date() >= cut and is_num(float(v))]
        if not splits or not yd.get("divs"):
            return yd
        raw = list(yd["divs"])
        new, fixes = fix_split_day_dividends(raw, splits)
        if not fixes:
            return yd
        yd["divs"] = new
        yd["div_fix"] = fixes
        info = yd.get("info") or {}
        dr = info.get("dividendRate")
        raw12 = sum(v for d0, v in raw if (TODAY - d0).days <= 366)
        new12 = sum(v for d0, v in new if (TODAY - d0).days <= 366)
        if is_num(dr) and raw12 > 0 and abs(dr - raw12) / raw12 < 0.03:
            # YahooのdividendRateが、未調整の配当を合計しただけの値のとき（豊田合成：102.6）は、補正後の直近12か月に置き換える
            info["dividendRate"] = round(new12, 4)
        elif is_num(dr) and new12 > 0:
            # 会社予想（分割前の株数ベース）のまま残っているとき（アカツキ：予想120円に対し、補正後の直近12か月は40円）は、
            # 分割比率で割る。分割比率3倍以上で、補正後の直近12か月の0.7〜1.5×比率の範囲に入るときだけ（2分割は増配との区別がつかないので除く）。
            r = max(f[3] for f in fixes)
            q = dr / new12
            if r >= 3 and 0.7 * r <= q <= 1.5 * r:
                info["dividendRate"] = round(dr / r, 4)
    except Exception:
        yd["div_fix"] = []
    return yd


def split_fix_rows(yd):
    """補正した配当を、報告書の参考欄に出す行（補正が無ければ空）。"""
    fx = yd.get("div_fix") or []
    if not fx:
        return []
    txt = "／".join(f"{d0.isoformat()}の配当 {_fmt_dps(v)}→{_fmt_dps(n)}（分割比率{r:g}倍で換算）" for d0, v, n, r in fx)
    return [{"name": "配当データの補正（株式分割）", "v": None, "disp": txt,
             "ref": "株式分割と同じ日の配当が、取得元で分割後の株数に調整されていなかったため、分割比率で割って換算しました。"
                    "取得元が修正されれば、この補正は自動的に行われなくなります", "key": None}]


def dividend_cut_rows(seq, usd=False, special_prev=None, unit_word="年度", max_show=10, basis_note=""):
    """過去の減配の一覧を、M["参考"]に足せる「行」の形で返す（表示専用・採点には使わない）。
    seq: [(年, 1株配当)]（古い順）。前年より0.5%を超えて下がった年をすべて拾う（連続非減配年数と同じ基準）。
    special_prev(i): seq[i] の年に、突出した支払い（通常の1.8倍超）があったか（記念・特別配当の疑い）。
    『前年が特別・記念配当で膨らみ、通常の額に戻っただけ』の可能性がある下げは、減配とは別の行に分ける。
    戻り値: [row, ...]（減配も特別配当の反動もなければ空）。"""
    cuts, specials = [], []
    for i in range(1, len(seq)):
        y, cur = seq[i]
        prev = seq[i - 1][1]
        if not (is_num(prev) and is_num(cur) and prev > 0) or cur >= prev * 0.995:
            continue
        if max(prev, cur) < 0.1:      # 古い年の端数（分割調整後の極小値）は拾わない
            continue
        pct = (cur / prev - 1) * 100
        sp = bool(special_prev and special_prev(i - 1))
        if not sp and i >= 2:         # 1年だけ上がって、元の水準（±5%）に戻った形
            b = seq[i - 2][1]
            sp = is_num(b) and b > 0 and abs(cur / b - 1) <= 0.05 and prev >= b * 1.05
        txt = f"{y}{unit_word} {_fmt_dps(prev, usd)}→{_fmt_dps(cur, usd)}{'' if usd else '円'}（{pct:+.1f}%"
        if pct <= -80:
            txt += "・株式併合や事業分離の影響の可能性"
        txt += "）"
        (specials if sp else cuts).append(txt)
    rows = []
    span = f"{seq[0][0]}〜{seq[-1][0]}{unit_word}" if seq else ""

    def lst(items):
        items = items[::-1]           # 新しい順
        t = "／".join(items[:max_show])
        return t + (f"／ほか{len(items) - max_show}件" if len(items) > max_show else "")

    if cuts:
        rows.append({"name": "過去の減配の記録（一覧）", "v": None, "disp": f"{len(cuts)}件：" + lst(cuts),
                     "ref": f"確認できた範囲（{span}）で、前年より0.5%を超えて下がった年。新しい順。{basis_note}参考表示（採点には使いません）。"
                            "古い年のデータは、株式併合・分割・事業分離などの影響で、本物でない下げが混ざることがあります",
                     "key": None})
    if specials:
        rows.append({"name": "特別・記念配当の反動の可能性（減配とは限らない）", "v": None,
                     "disp": f"{len(specials)}件：" + lst(specials),
                     "ref": "前の年に特別・記念配当が乗って膨らみ、通常の額に戻っただけの可能性がある下げ"
                            "（前年に通常の1.8倍超の支払いがある、または1年だけ上がって元の水準に戻った形）。"
                            "会社の発表（決算短信・配当予想の修正）で内訳を確認してください",
                     "key": None})
    return rows


def dividend_special_checker(divs, fye_month, series):
    """series（[(会計年度, 配当)]）に対応する special_prev(i) を作る。会計年度ごとの支払いのうち、
    最大の1回が、前後の年（-2〜+1年）の通常の支払いの中央値の1.8倍を超えていれば True。"""
    cutoff = (fye_month % 12) + 1
    by = {}
    for dd, v in divs or []:
        fy = dd.year if dd.month >= cutoff else dd.year - 1
        by.setdefault(fy, []).append(v)

    def chk(i):
        fy = series[i][0]
        mine = by.get(fy) or []
        others = [v for k in (fy - 2, fy - 1, fy + 1) for v in by.get(k, [])]
        if not mine or len(others) < 2:
            return False
        srt = sorted(others)
        med = srt[len(srt) // 2]
        return med > 0 and max(mine) > med * 1.8
    return chk


def _one_streak(vals, strict):
    s = 0
    for i in range(len(vals) - 1, 0, -1):
        cur, prev = vals[i], vals[i - 1]
        if not strict:
            # 連続非減配は保守的に：一度でも下げたら終了（ゆらぎ補修しない）
            if cur >= prev * 0.995:
                s += 1
                continue
            break
        # 連続増配（strict）：増配なら継続、横ばいは終了
        if cur > prev * 1.005:
            s += 1
            continue
        if cur >= prev * 0.995:
            break
        # ディップ。分割調整のゆらぎ（浅い＝−13%以内・1〜2年で元水準へ回復）なら橋渡し
        shallow = cur >= prev * 0.87
        recovered = any(vals[j] >= prev * 0.98 for j in range(i + 1, min(i + 3, len(vals))))
        if shallow and recovered:
            s += 1
            continue
        break                                         # 本物の減配
    return s


def find_last_cut(dps_series):
    """(fy, dps) oldest→newest から、直近の実質減配（0.5%超の下げ）があった会計年度を
    返す（無ければNone）。streak_flat と同じ判定ロジックを使い、その裏にある
    『いつ最後に減配したか』を可視化するための関数。"""
    if not dps_series or len(dps_series) < 2:
        return None
    vals = [v for _, v in dps_series]
    fys = [fy for fy, _ in dps_series]
    for i in range(len(vals) - 1, 0, -1):
        if vals[i] >= vals[i - 1] * 0.995:
            continue
        return fys[i]
    return None


def dividend_streaks(vals):
    """oldest→newest の DPS 列から (連続増配年数, 連続非減配年数)。
    連続増配は分割調整のゆらぎを橋渡しするが、連続非減配は一度の下げで途切れる
    （＝「無減配」の主張は保守的に、実際の記録より短く出ることがある）。"""
    if len(vals) < 3:
        return None, None
    return _one_streak(vals, True), _one_streak(vals, False)


def yearly_price_mean(hist_m):
    """月足から暦年ごとの平均終値。{year: mean_close}"""
    res = {}
    if hist_m is None or getattr(hist_m, "empty", True):
        return res
    tmp = {}
    for idx, r in hist_m.iterrows():
        c = r.get("Close")
        if c is None or (isinstance(c, float) and math.isnan(c)):
            continue
        tmp.setdefault(idx.year, []).append(float(c))
    for y, xs in tmp.items():
        res[y] = sum(xs) / len(xs)
    return res


def fiscal_yield_history(actual, hist_d, splits=None, today=None, n_years=6, divs=None):
    """配当利回りの決算期ごとの履歴（みんかぶ方式）。
    各決算期の利回り ＝ その決算期の年間配当（actual。Yahoo!ファイナンス日本の『年間配当（調整後）』）
                       ÷ その決算期（決算月の翌月1日〜決算月末の12か月）の日次終値の単純平均。
    actual: [(決算年月 'YYYYMM', 年間配当), ...]。hist_d: 日足（Close列）。splits: [(日付, 分割比率)]（あれば）。
    株価が分割後の基準に直っていない銘柄（分割の前後で終値が分割比率ぶん段差になる）は、分割前の終値を比率で割って直す。
    直し方を判定できない分割があるときは None（呼び出し側は従来の暦年方式に戻す）。
    divs: [(権利落ち日, 1株配当), ...]（yfinance）。あれば、その決算期に権利落ちした配当の合計と actual が3%以内で
    一致する決算期だけ使う（分割・分離上場などの調整が両者でずれた期を除く。実測では約98%が一致）。
    戻り値: [(決算期の西暦, 利回り%), ...]（古い順。直近 n_years 期まで。3期未満なら None）。"""
    import pandas as pd
    if not actual or hist_d is None or getattr(hist_d, "empty", True) or "Close" not in hist_d:
        return None
    today = today or TODAY
    close = hist_d["Close"].dropna().astype(float)
    if len(close) < 200:
        return None
    if getattr(close.index, "tz", None) is not None:
        close.index = close.index.tz_localize(None)
    close = close[close > 0]
    if splits:
        import div_yield_avg as _dya
        empty = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
        for d0, r in sorted(splits):
            try:
                ratio = float(r)
                if not (ratio > 0) or ratio == 1.0:
                    continue
                ts = pd.Timestamp(d0)
                if ts.tzinfo is not None:
                    ts = ts.tz_localize(None)
                if ts <= close.index[0] or ts >= close.index[-1]:
                    continue
                pu, _du = _dya._diag_one(close, empty, ts, ratio)
            except Exception:
                return None
            if pu is None:
                return None            # 株価が分割に合わせて直っているか判定できない
            if pu:
                close = close.copy()
                close[close.index < ts] = close[close.index < ts] / ratio
    out = []
    today_ts = pd.Timestamp(today)
    for settle, dps in actual:
        try:
            y, m = int(settle[:4]), int(settle[4:6])
            end = pd.Timestamp(year=y, month=m, day=1) + pd.offsets.MonthEnd(0)
        except Exception:
            continue
        if end >= today_ts or not is_num(dps) or dps <= 0:
            continue
        start = end - pd.DateOffset(years=1) + pd.Timedelta(days=1)
        w = close[start:end]
        if len(w) < 200:
            continue
        if divs:
            yfs = sum(v for d0, v in divs if start.date() <= d0 <= end.date())
            if not (yfs > 0 and abs(yfs / dps - 1) <= 0.03):
                continue
        avg = float(w.mean())
        if avg > 0:
            out.append((y, dps / avg * 100))
    out.sort()
    out = out[-n_years:]
    return out if len(out) >= 3 else None


def calc_technicals(hist_d):
    out = {"rsi": None, "macd_state": None, "stoch_state": None, "rsi_score": None}
    if hist_d is None or getattr(hist_d, "empty", True) or len(hist_d) < 40:
        return out
    close = hist_d["Close"].astype(float)
    low = hist_d["Low"].astype(float)
    high = hist_d["High"].astype(float)

    delta = close.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, math.nan)
    rsi = 100 - 100 / (1 + rs)
    rv = rsi.dropna()
    if len(rv):
        out["rsi"] = float(rv.iloc[-1])

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()
    if len(macd.dropna()) > 2:
        m, s = float(macd.iloc[-1]), float(signal.iloc[-1])
        mp, sp = float(macd.iloc[-2]), float(signal.iloc[-2])
        if m > s and mp <= sp:
            out["macd_state"] = "ゴールデンクロス直後（上向き転換）"
        elif m < s and mp >= sp:
            out["macd_state"] = "デッドクロス直後（下向き転換）"
        elif m > s:
            out["macd_state"] = "シグナル上（上向き継続）"
        else:
            out["macd_state"] = "シグナル下（下向き継続）"

    low14 = low.rolling(14).min()
    high14 = high.rolling(14).max()
    fastk = 100 * (close - low14) / (high14 - low14).replace(0, math.nan)
    slowk = fastk.rolling(3).mean()
    slowd = slowk.rolling(3).mean()
    kv = slowk.dropna()
    if len(kv):
        k = float(kv.iloc[-1])
        dd = float(slowd.dropna().iloc[-1]) if len(slowd.dropna()) else None
        zone = "買われすぎ（80超）" if k >= 80 else "売られすぎ（20未満）" if k <= 20 else "中立ゾーン"
        cross = ""
        if dd is not None and len(slowk.dropna()) > 1:
            kp = float(slowk.dropna().iloc[-2])
            dp = float(slowd.dropna().iloc[-2]) if len(slowd.dropna()) > 1 else dd
            if kp <= dp and k > dd:
                cross = "・%K が %D を上抜け" if k > dd else ""
            elif kp >= dp and k < dd:
                cross = "・%K が %D を下抜け"
        out["stoch_state"] = f"%K={k:.0f} {zone}{cross}"

    r = out["rsi"]
    if r is not None:
        out["rsi_score"] = 100 if r < 30 else 80 if r < 45 else 60 if r < 60 else 40 if r < 70 else 20
    return out


# 配当性向（純利益ベース）の求め方（配当株の日本株 generate() だけが使う。10年保有側は既定の "yahoo" のまま＝従来どおり）。
#   "annual" … 直近の決算期の「1株配当 ÷ その期の1株利益」（決算短信・IR BANK と同じ基準）。純損失の期は「赤字」とし、
#              数値は出さず採点しない。決算期の値が出せない銘柄は「―」（採点から外す）。
#   "yahoo"  … 従来：Yahoo Finance の payoutRatio（直近12ヶ月ベース）。EPSの取得が不正確な銘柄で
#              数百〜数千％になることがあった。比較検証用に残している。
PAYOUT_BASIS = "annual"

# 連続増配などに使う年別配当の「支払回数での整理」の方式（配当株の日本株 generate() だけが使う。10年保有側・米国株は既定の "legacy"＝従来どおり）。
#   "persistent" … clean_dps_series_persistent（払い方の変更は残し、特殊配当の疑いだけ落とす）
#   "legacy"     … clean_dps_series（比較検証用に残している）
DPS_CLEAN = "persistent"

# 財務データ（Yahoo Finance）の不備を自動で見つけ、PER・PBR・EPS成長率を「―」にして採点から外す（配当株の日本株 generate() だけ。
# 10年保有側・米国株は既定の False＝従来どおり）。置き換えはしない（どちらが正しいか機械では決められない銘柄があるため）。
#   R1 PER … Yahoo の PER と「直近4四半期の純利益から求めたPER（株価×発行済株式数÷4四半期の純利益）」の比が 0.5〜2倍を外れたら外す。
#            （IR BANKの四半期データで照合：正しい値は0.7〜1.3倍、誤りは19倍以上。四半期が4期そろわない・純利益がマイナスの銘柄は判定しない）
#   R2 PBR … Yahoo の PBR と「株価÷(純資産÷発行済株式数)」の比が 0.6〜1.6 を外れたら外す。
#   R3 EPS推移 … 最新期の1株利益が「前の年と同じ値」「純利益÷平均株式数と食い違う」「純利益の行がずれている」のとき、EPS成長率を外す。
# 【2026-11-06 見直し】IR BANK・10年保有側セッションの照合で、誤検出（Yahooの値が正しいのに外す）が見つかったため、次を足した：
#   R1 … 直近4四半期の日付が連続していない（417Aの新規上場直後など）ときは判定しない。
#   R2 … 決算期末の古い純資産で外れたときは、直近四半期の貸借対照表の純資産で再確認し、整合すれば外さない（サッポロ・グローリー）。
#   R3 … 最新期の純利益が欠損／純利益の行がEPSの行と1年分入れ替わっている（SOMPO）／平均株式数が発行済株式数と大きく食い違う（クレディセゾン）ときは、
#        純利益から求め直す判定（mismatch・shift）をしない。「前の年と同じ値」（stale）は、照合で5/5が本当の不備だったので、そのまま。
FIN_GUARD = True

# 【業種内偏差値】選定スコアが、同じ業種の中でどの位置か（表示専用。採点・軍・業種級・10年保有側には一切影響しない）。
# 業種ごとに選定スコアの中央値が違う（鉄鋼86.5〜情報・通信100.5）ため、業種をまたいで見るための目安として併記する。偏差値50＝その業種の平均。
# 母集団（配当株ランキングの対象銘柄）の分布から rank.py が site/sector_score_stats.json を書き出し、個別レポートは前回の書き出しを読む（1日遅れ）。
# 業種の銘柄数が SEL_DEV_MIN_N 未満のときは、その業種が属するグループ（rank.py の14グループ）の分布で出す（それも不足なら出さない）。
SEL_DEV_MIN_N = 10


def build_score_stats(rows):
    """rows: {"sel", "sector", "group"} を持つ辞書のリスト。業種別・グループ別の選定スコアの分布（件数・平均・標準偏差・昇順のスコア）。"""
    secs, grps, s2g = {}, {}, {}
    for r in rows:
        v = r.get("sel")
        if not is_num(v):
            continue
        secs.setdefault(r.get("sector"), []).append(v)
        grps.setdefault(r.get("group"), []).append(v)
        s2g[r.get("sector")] = r.get("group")

    def st(vs):
        n = len(vs)
        m = sum(vs) / n
        sd = (sum((x - m) ** 2 for x in vs) / n) ** 0.5
        return {"n": n, "mean": round(m, 2), "std": round(sd, 2), "scores": sorted(round(x, 1) for x in vs)}
    return {"asof": dt.date.today().isoformat(), "min_n": SEL_DEV_MIN_N,
            "sectors": {k: st(v) for k, v in secs.items() if k},
            "groups": {k: st(v) for k, v in grps.items() if k}, "sector_to_group": s2g}


def calc_sel_dev(sel, sector, group, stats):
    """選定スコア sel の、業種（足りなければグループ）内の偏差値（50＋10×(sel−平均)÷標準偏差）と順位。出せなければ None。"""
    if not is_num(sel) or not stats:
        return None
    for basis, key, pool in (("業種", sector, stats.get("sectors") or {}), ("グループ", group, stats.get("groups") or {})):
        t = pool.get(key) if key else None
        if t and t.get("n", 0) >= SEL_DEV_MIN_N and t.get("std", 0) > 0:
            dev = 50.0 + 10.0 * (sel - t["mean"]) / t["std"]
            rank = 1 + sum(1 for x in t["scores"] if x > round(sel, 1) + 1e-9)
            return {"dev": int(round(dev)), "rank": rank, "n": t["n"], "basis": basis, "name": key}
    return None


_SCORE_STATS_CACHE = {}


def load_score_stats():
    if "d" not in _SCORE_STATS_CACHE:
        try:
            _SCORE_STATS_CACHE["d"] = json.load(open(os.path.join(HERE, "site", "sector_score_stats.json"), encoding="utf-8"))
        except Exception:
            _SCORE_STATS_CACHE["d"] = None
    return _SCORE_STATS_CACHE["d"]


def _sel_dev_html(d):
    if not d:
        return ""
    return ('<div class="devline" title="選定スコアが、同じ業種（銘柄数が少ない業種はグループ）の中でどの位置かの目安。偏差値50＝その業種の平均。採点には使っていません。">'
            f'{d["basis"]}内偏差値 <b>{d["dev"]}</b>（{html.escape(str(d["name"]))} {d["n"]}銘柄中 {d["rank"]}位）</div>')


# リース・信販など（東証33業種の「その他金融業」）は、営業CFにリース資産・貸付債権の積み増しが含まれるため、成長するほど営業CFが赤字になる
# （CFグループが下限の20点に張り付き、選定スコアを約11〜13点押し下げていた）。Yahooのデータでは足し戻しも成り立たない（信販は黒字化するがリースは赤字のまま）ため、
# この業種ではキャッシュフローのグループを採点しない（銀行・保険・証券の簡易判定と同じ考え方。業績・財務は業種別のしきい値があるのでそのまま採点）。
# 【配当株の日本株 generate() だけに効く。10年保有側は score_all の既定（空）のまま＝従来どおり】
DOMAIN_EXCLUDE_JP = {"その他金融業": ("キャッシュフロー",)}


def fin_eps_problem(is_years, eps, ni_c, sh_c, so=None):
    """最新期の1株利益（Yahoo）が信頼できないときの種類を返す（無ければ None）。
    "stale"＝前の年と同じ値（更新遅れ）／"mismatch"＝純利益÷平均株式数と食い違う（符号が逆、または黒字で2割超）／
    "shift"＝1株利益×株式数が、最新期ではなく前の年の純利益と一致（年別データの並び違い）。"""
    if not eps or len(eps) < 2 or not is_num(eps[0]):
        return None
    e0, e1 = eps[0], eps[1]
    if is_num(e1) and e0 == e1:
        return "stale"
    n0 = ni_c[0] if ni_c and is_num(ni_c[0]) else None
    n1 = ni_c[1] if ni_c and len(ni_c) > 1 and is_num(ni_c[1]) else None
    s0 = sh_c[0] if sh_c and is_num(sh_c[0]) and sh_c[0] > 0 else None
    if s0 is None:
        return None
    # 純利益÷平均株式数で求め直す判定は、株式数の行が発行済株式数と大きく食い違うとき（株式分割の反映ずれなど）は信頼できないので、しない
    if is_num(so) and so > 0 and not (0.75 <= s0 / so <= 1.33):
        return None
    # 純利益の行が、EPSの行と1年分入れ替わっている（EPS×株式数が隣の年の純利益と交差して一致する）ときは、EPSは正しいので、しない
    e1_, s1_ = (eps[1] if len(eps) > 1 else None), (sh_c[1] if sh_c and len(sh_c) > 1 else None)
    if (is_num(n0) and is_num(n1) and is_num(e1_) and is_num(s1_) and n0 != 0 and n1 != 0
            and abs(e0 * s0 / n1 - 1) < 0.03 and abs(e1_ * s1_ / n0 - 1) < 0.03):
        return None
    if is_num(n0):
        ec = n0 / s0
        if (e0 > 0) != (ec > 0) or (e0 > 0 and abs(ec / e0 - 1) > 0.20):
            return "mismatch"
    if is_num(n0) and is_num(n1) and n1 != 0 and abs(e0 * s0 / n1 - 1) < 0.03 and abs(e0 * s0 / n0 - 1) >= 0.03:
        return "shift"          # 最新期の純利益が欠損（None）のときは判定しない（欠損は「ずれ」ではない）
    return None


def fin_ttm_per(yd, price):
    """直近4四半期の純利益から求めたPER（株価×発行済株式数÷4四半期の純利益）と、使った純利益。求められなければ (None, None)。"""
    qr = yd.get("q_rows") or {}
    qni = qr.get("Net Income Common Stockholders") or qr.get("Net Income")
    so = (yd.get("info") or {}).get("sharesOutstanding")
    if not qni or len(qni) < 4 or not all(is_num(x) for x in qni[:4]) or not (is_num(so) and so > 0 and is_num(price) and price > 0):
        return None, None
    # 直近4つの四半期の日付が連続していないと（新規上場直後で飛んでいる等）、足しても直近12か月にならないので判定しない
    try:
        _qd = [dt.date.fromisoformat(d) for d in (yd.get("q_dates") or [])[:4]]
        if len(_qd) < 4 or not all(75 <= (_qd[i] - _qd[i + 1]).days <= 105 for i in range(3)):
            return None, None
    except Exception:
        return None, None
    ttm = sum(qni[:4])
    if ttm <= 0:
        return None, ttm
    return price * so / ttm, ttm


def fin_quarter_pbr(code, price, shares):
    """直近四半期の貸借対照表の純資産から求めたPBR（株価÷(純資産÷発行済株式数)）。取れなければ None。
    決算期末の古い純資産だと、直近で純資産が大きく変わった会社（売却益など）を誤って「ずれ」と判定するため、外れたときの再確認にだけ使う。"""
    try:
        import io as _io, contextlib as _cl
        import yfinance as _yf
        with _cl.redirect_stdout(_io.StringIO()), _cl.redirect_stderr(_io.StringIO()):
            q = _yf.Ticker(f"{code}.T").quarterly_balance_sheet
        for k in ("Stockholders Equity", "Common Stock Equity"):
            if q is not None and not q.empty and k in q.index:
                v = q.loc[k].dropna()
                if len(v) and float(v.iloc[0]) > 0 and is_num(shares) and shares > 0 and is_num(price) and price > 0:
                    return price / (float(v.iloc[0]) / shares)
    except Exception:
        pass
    return None


def payout_split_factor(yd, info, is_years, isr, fye_month):
    """直近の決算期末より後に株式分割があり、Yahooの年次1株利益がまだ分割前の基準のとき、その分割倍率（分割前の基準に合わせる倍率）を返す。
    Yahooの配当(DPS)は分割のたびに自動で調整されるが、年次の1株利益（財務諸表）は次の決算が出るまで分割前の基準のまま残る。
    そのまま「配当÷EPS」とすると、分割倍率の分だけ配当性向が小さく出る（例：三井住友FG 2026-09-29の2:1分割で36%が19%）。
    倍率を適用するのは、次の両方に当てはまるときだけ（誤補正を避ける）：
      ①株価履歴（hist_d）に、直近の決算期末より後の株式分割が記録されている
      ②「現在の発行済株式数 ÷ 直近期の平均株式数」が、その分割倍率の0.8〜1.25倍（＝株式数が実際に分割後の基準になっている）
    価格が連続していて実際には分割されていない銘柄（株式数が変わらない）や、財務諸表の側が既に分割後に直されている銘柄には適用しない。
    返り値: (倍率, 説明文 or None)"""
    import calendar
    hd = yd.get("hist_d")
    if hd is None or getattr(hd, "empty", True) or "Stock Splits" not in getattr(hd, "columns", []) or not is_years:
        return 1.0, None
    y_last = max(is_years)
    fye = dt.date(y_last, fye_month, calendar.monthrange(y_last, fye_month)[1])
    ss = hd["Stock Splits"]
    ss = ss[ss > 0]
    f, desc = 1.0, []
    for ix, r in ss.items():
        if ix.date() > fye and r != 1:
            f *= float(r)
            desc.append(f"{ix.date().isoformat()} {r:g}:1")
    if f == 1.0:
        return 1.0, None
    sh = row(isr, "Basic Average Shares", "Diluted Average Shares")
    so = (info or {}).get("sharesOutstanding")
    if not (sh and y_last in is_years and is_years.index(y_last) < len(sh)):
        return 1.0, None
    avg = sh[is_years.index(y_last)]
    if not (is_num(so) and so > 0 and is_num(avg) and avg > 0):
        return 1.0, None
    if not (0.8 <= (so / avg) / f <= 1.25):
        return 1.0, None
    return f, "・".join(desc)


def data_asof_info(rows, stale_hours=20):
    """ランキング用：各銘柄の分析に使ったYahooデータの取得時刻（summaryの data_fetched_at）をまとめる。
    rows: {"fetched","price_date","asof"（そのサマリの生成時刻）} を持つ辞書のリスト。取得時刻が1件も無ければ None。
    n_stale＝『その銘柄を分析した時点で、データの取得から stale_hours 時間以上たっていた』銘柄の数
    （取得が失敗した夜に、前日に取得した保存結果で更新した銘柄。ランキングの生成時刻とは別に、データの鮮度を見せるため）。"""
    def p(x):
        try:
            return dt.datetime.fromisoformat(str(x))
        except Exception:
            return None
    known = [(r, p(r.get("fetched"))) for r in rows if r.get("fetched")]
    known = [(r, t) for r, t in known if t is not None]
    if not known:
        return None
    fs = sorted(t for _r, t in known)
    stale = []
    for r, t in known:
        g = p(r.get("asof"))
        if g is not None and (g - t).total_seconds() > stale_hours * 3600:
            stale.append(t)
    pds = [r.get("price_date") for r in rows if r.get("price_date")]
    mode = max(set(pds), key=pds.count) if pds else None
    return {"fetched_min": fs[0].isoformat(timespec="seconds"), "fetched_max": fs[-1].isoformat(timespec="seconds"),
            "n_known": len(known), "n_unknown": len(rows) - len(known), "n_stale": len(stale),
            "stale_oldest": min(stale).isoformat(timespec="seconds") if stale else None,
            "price_date_mode": mode, "price_date_max": max(pds) if pds else None}


def data_asof_html(d):
    """ランキングの『生成 …』の行に添える、データの取得時刻の表示（無ければ空）。"""
    if not d:
        return ""
    def mm(s):
        return str(s)[:16].replace("T", " ")
    rng = mm(d["fetched_min"]) if mm(d["fetched_min"]) == mm(d["fetched_max"]) else f'{mm(d["fetched_min"])}〜{mm(d["fetched_max"])}'
    tip = ("分析に使ったYahoo Financeのデータを取得した時刻（銘柄ごとに異なるため範囲で表示）。生成時刻は、ランキングを作り直した時刻です。"
           + (f'取得時刻が未記録の銘柄が{d["n_unknown"]}件あります。' if d.get("n_unknown") else ""))
    out = f'　｜　<span title="{html.escape(tip)}">データ取得 {rng}'
    if d.get("price_date_mode"):
        out += f'（株価は {d["price_date_mode"]} 終値）'
    out += "</span>"
    if d.get("n_stale"):
        out += (f'　<span style="color:#d9534f;font-weight:600" title="取得に失敗した夜などに、前日以前に取得したデータで更新した銘柄です">'
                f'⚠ 取得から20時間以上たったデータで更新した銘柄 {d["n_stale"]}件（最古の取得 {mm(d["stale_oldest"])}）</span>')
    return out


def build_metrics(yd, irbank, sec_avg, is_simple, jp_sector, rate_sensitive, jgb_10y, div_policies,
                  drop_in_progress=False, payout_basis="yahoo", dps_clean="legacy", fin_guard=False,
                  yj_div=None):
    """全指標を分野別 dict に。各指標は {v, disp, ref, key}（key は rules 参照名）。
    yj_div（配当側 generate() だけが渡す。10年保有側は None のまま＝従来どおり）:
      fetch_yahoojp_dividend() の結果。あれば、配当利回りを『みんかぶ方式』で出す。
        現在の予想利回り ＝ 会社予想の年間配当 ÷ 現在株価
        過去の利回り     ＝ 決算期ごとの年間配当 ÷ その決算期の日次終値の平均
      取れない・読めないときは、従来の計算（Yahoo予想配当・暦年の平均株価）に戻る。"""
    info = yd["info"]
    isr, bsr, cfr = yd["is_rows"], yd["bs_rows"], yd["cf_rows"]
    price = yd["price"]

    M = {"業績": [], "財務": [], "キャッシュフロー": [], "配当": [], "期待": [], "参考": []}
    flags = []

    # ---- 業績 ----
    rev = row(isr, "Total Revenue", "Operating Revenue")
    opi = row(isr, "Operating Income", "Total Operating Income As Reported", "EBIT")
    ord_ = row(isr, "Pretax Income")
    ni = row(isr, "Net Income", "Net Income Common Stockholders", "Net Income Continuous Operations")
    eps = row(isr, "Basic EPS", "Diluted EPS")

    is_years = yd.get("is_years", []) or []
    cf_years = yd.get("cf_years", []) or []

    def series_disp(s, yfmt=fmt_yen):
        if not s:
            return "―"
        return " ← ".join(yfmt(x) for x in s if x is not None)[:120]

    def series_pairs(s, years):
        """newest-first の値列 → [(year|None, val)] を古い順に。None は除外。"""
        if not s:
            return []
        if years and len(years) == len(s):
            pr = [(y, v) for y, v in zip(years, s) if is_num(v)]
        else:
            pr = [(None, v) for v in s if is_num(v)]
        return pr[::-1]

    def growth_row(name, s, key, target, years=is_years, kind="yen"):
        if s and len([x for x in s if is_num(x)]) >= 2:
            xs = [x for x in s if is_num(x)]
            c = cagr(xs[-1], xs[0], len(xs) - 1)  # xs[0]=最新, xs[-1]=最古
            M[target].append({"name": name, "v": c, "disp": series_disp(s),
                              "ref": f"年率 {fmt_pct(c)}（直近{len(xs)}期のデータから算出）", "key": key,
                              "series": series_pairs(s, years), "series_kind": kind})
        else:
            M[target].append({"name": name, "v": None, "disp": "―", "ref": "データ不足", "key": key})

    growth_row("売上高（推移／年率）", rev, "rev_cagr", "業績")
    review_fin = []   # 財務データの不備（「手動で調べる必要がある銘柄」欄用。PER・PBR・EPS）
    _fo = (load_fin_overrides().get(yd.get("code")) or {}) if fin_guard else {}
    if _fo:
        # 確認した決算期（fy）より新しい年次決算がYahooに出たら、その確認は期限切れ＝無視して自動チェックに戻す（古い確認が居座らないように）
        _ly = max([y for y in (yd.get("is_years") or []) if isinstance(y, int)] or [0])
        _fo = {k: v for k, v in _fo.items() if not (isinstance(v, dict) and v.get("fy") and _ly and _ly != v["fy"])}
    _eps_bad = None
    if fin_guard:
        _eps_bad = fin_eps_problem(is_years, eps,
                                   row(isr, "Net Income Common Stockholders", "Net Income"),
                                   row(isr, "Basic Average Shares", "Diluted Average Shares"),
                                   so=info.get("sharesOutstanding"))
    if _eps_bad and (_fo.get("eps") or {}).get("status") == "ok":
        _eps_bad = None                      # 手動確認でYahooの値が正しいと確認済み＝自動チェックの誤検出
    if _eps_bad:
        _eps_msg = {"stale": "最新期の1株利益が前の年と同じ値（更新遅れの疑い）",
                    "mismatch": "最新期の1株利益が、純利益÷平均株式数と大きく食い違う（株式分割の反映ずれ・訂正前の値など）",
                    "shift": "最新期の1株利益×株式数が、最新期ではなく前の年の純利益と一致（年別データの並び違いの疑い）"}[_eps_bad]
        review_fin.append({"k": "eps", "where": "EPS（1株利益）の推移",
                           "why": _eps_msg + "。EPSの成長率が正しく計算できないため、採点から外しています",
                           "how": f"IR BANK（irbank.net/{yd['code']}/results）の最新期のEPSと、Yahooの値を比べて確認",
                           "keys": ["eps_cagr"], "names": []})
        _confirm_fin(review_fin[-1], _fo.get("eps"))
        M["業績"].append({"name": "EPS（推移／年率）", "v": None, "disp": "―",
                          "ref": "Yahoo Financeの1株利益に不備の疑いがあるため算出せず、採点もしません", "key": "eps_cagr"})
    elif eps and len([x for x in eps if is_num(x)]) >= 2:
        xs = [x for x in eps if is_num(x)]
        c = cagr(xs[-1], xs[0], len(xs) - 1)
        M["業績"].append({"name": "EPS（推移／年率）", "v": c,
                          "disp": " ← ".join(fmt_num(x, 1) + "円" for x in eps if x is not None)[:120],
                          "ref": f"年率 {fmt_pct(c)}（直近{len(xs)}期のデータから算出）" + ("。Yahoo Financeに1株利益の行が無いため、純利益÷株式数で求めた概算（決算短信の値と数%ずれることがあります）" if yd.get("eps_filled") else ""), "key": "eps_cagr",
                          "series": series_pairs(eps, is_years), "series_kind": "eps"})
    else:
        M["業績"].append({"name": "EPS（推移／年率）", "v": None, "disp": "―", "ref": "データ不足", "key": "eps_cagr"})

    op_margin = None
    if rev and opi and is_num(rev[0]) and is_num(opi[0]) and rev[0] != 0:
        op_margin = opi[0] / rev[0] * 100
    opm_series = []
    for i in range(min(len(rev or []), len(opi or []), len(is_years))):
        if is_num(rev[i]) and is_num(opi[i]) and rev[i] != 0:
            opm_series.append((is_years[i], opi[i] / rev[i] * 100))
    M["業績"].append({"name": "営業利益率（直近）", "v": op_margin, "disp": fmt_pct(op_margin),
                      "ref": "業種により水準が違う", "key": "op_margin",
                      "series": opm_series[::-1], "series_kind": "pct"})

    # 利益の安定度＝営業利益の「最悪の前年比」（1に近いほどブレが小さい）
    earn_stab = None
    oip_chrono = [x for x in (opi or [])[::-1] if is_num(x)]
    if len(oip_chrono) >= 3:
        neg = sum(1 for x in oip_chrono if x <= 0)
        if neg == 0:
            earn_stab = min(oip_chrono[i] / oip_chrono[i - 1] for i in range(1, len(oip_chrono)))
        elif neg == 1 and oip_chrono[-1] > 0:
            earn_stab = 0.62  # 1期だけ赤字→黒字回復
        else:
            earn_stab = 0.0   # 複数期赤字 or 直近も赤字
    es_disp = ("―" if earn_stab is None else
               "1期赤字→回復（0.62）" if earn_stab == 0.62 else
               "赤字期あり（0.00）" if earn_stab == 0 else f"最悪の前年比 {earn_stab:.2f}")
    M["業績"].append({"name": "利益の安定度（営業利益のブレ）", "v": earn_stab, "disp": es_disp,
                      "ref": "1.00に近いほど減益年がない（安定）。0.88以上で安定・0.65未満は景気敏感。"
                             "1期だけ赤字→回復は一律0.62点、複数期赤字・直近赤字は最低の0点",
                      "key": "earnings_stability"})

    # 参考へ（採点しない）
    growth_row("営業利益（推移／年率）", opi, None, "参考")
    growth_row("当期純利益（推移／年率）", ni, None, "参考")
    if ord_:
        M["参考"].append({"name": "税引前利益（経常利益に相当・IFRS）", "v": None, "disp": series_disp(ord_),
                          "ref": "参考", "key": None, "series": series_pairs(ord_, is_years), "series_kind": "yen"})

    # ---- 財務 ----
    ta = row(bsr, "Total Assets")
    eq = row(bsr, "Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest")
    tdebt = row(bsr, "Total Debt")
    ndebt = row(bsr, "Net Debt")
    cash = row(bsr, "Cash And Cash Equivalents", "Cash Cash Equivalents And Short Term Investments")

    ta0 = ta[0] if ta else None
    eq0 = eq[0] if eq else None
    td0 = tdebt[0] if tdebt else None
    cash0 = cash[0] if cash else None
    nd0 = ndebt[0] if ndebt else (td0 - cash0 if is_num(td0) and is_num(cash0) else None)

    equity_ratio = safe_div(eq0, ta0)
    equity_ratio = equity_ratio * 100 if equity_ratio is not None else None
    bs_years = yd.get("bs_years", []) or []
    eqr_series = []
    for i in range(min(len(eq or []), len(ta or []), len(bs_years))):
        if is_num(eq[i]) and is_num(ta[i]) and ta[i] != 0:
            eqr_series.append((bs_years[i], eq[i] / ta[i] * 100))
    eqr_series = eqr_series[::-1]
    de = safe_div(td0, eq0)
    net_de = safe_div(nd0, eq0)
    debt_ratio = safe_div(td0, ta0)
    debt_ratio = debt_ratio * 100 if debt_ratio is not None else None
    cash_ratio = safe_div(cash0, ta0)
    cash_ratio = cash_ratio * 100 if cash_ratio is not None else None

    ocf = row(cfr, "Operating Cash Flow")
    ocf0 = ocf[0] if ocf else None
    debt_to_ocf = safe_div(td0, ocf0)

    # ROIC（対業種平均）＝ EBIT×(1−税率) ÷ 投下資本
    roic = None
    ebit0 = opi[0] if opi and is_num(opi[0]) else None
    inv = row(bsr, "Invested Capital")
    inv0 = inv[0] if inv and is_num(inv[0]) else (
        (td0 + eq0 - cash0) if all(is_num(x) for x in (td0, eq0, cash0)) else None)
    taxp = row(isr, "Tax Provision")
    ptx = row(isr, "Pretax Income")
    tax_rate = 0.30
    if taxp and ptx and is_num(taxp[0]) and is_num(ptx[0]) and ptx[0] > 0:
        tr = taxp[0] / ptx[0]
        if 0.15 <= tr <= 0.50:
            tax_rate = tr
    if is_num(ebit0) and is_num(inv0) and inv0 > 0:
        roic = ebit0 * (1 - tax_rate) / inv0 * 100
    roic_vs = safe_div(roic, sec_avg.get("roic"))

    sa = sec_avg
    M["財務"].append({"name": "自己資本比率", "v": equity_ratio, "disp": fmt_pct(equity_ratio),
                      "ref": f"業種平均 {fmt_pct(sa.get('equity_ratio'))}" if sa.get('equity_ratio') is not None else "―",
                      "key": "equity_ratio", "series": eqr_series, "series_kind": "pct"})
    M["財務"].append({"name": "D/Eレシオ（有利子負債÷自己資本）", "v": de, "disp": fmt_num(de, 2) + "倍" if is_num(de) else "―",
                      "ref": "1倍未満が安全圏（インフラ・不動産は高め正常）", "key": "de"})
    M["財務"].append({"name": "ネットD/Eレシオ", "v": net_de, "disp": fmt_num(net_de, 2) + "倍" if is_num(net_de) else "―",
                      "ref": "現金控除後。マイナス＝実質無借金", "key": "net_de"})
    M["財務"].append({"name": "有利子負債 ÷ 営業CF（返済年数の目安）", "v": debt_to_ocf,
                      "disp": fmt_num(debt_to_ocf, 1) + "年" if is_num(debt_to_ocf) else "―",
                      "ref": "数年以内に返せる水準か", "key": "debt_to_ocf"})

    # インタレストカバレッジレシオ＝EBIT÷支払利息（今の利益で利払いをどれだけ楽に
    # 賄えているか。D/Eは借金の大きさ、こちらは今の負担の重さを見る）
    ebit_row = row(isr, "EBIT") or opi
    int_exp = row(isr, "Interest Expense", "Interest Expense Non Operating")
    icr = None
    if ebit_row and is_num(ebit_row[0]) and int_exp and is_num(int_exp[0]) and int_exp[0] != 0:
        icr = ebit_row[0] / abs(int_exp[0])
    if not int_exp or not is_num(int_exp[0]) or int_exp[0] == 0:
        icr_disp = "無借金またはデータなし"
    elif is_num(icr) and icr < 0:
        icr_disp = f"営業損益が赤字（利払い以前の問題。参考値 {icr:.1f}倍）"
    elif is_num(icr) and icr > 100:
        icr_disp = f"100倍超（支払利息がごく僅か＝実質無借金水準。参考値 {icr:.0f}倍）"
    elif is_num(icr):
        icr_disp = f"{icr:.1f}倍"
    else:
        icr_disp = "データなし"
    M["参考"].append({"name": "インタレストカバレッジレシオ（EBIT÷支払利息）", "v": icr, "disp": icr_disp,
                      "ref": "10倍以上で余裕、3倍未満は利払い負担に注意。金利上昇局面で重要性が増す", "key": None})
    M["参考"].append({"name": "ROIC（投下資本利益率）", "v": None,
                      "disp": (fmt_pct(roic, 1) if is_num(roic) else "―"),
                      "ref": (f"業種中央値 {fmt_pct(sa.get('roic'))}（対平均 {fmt_num(roic_vs, 2)}倍）" if roic_vs
                              else "業種平均なし")
                             + "。業種中央値が新興企業で歪むため採点対象外、絶対ROEで見る",
                      "key": None})
    M["参考"].append({"name": "有利子負債比率（負債÷総資産）", "v": None, "disp": fmt_pct(debt_ratio),
                      "ref": "D/Eと重複するため参考", "key": None})
    M["参考"].append({"name": "現金比率（現金÷総資産）", "v": None, "disp": fmt_pct(cash_ratio),
                      "ref": "予測力が弱いため参考", "key": None})
    hedge = "ネットキャッシュ（実質無借金）＝倒産リスク低め" if is_num(nd0) and nd0 < 0 else \
            "純有利子負債あり。営業CFでの返済余力を確認" if is_num(nd0) else "―"
    M["参考"].append({"name": "倒産ヘッジ（ネット現金の有無）", "v": None, "disp": hedge, "ref": "", "key": None})

    # ---- キャッシュフロー ----
    icf = row(cfr, "Investing Cash Flow")
    fcf_flow = row(cfr, "Financing Cash Flow")
    fcf = row(cfr, "Free Cash Flow")
    capex = row(cfr, "Capital Expenditure")
    divpaid = row(cfr, "Cash Dividends Paid", "Common Stock Dividend Paid")

    ocf0 = ocf[0] if ocf else None
    icf0 = icf[0] if icf else None
    fin0 = fcf_flow[0] if fcf_flow else None
    fcf0 = fcf[0] if fcf else (ocf0 + capex[0] if is_num(ocf0) and capex and is_num(capex[0]) else None)

    M["キャッシュフロー"].append({"name": "営業CF（直近／推移）", "v": (1 if is_num(ocf0) and ocf0 > 0 else 0) if is_num(ocf0) else None,
                                    "disp": series_disp(ocf), "ref": "継続してプラス・安定が理想", "key": "ocf_positive",
                                    "series": series_pairs(ocf, cf_years), "series_kind": "yen"})
    M["参考"].append({"name": "投資CF（直近／推移）", "v": None, "disp": series_disp(icf),
                      "ref": "本業投資でマイナスが通常", "key": None,
                      "series": series_pairs(icf, cf_years), "series_kind": "yen"})
    M["参考"].append({"name": "財務CF（直近／推移）", "v": None, "disp": series_disp(fcf_flow),
                      "ref": "配当・自社株買い・返済でマイナス傾向", "key": None,
                      "series": series_pairs(fcf_flow, cf_years), "series_kind": "yen"})

    # 自社株買い（詳細項目を優先、無ければ純額項目［新株発行との差引］にフォールバック。
    # 三菱商事・トヨタ等は詳細項目が無く純額項目のみ、という yfinance のクセに対応）
    buyback_detail = row(cfr, "Repurchase Of Capital Stock")
    buyback_net = row(cfr, "Net Common Stock Issuance")
    buyback0, buyback_src = None, None
    if buyback_detail and is_num(buyback_detail[0]):
        buyback0, buyback_src = abs(buyback_detail[0]), "詳細項目（Repurchase Of Capital Stock）"
    elif buyback_net and is_num(buyback_net[0]):
        buyback0 = abs(buyback_net[0]) if buyback_net[0] < 0 else 0.0
        buyback_src = "純額項目（新株発行との差引。個別の金額ではない）"
    mcap = info.get("marketCap")
    buyback_yield = (buyback0 / mcap * 100) if is_num(buyback0) and is_num(mcap) and mcap > 0 else None
    M["参考"].append({"name": "自社株買い（直近期）", "v": buyback0,
                      "disp": (f"{fmt_yen(buyback0)}（時価総額比 {buyback_yield:.2f}%）"
                               if is_num(buyback0) and is_num(buyback_yield) else
                               fmt_yen(buyback0) if is_num(buyback0) else "データなし"),
                      "ref": f"出所：{buyback_src}" if buyback_src else "yfinanceに該当項目なし", "key": None})
    M["キャッシュフロー"].append({"name": "フリーCF（営業CF−設備投資）", "v": (1 if is_num(fcf0) and fcf0 > 0 else 0) if is_num(fcf0) else None,
                                    "disp": series_disp(fcf), "ref": "継続プラスなら配当の原資に余裕", "key": "fcf_positive",
                                    "series": series_pairs(fcf, cf_years), "series_kind": "yen"})

    pattern = None
    if is_num(ocf0) and is_num(icf0) and is_num(fin0):
        s = lambda x: "＋" if x > 0 else "－"
        pattern = f"営業{s(ocf0)} / 投資{s(icf0)} / 財務{s(fin0)}"
        note = "健全型（本業で稼ぎ→投資と株主還元に回す）" if ocf0 > 0 and icf0 < 0 and fin0 < 0 else "要確認"
        M["参考"].append({"name": "CFの符号パターン", "v": None, "disp": f"{pattern} … {note}", "ref": "", "key": None})

    fcf_payout = None
    if divpaid and is_num(divpaid[0]) and is_num(fcf0) and fcf0 > 0:
        fcf_payout = abs(divpaid[0]) / fcf0 * 100
    M["キャッシュフロー"].append({"name": "FCF配当性向（配当支払÷フリーCF）", "v": fcf_payout, "disp": fmt_pct(fcf_payout),
                                    "ref": "安定企業で70%未満。100%超は取り崩し", "key": "fcf_payout"})

    # ---- 配当 ----
    # 会計年度DPS（yfinance） … 未完了年を除外
    fye_ts = info.get("lastFiscalYearEnd")
    fye_month = 3
    if is_num(fye_ts):
        try:
            fye_month = dt.datetime.fromtimestamp(fye_ts, dt.timezone.utc).month
        except Exception:
            fye_month = 3
    yf_fy = annual_dps_from_divs(yd["divs"], fye_month, drop_in_progress)
    # 支払回数が異常な年（特殊配当）を除外。dps_clean="persistent" は払い方の変更（年1回→年2回など）を残す改良版
    dps_notes = []
    if dps_clean == "persistent":
        dps_series = clean_dps_series_persistent(yf_fy, dps_notes, load_dps_overrides().get(yd["code"]))
    else:
        dps_series = clean_dps_series(yf_fy)
    dps_src = "yfinance（会計年度換算）"
    if irbank and len(irbank) >= len(dps_series):
        dps_series = irbank
        dps_src = "IR BANK（決算期ベース）"

    streak_up = streak_flat = None
    dgr5 = None
    streak_capped = False
    if len(dps_series) >= 3:
        vals = [v for _, v in dps_series]
        streak_up, streak_flat = dividend_streaks(vals)
        # yfinance の JP 配当データは15年以上さかのぼると分割調整・特殊配当で
        # 崩れがち。12年以上の連続増配は「確認できた範囲、実際はより長い可能性」と注記
        if is_num(streak_up) and streak_up >= 12:
            streak_capped = True
        n = min(5, len(vals) - 1)
        if n >= 2:
            dgr5 = cagr(vals[-1 - n], vals[-1], n)

    # info["dividendRate"]（会社予想/yfinance集計の年間配当）は増配ペースが速い銘柄で
    # 更新が追いつかず、直近12ヶ月の実配当合計より大幅に低い値のまま残ることがある
    # （forwardEps/forwardPE と同様、yfinanceのJP予想系フィールドは信頼性が低い）。
    # 直近実績が取れるなら、それを大きく下回るdividendRateは採用しない。
    fwd_dps = info.get("dividendRate")
    last12 = [v for d0, v in yd["divs"] if (TODAY - d0).days <= 366]
    last12_sum = sum(last12) if last12 else None
    if not is_num(fwd_dps):
        fwd_dps = last12_sum
    elif is_num(last12_sum) and last12_sum > 0 and fwd_dps < last12_sum * 0.7:
        fwd_dps = last12_sum
    # みんかぶ方式：会社予想の年間配当（Yahoo!ファイナンス日本の配当ページ）があれば、それを使う。
    # yfinanceのdividendRateは、中間配当の2倍など過大な値や、特別配当を含む直近12か月の実績に置き換わることがあるため。
    fwd_dps_src = "yfinance"
    fwd_dps_fy = None
    _fc = (yj_div or {}).get("forecast")
    if _fc and is_num(_fc[1]) and _fc[1] > 0:
        fwd_dps, fwd_dps_src, fwd_dps_fy = float(_fc[1]), "company", _fc[0]
    yld_fwd = safe_div(fwd_dps, price)
    yld_fwd = yld_fwd * 100 if yld_fwd is not None else None
    if yld_fwd is None:
        raw = info.get("dividendYield")
        if is_num(raw):
            yld_fwd = raw if raw > 1 else raw * 100

    # 各期の「1株配当 ÷ その期のEPS」（推移グラフ用の系列。配当性向の行の値にも使う）
    eps_yr = {y: e for y, e in zip(is_years, eps or []) if is_num(e) and e != 0}
    payout_series = []
    dps_of_y = {}          # {決算期の西暦: その期の1株配当}（配当性向の代替計算用）
    # annual基準では、特別配当を含む「実際の年間配当」（yf_fy＝会計年度ごとの合計。決算短信の年間配当と同じ）を使う。
    # 連続増配用の dps_series は、支払回数が最頻値を超える年を落とすため、年1回払いから年2回払いに変えた会社で
    # 最近の年がすべて消え、配当性向を計算できなくなる（大和ハウス・西松建設など）。yahoo基準（10年保有側）は従来どおり。
    pay_dps = [(fy, v) for fy, v, _n in yf_fy] if payout_basis == "annual" else dps_series
    if payout_basis == "annual" and dps_src.startswith("IR BANK"):
        pay_dps = dps_series
    # 株式分割の反映のずれ（Yahooの配当は分割後の基準、年次の1株利益は分割前の基準）を、配当側の自動チェックのときだけ補正する
    split_f, split_desc = 1.0, None
    if fin_guard and payout_basis == "annual" and not dps_src.startswith("IR BANK"):
        try:
            split_f, split_desc = payout_split_factor(yd, info, is_years, isr, fye_month)
        except Exception:
            split_f, split_desc = 1.0, None
    for fy, d in pay_dps:  # [(会計年度, 1株配当)]
        if is_num(d) and split_f != 1.0:
            d = d * split_f
        if payout_basis == "annual":
            # 会計年度の対応づけ：配当の年度ラベル fy は「その期の開始年」（12月決算だけは期の終わりと同じ年）。
            # 対応するEPSの年（決算期末の西暦）は、12月決算なら fy、それ以外は fy+1。該当年のEPSが無い場合は
            # 前後の年のEPSで代用せず、その年は対応づけない（最新期のEPS未公表のときに1年ずれるのを防ぐ）。
            y = fy if fye_month == 12 else fy + 1
            y = y if y in eps_yr else None
        else:
            y = fy + 1 if (fy + 1) in eps_yr else (fy if fy in eps_yr else None)
        if y is not None and is_num(d):
            payout_series.append((y, d / eps_yr[y] * 100))
            dps_of_y[y] = d
    payout_state = None    # "赤字"＝直近の決算期が純損失。None＝値あり、または算出できない
    payout_fy = None       # 値の決算期（例：2026年3月期）
    payout_why = None      # 算出できなかった理由（表示用）
    payout_src = None      # "calc"＝Yahooの1株利益が使えず、純利益÷平均株式数で求めた
    if payout_basis == "annual":
        payout_ni = None
        if payout_series:
            y_last, p_last = payout_series[-1]
            payout_fy = f"{y_last}年{fye_month}月期"
            e_last, e_prev = eps_yr.get(y_last), eps_yr.get(y_last - 1)
            # Yahooの年間EPSの信頼性チェック（誤った値を出さない）
            ni_c = row(isr, "Net Income Common Stockholders", "Net Income")
            sh_c = row(isr, "Basic Average Shares", "Diluted Average Shares")
            e_calc = None
            if y_last in is_years and ni_c and sh_c:
                ix = is_years.index(y_last)
                if ix < len(ni_c) and ix < len(sh_c) and is_num(ni_c[ix]) and is_num(sh_c[ix]) and sh_c[ix] > 0:
                    e_calc = ni_c[ix] / sh_c[ix]
            bad_why = None
            if is_num(e_last) and is_num(e_prev) and e_last == e_prev:
                # 前の年とまったく同じ値＝最新期が未更新（前期の値が入っている）疑い
                bad_why = "Yahooの1株利益が前の年と同じ値で、更新遅れの疑いがあるため"
            elif is_num(e_last) and is_num(e_calc) and ((e_last > 0) != (e_calc > 0) or (e_last > 0 and abs(e_calc / e_last - 1) > 0.20)):
                # Yahooの1株利益が、同じ表の「純利益÷平均株式数」と、符号が逆、または（黒字のとき）2割以上違う
                # （株式分割の反映のずれ、訂正前の値のままなど）。どちらも赤字なら、金額がずれていても赤字として扱う。
                bad_why = "Yahooの1株利益が、純利益÷株式数と大きく違い信頼できないため"
            if bad_why:
                payout_fy = None
                payout_why = bad_why
                # 代替：同じ決算期の「純利益 ÷ 平均株式数」で1株利益を求める（純利益が前の年と同じ値＝未更新なら使わない）
                ni_stale = False
                if y_last in is_years and ni_c:
                    ix = is_years.index(y_last)
                    if (y_last - 1) in is_years:
                        ip = is_years.index(y_last - 1)
                        ni_stale = (ip < len(ni_c) and ix < len(ni_c) and is_num(ni_c[ip]) and ni_c[ip] == ni_c[ix])
                d_last = dps_of_y.get(y_last)
                # 代替値を出してよいか、2つの確認をする（誤った値を出すより「―」にする）。
                #  ①株式数の確認：「平均株式数」から求めた1株利益と、「現在の発行済株式数」から求めた1株利益が1割以内で一致
                #    （株式分割・併合や、Yahooの株式数の誤りで基準がずれている銘柄を外す）
                #  ②配当の確認：1株配当 × 平均株式数 が、キャッシュフローの配当支払額と近い（0.6〜1.67倍。
                #    配当が分割調整済みなのに株式数は未調整、などのずれを外す）
                sub_ok = False
                if is_num(e_calc) and e_calc != 0 and is_num(d_last) and not ni_stale and y_last in is_years:
                    ix = is_years.index(y_last)
                    so = info.get("sharesOutstanding")
                    e_so = (ni_c[ix] / so) if (is_num(so) and so > 0 and ix < len(ni_c) and is_num(ni_c[ix])) else None
                    chk1 = is_num(e_so) and e_so != 0 and (e_so > 0) == (e_calc > 0) and abs(e_calc / e_so - 1) <= 0.10
                    dp = divpaid[cf_years.index(y_last)] if (divpaid and y_last in cf_years and cf_years.index(y_last) < len(divpaid)) else None
                    chk2 = False
                    if is_num(dp) and dp != 0 and ix < len(sh_c) and is_num(sh_c[ix]) and sh_c[ix] > 0:
                        ratio = d_last * sh_c[ix] / abs(dp)
                        chk2 = 0.6 <= ratio <= 1.67
                    # ③純利益の行のずれの確認：Yahooの1株利益 × 平均株式数 が、純利益の行の「別の年」の値とほぼ一致するなら、
                    #    純利益の行が1年ずれている疑いがある（Yahooの年別データの並び違い）ので使わない。
                    #    （1株利益が前の年と同じ＝更新遅れのときは、この一致は当然なので確認しない）
                    chk3 = True
                    if is_num(e_last) and not (is_num(e_prev) and e_last == e_prev) and ix < len(sh_c) and is_num(sh_c[ix]):
                        implied = e_last * sh_c[ix]
                        for j in (ix - 1, ix + 1):
                            if 0 <= j < len(ni_c) and is_num(ni_c[j]) and ni_c[j] != 0 and abs(implied / ni_c[j] - 1) < 0.03:
                                chk3 = False
                    sub_ok = bool(chk1 and chk2 and chk3)
                if sub_ok:
                    p_alt = d_last / e_calc * 100
                    payout_series[-1] = (y_last, p_alt)
                    payout_fy = f"{y_last}年{fye_month}月期"
                    payout_why = None
                    payout_src = "calc"
                    if p_alt < 0:
                        payout_state = "赤字"
                    else:
                        payout_ni = p_alt
            elif is_num(p_last) and p_last < 0:
                payout_state = "赤字"
            elif is_num(p_last):
                payout_ni = p_last
        else:
            payout_why = "決算期ごとの1株配当と1株利益を対応づけられなかったため"
    else:
        payout_ni = info.get("payoutRatio")
        payout_ni = payout_ni * 100 if is_num(payout_ni) else None
        if payout_ni is None and eps and is_num(eps[0]) and is_num(fwd_dps) and eps[0] > 0:
            payout_ni = fwd_dps / eps[0] * 100
    roe = info.get("returnOnEquity")
    roe = roe * 100 if is_num(roe) else None

    # 配当利回りの年次履歴（暦年ごとの平均株価 ÷ その年のDPS）――レンジ帯グラフ用
    pm = yearly_price_mean(yd["hist_m"])
    dps_by_cal = {}
    for d0, v in yd["divs"]:
        dps_by_cal[d0.year] = dps_by_cal.get(d0.year, 0) + v
    yy = []  # [(year, yield%)]
    yy_fiscal = None
    if yj_div and yj_div.get("actual"):
        try:
            yy_fiscal = fiscal_yield_history(yj_div["actual"], yd.get("hist_d"), yd.get("splits"), TODAY,
                                             divs=yd.get("divs"))
        except Exception:
            yy_fiscal = None
    if yy_fiscal:
        yy = list(yy_fiscal)      # みんかぶ方式：決算期ごとの年間配当 ÷ その決算期の平均株価
    else:
        for y in sorted(pm):
            if y == TODAY.year:
                continue
            if y in dps_by_cal and pm[y] > 0 and dps_by_cal[y] > 0:
                yy.append((y, dps_by_cal[y] / pm[y] * 100))
    rb_yield = ({"hist": yy, "current": yld_fwd, "kind": "pct", "low_is_cheap": False}
                if len(yy) >= 3 and is_num(yld_fwd) else None)

    yb = sec_avg.get("yield")
    range_txt = f"業種の利回り目安 {yb[0]:.1f}〜{yb[1]:.1f}%" if yb else "―"
    if yj_div is None:
        # 10年保有側（と、会社予想を取得できなかった配当側）：従来の表記のまま
        _yld_ref = range_txt + "／安全圏3.5〜4%以上。推移＝各暦年の平均株価に対する利回り"
    else:
        if fwd_dps_src == "company":
            _fy_txt = f"{fwd_dps_fy[:4]}年{int(fwd_dps_fy[4:6])}月期" if fwd_dps_fy else "今期"
            _now_txt = f"今回の利回り＝会社予想の年間配当 {_fmt_dps(fwd_dps)}円（{_fy_txt}）÷現在株価"
        else:
            _now_txt = "今回の利回り＝予想配当（取得元の推計）÷現在株価（会社予想が無いため）"
        _hist_txt = ("推移＝各決算期の年間配当÷その決算期の平均株価（みんかぶと同じ方式）" if yy_fiscal
                     else "推移＝各暦年の配当÷その年の平均株価（決算期ごとの配当を使えなかったため暦年で計算）")
        _yld_ref = range_txt + "／安全圏3.5〜4%以上。" + _now_txt + "。" + _hist_txt
    M["配当"].append({"name": "予想配当利回り", "v": yld_fwd, "disp": fmt_pct(yld_fwd, 2),
                      "ref": _yld_ref,
                      "key": "div_yield", "series": yy, "series_kind": "pct", "series_current": yld_fwd})

    # 総還元利回り・総還元性向＝配当だけでなく自社株買いも含めた株主還元の全体像
    total_yield = (yld_fwd + buyback_yield) if is_num(yld_fwd) and is_num(buyback_yield) else None
    ni0 = ni[0] if ni and is_num(ni[0]) else None
    divpaid0 = abs(divpaid[0]) if divpaid and is_num(divpaid[0]) else None
    total_return_amt = (divpaid0 or 0) + (buyback0 or 0) if (is_num(divpaid0) or is_num(buyback0)) else None
    total_payout = (total_return_amt / ni0 * 100) if is_num(total_return_amt) and is_num(ni0) and ni0 > 0 else None
    M["参考"].append({"name": "総還元利回り（配当＋自社株買い）", "v": total_yield,
                      "disp": (f"{fmt_pct(yld_fwd,2)}（配当）＋{fmt_pct(buyback_yield,2)}（自社株買い）＝{fmt_pct(total_yield,2)}"
                               if is_num(total_yield) else "算出不可（自社株買いデータなし）"),
                      "ref": "配当だけでは見えない株主還元の全体像。自社株買いは単年の突発的な"
                             "実施額なので、毎年続くとは限らない点に注意", "key": None})
    payout_disp = ("純利益僅少のため参考にならず（純利益に対し配当・自社株買いが極端に大きい）"
                   if is_num(total_payout) and total_payout > 300 else fmt_pct(total_payout))
    M["参考"].append({"name": "総還元性向（（配当＋自社株買い）÷純利益）", "v": total_payout, "disp": payout_disp,
                      "ref": "100%超はその期の利益以上を還元＝内部留保の取り崩し", "key": None})
    M["配当"].append({"name": "増配率（直近5年・年率）", "v": dgr5, "disp": fmt_pct(dgr5),
                      "ref": f"3%以上が目安（0%以上で及第）／出所：{dps_src}", "key": "dgr5"})
    cap_note = "（yfinanceで追える範囲。実際はより長い可能性）" if streak_capped else ""
    st_disp = (f"{streak_up}年＋" if (streak_capped and is_num(streak_up)) else
               f"{streak_up}年" if is_num(streak_up) else "―")
    sf_disp = (f"{streak_flat}年＋" if (streak_capped and is_num(streak_flat)) else
               f"{streak_flat}年" if is_num(streak_flat) else "―")
    M["配当"].append({"name": "連続増配 年数", "v": streak_up, "disp": st_disp,
                      "ref": "10年以上で優良／20年超で王道" + cap_note, "key": "streak_up"})
    M["配当"].append({"name": "連続 非減配 年数", "v": streak_flat, "disp": sf_disp,
                      "ref": "減配なしで持続してきたか" + cap_note, "key": "streak_flat"})
    pn = sec_avg.get("payout")
    pn_txt = f"業種目安 {pn[0]}〜{pn[1]}%" if pn else "―"
    if sec_avg.get("payout_note"):
        pn_txt += f"（{sec_avg['payout_note']}）"
    # 推移は「その期の1株配当 ÷ その期のEPS」（CFの配当支払額÷純利益だと前期分が混ざり景気敏感株で歪む）。
    # annual基準では、行の値も同じ計算の直近の決算期（上で算出済み）。
    if payout_basis == "annual":
        if payout_state == "赤字":
            p_disp = "赤字"
            p_ref = pn_txt + f"／直近の決算期（{payout_fy}）は純損失のため算出せず、採点もしません。推移＝各期の1株配当÷EPS"
            if payout_src == "calc":
                p_ref += "（この期の純損失は、Yahooの1株利益ではなく純利益÷平均株式数で判定）"
        elif is_num(payout_ni):
            p_disp = fmt_pct(payout_ni)
            p_ref = pn_txt + f"／80%超は警戒。値＝直近の決算期（{payout_fy}）の1株配当÷1株利益。推移＝各期の同じ計算"
            if payout_src == "calc":
                p_ref += "（この期の1株利益はYahooの値に不備があるため、純利益÷平均株式数で求めた値を使用）"
            if split_f != 1.0:
                p_ref += (f"（株式分割 {split_desc} が決算期末より後で、Yahooの1株利益がまだ分割前の基準のため、"
                          f"1株配当を分割前の基準（×{split_f:g}）に直して計算）")
        else:
            p_disp = "―"
            p_ref = pn_txt + f"／{payout_why or '決算期ごとの1株配当と1株利益から算出できなかったため'}、算出せず採点から外しています"
        if yd.get("eps_filled") and is_num(payout_ni) and payout_src != "calc":
            p_ref += "（Yahoo Financeに1株利益の行が無いため、1株利益は純利益÷株式数で求めた概算。決算短信の値と数%ずれることがあり、ラインの近くでは判定が変わりうる）"
    else:
        p_disp = fmt_pct(payout_ni)
        p_ref = pn_txt + "／80%超は警戒。推移＝各期の1株配当÷EPS（行の値は予想/直近12ヶ月ベース）"
    M["配当"].append({"name": "配当性向（純利益ベース）", "v": payout_ni, "disp": p_disp,
                      "ref": p_ref,
                      "key": "payout_ni", "series": payout_series, "series_kind": "pct",
                      "series_current": payout_ni, "state": payout_state, "fy": payout_fy, "src": payout_src, "why": payout_why})
    M["配当"].append({"name": "ROE（配当の原資の効率）", "v": roe, "disp": fmt_pct(roe),
                      "ref": f"業種中央値 {fmt_pct(sec_avg.get('roe'))}／10%以上で優良" if sec_avg.get("roe") is not None else "10%以上で優良", "key": "roe"})

    # 累進配当・DOE の公式宣言（手管理リスト。宣言ありなら加点、なしは減点しない）
    pol = div_policies.get(yd["code"])
    if pol and "累進" in pol:
        dp_v, dp_disp = 106.0, f"{pol}（公式宣言あり）"
    elif pol == "DOE":
        dp_v, dp_disp = 100.0, "DOE（自己資本配当率を配当方針に明記）"
    else:
        dp_v, dp_disp = None, "公式宣言は確認できず（連続増配の実績で判断）"
    M["配当"].append({"name": "累進配当・DOE の宣言", "v": dp_v, "disp": dp_disp,
                      "ref": "手管理リスト（2026-09時点）。会社の中期経営計画・配当方針の最新開示で要確認",
                      "key": "div_policy"})

    # 減配履歴（連続非減配年数の裏側にある事実を可視化。過去の減配自体は恒久的な
    # 減点にはせず、その後の実績や累進配当・DOE宣言で現在の評価を見る）
    last_cut_fy = find_last_cut(dps_series) if len(dps_series) >= 3 else None
    if len(dps_series) < 3:
        cut_disp = "データ不足で判定不可"
    elif last_cut_fy is None:
        cut_disp = "減配歴なし（確認できたデータ範囲内）"
    else:
        yrs_txt = f"{streak_flat}年" if is_num(streak_flat) else "不明"
        if is_num(dp_v):
            cut_disp = f"最終減配 {last_cut_fy}年度（その後{yrs_txt}減配なし）。累進配当・DOE宣言があり現在は良好評価"
        elif is_num(streak_flat) and streak_flat >= 10:
            cut_disp = f"最終減配 {last_cut_fy}年度。その後{yrs_txt}間は減配なし＝現在は良好水準"
        elif is_num(streak_flat) and streak_flat >= 5:
            cut_disp = f"最終減配 {last_cut_fy}年度（{yrs_txt}前）。回復途上"
        else:
            cut_disp = f"最終減配 {last_cut_fy}年度（{yrs_txt}前）。直近の減配歴が新しく要注意"
    _dn = dps_notes_text(dps_notes, yf_fy[-1][0]) if (dps_notes and yf_fy) else None
    review_items = review_items_dps(dps_notes, yf_fy[-1][0], yd["code"]) if (dps_notes and yf_fy) else []
    if _dn:
        M["参考"].append({"name": "配当の年別データの整理（注記）", "v": None, "disp": _dn,
                          "ref": "支払い回数が通常より多い年の扱い。払い方の変更（年1回→年2回など）は残し、金額が急増した年は特別配当の疑いとして除く。"
                                 "迷う年だけを表示しています（採点には直接影響しません。連続増配などの数字に反映されます）",
                          "key": None})
    if len(dps_series) >= 2:   # 1株配当の推移（表示専用。上の「1株配当」グラフと同じデータ）
        _dp = [(fy, v) for fy, v in dps_series if is_num(v)]
        M["参考"].append({"name": "1株配当（推移）", "v": None,
                          "disp": " ← ".join(f"{fy}年度 {fmt_num(v, 1)}円" for fy, v in _dp[::-1][:5]),
                          "ref": f"1年間の1株あたり配当（{dps_src}）。グラフは直近9年度まで。参考値（採点には使いません）",
                          "key": None, "series": _dp, "series_kind": "eps", "series_all_values": True})
    M["参考"].append({"name": "減配履歴", "v": None, "disp": cut_disp,
                      "ref": "「連続非減配年数」の裏側にある事実。過去に減配があってもスコアを恒久的には"
                             "下げない：その後の非減配年数が長い（目安10年以上）か、累進配当・DOE宣言が"
                             "あれば現在の評価は良好になり得る（連続非減配年数・累進配当宣言の各スコアに反映済み）",
                      "key": None})
    # 過去の減配の一覧（表示専用）。IR BANKの決算期は区切り方が違うため、その場合は支払い単位の判定を使わない。
    try:
        if len(dps_series) >= 3:
            _chk = dividend_special_checker(yd["divs"], fye_month, dps_series) if dps_src.startswith("yfinance") else None
            M["参考"].extend(dividend_cut_rows(dps_series, False, _chk, "年度"))
    except Exception:
        pass

    # 配当の中身（記念・特別配当の疑い）
    if yd["divs"]:
        recent = [v for d0, v in yd["divs"] if (TODAY - d0).days <= 365 * 3]
        if len(recent) >= 3:
            srt = sorted(recent)
            med = srt[len(srt) // 2]
            mx = max(recent)
            if med > 0 and mx > med * 1.8:
                flags.append("直近3年の配当に、通常水準の1.8倍を超える回がある＝記念配当・特別配当が混じっている可能性。普通配当だけで利回りを見直すこと。")
            else:
                flags.append("直近の配当は普通配当のみと推定（突出した回なし）。ただし会社発表の内訳で最終確認を。")
    M["参考"].append({"name": "配当の中身（記念・特別の有無）", "v": None,
                      "disp": flags[-1] if flags else "配当データなし", "ref": "機械判定は目安。決算短信で確認", "key": None})
    M["参考"].append({"name": "配当方針の一次情報", "v": None,
                      "disp": "累進配当・DOE・配当性向目標などは会社の中期経営計画／決算説明資料で確認",
                      "ref": f"https://irbank.net/{yd['code']}/dividend", "key": None})

    # ---- 期待（バリュエーション）----
    per = info.get("trailingPE")
    pbr = info.get("priceToBook")
    per = per if is_num(per) and per > 0 else None
    pbr = pbr if is_num(pbr) and pbr > 0 else None
    if fin_guard and per:
        _pt, _ttm = fin_ttm_per(yd, price)
        if is_num(_pt) and not (0.5 <= per / _pt <= 2.0) and (_fo.get("per") or {}).get("status") != "ok":
            review_fin.append({"k": "per", "where": f"PER（Yahoo表示 {per:.1f}倍）",
                               "why": f"直近4四半期の純利益（{_ttm / 1e8:,.1f}億円）から求めたPERは{_pt:.1f}倍で、Yahoo表示と{per / _pt:.1f}倍ずれています。"
                                      "Yahooの1株利益に誤りがある可能性があるため、PER（業種比・過去レンジ内の位置・益回り）を採点から外しています",
                               "how": f"IR BANK（irbank.net/{yd['code']}/quarter）の四半期の純利益と、決算短信の直近4四半期の純利益を確認し、"
                                      "Yahooの値が誤りならそのまま「―」、Yahooが正しければ報告（基準の見直し）",
                               "keys": ["per_vs_sector", "per_band_pos"], "names": ["益回り（1÷PER）"]})
            _confirm_fin(review_fin[-1], _fo.get("per"))
            per = None
    if fin_guard and pbr:
        _eq = row(bsr, "Stockholders Equity", "Common Stock Equity")
        _so = info.get("sharesOutstanding")
        if _eq and is_num(_eq[0]) and _eq[0] > 0 and is_num(_so) and _so > 0 and is_num(price) and price > 0:
            _pc = price / (_eq[0] / _so)
            if not (0.6 <= _pc / pbr <= 1.6):
                # 決算期末の古い純資産で外れたときだけ、直近四半期の純資産で再確認する（整合すれば外さない。取得できないときは従来どおり外す）
                _pq = fin_quarter_pbr(yd.get("code"), price, _so)
                if _pq is not None:
                    _pc = _pq
            if not (0.6 <= _pc / pbr <= 1.6) and (_fo.get("pbr") or {}).get("status") != "ok":
                review_fin.append({"k": "pbr", "where": f"PBR（Yahoo表示 {pbr:.2f}倍）",
                                   "why": f"株価÷（純資産÷発行済株式数）で求めたPBRは{_pc:.2f}倍で、Yahoo表示と{_pc / pbr:.2f}倍ずれています。"
                                          "どちらが正しいか機械では決められないため、PBR（業種比）を採点から外しています",
                                   "how": f"IR BANK（irbank.net/{yd['code']}/results）の1株純資産（BPS）で、株価÷BPSを計算して確認",
                                   "keys": ["pbr_vs_sector"], "names": []})
                _confirm_fin(review_fin[-1], _fo.get("pbr"))
                pbr = None
    ey = (1 / per * 100) if per else None

    per_vs = safe_div(per, sec_avg.get("per"))
    pbr_vs = safe_div(pbr, sec_avg.get("pbr"))

    # 配当利回りの過去レンジ内の位置（yy・pm は上の 配当セクションで算出済み）
    yband_pos = None
    yrange = None
    yvals = [v for _, v in yy]
    if len(yvals) >= 3 and is_num(yld_fwd):
        lo, hi = min(yvals), max(yvals)
        yrange = (lo, hi)
        if hi > lo:
            yband_pos = max(0.0, min(1.0, (yld_fwd - lo) / (hi - lo)))

    chowder = (yld_fwd + dgr5) if is_num(yld_fwd) and is_num(dgr5) else None

    # PER の自社過去レンジ内の位置（yield_band_pos の PER 版）
    per_band_pos = None
    per_range = None
    eps_by_year = {}
    for y, e in zip(yd.get("is_years", []) or [], eps or []):
        if is_num(e) and e > 0:
            eps_by_year[y] = e
    # 業績が一時的に落ち込んだ年は PER が跳ねてレンジを壊すので除外
    eps_vals = sorted(eps_by_year.values())
    eps_med = eps_vals[len(eps_vals) // 2] if eps_vals else None
    pers = []  # [(year, PER)]
    for y in sorted(pm):
        if y == TODAY.year:
            continue
        e = eps_by_year.get(y)
        if e is None or pm[y] <= 0:
            continue
        if eps_med and e < 0.4 * eps_med:   # 業績急減の年は除外
            continue
        p_y = pm[y] / e
        if p_y > 60:                         # 外れ値の保険
            continue
        pers.append((y, p_y))
    pvals = [v for _, v in pers]
    if len(pvals) >= 3 and per:
        plo, phi = min(pvals), max(pvals)
        per_range = (plo, phi)
        if phi > plo:
            per_band_pos = max(0.0, min(1.0, (phi - per) / (phi - plo)))
    rb_per = ({"hist": pers, "current": per, "kind": "per", "low_is_cheap": True}
              if len(pvals) >= 3 and per else None)

    # 利回り − 10年国債スプレッド（金利敏感セクターのみ採点）
    rate_sens = jp_sector in rate_sensitive
    yield_spread = (yld_fwd - jgb_10y) if (rate_sens and is_num(yld_fwd) and is_num(jgb_10y)) else None

    M["期待"].append({"name": "PER（実績・対業種平均）", "v": per_vs, "disp": (fmt_num(per, 1) + "倍" if per else "―"),
                      "ref": f"業種平均 {fmt_num(sec_avg.get('per'),1)}倍（対平均 {fmt_num(per_vs,2)}倍）" if per_vs else "―", "key": "per_vs_sector"})
    M["期待"].append({"name": "PBR（実績・対業種平均）", "v": pbr_vs, "disp": (fmt_num(pbr, 2) + "倍" if pbr else "―"),
                      "ref": f"業種平均 {fmt_num(sec_avg.get('pbr'),1)}倍" + ("／1倍割れ＝東証改革の是正テーマ" if pbr and pbr < 1 else ""), "key": "pbr_vs_sector"})
    if per_range:
        M["期待"].append({"name": "PERの自社過去レンジ内の位置", "v": per_band_pos,
                          "disp": f"過去 {per_range[0]:.1f}〜{per_range[1]:.1f}倍 ／ 現在 {per:.1f}倍 ＝ 割安度 {per_band_pos*100:.0f}/100",
                          "ref": "0＝レンジ上端（高PER＝割高）／100＝下端（低PER＝割安）", "key": "per_band_pos", "rangeband": rb_per})
    else:
        M["期待"].append({"name": "PERの自社過去レンジ内の位置", "v": None, "disp": "履歴不足で算出不可",
                          "ref": "3年以上の株価・EPSが必要", "key": "per_band_pos"})
    M["参考"].append({"name": "益回り（1÷PER）", "v": None, "disp": fmt_pct(ey), "ref": "国債利回りとの比較に使う", "key": None})
    if yrange:
        M["期待"].append({"name": "配当利回りセオリー（自分の過去レンジ内の位置）", "v": yband_pos,
                          "disp": f"過去 {yrange[0]:.1f}〜{yrange[1]:.1f}% ／ 現在 {yld_fwd:.1f}% ＝ 割安度 {yband_pos*100:.0f}/100",
                          "ref": "0＝レンジ下端（低利回り＝割高）／100＝上端（高利回り＝割安）", "key": "yield_band_pos", "rangeband": rb_yield})
    else:
        M["期待"].append({"name": "配当利回りセオリー（過去レンジ内の位置）", "v": None, "disp": "履歴不足で算出不可", "ref": "5年以上の株価・配当が必要", "key": "yield_band_pos"})
    M["期待"].append({"name": "Chowderルール（利回り＋5年増配率）", "v": chowder, "disp": fmt_pct(chowder),
                      "ref": "合計12%以上で合格（公益・通信等は8%）／買い時スコアのうち"
                             "「利回り水準とChowder」24%の一部（利回りとほぼ折半＝単独でおよそ12%前後）",
                      "key": "chowder"})
    if rate_sens:
        M["期待"].append({"name": "利回り − 10年国債スプレッド", "v": yield_spread,
                          "disp": (f"{yld_fwd:.2f}% − {jgb_10y:.2f}% ＝ {yield_spread:+.2f}%" if yield_spread is not None else "利回り不明"),
                          "ref": f"「債券の代わり」需要のある業種。広いほど割安（2.5%以上が良好の目安）／国債は {fmt_num(jgb_10y,2)}%",
                          "key": "yield_spread"})
    else:
        M["期待"].append({"name": "利回り − 10年国債スプレッド", "v": None,
                          "disp": "金利敏感セクター外のため評価しない",
                          "ref": "公益・通信・不動産・鉄道・生活必需品・医薬・小売のみ採点", "key": "yield_spread"})

    # ---- テクニカル（採点しない・参考のみ）----
    tec = calc_technicals(yd["hist_d"])
    M["参考"].append({"name": "RSI(14)", "v": None,
                      "disp": (f"{tec['rsi']:.0f}" if tec["rsi"] is not None else "―") +
                              ("　売られすぎ水準" if tec["rsi"] is not None and tec["rsi"] < 30 else
                               "　買われすぎ水準" if tec["rsi"] is not None and tec["rsi"] >= 70 else "　中立"),
                      "ref": "短期すぎるため採点対象外。値動きの強弱を示す参考指標", "key": None})
    M["参考"].append({"name": "MACD(12,26,9)", "v": None, "disp": tec["macd_state"] or "―", "ref": "", "key": None})
    M["参考"].append({"name": "スローストキャスティクス(14,3,3)", "v": None, "disp": tec["stoch_state"] or "―", "ref": "", "key": None})

    ctx = {
        "per": per, "pbr": pbr, "yld_fwd": yld_fwd, "dgr5": dgr5,
        "yband_pos": yband_pos, "yrange": yrange, "dps_series": dps_series, "dps_src": dps_src,
        "review_items": review_fin + review_items,
        "payout_basis": payout_basis,
        "op_margin": op_margin, "roe": roe, "equity_ratio": equity_ratio,
        "streak_up": streak_up, "chowder": chowder, "tec": tec,
        "rev_series": rev, "ni_series": ni, "eps_series": eps,
        "fwd_dps": fwd_dps, "payout_ni": payout_ni,
        "fwd_dps_src": fwd_dps_src, "yield_basis": ("fiscal" if yy_fiscal else "calendar"),
        "per_band_pos": per_band_pos, "yield_spread": yield_spread, "jgb_10y": jgb_10y,
        "roic_vs": roic_vs, "earn_stab": earn_stab,
    }
    return M, flags, ctx


# ====================================================================
# スコアリング
# ====================================================================
DOMAIN_KEYS = {
    "業績": ["rev_cagr", "eps_cagr", "op_margin", "earnings_stability"],
    "財務": ["equity_ratio", "de", "net_de", "debt_to_ocf"],
    "キャッシュフロー": ["ocf_positive", "fcf_positive", "fcf_payout"],
    "配当": ["div_yield", "dgr5", "streak_up", "streak_flat", "payout_ni", "roe", "div_policy"],
    "期待": ["per_vs_sector", "pbr_vs_sector", "per_band_pos", "yield_band_pos", "chowder", "yield_spread"],
}


def rule_for(key, jp_sector, rules):
    base = dict(rules["default"].get(key, {}))
    ov = rules["overrides"].get(jp_sector, {})
    if key in ov:
        base.update(ov[key])
    return base or None


# 理論的に負を取らない指標（▲ゾーンの下限を 0 で止める）
NONNEG_KEYS = {"streak_up", "streak_flat", "cash_ratio", "equity_ratio",
               "op_margin", "debt_ratio", "div_yield"}


def score_metric(key, v, rule):
    """good / warn の2閾値の間を直線補間して 20〜110 点を返す（階段でなくスロープ）。
      good        → 100    warn        → 60    warn−幅（下限）→ 20
      good＋幅（別格）→ 110（上限）           それ以下 → 20 でフラット
    """
    if v is None or not rule:
        return None
    d = rule.get("dir")
    if d == "skip":
        return None

    if d in ("higher_better", "lower_better"):
        g, w = rule.get("good"), rule.get("warn")
        if not is_num(g) or not is_num(w):
            return None
        s = abs(g - w)
        if s == 0:  # 営業CF±など 実質2択
            ok = (v >= g) if d == "higher_better" else (v <= g)
            return 100.0 if ok else 20.0
        if d == "higher_better":
            lo = max(w - s, 0.0) if key in NONNEG_KEYS else (w - s)
            if v >= g + s:
                return 110.0
            if v >= g:
                return 100.0 + 10.0 * (v - g) / s
            if v >= w:
                return 60.0 + 40.0 * (v - w) / s
            if v > lo and (w - lo) > 0:
                return 20.0 + 40.0 * (v - lo) / (w - lo)
            return 20.0
        else:  # lower_better
            hi = w + s
            if v <= g - s:
                return 110.0
            if v <= g:
                return 100.0 + 10.0 * (g - v) / s
            if v <= w:
                return 60.0 + 40.0 * (w - v) / s
            if v <= hi:
                return 20.0 + 40.0 * (hi - v) / s
            return 20.0

    if d == "band":
        g, w = rule.get("good"), rule.get("warn")
        if not (isinstance(g, list) and isinstance(w, list)):
            return None
        g1, w1 = g[1], w[1]
        s = w1 - g1
        if v <= g1:
            return 100.0            # 帯型は「別格」加点なし（浅く収まっても100）
        if s <= 0:
            return 20.0
        if v <= w1:
            return 60.0 + 40.0 * (w1 - v) / s
        if v <= w1 + s:
            return 20.0 + 40.0 * ((w1 + s) - v) / s
        return 20.0
    return None


def metric_label(key, v, rule):
    """◎/△/▲ のラベルは従来どおり good / warn の閾値そのもので決める（据え置き）。"""
    if v is None or not rule:
        return None
    d = rule.get("dir")
    if d == "skip":
        return None
    if d == "higher_better":
        return "good" if v >= rule["good"] else "warn" if v >= rule["warn"] else "bad"
    if d == "lower_better":
        return "good" if v <= rule["good"] else "warn" if v <= rule["warn"] else "bad"
    if d == "band":
        g, w = rule["good"], rule["warn"]
        if g[0] <= v <= g[1]:
            return "good"
        if w[0] <= v <= w[1]:
            return "warn"
        return "bad"
    return None


def score_all(M, jp_sector, rules, is_simple, exclude_domains=()):
    excl_doms = set(exclude_domains or ())     # 配当株の日本株だけが渡す（業種ごとに採点しない分野）。既定は空＝従来どおり
    detail = {}
    dom_scores = {}
    by_key = {}  # key -> 採点済み item（グループ集計用）
    for dom, keys in DOMAIN_KEYS.items():
        excluded = (is_simple and dom in ("業績", "財務", "キャッシュフロー")) or dom in excl_doms
        pts = []
        rows_out = []
        for item in M.get(dom, []):
            k = item.get("key")
            if not k:
                continue
            if excluded:
                p, lab = None, None  # この業種は別基準。採点も行ごと判定もしない
            elif k == "rsi_score":
                p = item["v"] if is_num(item["v"]) else None  # 既に0〜110のスコア
                lab = "rsi"
            elif k == "div_policy":
                p = item["v"] if is_num(item["v"]) else None  # 宣言ありなら加点、なしは None
                lab = "good" if is_num(p) else None
            else:
                rl = rule_for(k, jp_sector, rules)
                p = score_metric(k, item["v"], rl)
                lab = metric_label(k, item["v"], rl)
            if p is not None:
                pts.append(p)
            row = {**item, "score": p, "label": lab}
            rows_out.append(row)
            by_key[k] = row
        detail[dom] = rows_out
        dom_scores[dom] = None if excluded else ((sum(pts) / len(pts)) if pts else None)

    # --- グループ集計 → 銘柄選定 / 買い時 の2スコア ---
    sg = rules["score_groups"]
    simple_ex = set(sg.get("simple_excludes", []))
    # 「本来は取れるべき指標」の集合。None が正常な指標（宣言なしで None の
    # div_policy、金利敏感セクター外で None の yield_spread）はカバレッジの
    # 分母に入れない＝データ欠損ではないため。
    BONUS_KEYS = {"div_policy", "yield_spread"}
    groups = {}          # group_name -> score(or None)
    heads = {}           # "選定" / "買い時" -> score(or None)
    coverage = {}        # "選定" / "買い時" -> (scored:int, possible:int)
    for head in ("選定", "買い時"):
        num = den = 0.0
        cov_scored = cov_possible = 0
        for gname, gdef in sg[head].items():
            excluded_grp = (is_simple and gname in simple_ex) or gname in excl_doms
            gpts = [by_key[k]["score"] for k in gdef["keys"]
                    if k in by_key and is_num(by_key[k]["score"])]
            gscore = None if excluded_grp else ((sum(gpts) / len(gpts)) if gpts else None)
            groups[gname] = gscore
            if gscore is not None:
                num += gdef["weight"] * gscore
                den += gdef["weight"]
            if not excluded_grp:
                for k in gdef["keys"]:
                    s = by_key.get(k, {}).get("score")
                    if k in BONUS_KEYS:
                        if is_num(s):        # 加点キーは実際に付いた時だけ数える
                            cov_scored += 1
                            cov_possible += 1
                    else:
                        cov_possible += 1
                        if is_num(s):
                            cov_scored += 1
        heads[head] = (num / den) if den else None
        coverage[head] = (cov_scored, cov_possible)

    return dom_scores, detail, groups, heads["選定"], heads["買い時"], coverage


# ====================================================================
# 判定文
# ====================================================================
# 2026-09-03、日本の代表的な配当・優良17銘柄で校正（batch_calib.py）。
# 銘柄選定 分布: min59 p25 79 中央値90 p75 94 max103
# 買い時   分布: min50 p25 53 中央値59 p75 64 max97（市場全体が割高寄りのため低め）
SEL_TIERS = (85, 68, 55)   # 長期保有できる配当株 / 及第点 / 質に不安あり / 基準を満たさない
TIM_TIERS = (72, 57, 45)   # 買い場（割安圏） / ほぼ妥当 / やや割高 / 割高で見送り


def _tier(score, tiers):
    """score → 'hi'/'mid'/'lo'/None"""
    if not is_num(score):
        return None
    hi, mid, lo = tiers
    return "hi" if score >= hi else "mid" if score >= mid else "lo" if score >= lo else "xlo"


def cov_label(pair):
    """(scored, possible) → (割合0-1, '高'/'中'/'低')"""
    scored, possible = pair
    if possible <= 0:
        return 0.0, "―"
    r = scored / possible
    return r, ("高" if r >= 0.85 else "中" if r >= 0.65 else "低")


SEL_LABEL = {"hi": "選定スコア上位（質・持続力とも高水準）", "mid": "選定スコア中位（一部に弱点）",
             "lo": "選定スコア下位（質に不安）", "xlo": "選定スコア基準未達", None: "判定不可（データ不足）"}
TIM_LABEL = {"hi": "買い時スコア上位（割安水準）", "mid": "買い時スコア中位（妥当水準）",
             "lo": "買い時スコア下位（やや割高水準）", "xlo": "買い時スコア最下位（割高水準）",
             None: "判定不可（PER・PBR・利回り履歴が不足）"}

# 象限コメントは「選定＝質、買い時＝現在の価格水準」の組み合わせをスコアの言葉のまま
# 記述する（売買を指示する表現にしない）。判断は読み手に委ねる。
QUADRANT = {
    ("hi", "hi"): "選定・買い時とも上位水準。",
    ("hi", "mid"): "選定は上位水準、買い時は中位（妥当水準）。",
    ("hi", "lo"): "選定は上位水準だが、買い時は下位（やや割高水準）。",
    ("hi", "xlo"): "選定は上位水準だが、買い時は最下位（割高水準）。",
    ("mid", "hi"): "買い時は上位（割安水準）だが、選定は中位（一部に弱点）。",
    ("mid", "mid"): "選定・買い時とも中位水準。",
    ("mid", "lo"): "選定は中位、買い時は下位（やや割高水準）。",
    ("mid", "xlo"): "選定は中位、買い時は最下位（割高水準）。",
    ("lo", "hi"): "買い時は上位（割安水準）だが、選定は下位（質に不安）。"
                   "低評価には理由があることが多い（バリュートラップの可能性）。",
    ("lo", "mid"): "選定スコアが基準未達の水準。",
    ("lo", "lo"): "選定・買い時とも下位水準。",
    ("lo", "xlo"): "選定は下位、買い時は最下位水準。",
    ("xlo", "hi"): "買い時は上位（割安水準）だが、選定は最下位水準。"
                    "低評価には理由があることが多い（バリュートラップの可能性）。",
    ("xlo", "mid"): "選定スコアが基準を大きく下回る水準。",
    ("xlo", "lo"): "選定・買い時とも下位水準。",
    ("xlo", "xlo"): "選定・買い時とも最下位水準。",
}


def verdicts(sel_score, tim_score, groups, dom_scores, ctx, sec_avg, is_simple, coverage):
    per, pbr = ctx["per"], ctx["pbr"]
    sig = []
    if per and sec_avg.get("per"):
        sig.append((sec_avg["per"] - per) / sec_avg["per"])
    if pbr and sec_avg.get("pbr"):
        sig.append((sec_avg["pbr"] - pbr) / sec_avg["pbr"])
    if ctx["yband_pos"] is not None:
        sig.append((ctx["yband_pos"] - 0.5) * 0.8)
    sig = [max(-0.5, min(0.5, s)) for s in sig]  # 1指標が支配しないよう頭打ち
    val_idx = sum(sig) / len(sig) if sig else None
    if val_idx is None:
        val_label = "判定不可（PER・PBR・利回り履歴が不足）"
    elif val_idx >= 0.12:
        val_label = "割安圏（業種平均・自分の過去レンジ比で安い）"
    elif val_idx <= -0.12:
        val_label = "割高圏（業種平均・過去レンジ比で高い）"
    else:
        val_label = "ほぼ妥当な水準"
    if pbr and pbr < 1:
        val_label += "／PBR1倍割れ"

    fin = dom_scores.get("財務")
    cf = dom_scores.get("キャッシュフロー")
    stab_vals = [x for x in (fin, cf) if x is not None]
    stab = sum(stab_vals) / len(stab_vals) if stab_vals else None
    if is_simple:
        stab_label = "簡易判定では未評価（財務・CFは構造的に別基準）"
    elif stab is None:
        stab_label = "判定不可"
    else:
        stab_label = "高い" if stab >= 88 else "中程度" if stab >= 68 else "低い（負債・CFに注意）"

    rc = cagr_of(ctx["rev_series"])
    ec = cagr_of(ctx["eps_series"])
    if is_simple:
        grow_label = "簡易判定では未評価（業績は参考欄に表示）"
    elif rc is None and ec is None:
        grow_label = "判定不可"
    elif (rc or 0) > 3 and (ec or 0) > 3:
        grow_label = "拡大（増収かつ増益）"
    elif (rc or -99) >= 0 and (ec or -99) >= -2:
        grow_label = "横ばい〜微増"
    else:
        grow_label = "縮小傾向（増配を配当性向の引き上げで支えていないか確認）"

    tec = ctx.get("tec") or {}
    macd = tec.get("macd_state")
    rsi = tec.get("rsi")
    short_bits = []
    if is_num(rsi):
        short_bits.append(f"RSI {rsi:.0f}" + ("（売られすぎ）" if rsi < 30 else "（買われすぎ）" if rsi >= 70 else "（中立）"))
    if macd:
        short_bits.append(macd)
    short_label = " ／ ".join(short_bits) if short_bits else "―"

    st_tier = _tier(sel_score, SEL_TIERS)
    ti_tier = _tier(tim_score, TIM_TIERS)
    quad = QUADRANT.get((st_tier or "mid", ti_tier or "mid"), "―")

    sel_cov = cov_label(coverage.get("選定", (0, 0)))
    tim_cov = cov_label(coverage.get("買い時", (0, 0)))
    if "低" in (sel_cov[1], tim_cov[1]):
        which = " と ".join(n for n, c in (("銘柄選定", sel_cov[1]), ("買い時", tim_cov[1])) if c == "低")
        quad = f"※データ不足（{which}のカバレッジ低）。点数は目安、参考程度に。　" + quad

    return {
        "選定ラベル": SEL_LABEL[st_tier],
        "買い時ラベル": TIM_LABEL[ti_tier],
        "総合コメント": quad,
        "割安・割高": val_label,
        "成長性": grow_label,
        "安定性": stab_label,
        "短期": short_label,
        "val_idx": val_idx,
        "選定cov": (coverage.get("選定", (0, 0)), sel_cov),
        "買い時cov": (coverage.get("買い時", (0, 0)), tim_cov),
    }


def cagr_of(series):
    if not series:
        return None
    xs = [x for x in series if is_num(x)]
    if len(xs) < 2:
        return None
    return cagr(xs[-1], xs[0], len(xs) - 1)


# ====================================================================
# 企業概要（yfinance info。事業内容の説明文は英語のみ＝Yahoo Financeの制約）
# ====================================================================
def build_company_overview(info):
    co = {
        "summary": info.get("longBusinessSummary"),
        "employees": info.get("fullTimeEmployees"),
        "city": info.get("city"),
        "country": info.get("country"),
        "website": info.get("website"),
    }
    co["has"] = bool(co["summary"] or co["employees"] or co["website"])
    return co


COMPANY_DISC = "※ 事業内容は yfinance（Yahoo Finance）由来の英語の説明文です。日本語の要約ではありません。"


def render_company_html(co):
    if not co or not co.get("has"):
        return ""
    rows = []
    loc = "、".join(x for x in (co.get("city"), co.get("country")) if x)
    if loc:
        rows.append(f'<div class="plain"><span class="mn">本社所在地</span>'
                    f'<span class="mv2">{html.escape(loc)}</span></div>')
    if is_num(co.get("employees")):
        rows.append(f'<div class="plain"><span class="mn">従業員数</span>'
                    f'<span class="mv2">{co["employees"]:,}名</span></div>')
    if co.get("website"):
        u = html.escape(co["website"])
        rows.append(f'<div class="plain"><span class="mn">Webサイト</span>'
                    f'<span class="mv2"><a href="{u}" target="_blank" rel="noopener">{u}</a></span></div>')
    summary_p = ""
    if co.get("summary"):
        summary_p = (f'<p class="rule"><b>事業内容（English・出典 Yahoo Finance）</b></p>'
                    f'<p style="white-space:pre-wrap">{html.escape(co["summary"])}</p>')
    return (f'<details class="chartbox"><summary>企業概要</summary>'
            f'<div class="mbody">{"".join(rows)}{summary_p}'
            f'<p class="rule" style="margin-top:10px">{COMPANY_DISC}</p></div></details>')


def render_company_md(co):
    if not co or not co.get("has"):
        return ""
    L = ["\n## 企業概要\n"]
    loc = "、".join(x for x in (co.get("city"), co.get("country")) if x)
    if loc:
        L.append(f"- **本社所在地**: {loc}")
    if is_num(co.get("employees")):
        L.append(f"- **従業員数**: {co['employees']:,}名")
    if co.get("website"):
        L.append(f"- **Webサイト**: {co['website']}")
    if co.get("summary"):
        L.append(f"\n**事業内容（English・出典 Yahoo Finance）**\n\n{co['summary']}")
    L.append(f"\n> {COMPANY_DISC}")
    return "\n".join(L)


# ====================================================================
# 直近決算・アナリスト予想（yfinance / Yahoo Finance 集計）
# ====================================================================
_RECO_JP = {"strong_buy": "強気買い", "buy": "買い", "hold": "中立",
            "underperform": "弱気", "sell": "売り", "none": "―"}


def quarterly_rows_jp(yd):
    """直近の四半期（最大5件）の売上高・営業利益・純利益を、M["参考"]に足せる「行」の形で返す（表示専用・採点には使わない）。
    yfinanceの四半期決算（各3か月の単独値）。取れた指標だけ。2件未満の指標は出さない。"""
    qr = yd.get("q_rows") or {}
    qd = yd.get("q_dates") or []

    def qrow(*labels):
        for lb in labels:
            if lb in qr:
                return qr[lb]
        return None

    def qlabel(d):
        d = str(d)
        return f"{d[2:4]}/{d[5:7]}" if len(d) >= 7 else d

    def build_row(name, s):
        pairs = [(qlabel(d), v) for d, v in zip(qd, s or []) if is_num(v)][:5][::-1]
        if len(pairs) < 2:
            return None
        yoy = None
        if s and len(s) >= 5 and is_num(s[0]) and is_num(s[4]) and s[4] > 0 and s[0] > 0:
            yoy = (s[0] / s[4] - 1) * 100
        disp = " ← ".join(f"{lb} {fmt_yen(v)}" for lb, v in pairs[::-1])
        ref = ("各四半期（3か月）の単独値。年月は四半期の末月。" + (f"直近は前年同期比 {yoy:+.1f}%。" if is_num(yoy) else "")
               + "参考値（採点には使いません）")
        return {"name": name, "v": None, "disp": disp, "ref": ref, "key": None,
                "series": pairs, "series_kind": "yen", "series_full_labels": True}

    rows = [build_row("売上高（直近の四半期）", qrow("Total Revenue", "Operating Revenue")),
            build_row("営業利益（直近の四半期）",
                      qrow("Operating Income", "Total Operating Income As Reported", "EBIT")),
            build_row("純利益（直近の四半期）", qrow("Net Income", "Net Income Common Stockholders"))]
    return [r for r in rows if r]


def investing_breakdown_rows(yd, usd=False, financial=False):
    """投資CFの内訳と、設備投資・利益の現金化の目安を M["参考"] に足せる「行」の形で返す（表示専用・採点には使わない）。
    FCF（yfinanceの Free Cash Flow ＝ 営業CF＋設備投資）に効くのは設備投資だけで、有価証券・預金等の出入りは入らない点を明示する。"""
    cr, cy = yd.get("cf_rows") or {}, yd.get("cf_years") or []
    fmt = _fmt_usd_big if usd else fmt_yen
    kind = "usd" if usd else "yen"

    def r(*labels):
        return row(cr, *labels)

    def at(s, i=0):
        return s[i] if s and len(s) > i and is_num(s[i]) else None

    def signed(v):
        return ("+" if v > 0 else "") + fmt(v)

    icf, ocf = r("Investing Cash Flow"), r("Operating Cash Flow")
    ppe, intg = r("Net PPE Purchase And Sale"), r("Net Intangibles Purchase And Sale")
    sec, biz = r("Net Investment Purchase And Sale"), r("Net Business Purchase And Sale")
    capex_gross = r("Capital Expenditure")
    rows = []

    # 直近期の内訳（合計＝設備投資＋有価証券等＋事業買収＋その他）
    tot = at(icf)
    cap_net = None
    if is_num(at(ppe)) or is_num(at(intg)):
        cap_net = (at(ppe) or 0.0) + (at(intg) or 0.0)
    elif is_num(at(capex_gross)):
        cap_net = at(capex_gross)
    if is_num(tot) and is_num(cap_net):
        sec0, biz0 = at(sec), at(biz)
        other = tot - cap_net - (sec0 or 0.0) - (biz0 or 0.0)
        parts = [f"設備投資 {signed(cap_net)}"]
        if is_num(sec0) and sec0 != 0:
            parts.append(f"有価証券等 {signed(sec0)}")
        if is_num(biz0) and biz0 != 0:
            parts.append(f"事業の取得・売却 {signed(biz0)}")
        if abs(other) >= max(abs(tot) * 0.02, 1.0):
            parts.append(f"その他 {signed(other)}")
        yr = f"{cy[0]}年度：" if cy else ""
        rows.append({"name": "投資CFの内訳（直近期）", "v": None,
                     "disp": f"{yr}" + " ／ ".join(parts) + f"（合計 {fmt(tot)}）",
                     "ref": "設備投資＝有形・無形固定資産の取得から売却を引いた純額。有価証券等＝購入と売却の差し引き（プラスは売却超）。"
                            "その他＝定期預金の出入りや分類されない分。FCF（営業CF−設備投資）に響くのは設備投資だけです。参考値（採点には使いません）",
                     "key": None})

    # 設備投資額（取得額）の推移
    cx = [abs(x) if is_num(x) else None for x in (capex_gross or [])]
    cxp = [(y, v) for y, v in zip(cy, cx) if is_num(v)][::-1] if cy and len(cy) == len(cx) else []
    if len(cxp) >= 2:
        rows.append({"name": "設備投資額（取得額・推移）", "v": None,
                     "disp": " ← ".join(fmt(v) for _, v in cxp[::-1]),
                     "ref": "Capital Expenditure（有形・無形固定資産の取得額）。FCFの計算で営業CFから差し引かれる金額。参考値",
                     "key": None, "series": cxp, "series_kind": kind})

    # 有価証券等の純増減の推移
    if sec and cy and len(cy) == len(sec):
        sp = [(y, v) for y, v in zip(cy, sec) if is_num(v)][::-1]
        if len(sp) >= 2 and any(v != 0 for _, v in sp):
            rows.append({"name": "有価証券等の純増減（推移）", "v": None,
                         "disp": " ← ".join(signed(v) for _, v in sp[::-1]),
                         "ref": "マイナス＝購入超（資金を運用に回した）、プラス＝売却超（運用資金を取り崩した）。FCFには入りません。参考値",
                         "key": None, "series": sp, "series_kind": kind})

    # 設備投資÷営業CF
    def ratio_row(name, num, den, ref, num_abs=False):
        if not (num and den and cy and len(num) == len(cy) == len(den)):
            return None
        items = []
        for y, n, d in zip(cy, num, den):
            if is_num(n) and is_num(d) and d > 0:
                items.append((y, (abs(n) if num_abs else n) / d * 100))
        if len(items) < 2:
            return None
        return {"name": name, "v": None, "disp": " ← ".join(f"{y}年度 {v:.0f}%" for y, v in items[:5]),
                "ref": ref, "key": None}

    # 銀行・保険・証券は営業CFが預金・貸出の増減で大きく振れるため、この2つの比率は意味を持たない
    rr = None if financial else ratio_row("設備投資÷営業CF", capex_gross, ocf,
                   "100%を超えると、本業で稼いだ現金より多く設備に使っている（FCFがマイナス）。参考値", True)
    if rr:
        rows.append(rr)

    # 営業CF÷純利益（利益の現金化）。年を揃えて比べる
    isr, isy = yd.get("is_rows") or {}, yd.get("is_years") or []
    ni = row(isr, "Net Income", "Net Income Common Stockholders", "Net Income Continuous Operations")
    if not financial and ocf and ni and cy and isy:
        nmap = {y: v for y, v in zip(isy, ni) if is_num(v)}
        items = [(y, o / nmap[y] * 100) for y, o in zip(cy, ocf)
                 if is_num(o) and y in nmap and nmap[y] > 0]
        if len(items) >= 2:
            rows.append({"name": "営業CF÷純利益（利益の現金化）", "v": None,
                         "disp": " ← ".join(f"{y}年度 {v:.0f}%" for y, v in items[:5]),
                         "ref": "100%を大きく下回る年が続くと、利益が売掛金・在庫などに化けて現金になっていない可能性。参考値",
                         "key": None})
    return rows


def build_earnings(yd, price):
    info = yd.get("info", {})
    ea = {"has": False, "q": [], "fwd": {}}

    eds = yd.get("earn_dates") or []
    if eds:
        last = eds[0]
        ea.update(disc_date=last["date"].isoformat(), eps_reported=last["reported"],
                  eps_est=last["est"], surprise=last["surprise"], has=True)

    qr, qd = yd.get("q_rows") or {}, yd.get("q_dates") or []

    def qrow(*labels):
        for lb in labels:
            if lb in qr:
                return qr[lb]
        return None
    # 米国株式など列が5つ以上ある場合は売上・利益の前年同期比が取れる
    for name, s in (("売上高", qrow("Total Revenue", "Operating Revenue")),
                    ("営業利益", qrow("Operating Income", "Total Operating Income As Reported", "EBIT")),
                    ("純利益", qrow("Net Income", "Net Income Common Stockholders"))):
        if s and is_num(s[0]) and len(s) >= 5 and is_num(s[4]) and s[4] != 0:
            ea["q"].append({"name": name, "val": s[0], "yoy": (s[0] / s[4] - 1) * 100})
    # 日本株の四半期は EPS 行と2列（当四半期・前年同四半期）だけのことが多い
    if not ea["q"]:
        eps_q = qrow("Diluted EPS", "Basic EPS")
        if eps_q and len(eps_q) >= 2 and is_num(eps_q[0]) and is_num(eps_q[1]) and eps_q[1] != 0:
            ea["q"].append({"name": "EPS（四半期）", "val": eps_q[0],
                            "yoy": (eps_q[0] / eps_q[1] - 1) * 100, "unit": "円"})
    if ea["q"]:
        ea["has"] = True
        ea["q_date"] = str(qd[0]) if qd else None

    sp = ea.get("surprise")
    prof = next((x["yoy"] for x in ea["q"] if x["name"] in ("営業利益", "純利益", "EPS（四半期）") and is_num(x["yoy"])), None)
    rev_yoy = next((x["yoy"] for x in ea["q"] if x["name"] == "売上高" and is_num(x["yoy"])), None)
    bits = []
    if is_num(rev_yoy) and is_num(prof):
        bits.append(("増収" if rev_yoy >= 0 else "減収") + ("増益" if prof >= 0 else "減益"))
    elif is_num(prof):
        bits.append("前年同期比 増益" if prof >= 0 else "前年同期比 減益")
    if is_num(sp):
        bits.append("市場予想を上回る" if sp >= 5 else "市場予想を下回る" if sp <= -5 else "ほぼ予想どおり")
    ea["verdict"] = "／".join(bits) if bits else "判定に必要な四半期データ・予想が不足"

    def _g(x):  # 成長率(%)。実額推定がずれて桁違いの値になることがあるので±60%で足切り
        v = x * 100 if is_num(x) else None
        return v if (is_num(v) and abs(v) <= 60) else None

    ee, re_ = yd.get("earn_est") or {}, yd.get("rev_est") or {}
    for pk, label in (("0y", "今期"), ("+1y", "来期")):
        e = ee.get(pk) or {}
        if is_num(e.get("avg")):
            ea["fwd"][pk] = {
                "label": label, "eps": e["avg"], "n": e.get("n"),
                "growth": _g(e.get("growth")),
                "per": (price / e["avg"]) if (is_num(price) and e["avg"] > 0) else None,
            }
    r0 = re_.get("0y") or {}
    if is_num(r0.get("avg")):
        ea["fwd_rev"] = {"avg": r0["avg"], "n": r0.get("n"), "growth": _g(r0.get("growth"))}
    ea["next_earn"] = yd["next_earn"].isoformat() if yd.get("next_earn") else None

    pt = yd.get("price_targets") or {}
    mean = pt.get("mean") or info.get("targetMeanPrice")
    if is_num(mean):
        ea["target"] = {
            "mean": mean, "high": pt.get("high") or info.get("targetHighPrice"),
            "low": pt.get("low") or info.get("targetLowPrice"),
            "vs": (mean / price - 1) * 100 if is_num(price) and price > 0 else None,
        }
    ea["reco"] = {"key": info.get("recommendationKey"), "mean": info.get("recommendationMean"),
                  "n": info.get("numberOfAnalystOpinions")}
    if ea.get("target") or ea["fwd"] or ea.get("next_earn"):
        ea["has"] = True
    return ea


EARN_DISC = ("※ yfinance（Yahoo Finance）のアナリスト集計。日本株は対象アナリストが少なく、"
             "予想が古い・欠損することがある。四半期のEPS実績/予想もyfinance換算で誤差あり。"
             "会社の正式な業績予想は決算短信・決算説明資料で必ず確認すること。")


def _earn_rows(ea):
    """(見出し, 本文) のリストを返す（HTML/MD 共通の素材）。"""
    R = []
    qs = list(ea.get("q") or [])
    # 四半期EPSが開示EPSとほぼ同じなら、別行にせず前年同期比だけをEPS行に添える
    epr = ea.get("eps_reported")
    merged_yoy = None
    if len(qs) == 1 and qs[0].get("unit") == "円" and is_num(epr) and epr != 0 \
            and abs(qs[0]["val"] / epr - 1) <= 0.02 and is_num(qs[0]["yoy"]):
        merged_yoy = qs[0]["yoy"]
        qs = []
    if is_num(epr):
        s = f"実績 {fmt_num(epr,1)}円"
        if is_num(merged_yoy):
            s += f"（前年同期比 {merged_yoy:+.1f}%）"
        if is_num(ea.get("eps_est")):
            s += f" ／ 事前予想 {fmt_num(ea['eps_est'],1)}円"
        if is_num(ea.get("surprise")):
            s += f" ／ サプライズ {ea['surprise']:+.1f}%"
        head = "直近決算 EPS" + (f"（開示 {ea['disc_date']}）" if ea.get("disc_date") else "")
        R.append((head, s))
    if qs:
        parts = []
        for x in qs:
            v = f"{fmt_num(x['val'],1)}円" if x.get("unit") == "円" else fmt_yen(x["val"])
            t = f"{x['name']} {v}"
            if is_num(x["yoy"]):
                t += f"（前年同期比 {x['yoy']:+.1f}%）"
            parts.append(t)
        R.append(("直近四半期" + (f"（{ea['q_date']}）" if ea.get("q_date") else ""), " ／ ".join(parts)))
    R.append(("決算の評価（機械判定）", ea.get("verdict", "―")))
    fw = []
    for pk in ("0y", "+1y"):
        f = ea["fwd"].get(pk)
        if not f:
            continue
        t = f"{f['label']}予想EPS {fmt_num(f['eps'],1)}円"
        if is_num(f["growth"]):
            t += f"（前期比 {f['growth']:+.1f}%）"
        if is_num(f["per"]):
            t += f" ／ 予想PER {fmt_num(f['per'],1)}倍"
        if is_num(f["n"]):
            t += f" ／ {int(f['n'])}名"
        fw.append(t)
    if ea.get("fwd_rev") and is_num(ea["fwd_rev"]["avg"]):
        rr = ea["fwd_rev"]
        t = f"今期予想 売上 {fmt_yen(rr['avg'])}"
        if is_num(rr["growth"]):
            t += f"（前期比 {rr['growth']:+.1f}%）"
        fw.append(t)
    if fw:
        R.append(("今後の見通し（アナリスト予想）", " ／ ".join(fw)))
    if ea.get("next_earn"):
        R.append(("次回決算 予定日", ea["next_earn"]))
    t = ea.get("target")
    if t and is_num(t.get("mean")):
        s = f"平均 {fmt_num(t['mean'],0)}円"
        if is_num(t.get("vs")):
            s += f"（現在株価比 {t['vs']:+.1f}%）"
        if is_num(t.get("high")) and is_num(t.get("low")):
            s += f" ／ 高値 {fmt_num(t['high'],0)} ・ 安値 {fmt_num(t['low'],0)}"
        R.append(("アナリスト目標株価", s))
    rc = ea.get("reco") or {}
    if rc.get("key") or is_num(rc.get("mean")):
        s = _RECO_JP.get((rc.get("key") or "none"), rc.get("key") or "―")
        if is_num(rc.get("mean")):
            s += f"（{rc['mean']:.2f}／1=強気・5=弱気）"
        if is_num(rc.get("n")):
            s += f" ／ 対象 {int(rc['n'])}名"
        R.append(("アナリスト・レーティング", s))
    return R


def render_earn_html(ea):
    if not ea or not ea.get("has"):
        return ""
    rows = "".join(f'<div class="plain"><span class="mn">{h}</span>'
                   f'<span class="mv2">{b}</span></div>' for h, b in _earn_rows(ea))
    return (f'<h2>直近決算とアナリスト予想</h2>'
            f'<div class="legend">{EARN_DISC}</div>{rows}')


def render_earn_md(ea):
    if not ea or not ea.get("has"):
        return ""
    L = ["\n## 直近決算とアナリスト予想\n", f"> {EARN_DISC}\n"]
    for h, b in _earn_rows(ea):
        L.append(f"- **{h}**: {b}")
    return "\n".join(L)


# ====================================================================
# SVG チャート
# ====================================================================
def nice_ticks(lo, hi, target=4):
    """[lo, hi] を目盛りに割る（1/2/2.5/5 刻み）。"""
    if not (hi > lo):
        return [lo]
    raw = (hi - lo) / max(target, 1)
    mag = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    step = 10.0 * mag
    for m in (1, 2, 2.5, 5, 10):
        if raw / mag <= m:
            step = m * mag
            break
    v = math.ceil(lo / step) * step
    out = []
    while v <= hi + step * 1e-9 and len(out) < 12:
        out.append(round(v, 10))
        v += step
    return out


def _fmt_usd_big(v):
    """米国株レポート用。大きなUSD金額を $B/$M/$K で。analyze_us と表記を揃える。"""
    if not is_num(v):
        return "―"
    a = abs(v)
    sign = "-" if v < 0 else ""
    if a >= 1e9:
        return f"{sign}${a/1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}${a/1e6:,.0f}M"
    if a >= 1e3:
        return f"{sign}${a/1e3:,.1f}K"
    return f"{sign}${a:,.0f}"


def _tick_fmt(v, kind):
    if kind == "pct":
        return f"{v:.1f}%" if abs(v) < 10 else f"{v:.0f}%"
    if kind == "usd":
        a = abs(v)
        if a >= 1e9:
            return f"${v/1e9:.1f}B"
        if a >= 1e6:
            return f"${v/1e6:.0f}M"
        if a >= 1e3:
            return f"${v/1e3:.0f}K"
        return f"${v:,.0f}"
    if kind == "eps_usd":
        return f"${v:,.2f}"
    if kind == "usd_px":
        return f"${v:,.2f}" if abs(v) < 100 else f"${v:,.0f}"
    if kind in ("eps", "price", "dps"):
        return f"{v:,.0f}"
    if kind == "per":
        return f"{v:.1f}"
    a = abs(v)  # yen
    if a >= 1e12:
        return f"{v/1e12:.1f}兆"
    if a >= 1e8:
        return f"{v/1e8:,.0f}億"
    if a >= 1e4:
        return f"{v/1e4:,.0f}万"
    return f"{v:,.0f}"


def _yscale(lo, hi, py, LX, RX, kind, target=4):
    """y 軸目盛り（水平線＋左ラベル）の SVG 断片を返す。"""
    out = []
    for t in nice_ticks(lo, hi, target):
        ty = py(t)
        out.append(f'<line x1="{LX}" y1="{ty:.0f}" x2="{RX}" y2="{ty:.0f}" stroke="var(--line)" stroke-width="1"/>')
        out.append(f'<text x="{LX-4}" y="{ty+3:.0f}" class="cm" style="text-anchor:end">{_tick_fmt(t, kind)}</text>')
    return "".join(out)


def svg_price(hist_m):
    if hist_m is None or getattr(hist_m, "empty", True):
        return "<p class='muted'>株価履歴なし</p>"
    pts = [(idx.to_pydatetime().date(), float(r["Close"])) for idx, r in hist_m.iterrows()
           if r.get("Close") is not None and not (isinstance(r["Close"], float) and math.isnan(r["Close"]))]
    if len(pts) < 4:
        return "<p class='muted'>株価履歴なし</p>"
    W, H, LX, RX, TP, BT = 620, 184, 52, 606, 26, 22
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0, x1 = xs[0].toordinal(), xs[-1].toordinal()
    lo, hi = min(ys), max(ys)
    pad = (hi - lo) * 0.08 or 1.0
    lo_ax, hi_ax = lo - pad, hi + pad

    def px(d):
        return LX + (d.toordinal() - x0) / (x1 - x0 or 1) * (RX - LX)

    def py(v):
        return TP + (1 - (v - lo_ax) / (hi_ax - lo_ax)) * (H - TP - BT)

    grid = _yscale(lo, hi, py, LX, RX, "price")
    # x 軸：年ラベル
    xlab = []
    for yr in range(xs[0].year, xs[-1].year + 1):
        d = dt.date(yr, 1, 1)
        if x0 <= d.toordinal() <= x1:
            xlab.append(f'<text x="{px(d):.0f}" y="{H-6}" class="cx">{str(yr)[-2:]}</text>')
    d = "M " + " L ".join(f"{px(x):.1f},{py(y):.1f}" for x, y in pts)
    last = pts[-1][1]
    return (f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="株価の推移">'
            f'{grid}{"".join(xlab)}'
            f'<path d="{d}" fill="none" stroke="var(--accent)" stroke-width="2"/>'
            f'<text x="{LX}" y="14" class="ct">株価（円）　{xs[0].year}年〜　'
            f'高値 {hi:,.0f} / 安値 {lo:,.0f} / 直近 {last:,.0f}</text></svg>')


DPS_CHART_CSS = (".chartclk{flex:1;min-width:280px;cursor:pointer}.chartclk .chart{display:block;width:100%;box-sizing:border-box}"
                 ".chartclk:hover .chart{border-color:var(--accent)}"
                 ".chartnote{margin:8px 0 14px;padding:12px 14px;background:var(--card);border:1px solid var(--line);border-radius:10px;font-size:13px;line-height:1.7}"
                 ".chartnote p{margin:4px 0}.chartnote ul{margin:4px 0 0 18px;padding:0}")


def dps_chart_wrap(svg):
    """1株配当のグラフ：クリックで「年率」の説明（dps_chart_note_html）を開閉する。配当履歴なしのときはそのまま返す。"""
    if not svg.startswith("<svg"):
        return svg
    return ('<div class="chartclk" role="button" tabindex="0" title="クリックで「年率」の説明が開きます" '
            'onclick="var n=document.getElementById(\'dpsnote\');n.hidden=!n.hidden" '
            'onkeydown="if(event.key===\'Enter\'||event.key===\' \'){this.click();event.preventDefault()}">' + svg + '</div>')


def dps_chart_note_html(svg):
    """1株配当グラフの下に置く、案内の一文と説明の箱（初期は非表示）。"""
    if not svg.startswith("<svg"):
        return ""
    return ('<p class="muted" style="font-size:12px;margin:2px 0">1株配当のグラフをクリックすると、「年率」の説明が出ます（もう一度クリックで閉じます）。</p>'
            '<div id="dpsnote" class="chartnote" hidden>'
            '<b>グラフの「年率」とは</b>'
            '<p>表示している<b>最初の年から最後の年まで</b>の、1株配当の<b>年平均成長率（CAGR）</b>です。'
            '最初の年の配当が、毎年同じ割合で増えて最後の年の配当になったと考えたときの、1年あたりの増加率です。</p>'
            '<p>計算：<b>年率 ＝（最後の年の配当 ÷ 最初の年の配当）の「年数」乗根 − 1</b>　（年数 ＝ 最後の年 − 最初の年 ＝ 棒の数 − 1）<br>'
            '例：13年で15円 → 80円（約5.3倍）なら、年率は約13.7%。</p>'
            '<ul>'
            '<li>途中の年の増減は計算に入りません。最初と最後の2点だけで決まります。</li>'
            '<li>表示は最大で直近14年分です。14年より長い履歴があっても、直近14年だけを使います。</li>'
            '<li>最初か最後の配当が0以下のときは「―」と表示されます。</li>'
            '<li>特別配当・記念配当が最初か最後の年に含まれると、年率が高く（または低く）出ます。</li>'
            '<li>指標の「増配率（直近5年・年率）」は、直近5年だけで同じ計算をしたものです（Chowderルールにも使います）。</li>'
            '</ul></div>')


def svg_dps(dps_series, src):
    if not dps_series or len(dps_series) < 2:
        return "<p class='muted'>配当履歴なし</p>"
    data = dps_series[-14:]
    W, H, LX, RX, TP, BT = 620, 194, 48, 604, 26, 24
    vals = [v for _, v in data]
    hi = max(vals) or 1.0
    hi_ax = hi * 1.12
    n = len(data)

    def py(v):
        return TP + (1 - v / hi_ax) * (H - TP - BT)

    bw = (RX - LX) / n * 0.6
    parts = [_yscale(0.0, hi, py, LX, RX, "dps")]
    for i, (yr, v) in enumerate(data):
        x = LX + (i + 0.5) * (RX - LX) / n - bw / 2
        y = py(v)
        parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{H-BT-y:.1f}" fill="var(--accent)" opacity="0.85"/>')
        parts.append(f'<text x="{x+bw/2:.1f}" y="{H-6:.0f}" class="cx">{str(yr)[-2:]}</text>')
    gr = cagr(vals[0], vals[-1], len(vals) - 1)
    return (f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="1株配当の推移">'
            f'{"".join(parts)}'
            f'<text x="{LX}" y="14" class="ct">1株配当（円・{src}）　{data[0][0]}→{data[-1][0]}　年率 {fmt_pct(gr)}</text></svg>')


def _short_disp(s):
    s = re.split(r"\s*[←／/]\s*", s or "")[0].strip()
    return s[:16]


def _trend_zones(rule):
    """rule → [(lo_val, hi_val, cls, label)] の3ゾーン（値が None＝±∞ の意味）。
    scoreと同じ good/warn 閾値で ◎/△/▲ を区切る。"""
    if not rule:
        return []
    d = rule.get("dir")
    g, w = rule.get("good"), rule.get("warn")
    if d == "higher_better" and is_num(g) and is_num(w):
        return [(g, None, "hi", "◎ 良好"), (w, g, "mid", "△ 注意"), (None, w, "lo", "▲ 弱い")]
    if d == "lower_better" and is_num(g) and is_num(w):
        return [(None, g, "hi", "◎ 良好"), (g, w, "mid", "△ 注意"), (w, None, "lo", "▲ 弱い")]
    if d == "band" and isinstance(g, list) and isinstance(w, list):
        return [(g[0], g[1], "hi", "◎ 良好"), (g[1], w[1], "mid", "△ 注意"), (w[1], None, "lo", "▲ 弱い")]
    return []


def _svg_trend_bars(pairs, kind, full_labels=False, all_values=False):
    """金額の推移（[(year|None, val)] 古い順・2件以上）を縦棒で。棒は必ず0から伸ばす（マイナスは下向き・灰色）。
    値ラベルは5本以下なら全部、6本以上は両端だけ（all_values=True なら本数によらず全部。6本以上は少し小さい字にし、
    それでも隣と重なりそうなら1本おきに上下へずらす）。各棒に title（ホバーで年と値）。サイズは折れ線（svg_trend）と同じ。"""
    fmt_v = (fmt_yen if kind == "yen" else
             _fmt_usd_big if kind == "usd" else
             (lambda x: "$" + fmt_num(x, 2)) if kind == "eps_usd" else
             (lambda x: fmt_num(x, 1) + "円"))          # eps（1株利益・1株配当）
    vals = [v for _, v in pairs]
    lo, hi = min(0.0, min(vals)), max(0.0, max(vals))
    if hi == lo:
        hi = lo + 1.0
    W, H = 456, 112
    LX, RX, TP, BT = 48, 392, 16, 20
    n = len(pairs)
    slot = (RX - LX) / n
    labs = [fmt_v(v) for _, v in pairs]
    small = all_values and n > 5
    fs = 8 if small else 9
    est_w = max(sum(fs if ord(ch) > 0x2000 else fs * 0.58 for ch in t) for t in labs)   # ラベル幅の見積もり
    stagger = small and est_w > slot - 2          # 隣のラベルと重なりそうなら1本おきに上下へずらす
    pad = (hi - lo) * (0.38 if stagger else 0.2)
    hi_ax = hi + pad if hi > 0 else 0.0
    lo_ax = lo - pad if lo < 0 else 0.0
    bw = min(slot * 0.62, 34.0)

    def py(v):
        return TP + (1 - (v - lo_ax) / (hi_ax - lo_ax)) * (H - TP - BT)

    parts = [_yscale(lo, hi, py, LX, RX, kind, target=3)]
    y0 = py(0.0)
    for i, (y, v) in enumerate(pairs):
        cx = LX + (i + 0.5) * slot
        yv = py(v)
        top, h = min(yv, y0), abs(y0 - yv)
        col = "var(--accent)" if v >= 0 else "var(--muted)"   # 投資CF・財務CFのマイナスは普通のことなので、赤（悪い）にしない
        tip = (f"{y}：" if y is not None else "") + fmt_v(v)
        parts.append(f'<rect x="{cx-bw/2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{max(h, 0.8):.1f}" '
                     f'fill="{col}" opacity="0.85"><title>{tip}</title></rect>')
        if y is not None:
            parts.append(f'<text x="{cx:.0f}" y="{H-6}" class="cx">{str(y) if full_labels else str(y)[-2:]}</text>')
        if all_values or n <= 5 or i in (0, n - 1):   # 5本以下は全部の棒に値、6本以上は両端だけ（重なり防止）
            off = 9 if (stagger and i % 2 == 1) else 0
            ly = (top - 4 - off) if v >= 0 else (top + h + 10 + off)
            st = "text-anchor:middle" + (f";font-size:{fs}px" if small else "")
            parts.append(f'<text x="{cx:.0f}" y="{ly:.0f}" class="cm" style="{st}">{labs[i]}</text>')
    parts.append(f'<line x1="{LX}" y1="{y0:.0f}" x2="{RX}" y2="{y0:.0f}" stroke="var(--muted)" stroke-width="1"/>')
    return (f'<svg viewBox="0 0 {W} {H}" class="chart trend" role="img" aria-label="推移（縦棒）">'
            + "".join(parts) + "</svg>")


def svg_trend(pairs, kind="yen", current=None, rule=None, full_labels=False, all_values=False):
    """[(year|None, val)] 古い順 → 小さな折れ線（y軸目盛りつき）。負値は0基準線。
    current を渡すと右端に「現在」マーカー。rule を渡すと ◎/△/▲ ゾーンを塗り分け。"""
    pairs = [p for p in pairs if is_num(p[1])][-9:]
    if len(pairs) < 2:
        return ""
    if kind in ("yen", "usd", "eps", "eps_usd") and current is None and not rule:
        return _svg_trend_bars(pairs, kind, full_labels, all_values)   # 金額（売上・利益・CF）と1株利益・1株配当は縦棒
    zones = _trend_zones(rule)
    edges = [e for z in zones for e in (z[0], z[1]) if is_num(e)]
    ys = [v for _, v in pairs] + ([current] if is_num(current) else []) + edges
    lo, hi = min(ys), max(ys)
    if hi == lo:
        hi = lo + max(abs(lo) * 0.1, 1.0)
    pad = (hi - lo) * 0.16
    lo_ax, hi_ax = lo - pad, hi + pad
    has_cur = is_num(current)
    has_zone = bool(zones)
    W, H = (508 if has_zone else 456), 112
    LX, TP, BT = 48, 16, 20
    RX = 356 if has_cur else (372 if has_zone else 392)
    CX = RX + 30                      # 「現在」点の x
    n = len(pairs)
    fmt_end = (fmt_yen if kind == "yen" else
               _fmt_usd_big if kind == "usd" else
               (lambda x: "$" + fmt_num(x, 2)) if kind == "eps_usd" else
               (lambda x: fmt_num(x, 1) + "%") if kind == "pct" else
               (lambda x: fmt_num(x, 1) + "円"))

    def px(i):
        return LX + i / (n - 1) * (RX - LX)

    def py(v):
        return TP + (1 - (v - lo_ax) / (hi_ax - lo_ax)) * (H - TP - BT)

    grid_r = CX if has_cur else RX
    parts = []
    # ◎/△/▲ ゾーンの帯＋境界線
    zcol = {"hi": "var(--hi)", "mid": "var(--mid)", "lo": "var(--lo)"}
    for zl, zh, cls, lab in zones:
        y_top = TP if zh is None else py(zh)
        y_bot = (H - BT) if zl is None else py(zl)
        y0, y1 = min(y_top, y_bot), max(y_top, y_bot)
        y0 = max(TP, y0)
        y1 = min(H - BT, y1)
        if y1 - y0 > 1:
            parts.append(f'<rect x="{LX}" y="{y0:.0f}" width="{grid_r-LX}" height="{y1-y0:.0f}" fill="{zcol[cls]}" opacity="0.11"/>')
            if y1 - y0 > 10:
                parts.append(f'<text x="{grid_r+4}" y="{(y0+y1)/2+3:.0f}" class="cm" '
                             f'style="fill:{zcol[cls]}">{lab}</text>')
    for zl, zh, cls, lab in zones:
        b = zl if zl is not None else zh
        if is_num(b) and lo_ax < b < hi_ax:
            by = py(b)
            parts.append(f'<line x1="{LX}" y1="{by:.0f}" x2="{grid_r}" y2="{by:.0f}" '
                         f'stroke="{zcol[cls]}" stroke-dasharray="4 3" stroke-width="1.2"/>')
    parts.append(_yscale(lo, hi, py, LX, grid_r, kind, target=3))
    ticks = [round(t, 10) for t in nice_ticks(lo, hi, 3)]
    if not zones and lo_ax < 0 < hi_ax and 0.0 not in ticks:
        zy = py(0.0)
        parts.append(f'<line x1="{LX}" y1="{zy:.0f}" x2="{grid_r}" y2="{zy:.0f}" '
                     f'stroke="var(--inkFaint,#9aa6af)" stroke-dasharray="2 2" stroke-width="1"/>')
    poly = " ".join(f"{px(i):.0f},{py(v):.0f}" for i, (_, v) in enumerate(pairs))
    parts.append(f'<polyline points="{poly}" fill="none" stroke="var(--accent)" stroke-width="2"/>')
    for i, (y, v) in enumerate(pairs):
        parts.append(f'<circle cx="{px(i):.0f}" cy="{py(v):.0f}" r="2.4" fill="var(--accent)"/>')
        if y is not None:
            parts.append(f'<text x="{px(i):.0f}" y="{H-6}" class="cx">{str(y) if full_labels else str(y)[-2:]}</text>')
    for i in (0, n - 1):
        v = pairs[i][1]
        anch = "start" if i == 0 else "end"
        parts.append(f'<text x="{px(i):.0f}" y="{py(v)-6:.0f}" class="cm" '
                     f'style="text-anchor:{anch}">{fmt_end(v)}</text>')
    if has_cur:
        ly, cyv = py(pairs[-1][1]), py(current)
        parts.append(f'<line x1="{px(n-1):.0f}" y1="{ly:.0f}" x2="{CX}" y2="{cyv:.0f}" '
                     f'stroke="var(--fg)" stroke-dasharray="3 2" stroke-width="1.4"/>')
        parts.append(f'<circle cx="{CX}" cy="{cyv:.0f}" r="3" fill="var(--fg)"/>')
        parts.append(f'<text x="{CX}" y="{cyv-6:.0f}" class="cm" style="text-anchor:end">{fmt_end(current)}</text>')
        parts.append(f'<text x="{CX}" y="{H-6}" class="cx">現在</text>')
    return (f'<svg viewBox="0 0 {W} {H}" class="chart trend" role="img" aria-label="推移">'
            + "".join(parts) + "</svg>")


def svg_rangeband(rb, title):
    """RSI風。値を y 軸に、履歴レンジを 低/標準/高 の3ゾーンに塗り分け、
    年次履歴の折れ線＋「現在」マーカーを重ねる。"""
    hist = [(y, v) for y, v in (rb.get("hist") or []) if is_num(v)]
    cur = rb.get("current")
    kind = rb.get("kind", "pct")
    up_cheap = not bool(rb.get("low_is_cheap"))   # True＝上ゾーンが割安（利回り）
    if len(hist) < 3 or not is_num(cur):
        return ""
    fmt = (lambda x: fmt_num(x, 2) + "%") if kind == "pct" else (lambda x: fmt_num(x, 1) + "倍")
    vals = [v for _, v in hist]
    vmin, vmax = min(vals), max(vals)
    rng = (vmax - vmin) or 1.0
    lo_ax, hi_ax = min(vmin, cur), max(vmax, cur)
    pad = (hi_ax - lo_ax) * 0.10 or 1.0
    lo_ax -= pad
    hi_ax += pad
    span = hi_ax - lo_ax
    t1, t2 = vmin + rng / 3, vmin + 2 * rng / 3
    W, H, LX, RX, TP, BT = 476, 156, 46, 336, 18, 22
    n = len(hist)

    def py(v):
        return TP + (1 - (v - lo_ax) / span) * (H - TP - BT)

    def px(i):
        return LX + (i / max(n - 1, 1)) * (RX - LX)

    col_up = "var(--hi)" if up_cheap else "var(--lo)"
    col_dn = "var(--lo)" if up_cheap else "var(--hi)"
    if kind == "pct":
        lab_up, lab_dn = "割安（高利回り）", "割高（低利回り）"
    else:
        lab_up, lab_dn = "割高（高PER）", "割安（低PER）"
    P = []
    for y0, y1, col, lab in ((TP, py(t2), col_up, lab_up),
                             (py(t2), py(t1), "var(--na)", "標準"),
                             (py(t1), H - BT, col_dn, lab_dn)):
        P.append(f'<rect x="{LX}" y="{y0:.0f}" width="{RX-LX}" height="{max(1.0,y1-y0):.0f}" fill="{col}" opacity="0.14"/>')
        P.append(f'<text x="{RX+5}" y="{(y0+y1)/2+3:.0f}" class="cm">{lab}</text>')
    tlo, thi = min(vals + [cur]), max(vals + [cur])
    P.append(_yscale(tlo, thi, py, LX, RX, kind, target=3))
    poly = " ".join(f"{px(i):.0f},{py(v):.0f}" for i, (_, v) in enumerate(hist))
    P.append(f'<polyline points="{poly}" fill="none" stroke="var(--muted)" stroke-width="1.5"/>')
    for i, (yr, v) in enumerate(hist):
        P.append(f'<circle cx="{px(i):.0f}" cy="{py(v):.0f}" r="2.2" fill="var(--muted)"/>')
        if yr is not None:
            P.append(f'<text x="{px(i):.0f}" y="{H-6}" class="cx">{str(yr)[-2:]}</text>')
    cy = py(max(lo_ax, min(hi_ax, cur)))
    P.append(f'<line x1="{LX}" y1="{cy:.0f}" x2="{RX+10}" y2="{cy:.0f}" stroke="var(--fg)" stroke-dasharray="3 2" stroke-width="1"/>')
    P.append(f'<path d="M {RX+10} {cy-5:.0f} L {RX+20} {cy:.0f} L {RX+10} {cy+5:.0f} Z" fill="var(--fg)"/>')
    P.append(f'<text x="{RX+13}" y="{H-6}" class="cx">現在</text>')
    cheap = (cur - vmin) / rng if up_cheap else (vmax - cur) / rng
    cheap = max(0.0, min(1.0, cheap)) * 100
    P.append(f'<text x="{LX-4}" y="{TP-6:.0f}" class="ct" style="text-anchor:start">'
             f'現在 {fmt(cur)}　割安度 {cheap:.0f}/100（過去{n}年の{fmt(vmin)}〜{fmt(vmax)}のうち）</text>')
    return f'<svg viewBox="0 0 {W} {H}" class="chart trend" role="img" aria-label="{title}">' + "".join(P) + "</svg>"


def svg_score_bars(groups_def, rowmap, group_scores, title):
    """グループ／指標ごとの「点（0〜110）」を横棒で一覧。実値も右に添える。"""
    W, LX, RX = 660, 190, 468
    BW = RX - LX
    rows = []  # ("grp", 名, 点) or ("m", 名, 点, 実値short)
    for gname, gdef in groups_def.items():
        rows.append(("grp", gname, group_scores.get(gname)))
        for k in gdef["keys"]:
            it = rowmap.get(k)
            if it is None:
                continue
            rows.append(("m", it["name"], it.get("score"), _short_disp(it.get("disp", ""))))
    if not rows:
        return "<p class='muted'>データなし</p>"
    rowH, top = 21, 34
    H = top + len(rows) * rowH + 12
    out = [f'<svg viewBox="0 0 {W} {H}" class="chart" role="img" aria-label="{title}">']
    out.append(f'<text x="6" y="14" class="ct">{title}（棒＝点。破線＝△60／◎100）</text>')
    for gx, lb in ((60, "△60"), (100, "◎100"), (110, "")):
        x = LX + gx / 110 * BW
        out.append(f'<line x1="{x:.0f}" y1="{top-6}" x2="{x:.0f}" y2="{H-8}" '
                   f'stroke="var(--inkFaint,#9aa6af)" stroke-dasharray="3 3" stroke-width="1"/>')
        if lb:
            out.append(f'<text x="{x:.0f}" y="{top-9}" class="cx">{lb}</text>')
    y = top
    for r in rows:
        if r[0] == "grp":
            gs = r[2]
            out.append(f'<text x="6" y="{y+13}" class="cg">{r[1]}'
                       f'{"" if gs is None else f"　{gs:.0f}"}</text>')
        else:
            _, name, sc, sd = r
            out.append(f'<text x="14" y="{y+14}" class="cm">{name[:17]}</text>')
            out.append(f'<rect x="{LX}" y="{y+3}" width="{BW}" height="13" rx="2.5" fill="var(--line)"/>')
            if is_num(sc):
                w = max(2.0, min(sc, 110.0) / 110.0 * BW)
                col = "var(--hi)" if sc >= 80 else "var(--mid)" if sc >= 62 else "var(--lo)"
                out.append(f'<rect x="{LX}" y="{y+3}" width="{w:.0f}" height="13" rx="2.5" fill="{col}"/>')
                out.append(f'<text x="{RX+6}" y="{y+14}" class="cm">{sc:.0f}点　{sd}</text>')
            else:
                out.append(f'<text x="{LX+6}" y="{y+14}" class="cm">― 不採点</text>')
        y += rowH
    out.append("</svg>")
    return "".join(out)


# ====================================================================
# レポート出力
# ====================================================================
DISC = ("教育目的の一般情報であり、投資助言・特定銘柄の売買推奨ではありません。"
        "表示される「銘柄選定」「買い時」のスコア・ラベルは、公開データをあらかじめ定めた"
        "ルールで機械的に算出したものであり、投資判断の代替にはなりません。運営者は"
        "金融商品取引法上の投資助言・代理業の登録を受けていません。"
        "数値は yfinance／IR BANK 由来で誤り・遅延・欠損があり得ます。"
        "業種平均と判定しきい値は2026年8月時点の目安です。最終判断はご自身の責任で、"
        "一次情報（決算短信・有価証券報告書）をご確認ください。詳しくは利用規約・免責事項を"
        "ご確認ください。")
DISC_HTML = DISC.replace("利用規約・免責事項", '<a href="../terms.html">利用規約・免責事項</a>')


# ======================================================================
# 配色テーマ（個別銘柄レポート用）。ランキング側 rank.py の THEME_* と考え方は
# 同じだが、レポートは意味色が --hi/--mid/--lo/--na（スコア棒の良/注意/弱/対象外）
# なのでこちら専用。localStorage キー pp_theme / pp_custom はサイト共通。
# THEME_HEAD / THEME_BAR は rank.py と「同一内容」（1か所直したら全部そろえる）。
# analyze_us.py の render_html_us もこの4定数を使う。
# ======================================================================
THEME_HEAD = (
    '<script>try{var t=JSON.parse(localStorage.getItem("pp_theme")||"{}");'
    'if(t.pal&&t.pal!=="genko"&&t.pal!=="custom"){document.documentElement.setAttribute("data-pal",t.pal);'
    'document.documentElement.setAttribute("data-hl","on");}'
    'if(t.pal==="custom")document.documentElement.setAttribute("data-hl","on");'
    'if(t.mode==="dark"||t.mode==="light")document.documentElement.setAttribute("data-mode",t.mode);}catch(e){}</script>'
)

THEME_CSS = """
:root{
  --bg:#ffffff;--fg:#1d232b;--muted:#6b7683;--line:#e4e8ec;--card:#f7f9fa;--accent:#2f9e91;
  --hi:#2f9e91;--mid:#e0912f;--lo:#d1584f;--na:#c3ccd3;
}
@media (prefers-color-scheme:dark){
  :root:not([data-mode]){
    --bg:#161a1e;--fg:#e7ecef;--muted:#9aa6af;--line:#2c333a;--card:#1e242a;--accent:#4fb8ab;
    --hi:#4fb8ab;--mid:#e0a45a;--lo:#e07b73;--na:#4a555e;
  }
}
:root[data-mode="dark"]{
  --bg:#161a1e;--fg:#e7ecef;--muted:#9aa6af;--line:#2c333a;--card:#1e242a;--accent:#4fb8ab;
  --hi:#4fb8ab;--mid:#e0a45a;--lo:#e07b73;--na:#4a555e;
}
:root[data-pal="blueplus"]{--bg:#f7f8fa;--card:#ffffff;--line:#dfe1e6;--muted:#5b6472;--fg:#161a1f;--accent:#2563eb;}
:root[data-pal="blueplus"][data-mode="dark"]{--bg:#0d0f14;--card:#191d26;--line:#30363f;--muted:#9aa3ae;--fg:#e9ebef;--accent:#7db0ff;}
:root[data-pal="teal"]{--bg:#f2f8f6;--card:#ffffff;--line:#d7e6e1;--muted:#556661;--fg:#132019;--accent:#0d7c72;}
:root[data-pal="teal"][data-mode="dark"]{--bg:#0b120f;--card:#152019;--line:#28372f;--muted:#8fa39c;--fg:#e2ece7;--accent:#3fd9c8;}
:root[data-pal="slate"]{--bg:#f5f6f9;--card:#ffffff;--line:#dde1e8;--muted:#5b6577;--fg:#171d28;--accent:#334c86;}
:root[data-pal="slate"][data-mode="dark"]{--bg:#0d0f13;--card:#181c23;--line:#2c323d;--muted:#96a0ae;--fg:#e6e8ec;--accent:#8fb0e6;}
:root[data-pal="sand"]{--bg:#f8f4ea;--card:#fffdf8;--line:#e7dcc7;--muted:#6a5f48;--fg:#221c11;--accent:#b1500a;}
:root[data-pal="sand"][data-mode="dark"]{--bg:#131009;--card:#201b11;--line:#372c1b;--muted:#a89d84;--fg:#ece4d3;--accent:#ffab2e;}
:root[data-pal="violet"]{--bg:#f8f6fd;--card:#ffffff;--line:#e4dcf1;--muted:#635a75;--fg:#1b1626;--accent:#6d28d9;}
:root[data-pal="violet"][data-mode="dark"]{--bg:#0f0d16;--card:#1c1727;--line:#302742;--muted:#a89fb8;--fg:#ebe5f4;--accent:#b79bff;}
:root[data-pal="rose"]{--bg:#fdf5f8;--card:#ffffff;--line:#efd9e2;--muted:#7a5a65;--fg:#24171d;--accent:#c2255c;}
:root[data-pal="rose"][data-mode="dark"]{--bg:#140f12;--card:#211820;--line:#3a2b33;--muted:#b499a3;--fg:#efe3e9;--accent:#f472b6;}

#theme-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:10px 0 4px;font-size:12px}
#theme-bar .tb-lbl{color:var(--muted)}
#theme-bar .sw{width:20px;height:20px;border-radius:50%;border:1px solid var(--line);cursor:pointer;padding:0;background:var(--tb-c,#ccc)}
#theme-bar .sw[data-pal="genko"]{background:linear-gradient(135deg,#fff 48%,#2f9e91 52%)}
#theme-bar .sw.custom{background:conic-gradient(#e74c8b,#f0b429,#28a48b,#4f7be0,#9b5de5,#e74c8b)}
#theme-bar .sw[aria-pressed="true"]{outline:2px solid var(--fg);outline-offset:1px}
#theme-bar .tb-btn{border:1px solid var(--line);background:var(--card);color:var(--muted);border-radius:7px;padding:3px 9px;font:inherit;font-size:12px;cursor:pointer}
#theme-bar .tb-reset{color:var(--accent);border:0;background:none;text-decoration:underline;text-underline-offset:2px;cursor:pointer;font:inherit;font-size:12px}
#theme-bar .tb-sep{width:1px;align-self:stretch;background:var(--line);margin:0 3px}
#cust-panel{display:none;flex-wrap:wrap;gap:10px 16px;align-items:center;width:100%;margin-top:4px;padding:10px 12px;border:1px solid var(--line);border-radius:9px;background:var(--card)}
#cust-panel.open{display:flex}
#cust-panel label{display:inline-flex;align-items:center;gap:7px;font-size:12px;color:var(--fg)}
#cust-panel input[type=color]{width:40px;height:24px;border:1px solid var(--line);border-radius:5px;padding:0;background:none;cursor:pointer}
#cust-panel .cc-more{border:0;background:none;color:var(--accent);font:inherit;font-size:11.5px;text-decoration:underline;text-underline-offset:2px;cursor:pointer}
#cust-panel .cc-adv{display:none;gap:10px 16px;flex-wrap:wrap;align-items:center}
#cust-panel .cc-adv.open{display:flex}
#cust-panel .cc-warn{font-size:11px;color:var(--lo);flex-basis:100%}
@media print{#theme-bar{display:none}}
"""

THEME_BAR = """
<div id="theme-bar">
  <span class="tb-lbl">配色</span>
  <button type="button" class="sw" data-pal="genko" title="現行（そのまま）" aria-label="現行"></button>
  <button type="button" class="sw" data-pal="blueplus" style="--tb-c:#2563eb" title="ブルー＋" aria-label="ブルー＋"></button>
  <button type="button" class="sw" data-pal="teal" style="--tb-c:#0d7c72" title="ティール" aria-label="ティール"></button>
  <button type="button" class="sw" data-pal="slate" style="--tb-c:#334c86" title="スレート" aria-label="スレート"></button>
  <button type="button" class="sw" data-pal="sand" style="--tb-c:#b1500a" title="サンド" aria-label="サンド"></button>
  <button type="button" class="sw" data-pal="violet" style="--tb-c:#6d28d9" title="バイオレット" aria-label="バイオレット"></button>
  <button type="button" class="sw" data-pal="rose" style="--tb-c:#c2255c" title="ローズ" aria-label="ローズ"></button>
  <button type="button" class="sw custom" data-pal="custom" title="カスタム" aria-label="カスタム"></button>
  <span class="tb-sep"></span>
  <button type="button" class="tb-btn tb-mode">🌙 ダークへ</button>
  <button type="button" class="tb-reset">↺ 標準に戻す</button>
  <div id="cust-panel">
    <label>地色 <input type="color" id="cc-bg" value="#ffffff"></label>
    <label>アクセント <input type="color" id="cc-accent" value="#2f9e91"></label>
    <button type="button" class="cc-more">＋ くわしく（面・枠・文字色も指定）</button>
    <div class="cc-adv">
      <label>面 <input type="color" id="cc-card" value="#f7f9fa"></label>
      <label>枠 <input type="color" id="cc-line" value="#e4e8ec"></label>
      <label>補助文字 <input type="color" id="cc-muted" value="#6b7683"></label>
      <label>文字色 <input type="color" id="cc-fg" value="#1d232b"></label>
    </div>
    <span class="cc-warn"></span>
  </div>
</div>
"""

THEME_JS = r"""
<script>
(function(){
  var PALS=['genko','blueplus','teal','slate','sand','violet','rose','custom'];
  var TKEY='pp_theme',CKEY='pp_custom',root=document.documentElement;
  var bar=document.getElementById('theme-bar'); if(!bar) return;
  function readT(){try{return JSON.parse(localStorage.getItem(TKEY)||'null')||{};}catch(e){return {};}}
  function readC(){try{return JSON.parse(localStorage.getItem(CKEY)||'null')||null;}catch(e){return null;}}
  function saveT(o){try{localStorage.setItem(TKEY,JSON.stringify(o));}catch(e){}}
  function h2r(h){h=h.replace('#','');return[parseInt(h.slice(0,2),16),parseInt(h.slice(2,4),16),parseInt(h.slice(4,6),16)];}
  function r2h(a){return '#'+a.map(function(x){x=Math.max(0,Math.min(255,Math.round(x)));return x.toString(16).padStart(2,'0');}).join('');}
  function mix(a,b,t){var A=h2r(a),B=h2r(b);return r2h([0,1,2].map(function(i){return A[i]+(B[i]-A[i])*t;}));}
  function lum(h){var c=h2r(h).map(function(x){x/=255;return x<=0.03928?x/12.92:Math.pow((x+0.055)/1.055,2.4);});return 0.2126*c[0]+0.7152*c[1]+0.0722*c[2];}
  function cr(a,b){var L1=lum(a),L2=lum(b);return (Math.max(L1,L2)+0.05)/(Math.min(L1,L2)+0.05);}
  function deriv(bg){var d=lum(bg)<0.35;return{dark:d,fg:d?mix(bg,'#ffffff',0.9):mix(bg,'#000000',0.86),card:d?mix(bg,'#ffffff',0.06):mix(bg,'#ffffff',0.72),line:d?mix(bg,'#ffffff',0.15):mix(bg,'#000000',0.1),muted:d?mix(bg,'#ffffff',0.55):mix(bg,'#000000',0.55)};}
  var CD={bg:'#ffffff',accent:'#2f9e91',card:'#f7f9fa',line:'#e4e8ec',muted:'#6b7683',fg:'#1d232b'};
  var CVARS=['--bg','--card','--line','--muted','--fg','--accent','--hi','--mid','--lo','--na'];
  function clearCP(){CVARS.forEach(function(p){root.style.removeProperty(p);});}
  function applyCustom(c){
    var bg=c.bg,ac=c.accent,card,line,muted,fg;
    if(c.adv){card=c.card;line=c.line;muted=c.muted;fg=c.fg;}
    else if(bg.toLowerCase()===CD.bg){card=CD.card;line=CD.line;muted=CD.muted;fg=CD.fg;}
    else{var d=deriv(bg);card=d.card;line=d.line;muted=d.muted;fg=d.fg;}
    var dark=lum(bg)<0.35,S=root.style;
    S.setProperty('--bg',bg);S.setProperty('--card',card);S.setProperty('--line',line);
    S.setProperty('--muted',muted);S.setProperty('--fg',fg);S.setProperty('--accent',ac);
    S.setProperty('--hi',dark?'#4fb8ab':'#2f9e91');S.setProperty('--mid',dark?'#e0a45a':'#e0912f');
    S.setProperty('--lo',dark?'#e07b73':'#d1584f');S.setProperty('--na',dark?'#4a555e':'#c3ccd3');
  }
  function apply(){
    var t=readT();
    var pal=(t.pal&&PALS.indexOf(t.pal)>=0)?t.pal:'genko';
    var mode=(t.mode==='dark')?'dark':(t.mode==='light'?'light':'');
    clearCP();
    if(pal==='custom'){
      applyCustom(readC()||Object.assign({},CD));
      root.removeAttribute('data-pal');root.removeAttribute('data-mode');root.setAttribute('data-hl','on');
    }else{
      if(pal==='genko'){root.removeAttribute('data-pal');root.removeAttribute('data-hl');}
      else{root.setAttribute('data-pal',pal);root.setAttribute('data-hl','on');}
      if(mode)root.setAttribute('data-mode',mode);else root.removeAttribute('data-mode');
    }
    bar.querySelectorAll('.sw').forEach(function(b){b.setAttribute('aria-pressed',b.dataset.pal===pal?'true':'false');});
    var mb=bar.querySelector('.tb-mode');
    if(mb){mb.textContent=(mode==='dark')?'☀ ライトへ':'🌙 ダークへ';mb.style.display=(pal==='custom')?'none':'';}
    var cp=document.getElementById('cust-panel');
    if(cp)cp.classList.toggle('open',pal==='custom');
  }
  bar.querySelectorAll('.sw').forEach(function(b){
    b.addEventListener('click',function(){var t=readT();t.pal=b.dataset.pal;if(!('mode' in t))t.mode='';saveT(t);apply();});
  });
  var mBtn=bar.querySelector('.tb-mode');
  if(mBtn)mBtn.addEventListener('click',function(){var t=readT();t.mode=(t.mode==='dark')?'light':'dark';saveT(t);apply();});
  var rBtn=bar.querySelector('.tb-reset');
  if(rBtn)rBtn.addEventListener('click',function(){try{localStorage.removeItem(TKEY);}catch(e){}apply();});
  var cp=document.getElementById('cust-panel');
  if(cp){
    var q=function(s){return cp.querySelector(s);};
    var ci={bg:q('#cc-bg'),accent:q('#cc-accent'),card:q('#cc-card'),line:q('#cc-line'),muted:q('#cc-muted'),fg:q('#cc-fg')};
    var adv=q('.cc-adv'),more=q('.cc-more'),warn=q('.cc-warn'),advOpen=false;
    var sv=readC();
    if(sv){ci.bg.value=sv.bg||CD.bg;ci.accent.value=sv.accent||CD.accent;ci.card.value=sv.card||CD.card;ci.line.value=sv.line||CD.line;ci.muted.value=sv.muted||CD.muted;ci.fg.value=sv.fg||CD.fg;advOpen=!!sv.adv;}
    if(advOpen){adv.classList.add('open');more.textContent='－ かんたんに戻す';}
    function push(){
      var c={bg:ci.bg.value,accent:ci.accent.value,adv:advOpen,card:ci.card.value,line:ci.line.value,muted:ci.muted.value,fg:ci.fg.value};
      try{localStorage.setItem(CKEY,JSON.stringify(c));}catch(e){}
      var t=readT();t.pal='custom';saveT(t);apply();
      var bg=c.bg,fg=advOpen?c.fg:(bg.toLowerCase()===CD.bg?CD.fg:deriv(bg).fg),m=[];
      if(cr(fg,bg)<4.5)m.push('文字と背景の差が小さめ');
      if(cr(c.accent,bg)<2.4)m.push('アクセントが埋もれ気味');
      warn.textContent=m.length?'⚠ '+m.join(' ／ '):'';
    }
    cp.addEventListener('input',push);
    more.addEventListener('click',function(){
      advOpen=!advOpen;adv.classList.toggle('open',advOpen);
      more.textContent=advOpen?'－ かんたんに戻す':'＋ くわしく（面・枠・文字色も指定）';
      if(advOpen){var d=deriv(ci.bg.value);ci.card.value=d.card;ci.line.value=d.line;ci.muted.value=d.muted;ci.fg.value=d.fg;}
      push();
    });
  }
  apply();
})();
</script>
"""


# ---- 指標の説明・判定ルール文の生成（クリックで開く用）----
METRIC_HELP = {
    "rev_cagr": {"what": "売上高の伸び（年率）。配当の一番の原資。伸びていれば増配の余力がある。減っている会社の連続増配は、配当性向の引き上げで支えているだけのことが多い。", "unit": "%"},
    "op_cagr": {"what": "本業の利益（営業利益）の伸び（年率）。売上より速く伸びていれば収益性が改善している。", "unit": "%"},
    "ni_cagr": {"what": "最終利益（純利益）の伸び（年率）。配当は基本ここから支払われる。", "unit": "%"},
    "eps_cagr": {"what": "1株あたり利益の伸び（年率）。自社株買いをすると純利益より速く伸びる。増配の持続力を見る芯。", "unit": "%"},
    "op_margin": {"what": "売上に対する本業利益の比率。高いほど価格競争力・ブランドが強い。業種で標準が大きく違う（商社は数％が普通、通信・医薬は15％超が普通）。", "unit": "%"},
    "earnings_stability": {"what": "過去の営業利益を1年ずつ振り返り、前年から最も大きく落ち込んだ年の下落率を見る指標。"
                            "1.00＝これまで減益した年が一度もない、0.75＝いちばん悪い年でも前年比75%（＝25%減益）は"
                            "維持できた、という意味（0が下限＝赤字転落）。増益の大きさよりも『大きく崩れないこと』を"
                            "配当投資家は重視するため、伸び率ではなくこの指標で見る。景気敏感株（商社・海運・鉄鋼）は"
                            "好不況で利益が大きく上下するため低め、内需ディフェンシブ（通信・食品）は高めに出やすい。"
                            "一度だけ赤字に転落しその後黒字回復した年がある場合は一律0.62点、複数期赤字または直近も"
                            "赤字の場合は最低の0点として扱う（この2つは通常の「前年比」計算とは別の固定値）。", "unit": ""},
    "equity_ratio": {"what": "総資産のうち返さなくてよい自己資本の割合。高いほど不況・金利上昇に強く、減配しにくい。銀行・保険・不動産・リースは構造的に低いのが正常。", "unit": "%"},
    "de": {"what": "有利子負債が自己資本の何倍か。1倍未満なら借金は重くない。インフラ・不動産は事業モデル上、高めでも問題ないことが多い。", "unit": "倍"},
    "net_de": {"what": "手元現金を引いた実質の借金倍率。マイナスなら実質無借金＝減配耐性が高い。", "unit": "倍"},
    "debt_ratio": {"what": "総資産に対する有利子負債の比率。低いほど財務が軽い。", "unit": "%"},
    "debt_to_ocf": {"what": "有利子負債を毎年の営業キャッシュフローで割った、返済にかかる年数の目安。数年以内なら健全。", "unit": "年"},
    "cash_ratio": {"what": "総資産に対する手元現金の比率。潤沢なら一時的な不況でも配当を維持しやすい。", "unit": "%"},
    "ocf_positive": {"what": "本業で現金を毎年きちんと稼げているか。配当の最終的な支払い原資。継続してプラスが理想。", "unit": ""},
    "fcf_positive": {"what": "営業キャッシュフローから設備投資を引いた、自由に使える現金。プラスなら配当・自社株買い・返済に余裕がある。", "unit": ""},
    "fcf_payout": {"what": "配当の支払い総額がフリーキャッシュフローの何％か。安定企業で70％未満なら無理がない。100％超は借入か現金取り崩しで払っている。", "unit": "%"},
    "div_yield": {"what": "株価に対する予想年間配当の割合。厚いほどインカムは大きいが、5％超は減配・業績悪化のサインのこともある。", "unit": "%"},
    "dgr5": {"what": "5年前の1株配当と現在を比べて、年平均でどれくらいのペースで増えてきたかを見る指標"
                     "（年平均成長率＝CAGR）。例えば5年前50円→現在100円なら、単純に2倍というより"
                     "「毎年+15%ずつ増えてきた」計算になる（1.15を5回掛けるとおよそ2.0倍）。プラスが"
                     "大きいほど増配のペースが速く、マイナスなら減配傾向にあることを意味する。5年分の"
                     "データがない銘柄は、取得できた期間（最大5年）で計算する。", "unit": "%"},
    "streak_up": {"what": "連続で増配してきた年数。10年以上で優良、20年超で王道クラス。景気に関係なく増やせる証拠。", "unit": "年"},
    "streak_flat": {"what": "減配せずに配当を維持・増加してきた年数＝直近の減配からの経過年数。危機でも下げなかったかを見る。分割調整のゆらぎも「減配」として途切れるため、実際の無減配記録より短く出ることがある（過小評価側）。過去に一度減配していても、その経過年数が長ければ得点は上がっていく設計＝過去の減配を恒久的な減点にはしない（詳しくは「減配履歴」参照）。", "unit": "年"},
    "div_policy": {"what": "会社が『累進配当（減配しない）』や『DOE（自己資本の一定％を配当）』を配当方針として公式に掲げているか。掲げていれば減配耐性が高い。手管理リスト（2026-09時点）で、宣言ありなら加点、宣言なしは減点しない（連続増配の実績で判断する）。連続増配20年超の銘柄は連続増配年数で既に評価されるため、公式宣言のある銘柄だけを対象にしている。", "unit": ""},
    "payout_ni": {"what": "純利益のうち配当に回す割合。低め〜中位だと不況でも減配せずに済む余裕がある。高すぎると次の減益で減配リスク。", "unit": "%"},
    "roe": {"what": "自己資本をどれだけ効率よく利益に変えているか。10％以上で優良。低いと増配の元手が細い。", "unit": "%"},
    "roic_vs_sector": {"what": "投下資本（有利子負債＋自己資本−現金）をどれだけ利益に変えているかを、同じ業種の中央値と比べた倍率。ROEはレバレッジで水増しされるが、ROICは借金に頼らない『事業そのものの稼ぐ力』を映す。1.0＝業種平均並み、1.1超で優良。", "unit": "倍"},
    "per_band_pos": {"what": "今のPERが、その銘柄自身の過去数年のレンジの中でどの位置にあるか。下限（＝低PER）に近いほど、その銘柄の物差しで割安。業種平均比（PER対業種）と違い、成長性の高い銘柄でも『自分史比で安いか』を見られる。", "unit": ""},
    "yield_spread": {"what": "予想配当利回りから10年国債利回りを引いた『上乗せ幅』。公益・通信・不動産・鉄道など"
                     "『株価が債券の代わりに買われやすい』業種で使う。例えば配当利回り3.5%・10年国債利回り"
                     "1.5%なら、スプレッドは+2.0%＝ほぼ無リスクの国債より2.0%多い利回りを株式のリスクを取って"
                     "得ている、という意味。金利が上がると国債の魅力が増して株が売られやすいため、利回りの"
                     "絶対値（3.5%）だけでは割安かどうか判断できず、その時々の金利水準との差で見る必要が"
                     "ある。スプレッドが広い（＝株価に対して配当が厚い）ほど割安。2.5%以上が良好の目安。",
                     "unit": "%"},
    "chowder": {"what": "現在の配当利回りと、過去5年の増配率（年平均）を単純に足し合わせた数字（米国の配当"
                "投資家コミュニティで広まった『Chowderルール』）。例えば利回り3.5%＋増配率年5%＝合計8.5%。"
                "『今の利回り』と『将来の伸びしろ』の両方を1つの数字で見られるので、利回りは低くても増配が"
                "速い銘柄（成長株寄り）と、増配は緩やかでも利回りが高い銘柄（成熟株寄り）を同じ土俵で比較"
                "できる。合計12%以上で合格が目安（配当が安定しやすく増配率が低めに出やすい公益・通信等は"
                "8%以上）。", "unit": "%"},
    "per_vs_sector": {"what": "株価が1株利益の何倍か（PER）を、同じ業種の平均と比べた倍率。1.0未満＝業種平均より安い。業種をまたいだ比較はしない。", "unit": "倍"},
    "pbr_vs_sector": {"what": "株価が1株純資産の何倍か（PBR）を業種平均と比べた倍率。1倍割れは東証が是正を求めているテーマでもある。", "unit": "倍"},
    "yield_band_pos": {"what": "配当利回りには『この銘柄はだいたいこの値幅で株価が調整されてきた』という、"
                       "銘柄ごとの“いつもの範囲”があるという考え方（配当利回りセオリー）。利回りがその値幅の"
                       "上限に近いほど、配当に対して株価が下がっている＝相対的に割安、下限に近いほど株価が"
                       "上がっている＝相対的に割高、とみなす。例えば過去5年の利回りが2.5%〜4.0%で推移してきた"
                       "銘柄なら、今3.8%なら値幅の上のほう＝割安、2.7%なら下のほう＝割高と読む。業種平均では"
                       "なく銘柄自身の過去と比べるので、成長株にも減配株にも使えるが、値幅そのものが年々"
                       "切り下がっている（構造的な株価低迷）銘柄では『割安に見えるだけ』のことがある点に注意。",
                       "unit": ""},
    "rsi_score": {"what": "株価の値動きの強弱（RSI）。売られすぎ（30未満）は押し目、買われすぎ（70超）は過熱。銘柄選びではなく『今 買うか少し待つか』の補助にだけ使う。", "unit": ""},
}

NAME_HELP = {
    "税引前利益（経常利益に相当・IFRS）": "IFRS採用企業には日本基準の『経常利益』がなく、最も近いのが税引前利益。営業外の損益まで含んだ利益。",
    "倒産ヘッジ（ネット現金の有無）": "手元現金が有利子負債を上回っていれば（ネットキャッシュ）、資金繰りで行き詰まるリスクが低い。",
    "投資CF（直近／推移）": "設備・買収などへの支出。成長企業は大きくマイナスになるのが普通。",
    "財務CF（直近／推移）": "配当・自社株買い・借入返済の収支。株主還元に積極的な会社はマイナスが続く。",
    "CFの符号パターン": "営業＋／投資－／財務－ が『本業で稼いで投資と株主還元に回す』健全型。",
    "配当の中身（記念・特別の有無）": "記念配当・特別配当が乗った年の利回りで判断すると、翌年それが外れて減配に見える。普通配当だけで見る。",
    "還元方針（累進配当・DOEの明記）": "『減配しない（累進配当）』『自己資本の一定％を配当する（DOE）』と会社が明言していれば減配耐性が高い。会社ごとに違うので自動判定はできない。",
    "益回り（1÷PER）": "PERの逆数。株式の『利回り』に相当し、国債利回りと比べて割高・割安の目安にする。",
    "MACD(12,26,9)": "中期の移動平均の向き。上向き転換（ゴールデンクロス）／下向き転換の判定に使う短期指標。",
    "スローストキャスティクス(14,3,3)": "直近の値幅の中で終値がどこにあるか。80超で買われすぎ、20未満で売られすぎ。",
    "インタレストカバレッジレシオ（EBIT÷支払利息）": "本業の利益（EBIT）で支払利息を何倍まかなえるかを見る指標。"
        "例えばEBIT100億円・支払利息10億円なら10倍＝利払いに十分な余裕がある。D/Eレシオが『借金の"
        "大きさ』を見るのに対し、こちらは『今の利益でその借金の利払いをどれだけ楽に賄えているか』を見る。"
        "金利が上がるほど利払い負担が重くなるため、金利上昇局面で重要性が増す。目安は10倍以上で余裕、"
        "3倍未満は要注意。",
    "自社株買い（直近期）": "会社が市場から自社の株を買い戻した金額。発行済み株式数が減るため、1株当たりの"
        "利益・配当の原資が相対的に増える効果がある。配当と並ぶ株主還元の手段で、東証の資本効率改善要請を"
        "背景に積極化している会社が多い（総合商社・メガバンク等）。",
    "総還元利回り（配当＋自社株買い）": "配当利回りだけでなく、自社株買いも時価総額に対する『利回り』とみなして"
        "合算した数字。例えば配当利回り3%＋自社株買い利回り2%＝総還元利回り5%。配当は控えめでも自社株買いに"
        "積極的な会社の株主還元姿勢を、配当利回りだけでは見落としてしまうのを補う。",
    "総還元性向（（配当＋自社株買い）÷純利益）": "配当性向は配当だけを見るが、これに自社株買いも加えて"
        "『純利益のうちどれだけを株主還元に回しているか』を見る。例えば純利益100億円に対し配当40億円＋"
        "自社株買い30億円なら総還元性向70%。100%を超えると、その期の利益以上を還元している（内部留保を"
        "取り崩している）ことを意味する。",
    "ROIC（投下資本利益率）": "本業で稼いだ利益（税引後の営業利益＝EBIT×(1−税率)）が、事業に投じた元手（投下資本＝有利子負債＋自己資本−現金など）に対して何%かを表す。"
        "借入も含めた『事業に使っている資金』の稼ぐ効率で、例えば税引後の営業利益8億円・投下資本100億円なら8%。高いほど元手を効率よく使えている。"
        "ROEが株主の資金（自己資本）だけで見るのに対し、ROICは借入も含めて見る。税率は決算の実績（取れないときは30%と仮定）。"
        "業種ごとに水準が大きく違い、新興企業で業種の中央値が歪むため、このツールでは採点に使わず参考表示にしている（ROEの絶対水準で見る）。",
    "有利子負債比率（負債÷総資産）": "総資産のうち、利息をつけて返す必要のある借入（有利子負債＝借入金・社債など）が占める割合。"
        "例えば総資産1,000億円・有利子負債300億円なら30%。低いほど借金に頼らない経営。"
        "D/Eレシオ（有利子負債÷自己資本）と同じ『借金の重さ』を別の分母で見たもので、重複するため採点には使わず参考表示にしている。"
        "有利子負債の金額は決算データ（yfinanceのTotal Debt）の値で、リース債務を含む場合がある。",
    "ROA（総資産利益率・決算書ベース）": "当期純利益 ÷ 総資産（決算書の最新期）。借入を含めた会社全体の資産で、どれだけ稼いだかを表す。"
        "借入に頼らず稼げているかを見る補助指標で、目安は5%以上で良好、3%未満は改善の余地。同じ業種の中央値との比較も出す。"
        "銀行・保険・証券・REITは構造上低く出るので、目安はそのまま当てはめない。"
        "<br><b>ROAは採点に使っていない</b>（選定・買い時スコアにも軍分けにも入らず、表示・絞り込み・並べ替えと⚠注意マークの判定にだけ使う）。"
        "<br><b>採点に入れない理由</b>：試算（2026年10月）で、ROAを加えても点数は平均で約1点しか変わらず、順位もほとんど変わらなかった（軍が変わる銘柄は4〜7%）。"
        "ROEやROAの約半分は、すでに業績・財務・キャッシュフローのスコアで説明できているため。ROEとセットで確認する補助として使う。",
    "財務レバレッジ（総資産÷自己資本）": "総資産が自己資本の何倍か。借入などの他人資本をどれだけ使って事業をしているかを表す。"
        "例えば総資産300億円・自己資本100億円なら3.0倍（資産の3分の2は借入などの他人資本）。"
        "ROE＝ROA×財務レバレッジの関係があり、ROEが高くてもROAが低くレバレッジが高いなら、借入で数字が押し上げられている可能性がある（景気が悪くなると返済負担が重くなる）。"
        "銀行・保険・証券・REITは構造上レバレッジが大きいのが普通。",
    "設備投資÷営業CF": "設備投資（工場・設備・ソフトウェアなどの取得額）が、本業で稼いだ現金（営業CF）の何%かを表す。"
        "100%を超えると、稼いだ現金より多く設備に使っている状態で、フリーCF（営業CF−設備投資）がマイナスになる。"
        "成長のために大きく投資した年は一時的に高くなる。ただし何年も続くなら、配当や借入返済の原資が足りているかを確認する。"
        "営業CFがプラスの年だけ計算する。",
    "営業CF÷純利益（利益の現金化）": "営業CFが純利益の何%かを表す。100%以上なら、利益が現金でしっかり裏付けられている。"
        "100%を大きく下回る年が続くと、売掛金・在庫の増加などで利益が現金になっていない可能性がある。"
        "<br><b>100%を超える主な理由</b><br>（1）減価償却費など、現金が出ていかない費用が利益から引かれている（設備の多い会社ほど、営業CFが純利益より大きくなるのが普通）。"
        "<br>（2）売掛金の回収が進んだ・在庫が減った・仕入れの未払いが増えた、など運転資本が改善した。"
        "<br>（3）減損損失など、現金の支出を伴わない損失が純利益を押し下げている。"
        "<br>（4）前受金など、先に現金を受け取っている。"
        "<br>※100%超がいつも良いとは限らず、運転資本の一時的な改善による場合は、翌年に反動で下がることがある。"
        "純利益が小さい年は比率が極端に大きくなる。純利益が赤字の年は、意味のある比率にならないため計算しない。",
}


def _fmt_thr(key, val):
    if not is_num(val):
        return "―"
    u = METRIC_HELP.get(key, {}).get("unit", "")
    if key in ("yield_band_pos", "per_band_pos"):
        return f"割安度 {val * 100:.0f}/100"
    if key == "earnings_stability":
        return f"{val:.2f}"
    if abs(val - round(val)) < 1e-9:
        return f"{int(round(val))}{u}"
    return f"{val:.2f}{u}" if u == "倍" else f"{val:.1f}{u}"


def rule_block_html(key, rule, jp_sector):
    if key == "div_policy":
        return ("手管理リスト（dividend_policy.json・2026-09時点）で会社の配当方針を判定<br>"
                "◎ 『累進配当』を含む宣言あり … 106点<br>"
                "◎ 『DOE』のみ宣言あり … 100点<br>"
                "― 宣言が確認できない … 採点しない（減点はしない。連続増配の実績で判断）<br>"
                "<span class='muted'>※会社の中期経営計画・配当方針の最新開示で要確認。</span>")
    if not rule:
        return "判定ルールなし（参考値として表示）。"
    d = rule.get("dir")
    if d == "skip":
        return f"{jp_sector} ではこの指標を評価しません（業種の構造上、他の指標で判断します）。"
    lab = f"（{jp_sector}の基準）"
    if key in ("ocf_positive", "fcf_positive"):
        return f"{lab}<br>◎ 良好 … 直近がプラス（黒字）＝100点<br>▲ 弱い … 直近がマイナス（赤字）＝20点"
    if key == "rsi_score":
        return ("◎ 押し目 … RSI 30未満（売られすぎ）＝100点<br>○ 中立 … 30〜60＝80〜60点<br>"
                "△ やや過熱 … 60〜70＝40点<br>▲ 過熱 … 70以上（買われすぎ）＝20点")

    g, w = rule.get("good"), rule.get("warn")
    if d in ("higher_better", "lower_better"):
        s = abs(g - w)
        hi_better = (d == "higher_better")
        far = (g + s) if hi_better else (g - s)
        near = (max(w - s, 0.0) if (hi_better and key in NONNEG_KEYS) else
                (w - s) if hi_better else (w + s))
        a1, a2 = ("以上", "未満") if hi_better else ("以下", "超")
        dirword = "大きい" if hi_better else "小さい"
        return (f"{lab}・値が{dirword}ほど良い<br>"
                f"◎ 良好 … {_fmt_thr(key,g)} {a1}"
                f"（{_fmt_thr(key,far)} {a1}で「別格」＝最大110点）<br>"
                f"△ 注意 … {_fmt_thr(key,w)}〜{_fmt_thr(key,g)}（この区間を 60→100点で直線補間）<br>"
                f"▲ 弱い … {_fmt_thr(key,w)} {a2}"
                f"（{_fmt_thr(key,near)} で20点、それ以降はフラット20）<br>"
                f"<span class='muted'>※ラベル ◎△▲ は {_fmt_thr(key,g)} / {_fmt_thr(key,w)} の閾値どおり。</span>")
    if d == "band":
        u = METRIC_HELP.get(key, {}).get("unit", "")
        s = w[1] - g[1]
        return (f"{lab}<br>◎ 良好 … {g[0]:g}〜{g[1]:g}{u}（100点。浅く収まっても「別格」加点はなし）<br>"
                f"△ 注意 … {g[1]:g}〜{w[1]:g}{u}（100→60点で直線補間）<br>"
                f"▲ 弱い … {w[1]:g}{u} 超（{w[1] + s:g}{u} で20点、それ以降フラット20）")
    return "―"


def why_block_html(item, rule, jp_sector, is_simple, dom, excl_doms=()):
    key = item.get("key")
    v = item.get("v")
    score = item.get("score")
    label = item.get("label")
    disp = item.get("disp", "")
    if is_simple and dom in ("業績", "財務", "キャッシュフロー"):
        return (f"{jp_sector} ではこの分野を構造的に別基準で見るため、本ツールでは採点していません"
                "（上のルールは通常業種向けの参考）。")
    if dom in excl_doms:
        return (f"{jp_sector}（リース・信販など）では、リース資産・貸付債権の積み増しが営業CFに含まれ、成長するほど営業CFが赤字になる構造のため、"
                "この分野は採点していません（参考表示のみ）。")
    if key == "div_policy":
        if not is_num(v):
            return "累進配当・DOE の公式宣言はリストで確認できませんでした。減点はせず、連続増配の実績で判断しています。"
        return f"{disp} → 減配耐性が高い方針なので加点（{score:.0f}点／◎）。会社の最新開示で要確認。"
    if not rule:
        return "参考値のため判定していません。"
    if key == "payout_ni" and item.get("state") == "赤字":
        return (f"直近の決算期（{item.get('fy') or ''}）は純損失（赤字）のため、配当性向は計算できません。"
                "この項目は採点せず、ほかの指標で配当の持続力を見ています（⚠赤字）。")
    if v is None or score is None:
        return "この指標の値を取得できなかったため判定していません（―）。"
    pt = f"{score:.0f}点"
    if key in ("ocf_positive", "fcf_positive"):
        return (f"直近がプラス（黒字）なので ◎ 良好（{pt}）。" if v > 0
                else f"直近がマイナス（赤字）なので ▲ 弱い（{pt}）。")
    if key == "rsi_score":
        m = re.match(r"\s*(\d+)", disp or "")
        rv = m.group(1) if m else "―"
        si = int(score) if is_num(score) else 0
        lbl = {100: "売られすぎ＝押し目", 80: "やや売られ気味", 60: "中立",
               40: "やや買われすぎ", 20: "買われすぎ＝過熱"}.get(si, "")
        tg = {100: "◎ 押し目", 80: "○ 中立", 60: "○ 中立", 40: "△ やや過熱", 20: "▲ 過熱"}.get(si, "")
        return f"RSI は {rv}。{lbl}なので {tg}（{pt}）。※銘柄選定には使わず、買うタイミングの補助のみ。"

    d = rule.get("dir")
    g, w = rule.get("good"), rule.get("warn")
    vs = _fmt_thr(key, v)

    if d in ("higher_better", "lower_better"):
        s = abs(g - w)
        hi_better = (d == "higher_better")
        far = (g + s) if hi_better else (g - s)
        beyond = (v >= far) if hi_better else (v <= far)
        gword = "上回って" if hi_better else "下回って"
        wword_ok = "上回る" if hi_better else "下回る"
        wword_ng = "下回る" if hi_better else "超える"
        gmiss = "には届かない" if hi_better else "は超えてしまう"
        if label == "good":
            if beyond:
                return (f"値は {vs}。良好ライン {_fmt_thr(key,g)} を大きく{gword}、"
                        f"別格ライン {_fmt_thr(key,far)} も突破したので満点級（{pt}／◎ 良好）。")
            return (f"値は {vs}。良好ライン {_fmt_thr(key,g)} を{gword}いるので ◎ 良好。"
                    f"良好ラインから別格ラインまでの距離に応じて 100〜110点 → {pt}。")
        if label == "warn":
            return (f"値は {vs}。良好ライン {_fmt_thr(key,g)} {gmiss}が、"
                    f"注意ライン {_fmt_thr(key,w)} は{wword_ok}。"
                    f"良好ラインまでの距離に応じて 60〜100点 → {pt}（△ 注意）。")
        return (f"値は {vs}。注意ライン {_fmt_thr(key,w)} を{wword_ng}ので ▲ 弱い。"
                f"注意ラインからの距離に応じて 20〜60点 → {pt}。")

    if d == "band":
        u = METRIC_HELP.get(key, {}).get("unit", "")
        if label == "good":
            return f"値は {vs}。健全域 {g[0]:g}〜{g[1]:g}{u} に収まっているので ◎ 良好（{pt}）。"
        if label == "warn":
            return (f"値は {vs}。健全域 {g[0]:g}〜{g[1]:g}{u} は外れたが許容範囲 {w[0]:g}〜{w[1]:g}{u} 内。"
                    f"健全域の端からの距離に応じて 60〜100点 → {pt}（△ 注意）。")
        return (f"値は {vs}。許容範囲 {w[0]:g}〜{w[1]:g}{u} も外れたので ▲ 弱い（{pt}）。")
    return ""


def bar(score):
    if score is None:
        return '<div class="bar"><div class="fill na" style="width:100%"></div></div><span class="sc na">評価対象外</span>'
    w = min(100.0, score)
    cls = "hi" if score >= 80 else "mid" if score >= 62 else "lo"
    return f'<div class="bar"><div class="fill {cls}" style="width:{w:.0f}%"></div></div><span class="sc {cls}">{score:.0f}</span>'


def tag(item):
    lab = item.get("label")
    sc = item.get("score")
    if lab == "rsi":
        if sc is None:
            return '<span class="t na">―</span>'
        if sc >= 80:
            return '<span class="t hi">◎ 押し目</span>'
        if sc >= 60:
            return '<span class="t mid">○ 中立</span>'
        if sc >= 40:
            return '<span class="t mid">△ やや過熱</span>'
        return '<span class="t lo">▲ 過熱</span>'
    if lab == "good":
        return '<span class="t hi">◎ 良好</span>'
    if lab == "warn":
        return '<span class="t mid">△ 注意</span>'
    if lab == "bad":
        return '<span class="t lo">▲ 弱い</span>'
    return '<span class="t na">―</span>'


KEY_DOMAIN = {k: dom for dom, ks in DOMAIN_KEYS.items() for k in ks}


RV_BADGE = '<span class="rvb">要確認</span>'


def linkify_irbank(text):
    """文中の「irbank.net/コード/ページ」を、日本語の文字を含まない正しいURLのリンクにする（HTMLエスケープ済みの文字列を返す）。"""
    return re.sub(r"irbank\.net/[0-9A-Za-z]+/[a-z]+",
                  lambda m: f'<a href="https://{m.group(0)}" target="_blank" rel="noopener">{m.group(0)}</a>',
                  html.escape(text))


def render_review_notice(items):
    """個別レポートの企業概要の上に出す「手動で調べる必要がある理由」の枠。該当する分析結果の行は rvhl（色付き）で示す。"""
    if not items:
        return ""
    lis = "".join(
        f'<li><b>{html.escape(x["where"])}</b>：{html.escape(x["why"])}'
        f'<div class="rvhow">確認方法：{linkify_irbank(x["how"])}</div></li>' for x in items)
    return ('<div class="rvnotice"><div class="rvt0">⚠ この銘柄には、手動で調べる必要がある項目があります</div>'
            f'<ul>{lis}</ul>'
            '<p class="rvsub">下の分析結果のうち、<span class="rvb">要確認</span>の印と色が付いた行が、この項目に該当します。'
            '数字は参考として見て、確認が済むまでは判断の根拠にしすぎないでください。</p></div>')


JP_PAYOUT_WHAT = "純利益のうち配当に回す割合（直近の決算期の1株配当÷1株利益。決算短信・IR BANKと同じ基準）。低め〜中位だと不況でも減配せずに済む余裕がある。高すぎると次の減益で減配リスク。純損失（赤字）の期は計算せず「赤字」と表示し、この項目は採点しない。"


def _metric_details_html(it, jp, is_simple, rules, hl_keys=(), jp_div=False):
    dom = KEY_DOMAIN.get(it.get("key"), "")
    rule = rule_for(it["key"], jp, rules) if it.get("key") else None
    wht = METRIC_HELP.get(it.get("key"), {}).get("what", "")
    if jp_div and it.get("key") == "payout_ni":
        wht = JP_PAYOUT_WHAT      # 配当株の日本株だけ：配当性向の求め方が違う（直近の決算期の1株配当÷1株利益）
    rb = rule_block_html(it.get("key"), rule, jp)
    wb = why_block_html(it, rule, jp, is_simple, dom, DOMAIN_EXCLUDE_JP.get(jp, ()) if jp_div else ())
    what_p = f'<p class="what"><b>見るポイント：</b>{wht}</p>' if wht else ""
    sc = it.get("score")
    sc_txt = f"{sc:.0f} / 110" if is_num(sc) else "―（不採点）"
    trend_p = ""
    sp = it.get("series")
    if sp and len([1 for _, v in sp if is_num(v)]) >= 2:
        # 推移の単位と判定ルールの単位が一致する指標だけ ◎/△/▲ ゾーンを描く
        trend_rule = rule if it.get("key") in ("op_margin", "equity_ratio", "payout_ni", "div_yield") else None
        trend_p = ('<p class="rule"><b>推移：</b>古い→新しい'
                   + ("　（帯＝◎良好／△注意／▲弱いの区切り）" if trend_rule else "")
                   + f'</p><div class="trendwrap wide">'
                   f'{svg_trend(sp, it.get("series_kind", "yen"), it.get("series_current"), trend_rule)}</div>')
    band_p = ""
    rbd = it.get("rangeband")
    if rbd:
        bsvg = svg_rangeband(rbd, it["name"])
        if bsvg:
            band_p = (f'<p class="rule"><b>過去レンジ内の位置：</b>塗り分けたゾーン（割安・標準・割高。'
                      f'どちらが割安かは帯の右のラベルを参照）に、折れ線＝年次の実績推移、▶＝現在の値を'
                      f'重ねたグラフ。</p><div class="trendwrap wide">{bsvg}</div>')
    _hl = bool(it.get("key") and it.get("key") in hl_keys)
    return (
        f'<details class="m{" rvhl" if _hl else ""}"><summary>'
        f'<span class="mn">{it["name"]}{RV_BADGE if _hl else ""}</span>'
        f'<span class="mv">{it["disp"]}</span>'
        f'<span class="mr">{it.get("ref","")}</span>'
        f'<span class="mt">{tag(it)}</span></summary>'
        f'<div class="mbody">{what_p}'
        f'{band_p}'
        f'{trend_p}'
        f'<p class="rule"><b>判定ルール：</b><br>{rb}</p>'
        f'<p class="why"><b>この銘柄：</b>{wb}</p>'
        f'<p class="rule">この指標の点：<b>{sc_txt}</b>（グループスコアはこの点の平均）</p>'
        f'</div></details>')


# 銀行・保険・証券で「業績・財務・キャッシュフロー」を採点しない理由（見出しをクリックすると出る説明）。銘柄自身の値を差し込む。
FIN_SIMPLE_SECTORS = ("銀行業", "保険業", "証券・商品先物取引業")


def simple_why_html(gname, jp, M):
    """見出し（業績／財務／キャッシュフロー）の説明。銀行業は決めた文言そのまま、保険・証券は預金の部分だけ言い換える。"""
    def item(group, key):
        for it in M.get(group, []):
            if it.get("key") == key:
                return it
        return {}
    bank = (jp == "銀行業")
    kind = {"銀行業": "銀行", "保険業": "保険", "証券・商品先物取引業": "証券"}.get(jp, "金融")
    if gname == "財務":
        eq, de = item("財務", "equity_ratio"), item("財務", "de")
        own = (f"この銘柄は、自己資本比率 {eq.get('disp', '―')}（{eq.get('ref', '').replace('業種平均 ', '業種平均は約') if eq.get('ref') not in (None, '―') else '業種平均は不明'}）、"
               f"D/Eレシオ {de.get('disp', '―')}。")
        if bank:
            body = ("<li>自己資本比率は、数%が普通です。一般企業の目安（15%以上が良好）に当てはめると、金融は全部「弱い」になります。</li>"
                    "<li>預金は「負債」にあたり、D/Eは2倍超になるのが普通です。借金の重さを示す指標として使えません。</li>")
        else:
            liab = "保険契約準備金など" if jp == "保険業" else "顧客からの預り金や信用取引などの"
            body = ("<li>自己資本比率は、数%〜十数%と低めなのが普通です。一般企業の目安（15%以上が良好）に当てはめると、金融は「弱い」になりやすくなります。</li>"
                    f"<li>{kind}は、{liab}負債が大きく、D/Eも一般企業とは別の水準になります。借金の重さを示す指標として使えません。</li>")
        return f'<p class="dwown">{own}</p><ol>{body}</ol>'
    if gname == "キャッシュフロー":
        ocf = item("キャッシュフロー", "ocf_positive")
        own = f"この銘柄の営業CF（直近→過去）：{ocf.get('disp', '―')}。"
        if bank:
            body = "<li>営業キャッシュフローが、預金や貸出の増減で大きく動きます。年ごとに符号が入れ替わることがあり、「継続してプラスが良い」という基準が成り立ちません。</li>"
        else:
            drv = "保険料の収入と保険金の支払い、運用資産の入れ替え" if jp == "保険業" else "顧客資金や信用取引の増減"
            body = f"<li>営業キャッシュフローが、{drv}で大きく動きます。年ごとに符号が入れ替わることがあり、「継続してプラスが良い」という基準が成り立ちません。</li>"
        return f'<p class="dwown">{own}</p><ol>{body}</ol>'
    # 業績
    opm = item("業績", "op_margin")
    own = f"この銘柄の営業利益率：{opm.get('disp', '―')}。"
    body = "<li>業績の項目の定義が違います。営業利益が取れず、営業利益率は「―」になります。</li>"
    return f'<p class="dwown">{own}</p><ol>{body}</ol>'


def render_html(meta, dom_scores, detail, groups, sel_score, tim_score, vd, M, ctx, sec_avg, warnings, rules, fq_score=None, fq_parts=None):
    jp = meta["jp_sector"]
    rowmap = {r["key"]: r for dom in detail for r in detail[dom] if r.get("key")}
    sg = rules["score_groups"]
    rv_items = ctx.get("review_items") or []
    hl_keys = {k for x in rv_items for k in (x.get("keys") or [])}
    hl_names = {n for x in rv_items for n in (x.get("names") or [])}

    def head_section(head):
        out = []
        for gname, gdef in sg[head].items():
            if meta["is_simple"] and jp in FIN_SIMPLE_SECTORS and gname in ("業績", "財務", "キャッシュフロー"):
                out.append(
                    f'<details class="domhead dwhy"><summary><b>{gname}</b> {bar(groups.get(gname))}'
                    f'<span class="whyhint">▶ なぜ評価しないのか（クリック）</span></summary>'
                    f'<div class="dwbody">{simple_why_html(gname, jp, M)}'
                    '<p class="dwsub">代わりに「金融品質」（ROE・増収率・EPS成長率・利益の安定度。銀行は経費率・貸出金の成長率も）を銘柄選定の点数に使い、'
                    'この項目は参考表示のみです。貸倒・不良債権・自己資本比率（規制）・有価証券の含み損益はYahoo Financeにないため評価できません。</p></div></details>')
            else:
                out.append(f'<div class="domhead"><b>{gname}</b> {bar(groups.get(gname))}</div>')
            got = False
            for k in gdef["keys"]:
                it = rowmap.get(k)
                if it is None:
                    continue
                got = True
                out.append(_metric_details_html(it, jp, meta["is_simple"], rules, hl_keys, ctx.get("payout_basis") == "annual"))
            if not got:
                out.append('<div class="plain"><span class="mn">―</span>'
                           '<span class="mv2">この業種では評価対象外</span></div>')
        return "".join(out)

    sel_blocks = head_section("選定")
    tim_blocks = head_section("買い時")
    sel_chart = (
        '<details class="chartbox"><summary>銘柄選定の指標スコアを一覧グラフで見る</summary>'
        '<div class="cbody">'
        + svg_score_bars(sg["選定"], rowmap, groups, "銘柄選定 指標スコア一覧")
        + '</div></details>')

    ref_blocks = []
    for it in M.get("参考", []):
        link = it.get("ref", "")
        link_html = f' <a href="{link}">{link}</a>' if link.startswith("http") else ""
        h = NAME_HELP.get(it["name"])
        sp = it.get("series")
        trend = ""
        if sp and len([1 for _, v in sp if is_num(v)]) >= 2:
            trend = (f'<p class="rule"><b>推移：</b>古い→新しい</p>'
                     f'<div class="trendwrap">{svg_trend(sp, it.get("series_kind", "yen"), full_labels=bool(it.get("series_full_labels")), all_values=bool(it.get("series_all_values")))}</div>')
        _rc, _rb = (" rvhl", RV_BADGE) if it["name"] in hl_names else ("", "")
        if h or trend:
            ref_blocks.append(
                f'<details class="m{_rc}"><summary>'
                f'<span class="mn">{it["name"]}{_rb}</span>'
                f'<span class="mv2">{it["disp"]}{link_html}</span></summary>'
                f'<div class="mbody">{(f"<p class=\"what\">{h}</p>" if h else "")}{trend}</div></details>')
        else:
            ref_blocks.append(
                f'<div class="plain{_rc}"><span class="mn">{it["name"]}{_rb}</span>'
                f'<span class="mv2">{it["disp"]}{link_html}</span></div>')

    legend = ("各行をクリックすると「見るポイント／判定ルール／この評価になった理由」が開きます。"
              "ラベルは3段階（◎良好／△注意／▲弱い）＋対象外「―」。"
              "点は good/warn の2閾値の間を直線補間（warn=60・good=100・別格ライン=最大110・下限20）。"
              "ラベルの◎△▲は閾値どおりなので『△なのに94点（＝基準ぎりぎり）』とズレることがあります。"
              "グループスコア＝その指標の点の平均、"
              "銘柄選定＝業績28・財務27・CF15・配当の持続力30％、"
              "買い時＝配当利回りセオリー38・利回り水準とChowder24・株価バリュエーション20・金利スプレッド18％の加重平均。"
              + ("　この業種は簡易判定：業績・財務・CF は不採点、銘柄選定は配当の持続力のみで出します。"
                 if meta["is_simple"] else ""))

    warn_html = ""
    if warnings:
        warn_html = '<div class="warn"><b>データ上の注意</b><ul>' + "".join(f"<li>{w}</li>" for w in warnings) + "</ul></div>"

    gauge_pos = 50
    if vd.get("val_idx") is not None:
        gauge_pos = max(2, min(98, 50 - vd["val_idx"] * 180))

    def _sc_cls(sc, tiers):
        t = _tier(sc, tiers)
        return "hi" if t == "hi" else "mid" if t == "mid" else "lo"

    sel_cls = _sc_cls(sel_score, SEL_TIERS)
    tim_cls = _sc_cls(tim_score, TIM_TIERS)
    sel_n = f"{sel_score:.0f}" if is_num(sel_score) else "―"
    tim_n = f"{tim_score:.0f}" if is_num(tim_score) else "―"
    sel_w = min(100, sel_score) if is_num(sel_score) else 0
    tim_w = min(100, tim_score) if is_num(tim_score) else 0
    (sel_sc, sel_ps), (_, sel_cl) = vd["選定cov"]
    (tim_sc, tim_ps), (_, tim_cl) = vd["買い時cov"]
    sel_cov_h = f'採点できた指標 {sel_sc}/{sel_ps}　カバレッジ<b>{sel_cl}</b>'
    tim_cov_h = f'採点できた指標 {tim_sc}/{tim_ps}　カバレッジ<b>{tim_cl}</b>'

    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{THEME_HEAD}
<title>{meta['name']}（{meta['code']}）銘柄診断</title>
<style>
{THEME_CSS}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);
  font-family:"Segoe UI","Hiragino Kaku Gothic ProN","Noto Sans JP",Meiryo,sans-serif;
  line-height:1.6;font-size:14px}}
.wrap{{max-width:820px;margin:0 auto;padding:26px 20px 60px}}
h1{{font-size:20px;margin:0 0 2px}}
.sub{{color:var(--muted);font-size:12.5px;margin-bottom:18px}}
.top{{background:var(--card);border:1px solid var(--line);border-radius:12px;
  padding:14px 18px;margin-bottom:8px}}
.score2{{display:flex;gap:18px;flex-wrap:wrap}}
.sblk{{flex:1;min-width:250px}}
.sblk .hd{{display:flex;align-items:baseline;gap:8px;margin-bottom:3px}}
.sblk .hd b{{font-size:13px}}
.sblk .num{{font-size:26px;font-weight:700;line-height:1}}
.sblk .num.hi{{color:var(--hi)}} .sblk .num.mid{{color:var(--mid)}} .sblk .num.lo{{color:var(--lo)}}
.sblk .lab{{font-size:12.5px;font-weight:700}}
.gbar{{height:10px;border-radius:5px;background:var(--line);overflow:hidden;margin:4px 0 6px}}
.gbar>i{{display:block;height:100%}}
.devline{{font-size:11.5px;color:var(--muted);margin:-2px 0 5px}}
.devline b{{color:var(--fg)}}
.gbar>i.hi{{background:var(--hi)}} .gbar>i.mid{{background:var(--mid)}} .gbar>i.lo{{background:var(--lo)}}
.sblk .sub{{font-size:11.5px;color:var(--muted)}}
.sblk .cov{{font-size:11px;color:var(--muted);margin:0 0 5px}}
.sblk .cov b{{font-weight:700}}
.sblk .cov.cov-低{{color:var(--lo)}} .sblk .cov.cov-低 b{{color:var(--lo)}}
.sblk .cov.cov-中 b{{color:var(--mid)}}
.quad{{margin:10px 0 14px;padding:10px 14px;border-left:4px solid var(--accent);
  background:var(--card);border-radius:6px;font-size:13.5px;font-weight:700}}
.lines div{{padding:3px 0;border-bottom:1px dashed var(--line)}}
.lines div:last-child{{border:0}}
.lines k{{display:inline-block;width:76px;color:var(--muted);font-size:12px}}
a{{color:var(--accent)}}
.legend{{font-size:11.5px;color:var(--muted);margin:2px 0 12px;line-height:1.5}}
.domhead{{background:var(--card);border:1px solid var(--line);border-radius:6px;
  padding:8px 10px;margin:16px 0 0;font-size:14px}}
details.m{{border-bottom:1px solid var(--line)}}
details.dwhy>summary{{list-style:none;cursor:pointer}}
details.dwhy>summary::-webkit-details-marker{{display:none}}
details.dwhy>summary:hover{{background:rgba(127,127,127,.08)}}
.whyhint{{font-size:11.5px;color:var(--accent);margin-left:10px;white-space:nowrap}}
details.dwhy[open] .whyhint{{display:none}}
.dwbody{{font-size:13px;line-height:1.75;margin-top:8px;padding-top:8px;border-top:1px dashed var(--line)}}
.dwbody ol{{margin:4px 0 6px;padding-left:22px}}
.dwbody li{{margin:4px 0}}
.dwown{{margin:2px 0;color:var(--muted);font-size:12.5px}}
.dwsub{{margin:6px 0 2px;font-size:12px;color:var(--muted)}}
.rvnotice{{border:2px solid #d97706;background:rgba(245,158,11,.13);border-radius:8px;padding:10px 14px;margin:12px 0}}
.rvnotice .rvt0{{font-weight:700;font-size:15px;color:#b45309;margin-bottom:6px}}
.rvnotice ul{{margin:4px 0 6px;padding-left:20px}}
.rvnotice li{{margin:6px 0;font-size:13px;line-height:1.65}}
.rvnotice .rvhow{{font-size:12px;color:var(--muted);margin-top:2px}}
.rvnotice .rvsub{{font-size:12.5px;margin:6px 0 0}}
.rvb{{display:inline-block;margin-left:6px;padding:0 7px;border-radius:9px;background:#d97706;color:#fff;font-size:11px;font-weight:700;vertical-align:1px}}
details.m.rvhl,.plain.rvhl{{background:rgba(245,158,11,.17);border-left:4px solid #d97706}}
details.m>summary{{list-style:none;cursor:pointer;display:grid;
  grid-template-columns:minmax(130px,1.5fr) 1fr 1.25fr 86px;gap:10px;align-items:start;
  padding:9px 6px 9px 22px;position:relative;font-size:13px}}
details.m>summary::-webkit-details-marker{{display:none}}
details.m>summary::before{{content:"▸";position:absolute;left:6px;top:9px;color:var(--muted);
  transition:transform .15s}}
details.m[open]>summary::before{{transform:rotate(90deg)}}
details.m>summary:hover{{background:var(--card)}}
details.m .mv{{font-variant-numeric:tabular-nums}}
details.m .mr{{color:var(--muted);font-size:12px}}
details.m .mt{{text-align:right;white-space:nowrap}}
.mv2{{font-size:12.5px}}
.mbody{{padding:2px 14px 14px 22px;background:var(--card);font-size:12.5px}}
.mbody p{{margin:6px 0}}
.mbody .rule{{color:var(--muted)}}
.mbody .why{{border-left:3px solid var(--accent);padding-left:8px}}
.plain{{display:grid;grid-template-columns:minmax(130px,1fr) 2fr;gap:10px;
  padding:9px 6px 9px 22px;border-bottom:1px solid var(--line);font-size:13px}}
@media(max-width:560px){{
  details.m>summary{{grid-template-columns:1fr 80px}}
  details.m>summary .mv,details.m>summary .mr{{display:none}}
  .plain{{grid-template-columns:1fr}}
}}
.bar{{display:inline-block;width:150px;height:9px;border-radius:5px;background:var(--line);
  overflow:hidden;vertical-align:middle;margin:0 8px}}
.fill{{height:100%}} .fill.hi{{background:var(--hi)}} .fill.mid{{background:var(--mid)}}
.fill.lo{{background:var(--lo)}} .fill.na{{background:var(--na)}}
.sc{{font-weight:700}} .sc.hi{{color:var(--hi)}} .sc.mid{{color:var(--mid)}} .sc.lo{{color:var(--lo)}} .sc.na{{color:var(--muted);font-weight:400;font-size:12px}}
.t{{font-size:11.5px;padding:2px 6px;border-radius:5px;border:1px solid var(--line)}}
.t.hi{{color:var(--hi)}} .t.mid{{color:var(--mid)}} .t.lo{{color:var(--lo)}} .t.na{{color:var(--muted)}}
.gauge{{position:relative;height:30px;border-radius:6px;margin:10px 0 4px;
  background:linear-gradient(90deg,var(--lo),var(--na) 50%,var(--hi))}}
.gauge i{{position:absolute;top:-4px;width:2px;height:38px;background:var(--fg);left:{gauge_pos:.0f}%}}
.gauge b{{position:absolute;font-size:10px;color:#fff;top:7px}}
.gl{{left:8px}} .gr{{right:8px}}
h2{{font-size:15px;margin:26px 0 4px;border-left:4px solid var(--accent);padding-left:8px}}
.charts{{display:flex;gap:14px;flex-wrap:wrap}}
.chart{{flex:1;min-width:280px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:6px}}
{DPS_CHART_CSS}
.ct{{fill:var(--muted);font-size:10px}} .cx{{fill:var(--muted);font-size:9px;text-anchor:middle}}
.cm{{fill:var(--muted);font-size:9px}} .cg{{fill:var(--fg);font-size:10px;font-weight:700}}
details.chartbox{{border:1px solid var(--line);border-radius:8px;margin:8px 0 4px;background:var(--card)}}
details.chartbox>summary{{list-style:none;cursor:pointer;padding:8px 12px;font-size:12.5px;font-weight:700;position:relative}}
details.chartbox>summary::-webkit-details-marker{{display:none}}
details.chartbox>summary::before{{content:"▸";color:var(--muted);margin-right:6px;display:inline-block;transition:transform .15s}}
details.chartbox[open]>summary::before{{transform:rotate(90deg)}}
details.chartbox .cbody{{padding:0 8px 10px}}
details.chartbox .chart{{border:0;background:transparent;padding:0}}
.trendwrap{{max-width:440px;margin:2px 0 8px}}
.trendwrap.wide{{max-width:490px}}
svg.trend{{width:100%;height:auto;border:1px solid var(--line);border-radius:8px;background:var(--bg);padding:4px}}
.warn{{background:color-mix(in srgb,var(--mid) 12%,var(--bg));border:1px solid var(--mid);
  border-radius:10px;padding:10px 14px;margin:14px 0;font-size:12.5px}}
.warn ul{{margin:6px 0 0;padding-left:18px}}
.muted{{color:var(--muted)}}
.disc{{margin-top:30px;padding-top:12px;border-top:1px solid var(--line);color:var(--muted);font-size:11.5px}}
.meta2{{color:var(--muted);font-size:12px;margin:4px 0 12px}}
.meta2 b{{color:var(--fg)}}
.topbar{{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}}
.topbar a{{font-size:12.5px;white-space:nowrap}}
.topbar .blk{{display:flex;gap:10px;flex-wrap:wrap}}
@media print{{body{{font-size:11px}} .wrap{{max-width:none}} .topbar a{{display:none}}}}
</style></head><body><div class="wrap">

<div class="topbar"><h1>{meta['name']}（{meta['code']}）　配当株スクリーニング</h1>
<span class="blk"><a href="../terms.html">利用規約・免責事項</a><a href="../guide.html">使い方・見方</a><a href="../index.html">ランキング</a><a href="../watchlist.html">ウォッチリスト</a><a href="../portfolio.html">ポートフォリオ</a></span></div>
{THEME_BAR}
{f'<div class="meta2">前回の値動き（{meta["price_date"] or "―"}）　終値 <b>{fmt_num(meta["ohlc"]["close"],1)}円</b>　／　高値 {fmt_num(meta["ohlc"]["high"],1)}円　／　安値 {fmt_num(meta["ohlc"]["low"],1)}円　／　始値 {fmt_num(meta["ohlc"]["open"],1)}円</div>' if meta.get("ohlc") else ""}
<div class="sub">東証33業種：<b>{meta['jp_sector']}</b>
（yfinance分類：{meta['industry'] or '―'} / {meta['sector'] or '―'}　→ {meta['sector_src']}）
{'　｜　<b>簡易判定モード</b>（財務・CF・業績は構造的に別基準のため参考表示）' if meta['is_simple'] else ''}<br>
現在株価 <b>{fmt_num(meta['price'],1)}円</b>{f"（{meta['price_date']} 終値）" if meta.get('price_date') else ''}　｜　時価総額 {fmt_yen(meta['mcap'])}　｜　レポート作成 {meta['today']}{(' （データ取得 ' + meta['fetched'][:16].replace('T', ' ') + '）') if meta.get('fetched') else ''}
{('　｜　取得単価 ' + fmt_num(meta['cost'],0) + '円 → YOC <b>' + fmt_pct(meta['yoc'],2) + '</b>') if meta.get('yoc') else ''}
</div>

{render_review_notice(rv_items)}

{render_company_html(ctx.get('company'))}

{warn_html}

<div class="top">
  <div class="score2">
    <div class="sblk">
      <div class="hd"><b>銘柄選定</b><span class="num {sel_cls}">{sel_n}</span><span class="lab {sel_cls}">{vd['選定ラベル']}</span></div>
      <div class="gbar"><i class="{sel_cls}" style="width:{sel_w:.0f}%"></i></div>
      {_sel_dev_html(ctx.get("sel_dev"))}
      <div class="cov cov-{sel_cl}">{sel_cov_h}</div>
      <div class="sub">＝配当株としての質のスコア（業績・財務・CF・配当の持続力）<br>
        成長性：{vd['成長性']}　／　安定性：{vd['安定性']}</div>
    </div>
    <div class="sblk">
      <div class="hd"><b>買い時</b><span class="num {tim_cls}">{tim_n}</span><span class="lab {tim_cls}">{vd['買い時ラベル']}</span></div>
      <div class="gbar"><i class="{tim_cls}" style="width:{tim_w:.0f}%"></i></div>
      <div class="cov cov-{tim_cl}">{tim_cov_h}</div>
      <div class="sub">＝現在の株価水準のスコア（配当利回りセオリー・利回り水準とChowder・株価バリュエーション・金利スプレッド）<br>
        割安・割高：{vd['割安・割高']}　／　参考・短期：{vd['短期']}</div>
    </div>
  </div>
</div>
<div class="quad">→ {vd['総合コメント']}</div>

<div class="gauge"><b class="gl">割安</b><b class="gr">割高</b><i></i></div>
<div class="muted" style="font-size:11.5px">PER・PBR（対業種平均）と配当利回りの過去レンジ内の位置を合成した「割安・割高」の目安。</div>

<h2>① 銘柄選定の指標</h2>
{sel_chart}
<div class="legend">{legend}</div>
{sel_blocks}
{(_lease_quality_html_jp(fq_score, fq_parts, ctx.get("lq_lender")) if ctx.get("fq_kind") == "lease" else _financial_quality_html_jp(fq_score, fq_parts)) if fq_score is not None else ""}

<h2>② 買い時の指標</h2>
{tim_blocks}

<h2>推移チャート</h2>
<div class="charts">{svg_price(ctx.get('hist_m'))}{dps_chart_wrap(svg_dps(ctx['dps_series'], ctx['dps_src']))}</div>
{dps_chart_note_html(svg_dps(ctx['dps_series'], ctx['dps_src']))}

{render_earn_html(ctx.get('earn'))}

<h2>参考・自動判定できない項目</h2>
<div class="legend">クリックで説明が開く行があります。</div>
{''.join(ref_blocks)}

<div class="disc">{DISC_HTML}</div>
{THEME_JS}
</div></body></html>"""


def render_md(meta, dom_scores, detail, groups, sel_score, tim_score, vd, M, ctx, rules, fq_score=None, fq_parts=None):
    jp = meta["jp_sector"]
    rowmap = {r["key"]: r for dom in detail for r in detail[dom] if r.get("key")}
    sg = rules["score_groups"]
    L = []
    L.append(f"# {meta['name']}（{meta['code']}）配当株スクリーニング\n")
    L.append(f"- 東証33業種: **{meta['jp_sector']}**（yfinance: {meta['industry']} / {meta['sector']} → {meta['sector_src']}）")
    L.append(f"- 現在株価: {fmt_num(meta['price'],1)}円"
             + (f"（{meta['price_date']} 終値）" if meta.get('price_date') else "")
             + f" ／ 時価総額: {fmt_yen(meta['mcap'])} ／ レポート作成: {meta['today']}")
    if meta.get("yoc"):
        L.append(f"- 取得単価 {fmt_num(meta['cost'],0)}円 → YOC {fmt_pct(meta['yoc'],2)}")
    if meta["is_simple"]:
        L.append("- **簡易判定モード**（銀行・保険・証券／REIT：財務・CF・業績は不採点）")
    co_md = render_company_md(ctx.get("company"))
    if co_md:
        L.append(co_md)
    sn = f"{sel_score:.0f}" if is_num(sel_score) else "―"
    tn = f"{tim_score:.0f}" if is_num(tim_score) else "―"
    (sel_sc, sel_ps), (_, sel_cl) = vd["選定cov"]
    (tim_sc, tim_ps), (_, tim_cl) = vd["買い時cov"]
    L.append(f"\n## 銘柄選定: {sn} ― {vd['選定ラベル']}")
    _sd = ctx.get("sel_dev")
    if _sd:
        L.append(f"- {_sd['basis']}内偏差値: {_sd['dev']}（{_sd['name']} {_sd['n']}銘柄中 {_sd['rank']}位。偏差値50＝その{_sd['basis']}の平均。採点には使わない）")
    L.append(f"- 成長性: {vd['成長性']}　／　安定性: {vd['安定性']}")
    L.append(f"- 採点できた指標: {sel_sc}/{sel_ps}　カバレッジ: **{sel_cl}**")
    L.append(f"\n## 買い時: {tn} ― {vd['買い時ラベル']}")
    L.append(f"- 割安・割高: {vd['割安・割高']}　／　短期: {vd['短期']}")
    L.append(f"- 採点できた指標: {tim_sc}/{tim_ps}　カバレッジ: **{tim_cl}**")
    L.append(f"\n**→ {vd['総合コメント']}**\n")
    L.append("> ラベルは3段階：◎良好／△注意／▲弱い（＋対象外「―」）。"
             "点は good/warn の間を直線補間（warn=60・good=100・別格=最大110・下限20）。"
             "ラベルは閾値どおりなので『△なのに94点』とずれることがある。"
             "グループスコア＝指標の点の平均。銘柄選定＝業績28/財務27/CF15/配当の持続力30％、"
             "買い時＝配当利回りセオリー38/利回り水準とChowder24/株価バリュエーション20/金利スプレッド18％の加重平均。\n")

    for head in ("選定", "買い時"):
        L.append(f"# {'① 銘柄選定の指標' if head == '選定' else '② 買い時の指標'}\n")
        for gname, gdef in sg[head].items():
            gs = groups.get(gname)
            L.append(f"### {gname}　（スコア: {'―' if gs is None else f'{gs:.0f}'}）")
            L.append("| 指標 | 値 | 目安 | 点 | 判定・根拠 |")
            L.append("|---|---|---|---|---|")
            any_row = False
            for k in gdef["keys"]:
                it = rowmap.get(k)
                if it is None:
                    continue
                any_row = True
                sc = it.get("score")
                lab = it.get("label")
                if k == "rsi_score":
                    j = "―" if sc is None else "◎押し目" if sc >= 80 else "○中立" if sc >= 60 else "△やや過熱" if sc >= 40 else "▲過熱"
                else:
                    j = {"good": "◎良好", "warn": "△注意", "bad": "▲弱い"}.get(lab, "―")
                scn = f"{sc:.0f}" if is_num(sc) else "―"
                rule = rule_for(k, jp, rules)
                why = re.sub(r"<[^>]+>", "", why_block_html(it, rule, jp, meta["is_simple"], KEY_DOMAIN.get(k, ""),
                                                                      DOMAIN_EXCLUDE_JP.get(jp, ()) if ctx.get("payout_basis") == "annual" else ())).replace("|", "／")
                L.append(f"| {it['name']} | {it['disp']} | {it.get('ref','')} | {scn} | {j}　{why} |")
            if not any_row:
                L.append("| ― | この業種では評価対象外 |  |  |  |")
            L.append("")
        if head == "選定" and fq_score is not None:
            L.append(_lease_quality_md_jp(fq_score, fq_parts, ctx.get("lq_lender")) if ctx.get("fq_kind") == "lease"
                     else _financial_quality_md_jp(fq_score, fq_parts))
    em = render_earn_md(ctx.get("earn"))
    if em:
        L.append(em)

    L.append("\n## 参考・自動判定できない項目")
    for it in M.get("参考", []):
        L.append(f"- **{it['name']}**: {it['disp']}" + (f"  <{it['ref']}>" if it.get("ref", "").startswith("http") else ""))
    disc_md = DISC.replace("利用規約・免責事項", "[利用規約・免責事項](../terms.html)")
    L.append(f"\n---\n{disc_md}\n")
    return "\n".join(L)


# ====================================================================
# generate() ― 1銘柄ぶんのレポートとサマリを返す（副作用なし・バッチ/Web兼用）
# ====================================================================
_CFG_CACHE = {}


def load_config(force=False):
    """4つのJSONをまとめて読む。バッチで使い回すためプロセス内キャッシュ。"""
    if _CFG_CACHE and not force:
        return _CFG_CACHE
    _CFG_CACHE.clear()
    _CFG_CACHE.update(
        sec_avg_all=load_json("sector_averages.json"),
        smap=load_json("sector_map.json"),
        rules=load_json("sector_rules.json"),
    )
    try:
        _CFG_CACHE["div_policies"] = load_json("dividend_policy.json").get("policies", {})
    except Exception:
        _CFG_CACHE["div_policies"] = {}
    return _CFG_CACHE


def fill_missing_eps(yd):
    """Yahooの年次の1株利益（Basic EPS・Diluted EPS）の行が丸ごと欠けているとき、純利益÷平均株式数で補う（yd を直接書き換え、補ったら True）。
    【背景 2026-12】Yahooは12月上旬から、年次の損益計算書の1株利益・平均株式数の行を、日米の多くの銘柄で返さなくなった。
    そのままだと「EPS（推移／年率）」が不採点になり、日本株では配当性向（年間配当÷EPS）も算出できず、カバレッジが下がる。
    補い方：1株利益(年) ＝ 純利益（親会社帰属）÷ 株式数。株式数は貸借対照表の期末の発行済株式数（自己株式を除く Ordinary Shares Number）の
    「その年末と前年末の平均」（前年末が無ければその年末）。Yahooの株式数は株式分割を反映済みなので分割の補正はしない。
    決算短信のEPSとの差は数%（加重平均株式数と期末株式数の違い）。補ったのは「Basic EPS」の行だけ（平均株式数の行は足さない
    ＝1株利益の整合チェックなど、平均株式数を使う他の処理には影響させない）。
    期末の株式数が時価総額÷株価と大きくずれる銘柄（株式の種類が複数ある会社など）や、株式数がでたらめな年は補わない
    （誤った値を入れるより欠損のままにする）。補った場合は yd["eps_filled"]=True を付ける（表示で「概算」と明記する用）。
    10年保有側は analyze_long._fill_missing_eps で同じ考え方を独自に持つ（共有しない）。"""
    isr = yd.get("is_rows") or {}
    years = list(yd.get("is_years") or [])
    if not years:
        return False
    for lb in ("Basic EPS", "Diluted EPS"):
        cur = isr.get(lb)
        if cur and len([x for x in cur if is_num(x)]) >= 2:
            return False                           # Yahooに1株利益がある＝補わない
    ni = row(isr, "Net Income Common Stockholders", "Net Income")
    bsr, bsy = yd.get("bs_rows") or {}, list(yd.get("bs_years") or [])
    sh = bsr.get("Ordinary Shares Number")
    if not (ni and sh and len(ni) == len(years) and len(sh) == len(bsy)):
        return False
    shy = {y: v for y, v in zip(bsy, sh) if is_num(v) and v > 0}
    info = yd.get("info") or {}
    mc, pr = info.get("marketCap"), yd.get("price")
    if is_num(mc) and mc > 0 and is_num(pr) and pr > 0 and years[0] in shy:
        if not (0.7 <= shy[years[0]] / (mc / pr) <= 1.4):
            return False
    if years[0] not in shy:
        return False
    base = shy[years[0]]

    def _okshare(v):
        return is_num(v) and 0.4 <= v / base <= 2.5
    eps = []
    for y, n in zip(years, ni):
        s1, s0 = shy.get(y), shy.get(y - 1)
        if not (is_num(n) and _okshare(s1)):
            eps.append(None)
            continue
        if not _okshare(s0):
            s0 = None
        eps.append(n / ((s1 + s0) / 2.0 if s0 else s1))
    if len([x for x in eps if is_num(x)]) < 2:
        return False
    isr2 = dict(isr)
    isr2["Basic EPS"] = eps
    yd["is_rows"] = isr2
    yd["eps_filled"] = True
    return True


def generate(code, name=None, cost=None, jgb=None, use_irbank=False, cfg=None, log=None):
    """証券コード1つを診断して {code,name,ok,error,html,md,summary} を返す。
    ファイル書き出し・print はしない。summary はランキング集計用のフラット辞書。
    jgb=None なら sector_rules.json の同梱値を使う（バッチでは呼び出し側で1回だけ
    fetch_jgb10() して渡す）。"""
    log = log or (lambda *_: None)
    code = re.sub(r"[^0-9A-Za-z]", "", str(code)).upper()   # 東証の英字入りコード（255A等）を欠けさせない
    res = {"code": code, "name": name, "ok": False, "error": None,
           "html": None, "md": None, "summary": None, "portfolio_data": None}
    if not code:
        res["error"] = "証券コードが不正"
        return res
    cfg = cfg or load_config()
    sec_avg_all, smap, rules = cfg["sec_avg_all"], cfg["smap"], cfg["rules"]
    div_policies = cfg["div_policies"]

    log(f"[1/3] yfinance 取得 {code}.T")
    try:
        yd = fetch_yf(code)
    except Exception as e:
        res["error"] = f"取得失敗: {e}"
        return res
    apply_split_day_fix(yd)
    try:
        fill_missing_eps(yd)          # Yahooが1株利益の行を返さないとき、純利益÷株式数で補う（2026-12〜）
    except Exception:
        pass
    info = yd.get("info") or {}
    if not info and yd.get("price") is None:
        res["error"] = "データ取得できず（コード確認。日本株のみ）"
        return res

    name = name or info.get("longName") or info.get("shortName") or code
    jp_sector, industry, sector, sector_src, is_reit = classify_sector(info, smap)
    sec_avg = sec_avg_all.get(jp_sector, {})
    is_simple = bool(rules["overrides"].get(jp_sector, {}).get("_simple")) or is_reit

    irbank = None
    if use_irbank:
        try:
            irbank = fetch_irbank_dps(code)
        except Exception:
            irbank = None

    rate_sensitive = set(smap["_meta"].get("rate_sensitive", []))
    jgb_10y = jgb if is_num(jgb) else rules.get("market", {}).get("jgb_10y")
    jgb_src = "指定値" if is_num(jgb) else "同梱設定"

    # 配当利回りはみんかぶ方式（会社予想配当÷現在株価／決算期ごとの配当÷その期の平均株価）。取れなければ従来の計算に戻る
    # YJ_DIV_CACHE_FILE を設定した夜間実行では、取得結果を保存して必要な銘柄だけ取り直す（yj_div_cache.py）。未設定なら毎回取得
    try:
        import yj_div_cache
        try:
            _sp = max((d0.isoformat() for d0, _ in (yd.get("splits") or [])), default="")
        except Exception:
            _sp = ""
        yj_div, _yj_src = yj_div_cache.get(code, fetch_yahoojp_dividend, split_sig=_sp)
        log(f"      配当ページ {_yj_src}")
    except Exception:
        yj_div = None

    log("[2/3] 採点")
    try:
        M, flags, ctx = build_metrics(yd, irbank, sec_avg, is_simple, jp_sector,
                                      rate_sensitive, jgb_10y, div_policies,
                                      drop_in_progress=True,   # 配当側のみ。10年保有側は既定(False)のまま
                                      payout_basis=PAYOUT_BASIS,   # 同上（配当性向の求め方）
                                      dps_clean=DPS_CLEAN,         # 同上（年別配当の整理の方式）
                                      fin_guard=FIN_GUARD,         # 同上（財務データの不備の自動チェック）
                                      yj_div=yj_div)               # 同上（配当利回りのみんかぶ方式）
        ctx["hist_m"] = yd["hist_m"]
        ctx["jgb_src"] = jgb_src
        ctx["earn"] = build_earnings(yd, yd["price"])
        ctx["company"] = build_company_overview(info)
        dom_scores, detail, groups, sel_score, tim_score, coverage = score_all(
            M, jp_sector, rules, is_simple, exclude_domains=DOMAIN_EXCLUDE_JP.get(jp_sector, ()))   # リース・信販はCFを採点しない（配当側だけ）

        # 銀行・保険・証券：業績・財務・CFの代役として金融品質スコアをsel_scoreに
        # 合成する。score_all()自体・DOMAIN_KEYS・build_metrics()には一切手を
        # 入れず、その結果を受け取った後にここで独立に計算・合成するだけ
        # （10年保有ツールと同じ「呼び出し側で後から合成」方式）。
        fq_score = fq_parts = None
        if is_simple and not is_reit:
            fin_q = raw_financial_quality_jp(yd, info, bank=(jp_sector == "銀行業"))
            fq_score, fq_parts = financial_quality_score_jp(fin_q)
            if fq_score is not None:
                div_w = rules["score_groups"]["選定"]["配当の持続力"]["weight"]
                div_score = groups.get("配当の持続力")
                groups = dict(groups)
                groups["金融品質"] = fq_score
                if div_score is not None:
                    sel_score = round((fq_score * 0.70 + div_score * div_w) / (0.70 + div_w), 1)
                else:
                    sel_score = round(fq_score, 1)

        # リース・信販など（DOMAIN_EXCLUDE_JP の業種）：キャッシュフローを採点しない代わりに、専用の品質スコア（lease_quality_jp.json）を
        # キャッシュフローのグループの重みで銘柄選定に入れる（金融品質と同じ『呼び出し側で後から合成』方式。配当側だけ）。
        if DOMAIN_EXCLUDE_JP.get(jp_sector) and not is_simple:
            _lraw = raw_lease_quality_jp(yd, info)
            _ls, _lparts, _lgot, _lposs = lease_quality_score_jp(_lraw)
            if _ls is not None:
                _sg = rules["score_groups"]["選定"]
                groups = dict(groups)
                groups["リース・信販品質"] = _ls
                _num = _den = 0.0
                for _gn, _gd in _sg.items():
                    _gv = groups.get(_gn)
                    if _gn == "キャッシュフロー":
                        _gv, _wt = _ls, _gd["weight"]
                    else:
                        _wt = _gd["weight"]
                    if is_num(_gv):
                        _num += _wt * _gv
                        _den += _wt
                sel_score = round(_num / _den, 1) if _den else sel_score
                coverage = dict(coverage)
                _cs, _cp = coverage["選定"]
                coverage["選定"] = (_cs + _lgot, _cp + _lposs)
                fq_score, fq_parts = _ls, _lparts
                ctx["fq_kind"], ctx["lq_lender"] = "lease", bool(_lraw.get("lender"))

        # 業種内偏差値（表示専用）。前回の rank.py の書き出し（site/sector_score_stats.json）を読む。無ければ出さない。
        try:
            _stt = load_score_stats()
            ctx["sel_dev"] = (calc_sel_dev(sel_score, jp_sector, (_stt.get("sector_to_group") or {}).get(jp_sector), _stt)
                              if _stt else None)
        except Exception:
            ctx["sel_dev"] = None

        vd = verdicts(sel_score, tim_score, groups, dom_scores, ctx, sec_avg, is_simple, coverage)
    except Exception as e:
        res["error"] = f"採点失敗: {e}"
        return res

    warnings = []
    for nm, key in (("銘柄選定", "選定"), ("買い時", "買い時")):
        sc, ps = coverage[key]
        _, lab = cov_label(coverage[key])
        if lab == "低" and ps:
            warnings.append(f"{nm}スコアは取得できた指標が少なく（{sc}/{ps}・カバレッジ低）、点数は目安です。")
    if not yd["is_rows"]:
        warnings.append("損益計算書を取得できず、業績・成長性の評価が限定的です。")
    if not yd["bs_rows"]:
        warnings.append("貸借対照表を取得できず、財務の評価が限定的です。")
    if not yd["divs"]:
        warnings.append("配当履歴を取得できませんでした（無配、または yfinance 未収録）。")
    if is_reit:
        warnings.append("REIT はFFO・NAV倍率・LTV・分配金の内訳で見るべき指標が別にあり、本ツール（株式用）では正しく評価できません。参考程度に。")
    if is_simple and not is_reit:
        warnings.append("銀行・保険・証券は自己資本比率・D/E・ROA・営業CFが構造的に別水準のため財務・CF・業績は参考表示のみです。"
                         "代わりに「金融品質」スコア（ROE・増収率・EPS成長率・利益の安定度）を銘柄選定に使用しています。買い時は通常どおりの判定です。")
    if DOMAIN_EXCLUDE_JP.get(jp_sector):
        warnings.append(f"{jp_sector}（リース・信販など）は、リース資産・貸付債権の積み増しが営業CFに含まれ、成長するほど営業CFが赤字になる構造のため、"
                        "キャッシュフロー（営業CF・FCF・FCF配当性向）は採点せず参考表示のみです。代わりに「リース・信販品質」スコア（ROA・総資産成長率・利払い余力）を銘柄選定に使い、"
                        "業績・財務・配当の持続力は通常どおり採点しています。貸倒費用・延滞率・調達構成はYahoo Financeで取れないため、決算短信で確認してください。")
    if industry and not smap["industry_map"].get(industry):
        warnings.append(f"yfinance の業種『{industry}』が対応表に無く、{sector_src} で {jp_sector} に割り当てました。業種平均との比較は目安です。")

    # ROA・財務レバレッジ・注意マーク（⚠）。表示専用で、採点には使わない（div_insight.py。配当側専用）。
    # 遅延import＋失敗しても本体の診断は止めない（10年保有側の夜間更新が、このファイルの不具合で止まらないように）。
    insight = {"rows": [], "flags": [], "raw": {}}
    try:
        import div_insight
        insight = div_insight.compute(yd, M, is_simple, is_reit, sel_score, tim_score, info,
                                      div_insight.load_sector_median("jp", jp_sector), "jp",
                                      fin_extra=(jp_sector in ("銀行業", "保険業", "証券・商品先物取引業", "その他金融業")))
        M["参考"].extend(insight["rows"])
        for _fl in insight["flags"]:
            warnings.append("⚠ " + _fl["t"])
    except Exception:
        insight = {"rows": [], "flags": [], "raw": {}}

    # 直近の四半期の売上高・営業利益・純利益（表示専用）。失敗しても診断は止めない。
    try:
        M["参考"].extend(quarterly_rows_jp(yd))
    except Exception:
        pass
    try:
        M["参考"].extend(split_fix_rows(yd))
    except Exception:
        pass
    try:
        M["参考"].extend(investing_breakdown_rows(
            yd, financial=jp_sector in ("銀行業", "保険業", "証券・商品先物取引業", "その他金融業")))
    except Exception:
        pass

    yoc = None
    if is_num(cost) and cost > 0 and is_num(ctx.get("fwd_dps")):
        yoc = ctx["fwd_dps"] / cost * 100

    pdate = yd.get("price_date")
    meta = {
        "code": code, "name": name, "jp_sector": jp_sector, "industry": industry, "sector": sector,
        "sector_src": sector_src, "price": yd["price"], "mcap": info.get("marketCap"),
        "price_date": pdate.isoformat() if pdate else None, "ohlc": yd.get("ohlc"),
        "today": TODAY.isoformat(), "is_simple": is_simple, "cost": cost, "yoc": yoc,
        "fetched": yd.get("fetched_at"),
    }

    log("[3/3] レンダリング")
    try:
        res["html"] = render_html(meta, dom_scores, detail, groups, sel_score, tim_score, vd, M, ctx, sec_avg, warnings, rules, fq_score, fq_parts)
        res["md"] = render_md(meta, dom_scores, detail, groups, sel_score, tim_score, vd, M, ctx, rules, fq_score, fq_parts)
    except Exception as e:
        res["error"] = f"描画失敗: {e}"
        return res

    rowmap = {r["key"]: r for dom in detail for r in detail[dom] if r.get("key")}

    def gv(k):
        it = rowmap.get(k)
        return it.get("v") if it else None

    def gref(name):
        """key を持たない M['参考'] 行から名前で v を拾う（自社株買い等）。"""
        it = next((r for r in M.get("参考", []) if r.get("name") == name), None)
        return it.get("v") if it else None

    _, lab_cov = cov_label(coverage["選定"])
    _, tlab_cov = cov_label(coverage["買い時"])
    ea = ctx.get("earn") or {}
    res["summary"] = {
        "code": code, "name": name, "asof": TODAY.isoformat(), "data_fetched_at": yd.get("fetched_at"),
        "jp_sector": jp_sector, "industry": industry, "is_simple": is_simple, "is_reit": is_reit,
        **({"excl_domains": list(DOMAIN_EXCLUDE_JP[jp_sector])} if DOMAIN_EXCLUDE_JP.get(jp_sector) else {}),
        **({"sel_dev": ctx["sel_dev"]} if ctx.get("sel_dev") else {}),    # 業種内偏差値（表示専用。出せるときだけ）   # 採点から外した分野（該当業種だけ。他のsummaryは従来と同じ）
        "price": yd["price"], "price_date": meta["price_date"], "mcap": info.get("marketCap"),
        "sel_score": round(sel_score, 1) if is_num(sel_score) else None,
        "tim_score": round(tim_score, 1) if is_num(tim_score) else None,
        "sel_label": vd.get("選定ラベル"), "tim_label": vd.get("買い時ラベル"),
        "comment": vd.get("総合コメント"),
        "cov_sel": [coverage["選定"][0], coverage["選定"][1], lab_cov],
        "cov_tim": [coverage["買い時"][0], coverage["買い時"][1], tlab_cov],
        "groups": {g: (round(v, 1) if is_num(v) else None) for g, v in groups.items()},
        "div_yield": gv("div_yield"), "streak_up": gv("streak_up"), "streak_flat": gv("streak_flat"),
        "payout_ni": gv("payout_ni"), "payout_state": (rowmap.get("payout_ni") or {}).get("state"),
        "payout_fy": (rowmap.get("payout_ni") or {}).get("fy"),
        "roe": gv("roe"), "div_policy": gv("div_policy"),
        "dgr5": gv("dgr5"), "chowder": gv("chowder"), "ocf_positive": gv("ocf_positive"),
        "fcf_positive": gv("fcf_positive"), "fcf_payout": gv("fcf_payout"),
        "per_vs_sector": gv("per_vs_sector"), "pbr_vs_sector": gv("pbr_vs_sector"),
        "per_band_pos": gv("per_band_pos"), "yield_band_pos": gv("yield_band_pos"),
        "next_earn": ea.get("next_earn"), "earn_disc_date": ea.get("disc_date"),
        "buyback_yen": gref("自社株買い（直近期）"),
        "total_yield": gref("総還元利回り（配当＋自社株買い）"),
        "total_payout": gref("総還元性向（（配当＋自社株買い）÷純利益）"),
        "interest_coverage": gref("インタレストカバレッジレシオ（EBIT÷支払利息）"),
        "warnings": warnings,
        # 表示専用（採点には使わない）。div_insight.py。決算書ベースのROA・財務レバレッジと、注意マーク。
        "roa": (round(insight["raw"]["roa"], 2) if is_num(insight["raw"].get("roa")) else None),
        "leverage": (round(insight["raw"]["leverage"], 2) if is_num(insight["raw"].get("leverage")) else None),
        "insight_flags": insight["flags"],
        "review": ctx.get("review_items") or [],      # 「手動で調べる必要がある銘柄」欄用（ランキングページに表示）
        "kind": ("fin" if insight["raw"].get("fin_like") else "gen"),   # 業種の区分（ROAが構造的に低く出る金融・REITを分ける）
    }
    try:
        res["portfolio_data"] = portfolio_data_with_open(yd)
    except Exception:
        res["portfolio_data"] = {"prices": [], "divs": []}
    res["ok"] = True
    res["name"] = name
    return res


# ====================================================================
# main
# ====================================================================
def main():
    ap = argparse.ArgumentParser(description="銘柄診断ツール v1（日本株）")
    ap.add_argument("code", help="証券コード（例: 9433）")
    ap.add_argument("--name", default=None, help="会社名（省略時は yfinance の名称）")
    ap.add_argument("--cost", type=float, default=None, help="取得単価（YOC計算用）")
    ap.add_argument("--irbank", action="store_true",
                    help="IR BANK 補助を使う（実験用。既定は使わない＝夜間バッチ・本番サイトと同じ結果。"
                         "使うと年別配当がIR BANKの年数で丸ごと置き換わり、dps_overrides.json の指定も効かなくなる）")
    ap.add_argument("--jgb", type=float, default=None, help="10年国債利回り(％)を明示（金利スプレッド用）")
    args = ap.parse_args()

    code = re.sub(r"[^0-9A-Za-z]", "", args.code).upper()
    if not code:
        sys.exit("証券コードを数字で指定してください（例: 9433）")

    cfg = load_config()
    jgb_10y = args.jgb
    if jgb_10y is None:
        print("[*] 10年国債利回りを取得中…")
        jgb_10y = fetch_jgb10()
    if jgb_10y is None:
        jgb_10y = cfg["rules"].get("market", {}).get("jgb_10y")

    print(f"[*] 診断中… {code}.T")
    res = generate(code, name=args.name, cost=args.cost, jgb=jgb_10y,
                   use_irbank=args.irbank, cfg=cfg,
                   log=lambda m: print("   " + m))
    if not res["ok"]:
        sys.exit(f"失敗: {res['error']}")

    s = res["summary"]
    os.makedirs(OUT_DIR, exist_ok=True)
    safe_name = re.sub(r'[\\/:*?"<>|\s]+', "_", res["name"])[:40]
    base = os.path.join(OUT_DIR, f"{code}_{safe_name}")
    with open(base + ".html", "w", encoding="utf-8") as f:
        f.write(res["html"])
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write(res["md"])

    _s = f"{s['sel_score']:.0f}" if is_num(s["sel_score"]) else "―"
    _t = f"{s['tim_score']:.0f}" if is_num(s["tim_score"]) else "―"
    print("[完了]")
    print(f"  HTML : {base}.html")
    print(f"  MD   : {base}.md")
    print(f"  銘柄選定 {_s}（{s['sel_label']}・カバレッジ {s['cov_sel'][0]}/{s['cov_sel'][1]}({s['cov_sel'][2]})）"
          f" ／ 買い時 {_t}（{s['tim_label']}・カバレッジ {s['cov_tim'][0]}/{s['cov_tim'][1]}({s['cov_tim'][2]})）")
    print(f"  → {s['comment']}")


if __name__ == "__main__":
    main()
