"""富果日 K 線：控制請求速度、遇到限流會重試，並把結果留給後面的步驟共用。

富果超過每分鐘 60 次左右就會拒絕請求。每檔股票只抓一次，存在 .cache/candles，
main.py 抓完後 price_volume_pages.py 直接讀，不再重抓。
"""
import json
import os
import time
from datetime import datetime, timedelta

import requests

API_KEY = os.environ.get("FUGLE_API_KEY", "")
BASE = "https://api.fugle.tw/marketdata/v1.0/stock"
CACHE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".cache", "candles")
DAYS = 190
MIN_INTERVAL = 1.1   # 秒，約每分鐘 54 次
TRIES = 4
GIVE_UP_AFTER = 15   # 連續這麼多檔失敗就停止，避免服務中斷時整個排程卡住

stats = {"ok": 0, "cached": 0, "no_data": 0, "failed": {}}
_last = 0.0
_fails_in_a_row = 0


def _get(url, params):
    global _last
    wait = MIN_INTERVAL - (time.monotonic() - _last)
    if wait > 0:
        time.sleep(wait)
    _last = time.monotonic()
    return requests.get(url, headers={"X-API-KEY": API_KEY}, params=params, timeout=15)


def _retry_wait(resp):
    try:
        return min(max(float(resp.headers.get("Retry-After", 20)), 1), 60)
    except ValueError:
        return 20


def daily_candles(code):
    """回傳近 190 天日 K（舊到新）。抓不到時回傳空 list，原因記在 stats。"""
    global _fails_in_a_row
    if not API_KEY:
        return []
    today = datetime.today()
    path = os.path.join(CACHE, f"{today:%Y%m%d}-{code}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            stats["cached"] += 1
            return json.load(f)
    if _fails_in_a_row >= GIVE_UP_AFTER:
        stats["failed"]["skipped"] = stats["failed"].get("skipped", 0) + 1
        return []

    params = {
        "from": (today - timedelta(days=DAYS)).strftime("%Y-%m-%d"),
        "to": today.strftime("%Y-%m-%d"),
        "timeframe": "D",
        "fields": "open,high,low,close,volume",
        "sort": "asc",
    }
    reason = ""
    for attempt in range(TRIES):
        wait = 3
        try:
            r = _get(f"{BASE}/historical/candles/{code}", params)
            if r.status_code == 200:
                rows = r.json().get("data") or []
                os.makedirs(CACHE, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(rows, f)
                stats["ok" if rows else "no_data"] += 1
                _fails_in_a_row = 0
                return rows
            reason = f"HTTP {r.status_code}"
            if r.status_code == 404:
                stats["no_data"] += 1
                _fails_in_a_row = 0
                return []
            if r.status_code == 429:
                wait = _retry_wait(r)
            elif r.status_code < 500:
                break
        except (requests.RequestException, ValueError) as e:
            reason = type(e).__name__
        if attempt < TRIES - 1:
            time.sleep(wait)
    _fails_in_a_row += 1
    stats["failed"][reason] = stats["failed"].get(reason, 0) + 1
    return []


def report():
    print(f"📈 富果 K 線：抓取 {stats['ok']}、共用 {stats['cached']}、查無資料 {stats['no_data']}、失敗 {stats['failed'] or 0}")
