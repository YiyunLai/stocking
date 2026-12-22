"""
大盤融資維持率（民間口徑重算）＋ 證交所官方全市場擔保維持率

民間口徑（同財經M平方）：
    融資維持率 = Σ(個股融資餘額張數 × 1000 × 收盤價，不含 ETF/基金) ÷ 融資餘額金額
官方口徑：
    證交所臺股儀表板 BFIJ3U.keepRate（整戶：融資+融券+抵繳，上市+上櫃），2026-08-03 起

資料來源（全部第一手官方）：
    TWSE  MI_MARGN（逐檔融資餘額＋融資金額合計）、MI_INDEX（收盤價）、BFIJ3U（官方維持率）
    TPEx  margin/balance（逐檔融資餘額＋融資金合計）、afterTrading/otc（收盤價）

用法：
    python scanner/margin_ratio.py backfill --year 2008     # 補一整年 → data/margin/raw/2008.csv
    python scanner/margin_ratio.py update --days 10         # 重抓最近 N 天（併入當年檔）
    python scanner/margin_ratio.py official                 # 官方維持率增量更新
    python scanner/margin_ratio.py build                    # 合併 → docs/margin/
"""
import argparse
import csv
import datetime as dt
import json
import os
import sys
import time

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW_DIR = os.path.join(ROOT, "data", "margin", "raw")
OFFICIAL_CSV = os.path.join(ROOT, "data", "margin", "official.csv")
OUT_DIR = os.path.join(ROOT, "docs", "margin")

TWSE = "https://www.twse.com.tw"
TPEX = "https://www.tpex.org.tw"
OFFICIAL_START = dt.date(2026, 8, 3)

UA = {"User-Agent": "Mozilla/5.0 (stocking margin-ratio research)"}
TWSE_SLEEP = 3.2   # 證交所約每 5 秒 3 次上限，超過會封 IP
TPEX_SLEEP = 1.5

RAW_FIELDS = [
    "date",
    "twse_mv", "twse_amt", "twse_lots_sum", "twse_lots_total", "twse_missing_px",
    "tpex_mv", "tpex_amt", "tpex_lots_sum", "tpex_lots_total", "tpex_missing_px",
]

TPEX_DOWN = False  # 櫃買中心擋 GitHub Actions IP（403/522）時，本次執行就不再嘗試

session = requests.Session()
session.headers.update(UA)


# ---------- helpers ----------
def num(s):
    if s is None:
        return None
    s = str(s).replace(",", "").strip()
    if s in ("", "--", "---", "----", "X", "除權息"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def is_stock(code):
    """排除 ETF/基金/受益憑證（代號 0 開頭），只留普通股與特別股。"""
    code = code.strip()
    return bool(code) and not code.startswith("0")


def get_json(url, sleep, tries=5, backoff=20):
    for i in range(tries):
        try:
            r = session.get(url, timeout=30)
            time.sleep(sleep)
            if r.status_code == 200:
                return r.json()
            print(f"  HTTP {r.status_code} {url}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"  {type(e).__name__} {url}: {e}", file=sys.stderr)
            time.sleep(sleep)
        time.sleep(backoff * (i + 1))  # 被限流時退避
    raise RuntimeError(f"failed after {tries} tries: {url}")


def find_table(j, must_have):
    for t in j.get("tables") or []:
        f = [x.strip() for x in (t.get("fields") or [])]
        if all(m in f for m in must_have) and t.get("data"):
            return t, f
    return None, None


# ---------- TWSE ----------
def twse_day(d, last_px):
    ymd = d.strftime("%Y%m%d")
    m = get_json(f"{TWSE}/rwd/zh/marginTrading/MI_MARGN?date={ymd}&selectType=ALL&response=json", TWSE_SLEEP)
    if str(m.get("stat")).upper() != "OK":
        return None  # 休市
    stat_t, _ = find_table(m, ["項目", "今日餘額"])
    det_t, det_f = find_table(m, ["代號", "今日餘額"])
    if not stat_t or not det_t:
        return None
    amt = lots_total = None
    for row in stat_t["data"]:
        if row[0].startswith("融資金額"):
            amt = num(row[5]) * 1000
        elif row[0].startswith("融資("):
            lots_total = num(row[5])
    if not amt:
        return None
    bal_i = det_f.index("今日餘額")  # 第一個 今日餘額 = 融資

    p = get_json(f"{TWSE}/rwd/zh/afterTrading/MI_INDEX?date={ymd}&type=ALLBUT0999&response=json", TWSE_SLEEP)
    px_t, px_f = find_table(p, ["證券代號", "收盤價"])
    if not px_t:
        raise RuntimeError(f"TWSE MI_INDEX 無收盤價表 {ymd}")
    ci, bi = px_f.index("收盤價"), px_f.index("最後揭示買價")
    for row in px_t["data"]:
        c = row[0].strip()
        v = num(row[ci]) or num(row[bi])  # 當日無成交 → 最後揭示買價
        if v:
            last_px[c] = v

    mv = lots_sum = 0.0
    missing = 0
    for row in det_t["data"]:
        code = row[0].strip()
        lots = num(row[bal_i]) or 0
        lots_sum += lots
        if not is_stock(code) or lots == 0:
            continue
        px = last_px.get(code)
        if px is None:
            missing += 1
            continue
        mv += lots * 1000 * px
    return dict(twse_mv=round(mv), twse_amt=round(amt), twse_lots_sum=int(lots_sum),
                twse_lots_total=int(lots_total or 0), twse_missing_px=missing)


# ---------- TPEx ----------
def tpex_day(d, last_px):
    global TPEX_DOWN
    if TPEX_DOWN:
        return None
    try:
        return _tpex_day(d, last_px)
    except RuntimeError as e:
        TPEX_DOWN = True
        print(f"  櫃買中心無法連線，本次略過上櫃：{e}", file=sys.stderr)
        return None


def _tpex_day(d, last_px):
    ds = d.strftime("%Y/%m/%d")
    m = get_json(f"{TPEX}/www/zh-tw/margin/balance?date={ds}&response=json", TPEX_SLEEP, tries=2, backoff=5)
    det_t, det_f = find_table(m, ["代號", "資餘額"])
    if not det_t:
        return None
    amt = lots_total = None
    for row in det_t.get("summary") or []:
        label = (row[1] or "").strip()
        if label.startswith("融資金"):
            amt = num(row[6]) * 1000
        elif label.startswith("合計(張)"):
            lots_total = num(row[6])
    if not amt:
        return None
    bal_i = det_f.index("資餘額")

    p = get_json(f"{TPEX}/www/zh-tw/afterTrading/otc?date={ds}&type=EW&response=json", TPEX_SLEEP, tries=2, backoff=5)
    px_t, px_f = find_table(p, ["代號", "收盤"])
    if px_t:
        ci = px_f.index("收盤")
        bi = px_f.index("最後買價") if "最後買價" in px_f else ci
        for row in px_t["data"]:
            v = num(row[ci]) or num(row[bi])
            if v:
                last_px[row[0].strip()] = v

    mv = lots_sum = 0.0
    missing = 0
    for row in det_t["data"]:
        code = row[0].strip()
        lots = num(row[bal_i]) or 0
        lots_sum += lots
        if not is_stock(code) or lots == 0:
            continue
        px = last_px.get(code)
        if px is None:
            missing += 1
            continue
        mv += lots * 1000 * px
    return dict(tpex_mv=round(mv), tpex_amt=round(amt), tpex_lots_sum=int(lots_sum),
                tpex_lots_total=int(lots_total or 0), tpex_missing_px=missing)


# ---------- raw files ----------
def raw_path(year):
    return os.path.join(RAW_DIR, f"{year}.csv")


def read_raw(year):
    p = raw_path(year)
    if not os.path.exists(p):
        return {}
    with open(p, newline="", encoding="utf-8") as f:
        return {r["date"]: r for r in csv.DictReader(f)}


def write_raw(year, rows):
    os.makedirs(RAW_DIR, exist_ok=True)
    with open(raw_path(year), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RAW_FIELDS)
        w.writeheader()
        for k in sorted(rows):
            w.writerow({x: rows[k].get(x, "") for x in RAW_FIELDS})


def fetch_range(start, end, rows, flush_year=None):
    twse_px, tpex_px = {}, {}
    # 先抓起始日前 7 天的收盤價墊底，避免年初停牌股缺價
    warm = start - dt.timedelta(days=7)
    d = warm
    while d < start:
        if d.weekday() < 5:
            try:
                twse_day(d, twse_px)
                tpex_day(d, tpex_px)
            except Exception as e:  # noqa: BLE001
                print(f"  warm-up {d}: {e}", file=sys.stderr)
        d += dt.timedelta(days=1)

    d = start
    n = 0
    while d <= end:
        if d.weekday() < 5:
            a = twse_day(d, twse_px)
            if a:
                b = tpex_day(d, tpex_px) or {}
                row = {**rows.get(d.isoformat(), {}), "date": d.isoformat(), **a, **b}  # 上櫃抓不到時保留舊值
                rows[row["date"]] = row
                n += 1
                r = a["twse_mv"] / a["twse_amt"] * 100
                print(f"{d} 上市 {r:6.2f}%  張數核對 {a['twse_lots_sum']}/{a['twse_lots_total']}  缺價 {a['twse_missing_px']}")
                if flush_year and n % 20 == 0:
                    write_raw(flush_year, rows)
        d += dt.timedelta(days=1)
    return rows


def cmd_backfill(year):
    start = dt.date(year, 1, 1)
    end = min(dt.date(year, 12, 31), dt.date.today())
    rows = read_raw(year)
    done = {dt.date.fromisoformat(k) for k in rows}
    if done:
        start = max(done) + dt.timedelta(days=1)
    if start > end:
        print(f"{year} 已完成")
        return
    fetch_range(start, end, rows, flush_year=year)
    write_raw(year, rows)


def cmd_update(days):
    end = dt.date.today()
    start = end - dt.timedelta(days=days)
    for y in sorted({start.year, end.year}):
        rows = read_raw(y)
        s, e = max(start, dt.date(y, 1, 1)), min(end, dt.date(y, 12, 31))
        fetch_range(s, e, rows)
        write_raw(y, rows)


# ---------- TAIEX ----------
TAIEX_CSV = os.path.join(ROOT, "data", "margin", "taiex.csv")


def cmd_taiex():
    """加權指數收盤（證交所 FMTQIK，按月抓；每次重抓最後兩個月）。"""
    rows = {}
    if os.path.exists(TAIEX_CSV):
        with open(TAIEX_CSV, newline="", encoding="utf-8") as f:
            rows = {r["date"]: r["taiex"] for r in csv.DictReader(f)}
    if rows:
        last = dt.date.fromisoformat(max(rows))
        y, m = (last.year, last.month - 1) if last.month > 1 else (last.year - 1, 12)
    else:
        y, m = 2006, 1
    today = dt.date.today()
    while (y, m) <= (today.year, today.month):
        j = get_json(f"{TWSE}/rwd/zh/afterTrading/FMTQIK?response=json&date={y}{m:02d}01", TWSE_SLEEP)
        f = j.get("fields") or []
        if str(j.get("stat")).upper() == "OK" and "發行量加權股價指數" in f:
            i = f.index("發行量加權股價指數")
            for r in j.get("data") or []:
                ry, rm, rd = [int(x) for x in r[0].strip().split("/")]
                rows[dt.date(ry + 1911, rm, rd).isoformat()] = num(r[i])
        print(f"TAIEX {y}-{m:02d} ok")
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    os.makedirs(os.path.dirname(TAIEX_CSV), exist_ok=True)
    with open(TAIEX_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "taiex"])
        for k in sorted(rows):
            w.writerow([k, rows[k]])


# ---------- 費城半導體指數 ----------
SOX_CSV = os.path.join(ROOT, "data", "margin", "sox.csv")


def cmd_sox():
    """費半 ^SOX 日收盤（Yahoo Finance chart API，一次抓 2006 起全部）。日期為美國交易日。"""
    p1 = int(dt.datetime(2005, 12, 1).timestamp())
    p2 = int(time.time()) + 86400
    rows = {}
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/%5ESOX?period1={p1}&period2={p2}&interval=1d"
        try:
            j = get_json(url, 1, tries=3, backoff=10)
            res = j["chart"]["result"][0]
            ts = res["timestamp"]
            cl = res["indicators"]["quote"][0]["close"]
            off = res["meta"].get("gmtoffset", -18000)
            for t, c in zip(ts, cl):
                if c is not None:
                    rows[dt.datetime.utcfromtimestamp(t + off).date().isoformat()] = round(c, 2)
            break
        except Exception as e:  # noqa: BLE001
            print(f"  SOX {host} 失敗：{e}", file=sys.stderr)
    if not rows:
        print("SOX 無資料，保留舊檔", file=sys.stderr)
        return
    os.makedirs(os.path.dirname(SOX_CSV), exist_ok=True)
    with open(SOX_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date", "sox"])
        for k in sorted(rows):
            w.writerow([k, rows[k]])
    print(f"SOX {len(rows)} 天，最後 {max(rows)}")


# ---------- official ----------
def cmd_official():
    rows = {}
    if os.path.exists(OFFICIAL_CSV):
        with open(OFFICIAL_CSV, newline="", encoding="utf-8") as f:
            rows = {r["date"]: r for r in csv.DictReader(f)}
    d = max([dt.date.fromisoformat(k) for k in rows] or [OFFICIAL_START - dt.timedelta(days=1)]) + dt.timedelta(days=1)
    today = dt.date.today()
    while d <= today:
        if d.weekday() < 5:
            j = get_json(f"{TWSE}/rwd/zh/marginTrading/BFIJ3U?response=json&date={d:%Y%m%d}", TWSE_SLEEP)
            if str(j.get("stat")).upper() == "OK" and j.get("keepRate") is not None:
                rows[d.isoformat()] = {"date": d.isoformat(), "keep_rate": j["keepRate"],
                                       "crd_amt": j.get("crdAmt", ""), "call_acc": j.get("callAccNum", ""),
                                       "call_amt": j.get("callAmt", ""), "exe_acc": j.get("exeAccNum", ""),
                                       "exe_amt": j.get("exeAmt", "")}
                print(f"{d} 官方 {j['keepRate']}%")
        d += dt.timedelta(days=1)
    os.makedirs(os.path.dirname(OFFICIAL_CSV), exist_ok=True)
    fields = ["date", "keep_rate", "crd_amt", "call_acc", "call_amt", "exe_acc", "exe_amt"]
    with open(OFFICIAL_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for k in sorted(rows):
            w.writerow(rows[k])


# ---------- 每日通知 ----------
def cmd_notify(out_path):
    """把最新一天的數字寫成 Markdown（給 GitHub Issue 留言用）。"""
    with open(os.path.join(OUT_DIR, "margin_ratio.csv"), newline="", encoding="utf-8-sig") as f:
        R = [r for r in csv.DictReader(f) if r["twse_ratio"]]
    cur, prev = R[-1], R[-2]

    def chg(k, unit="%", nd=2):
        a, b = fnum(cur.get(k)), fnum(prev.get(k))
        if a is None:
            return "—"
        if b is None:
            return f"{a:,.{nd}f}{unit}"
        d = a - b
        return f"{a:,.{nd}f}{unit}（{'+' if d >= 0 else ''}{d:,.{nd}f}）"

    off = [r for r in R if r.get("official_keep_rate")]
    off_s = f"{float(off[-1]['official_keep_rate']):.2f}%（{off[-1]['date']}）" if off else "—"
    t = fnum(cur.get("twse_ratio"))
    alerts = []
    for lv in (125, 130, 135):
        if t < lv:
            alerts.append(f"⚠️ 上市融資維持率低於 **{lv}%**")
            break
    if t >= 180:
        alerts.append("⚠️ 上市融資維持率高於 **180%**（歷史上之後一年表現最差的區間）")
    sx, sxp = fnum(cur.get("sox")), fnum(prev.get("sox"))
    if sx and sxp and sx / sxp - 1 <= -0.05:
        alerts.append(f"⚠️ 費半前一晚大跌 **{(sx / sxp - 1) * 100:.2f}%**")
    lines = [
        f"## {cur['date']} 大盤融資維持率",
        "",
        "| 項目 | 數值（較前一交易日） |",
        "|---|---|",
        f"| 上市（民間口徑） | {chg('twse_ratio')} |",
        f"| 上櫃（民間口徑） | {chg('tpex_ratio')} |",
        f"| 上市＋上櫃（民間口徑） | {chg('market_ratio')} |",
        f"| 證交所官方整戶 | {off_s} |",
        f"| 加權指數 | {chg('taiex', '', 2)} |",
        f"| 費半（前一晚美股收盤） | {chg('sox', '', 2)} |",
        "",
    ]
    lines += alerts or ["今天沒有觸發警示。"]
    lines += ["", "圖表與回測：https://yiyunlai.github.io/stocking/margin/"]
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("\n".join(lines))


# ---------- build ----------
def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def cmd_build():
    raw = {}
    if os.path.isdir(RAW_DIR):
        for fn in sorted(os.listdir(RAW_DIR)):
            if fn.endswith(".csv"):
                raw.update(read_raw(int(fn[:4])))
    official = {}
    if os.path.exists(OFFICIAL_CSV):
        with open(OFFICIAL_CSV, newline="", encoding="utf-8") as f:
            official = {r["date"]: fnum(r["keep_rate"]) for r in csv.DictReader(f)}

    taiex = {}
    if os.path.exists(TAIEX_CSV):
        with open(TAIEX_CSV, newline="", encoding="utf-8") as f:
            taiex = {r["date"]: fnum(r["taiex"]) for r in csv.DictReader(f)}
    sox_days, sox_vals = [], []
    if os.path.exists(SOX_CSV):
        with open(SOX_CSV, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                sox_days.append(r["date"]); sox_vals.append(fnum(r["sox"]))

    import bisect

    def sox_before(k):
        """台股 k 日開盤前最近一次收盤的費半（美國日期 < k）。"""
        i = bisect.bisect_left(sox_days, k) - 1
        return sox_vals[i] if i >= 0 else None

    out, warn = [], []
    for k in sorted(set(raw) | set(official)):
        r = raw.get(k, {})
        tm, ta = fnum(r.get("twse_mv")), fnum(r.get("twse_amt"))
        om, oa = fnum(r.get("tpex_mv")), fnum(r.get("tpex_amt"))
        twse = tm / ta * 100 if tm and ta else None
        tpex = om / oa * 100 if om and oa else None
        allm = (tm + om) / (ta + oa) * 100 if tm and ta and om and oa else None
        for mk in ("twse", "tpex"):
            s, t = fnum(r.get(f"{mk}_lots_sum")), fnum(r.get(f"{mk}_lots_total"))
            if s and t and abs(s - t) / t > 0.001:
                warn.append(f"{k} {mk} 逐檔張數合計 {s:.0f} ≠ 官方合計 {t:.0f}")
        out.append({"date": k,
                    "twse_ratio": round(twse, 2) if twse else "",
                    "tpex_ratio": round(tpex, 2) if tpex else "",
                    "market_ratio": round(allm, 2) if allm else "",
                    "official_keep_rate": official.get(k) or "",
                    "taiex": taiex.get(k) or "",
                    "sox": (sox_before(k) or "") if sox_days and taiex.get(k) else "",
                    "twse_margin_amt": r.get("twse_amt", ""),
                    "tpex_margin_amt": r.get("tpex_amt", "")})

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "margin_ratio.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0].keys()) if out else ["date"])
        w.writeheader()
        w.writerows(out)
    with open(os.path.join(OUT_DIR, "check.txt"), "w", encoding="utf-8") as f:
        f.write(f"核對異常 {len(warn)} 筆（逐檔融資張數合計 vs 官方合計，容許 0.1%）\n")
        f.write("\n".join(warn))
    with open(os.path.join(OUT_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(PAGE.replace("__DATA__", json.dumps(out, ensure_ascii=False)).replace("__NWARN__", str(len(warn))))
    print(f"build: {len(out)} 天，核對異常 {len(warn)} 筆")


PAGE = r"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>大盤融資維持率</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>body{font-family:-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif;background:#f5f5f5;color:#111827;margin:0}
.wrap{max-width:1100px;margin:auto;padding:28px 16px}.card{background:#fff;border:1px solid #e5e7eb;border-radius:16px;padding:18px;margin-bottom:14px}
.kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}.k b{display:block;font-size:24px}.k span{color:#6b7280;font-size:13px}
.btns button{border:1px solid #d1d5db;background:#fff;border-radius:999px;padding:4px 12px;margin:0 4px 8px 0;cursor:pointer}.btns button.on{background:#111827;color:#fff}
.ctl{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;margin-bottom:12px;font-size:14px}.ctl input{width:64px;padding:4px;border:1px solid #d1d5db;border-radius:8px}.ctl select{padding:4px;border:1px solid #d1d5db;border-radius:8px}
#sx_go,#bt_go{background:#111827;color:#fff;border:0;border-radius:999px;padding:6px 18px;cursor:pointer}
.tw{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:6px 8px;border-bottom:1px solid #f0f0f0;text-align:right;white-space:nowrap}th{color:#6b7280;font-weight:600}td:first-child,th:first-child{text-align:left}
.up{color:#dc2626}.dn{color:#16a34a}.sum{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:8px 0}.sum div{background:#f9fafb;border-radius:12px;padding:10px}.sum b{display:block;font-size:20px}
#c{height:720px}.note{color:#6b7280;font-size:13px;line-height:1.7}a{color:#2563eb}</style></head><body><div class="wrap">
<p><a href="../index.html">← 回首頁</a></p><h1>大盤融資維持率 × 加權指數</h1>
<div class="card kpi" id="kpi"></div>
<div class="card"><div class="btns" id="btns"></div><div id="c"></div></div>
<div class="card" id="bt"><h2 style="margin-top:0">回測：融資維持率跌破門檻，隔日買進加權指數</h2>
<div class="ctl">
<label>維持率序列 <select id="bt_key"><option value="twse_ratio">上市（民間）</option><option value="market_ratio">上市＋上櫃（民間）</option><option value="tpex_ratio">上櫃（民間）</option></select></label>
<label>門檻 <input id="bt_th" type="number" value="130" step="1" min="90" max="200">%</label>
<label>回到門檻＋<input id="bt_re" type="number" value="5" step="1" min="0" max="50">% 以上才重新觸發</label>
<label>明細持有 <select id="bt_h"><option>5</option><option>10</option><option selected>20</option><option>60</option><option>120</option><option>250</option></select> 個交易日</label>
<button id="bt_go">計算</button></div>
<div id="bt_sum"></div>
<h3>持有期間比較</h3><div class="tw"><table id="bt_tab"></table></div>
<h3>不同門檻比較（持有 <span class="hh"></span> 日）</h3><div class="tw"><table id="bt_sweep"></table></div>
<h3>每筆交易（持有 <span class="hh"></span> 日）</h3><div class="tw"><table id="bt_trades"></table></div>
<p class="note">規則：某日收盤後的維持率低於門檻 → 下一個交易日以加權指數收盤價買進，持有 N 個交易日後以收盤價賣出。跌破後要先回到「門檻＋重新觸發幅度」以上，才算下一次訊號，避免同一波下跌重複進場。加權指數是價格指數，不含股利；未計手續費、稅與滑價。「同期基準」是不論維持率高低、任何一天買進持有同樣天數的平均結果，用來判斷訊號有沒有比隨便買更好。歷史回測不代表未來報酬。</p>
</div>
<div class="card" id="sx"><h2 style="margin-top:0">費半 × 台股連動</h2>
<div class="sum" id="sx_kpi"></div>
<div id="sx_c" style="height:260px"></div>
<h3>費半前一晚漲跌 → 台股當天表現</h3><div class="tw"><table id="sx_react"></table></div>
<h3>回測：費半大跌後，台股當天收盤買進</h3>
<div class="ctl">
<label>費半 <select id="sx_n"><option value="1">單日</option><option value="3">3日累計</option><option value="5">5日累計</option><option value="20">20日累計</option></select></label>
<label>跌幅 ≥ <input id="sx_th" type="number" value="5" step="0.5" min="0.5" max="60">%</label>
<label>且前一日上市融資維持率 &lt; <input id="sx_mr" type="number" value="999" step="1">%（999＝不限）</label>
<label>冷卻 <input id="sx_cd" type="number" value="10" step="1" min="0">個交易日</label>
<label>明細持有 <select id="sx_h"><option>1</option><option>5</option><option selected>20</option><option>60</option><option>120</option><option>250</option></select> 日</label>
<button id="sx_go" class="go">計算</button></div>
<div id="sx_sum"></div>
<div class="tw"><table id="sx_tab"></table></div>
<h3>不同跌幅比較（持有 <span class="sh"></span> 日）</h3><div class="tw"><table id="sx_sweep"></table></div>
<h3>每筆交易（持有 <span class="sh"></span> 日）</h3><div class="tw"><table id="sx_trades"></table></div>
<p class="note">費半為美國收盤，對應到「下一個台股交易日」。訊號日＝費半大跌後的第一個台股交易日，當天台股收盤買進（台股當天已反應費半，買在反應之後）。冷卻＝訊號後 N 個交易日內不重複進場。費半資料來自 Yahoo Finance。歷史回測不代表未來報酬，未計成本。</p>
</div>
<div class="card note">
<b>兩條維持率口徑不同，不能直接比大小：</b><br>
・<b>民間口徑（重算）</b>＝Σ（個股融資餘額張數×1000×收盤價，不含ETF/基金）÷ 融資餘額金額。與財經M平方停更前公開的算法相同。逐檔資料取自證交所 MI_MARGN / MI_INDEX、櫃買中心融資融券餘額 / 收盤行情。<br>
・<b>證交所官方</b>＝臺股儀表板「全市場擔保維持率」（整戶：融資＋融券＋抵繳，上市＋上櫃），2026-08-03 起才有。<br>
・加權指數取自證交所 FMTQIK。急跌時民間口徑通常比官方低 20–30 個百分點；130% 為個別帳戶追繳線，不等於大盤全面斷頭。<br>
・資料核對：逐檔融資張數加總 vs 官方合計，異常 __NWARN__ 筆（<a href="check.txt">明細</a>）。<a href="margin_ratio.csv">下載 CSV</a>
</div></div>
<script>
const D=__DATA__;const x=D.map(r=>r.date);const v=k=>D.map(r=>r[k]===""?null:r[k]);
const last=k=>{for(let i=D.length-1;i>=0;i--)if(D[i][k]!=="")return [D[i][k],D[i].date];return ["—",""]};
const kp=[["taiex","加權指數",""],["twse_ratio","上市維持率（民間）","%"],["tpex_ratio","上櫃維持率（民間）","%"],["market_ratio","上市＋上櫃（民間）","%"],["official_keep_rate","證交所官方整戶","%"]];
document.getElementById("kpi").innerHTML=kp.map(([k,n,u])=>{let [a,d]=last(k);if(k==="taiex"&&a!=="—")a=Number(a).toLocaleString();return `<div class="k"><span>${n}</span><b>${a}${a==="—"?"":u}</b><span>${d}</span></div>`}).join("");
const ch=echarts.init(document.getElementById("c"));
ch.setOption({tooltip:{trigger:"axis",axisPointer:{link:[{xAxisIndex:"all"}]}},legend:{top:0},
axisPointer:{link:[{xAxisIndex:"all"}]},
grid:[{left:60,right:90,top:40,height:"34%"},{left:60,right:90,top:"48%",height:"38%"}],
xAxis:[{type:"category",data:x,gridIndex:0,axisLabel:{show:false}},{type:"category",data:x,gridIndex:1}],
yAxis:[{type:"value",scale:true,gridIndex:0,name:"加權指數"},{type:"value",scale:true,gridIndex:1,name:"維持率",axisLabel:{formatter:"{value}%"}}],
dataZoom:[{type:"inside",xAxisIndex:[0,1]},{type:"slider",xAxisIndex:[0,1],bottom:8}],
series:[{name:"加權指數",type:"line",data:v("taiex"),showSymbol:false,xAxisIndex:0,yAxisIndex:0,lineStyle:{width:1.4,color:"#6b7280"},areaStyle:{opacity:.08},connectNulls:true},
 {name:"上市（民間）",type:"line",data:v("twse_ratio"),showSymbol:false,xAxisIndex:1,yAxisIndex:1,lineStyle:{width:1.4},
  markLine:{silent:true,symbol:"none",data:[{yAxis:130,label:{formatter:"130% 追繳線"},lineStyle:{color:"#dc2626",type:"dashed"}},{yAxis:166,label:{formatter:"166% 原始"},lineStyle:{color:"#9ca3af",type:"dashed"}}]}},
 {name:"上櫃（民間）",type:"line",data:v("tpex_ratio"),showSymbol:false,xAxisIndex:1,yAxisIndex:1,lineStyle:{width:1}},
 {name:"上市＋上櫃（民間）",type:"line",data:v("market_ratio"),showSymbol:false,xAxisIndex:1,yAxisIndex:1,lineStyle:{width:1}},
 {name:"證交所官方整戶",type:"line",data:v("official_keep_rate"),showSymbol:false,connectNulls:true,xAxisIndex:1,yAxisIndex:1,lineStyle:{width:2.4,color:"#111827"}}]});
const R=[["1年",1],["3年",3],["5年",5],["10年",10],["全部",0]];
const zoom=y=>{let s=0;if(y){const t=new Date(x[x.length-1]);t.setFullYear(t.getFullYear()-y);const c=t.toISOString().slice(0,10);s=Math.max(0,x.findIndex(d=>d>=c))}ch.dispatchAction({type:"dataZoom",startValue:s,endValue:x.length-1});document.querySelectorAll("#btns button").forEach(b=>b.classList.toggle("on",+b.dataset.y===y))};
document.getElementById("btns").innerHTML=R.map(([n,y])=>`<button data-y="${y}">${n}</button>`).join("");
document.querySelectorAll("#btns button").forEach(b=>b.onclick=()=>zoom(+b.dataset.y));zoom(3);

// ---------- 回測 ----------
const T=D.filter(r=>r.taiex!=="");const HS=[5,10,20,60,120,250];
const pct=x=>x==null?"—":`<span class="${x>0?"up":x<0?"dn":""}">${(x*100).toFixed(2)}%</span>`;
function sigs(key,th,re){const out=[];let armed=true;for(let i=0;i<T.length;i++){const v=T[i][key];if(v==="")continue;
  if(armed&&v<th){out.push({i,v});armed=false}else if(!armed&&v>=th+re)armed=true}return out}
function stats(rs){if(!rs.length)return null;const s=[...rs].sort((a,b)=>a-b);return {n:rs.length,win:rs.filter(x=>x>0).length/rs.length,avg:rs.reduce((a,b)=>a+b,0)/rs.length,med:s[Math.floor(s.length/2)],min:s[0],max:s[s.length-1]}}
function rets(list,h){const r=[];for(const s of list){const e=s.i+1,x=e+h;if(x<T.length)r.push(T[x].taiex/T[e].taiex-1)}return r}
const baseCache={};function base(key,h){const k=key+h;if(baseCache[k])return baseCache[k];const r=[];for(let i=0;i+1+h<T.length;i++){if(T[i][key]==="")continue;r.push(T[i+1+h].taiex/T[i+1].taiex-1)}return baseCache[k]=stats(r)}
function run(){const key=bt_key.value,th=+bt_th.value,re=+bt_re.value,H=+bt_h.value;const S=sigs(key,th,re);
 document.querySelectorAll(".hh").forEach(e=>e.textContent=H);
 const first=T.find(r=>r[key]!=="");
 const st=stats(rets(S,H)),b=base(key,H);
 bt_sum.innerHTML=`<div class="sum"><div>訊號次數<b>${S.length}</b>${first?first.date+" 起":""}</div><div>勝率（${H}日）<b>${st?(st.win*100).toFixed(1)+"%":"—"}</b>基準 ${b?(b.win*100).toFixed(1)+"%":"—"}</div><div>平均報酬（${H}日）<b>${st?pct(st.avg):"—"}</b>基準 ${b?pct(b.avg):"—"}</div><div>最差一筆<b>${st?pct(st.min):"—"}</b></div></div>`;
 let h=`<tr><th>持有天數</th><th>完成筆數</th><th>勝率</th><th>平均</th><th>中位數</th><th>最差</th><th>最好</th><th>同期基準勝率</th><th>同期基準平均</th></tr>`;
 for(const d of HS){const s=stats(rets(S,d)),bb=base(key,d);h+=`<tr><td>${d} 日</td><td>${s?s.n:0}</td><td>${s?(s.win*100).toFixed(1)+"%":"—"}</td><td>${s?pct(s.avg):"—"}</td><td>${s?pct(s.med):"—"}</td><td>${s?pct(s.min):"—"}</td><td>${s?pct(s.max):"—"}</td><td>${bb?(bb.win*100).toFixed(1)+"%":"—"}</td><td>${bb?pct(bb.avg):"—"}</td></tr>`}
 bt_tab.innerHTML=h;
 let w=`<tr><th>門檻</th><th>訊號次數</th><th>勝率</th><th>平均</th><th>中位數</th><th>最差</th></tr>`;
 for(let t=110;t<=170;t+=5){const s=stats(rets(sigs(key,t,re),H));w+=`<tr${t===th?' style="background:#fef9c3"':''}><td>${t}%</td><td>${s?s.n:0}</td><td>${s?(s.win*100).toFixed(1)+"%":"—"}</td><td>${s?pct(s.avg):"—"}</td><td>${s?pct(s.med):"—"}</td><td>${s?pct(s.min):"—"}</td></tr>`}
 bt_sweep.innerHTML=w;
 let tr=`<tr><th>訊號日</th><th>維持率</th><th>買進日</th><th>買進指數</th><th>賣出日</th><th>賣出指數</th><th>報酬</th><th>期間最大跌幅</th></tr>`;
 const pts=[];
 for(const s of [...S].reverse()){const e=s.i+1;if(e>=T.length){tr+=`<tr><td>${T[s.i].date}</td><td>${s.v}%</td><td colspan="6">等待下一個交易日買進</td></tr>`;continue}
  const x=e+H,done=x<T.length,xe=done?x:T.length-1;let lo=T[e].taiex;for(let k=e;k<=xe;k++)lo=Math.min(lo,T[k].taiex);
  pts.push([T[e].date,T[e].taiex]);
  tr+=`<tr><td>${T[s.i].date}</td><td>${s.v}%</td><td>${T[e].date}</td><td>${Number(T[e].taiex).toLocaleString()}</td><td>${done?T[x].date:"持有中"}</td><td>${Number(T[xe].taiex).toLocaleString()}</td><td>${pct(T[xe].taiex/T[e].taiex-1)}${done?"":"（未實現）"}</td><td>${pct(lo/T[e].taiex-1)}</td></tr>`}
 bt_trades.innerHTML=tr;
 const idx=Object.fromEntries(x.map((d,i)=>[d,i]));
 ch.setOption({series:[{name:"加權指數",markPoint:{symbol:"triangle",symbolSize:9,itemStyle:{color:"#dc2626"},label:{show:false},data:pts.map(p=>({coord:[idx[p[0]],p[1]]}))}}]});
}
bt_go.onclick=run;[bt_key,bt_h].forEach(e=>e.onchange=run);[bt_th,bt_re].forEach(e=>e.onkeydown=ev=>{if(ev.key==="Enter")run()});run();

// ---------- 費半 ----------
const S2=T.filter(r=>r.sox!=="");
if(S2.length<50){document.getElementById("sx").innerHTML='<h2 style="margin-top:0">費半 × 台股連動</h2><p class="note">費半資料尚未載入。</p>'}else{
 const n=S2.length,tw=[],sx=[];for(let i=1;i<n;i++){tw.push(S2[i].taiex/S2[i-1].taiex-1);sx.push(S2[i].sox/S2[i-1].sox-1)}
 const corr=(a,b)=>{const m=a.length;const ma=a.reduce((x,y)=>x+y)/m,mb=b.reduce((x,y)=>x+y)/m;let c=0,va=0,vb=0;for(let i=0;i<m;i++){c+=(a[i]-ma)*(b[i]-mb);va+=(a[i]-ma)**2;vb+=(b[i]-mb)**2}return {r:c/Math.sqrt(va*vb),beta:c/vb}};
 const all=corr(tw,sx),y1=corr(tw.slice(-250),sx.slice(-250)),y5=corr(tw.slice(-1250),sx.slice(-1250));
 sx_kpi.innerHTML=`<div>相關係數（全期）<b>${all.r.toFixed(2)}</b>${S2[0].date} 起</div><div>相關係數（近5年）<b>${y5.r.toFixed(2)}</b></div><div>相關係數（近1年）<b>${y1.r.toFixed(2)}</b></div><div>敏感度（近1年）<b>${y1.beta.toFixed(2)}</b>費半漲跌1%，台股平均同向 ${(y1.beta).toFixed(2)}%</div>`;
 const W=60,rc=[],rd=[];for(let i=W;i<=tw.length;i++){rc.push(+corr(tw.slice(i-W,i),sx.slice(i-W,i)).r.toFixed(3));rd.push(S2[i].date)}
 echarts.init(sx_c).setOption({tooltip:{trigger:"axis"},title:{text:"60日滾動相關係數（費半前一晚 vs 台股當天）",textStyle:{fontSize:13,fontWeight:500}},grid:{left:45,right:20,top:36,bottom:30},xAxis:{type:"category",data:rd},yAxis:{type:"value",min:-0.2,max:1},series:[{type:"line",data:rc,showSymbol:false,lineStyle:{width:1.2,color:"#7c3aed"},areaStyle:{opacity:.08}}],dataZoom:[{type:"inside"}]});
 const B=[[-99,-5,"≤ −5%"],[-5,-3,"−5% ~ −3%"],[-3,-1,"−3% ~ −1%"],[-1,1,"−1% ~ +1%"],[1,3,"+1% ~ +3%"],[3,5,"+3% ~ +5%"],[5,99,"≥ +5%"]];
 let h=`<tr><th>費半前一晚</th><th>次數</th><th>台股當天平均</th><th>台股當天下跌比例</th><th>台股之後5日平均</th></tr>`;
 for(const [a,b,lab] of B){const ix=[];for(let i=0;i<sx.length;i++){const v=sx[i]*100;if(v>=a&&v<b)ix.push(i)}
  if(!ix.length){h+=`<tr><td>${lab}</td><td>0</td><td colspan="3">—</td></tr>`;continue}
  const td=ix.map(i=>tw[i]),f5=ix.filter(i=>i+1+5<n).map(i=>S2[i+1+5].taiex/S2[i+1].taiex-1);
  h+=`<tr><td>${lab}</td><td>${ix.length}</td><td>${pct(td.reduce((x,y)=>x+y)/td.length)}</td><td>${(td.filter(x=>x<0).length/td.length*100).toFixed(1)}%</td><td>${f5.length?pct(f5.reduce((x,y)=>x+y)/f5.length):"—"}</td></tr>`}
 sx_react.innerHTML=h;
 const HS2=[1,5,20,60,120,250];
 function sxsig(N,th,mr,cd){const out=[];let block=-1;for(let i=N;i<n;i++){const ch=S2[i].sox/S2[i-N].sox-1;const m=S2[i-1].twse_ratio;
   if(i>block&&ch<=-th/100&&(mr>=999||(m!==""&&m<mr))){out.push({i,ch});block=i+cd}}return out}
 const rr=(L,h)=>L.filter(s=>s.i+h<n).map(s=>S2[s.i+h].taiex/S2[s.i].taiex-1);
 const bc={};const bs=h=>bc[h]||(bc[h]=stats(S2.slice(0,n-h).map((r,i)=>S2[i+h].taiex/r.taiex-1)));
 function sxrun(){const N=+sx_n.value,th=+sx_th.value,mr=+sx_mr.value,cd=+sx_cd.value,H=+sx_h.value;const L=sxsig(N,th,mr,cd);
  document.querySelectorAll(".sh").forEach(e=>e.textContent=H);
  const st=stats(rr(L,H)),b=bs(H);
  sx_sum.innerHTML=`<div class="sum"><div>訊號次數<b>${L.length}</b></div><div>勝率（${H}日）<b>${st?(st.win*100).toFixed(1)+"%":"—"}</b>基準 ${(b.win*100).toFixed(1)}%</div><div>平均報酬（${H}日）<b>${st?pct(st.avg):"—"}</b>基準 ${pct(b.avg)}</div><div>最差一筆<b>${st?pct(st.min):"—"}</b></div></div>`;
  let t=`<tr><th>持有天數</th><th>完成筆數</th><th>勝率</th><th>平均</th><th>中位數</th><th>最差</th><th>最好</th><th>同期基準勝率</th><th>同期基準平均</th></tr>`;
  for(const d of HS2){const s=stats(rr(L,d)),bb=bs(d);t+=`<tr><td>${d} 日</td><td>${s?s.n:0}</td><td>${s?(s.win*100).toFixed(1)+"%":"—"}</td><td>${s?pct(s.avg):"—"}</td><td>${s?pct(s.med):"—"}</td><td>${s?pct(s.min):"—"}</td><td>${s?pct(s.max):"—"}</td><td>${(bb.win*100).toFixed(1)}%</td><td>${pct(bb.avg)}</td></tr>`}
  sx_tab.innerHTML=t;
  let w=`<tr><th>費半跌幅 ≥</th><th>訊號次數</th><th>勝率</th><th>平均</th><th>中位數</th><th>最差</th></tr>`;
  const steps=N===1?[2,3,4,5,6,7,8,10]:N<=5?[4,6,8,10,12,15,20]:[10,15,20,25,30,35,40];
  for(const v of steps){const s=stats(rr(sxsig(N,v,mr,cd),H));w+=`<tr${v===th?' style="background:#fef9c3"':''}><td>${v}%</td><td>${s?s.n:0}</td><td>${s?(s.win*100).toFixed(1)+"%":"—"}</td><td>${s?pct(s.avg):"—"}</td><td>${s?pct(s.med):"—"}</td><td>${s?pct(s.min):"—"}</td></tr>`}
  sx_sweep.innerHTML=w;
  let tr=`<tr><th>買進日</th><th>費半跌幅</th><th>上市維持率</th><th>買進指數</th><th>賣出日</th><th>報酬</th><th>期間最大跌幅</th></tr>`;
  for(const s of [...L].reverse()){const e=s.i,x=e+H,done=x<n,xe=done?x:n-1;let lo=S2[e].taiex;for(let k=e;k<=xe;k++)lo=Math.min(lo,S2[k].taiex);
   tr+=`<tr><td>${S2[e].date}</td><td>${pct(s.ch)}</td><td>${S2[e].twse_ratio===""?"—":S2[e].twse_ratio+"%"}</td><td>${Number(S2[e].taiex).toLocaleString()}</td><td>${done?S2[x].date:"持有中"}</td><td>${pct(S2[xe].taiex/S2[e].taiex-1)}${done?"":"（未實現）"}</td><td>${pct(lo/S2[e].taiex-1)}</td></tr>`}
  sx_trades.innerHTML=tr}
 sx_go.onclick=sxrun;[sx_n,sx_h].forEach(e=>e.onchange=sxrun);[sx_th,sx_mr,sx_cd].forEach(e=>e.onkeydown=ev=>{if(ev.key==="Enter")sxrun()});sxrun();
 ch.setOption({legend:{top:0},yAxis:[{type:"value",scale:true,gridIndex:0,name:"加權指數"},{type:"value",scale:true,gridIndex:1,name:"維持率",axisLabel:{formatter:"{value}%"}},{type:"value",scale:true,gridIndex:0,name:"費半",position:"right",splitLine:{show:false}}],
  series:[{name:"加權指數"},{name:"上市（民間）"},{name:"上櫃（民間）"},{name:"上市＋上櫃（民間）"},{name:"證交所官方整戶"},{name:"費半",type:"line",data:v("sox"),showSymbol:false,xAxisIndex:0,yAxisIndex:2,connectNulls:true,lineStyle:{width:1.2,color:"#7c3aed"}}]});
}
addEventListener("resize",()=>ch.resize());
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill"); b.add_argument("--year", type=int, required=True)
    u = sub.add_parser("update"); u.add_argument("--days", type=int, default=10)
    sub.add_parser("official")
    sub.add_parser("taiex")
    sub.add_parser("sox")
    nt = sub.add_parser("notify"); nt.add_argument("--out", default="notify.md")
    sub.add_parser("build")
    a = ap.parse_args()
    if a.cmd == "backfill":
        cmd_backfill(a.year)
    elif a.cmd == "update":
        cmd_update(a.days)
    elif a.cmd == "official":
        cmd_official()
    elif a.cmd == "taiex":
        cmd_taiex()
    elif a.cmd == "sox":
        cmd_sox()
    elif a.cmd == "notify":
        cmd_notify(a.out)
    else:
        cmd_build()


if __name__ == "__main__":
    main()
