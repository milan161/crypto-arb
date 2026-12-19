#!/usr/bin/env python3
"""币安公开行情采集器（只读，不需要任何密钥）。部署在东京 VPS，给 crypto-arb 本机拉取。

用法：
  python3 binance_collector.py premium --out /root/binance_collector/out   # 每 5 分钟跑一次
  python3 binance_collector.py daily   --out /root/binance_collector/out   # 每天跑一次
  python3 binance_collector.py hist    --out /root/binance_collector/out   # 每天跑一次（30 天历史费率）

输出（都是原子写：先写 .tmp 再替换；某次失败时保留上一次成功的文件）：
  premium.json  合约费率与成交额：{"at": 时间, "premium": [...], "vol": {...}}
  daily.json    结算周期 + 现货币种：{"at": 时间, "fundingInfo": {symbol: 周期小时},
                "spot_bases": [...], "spot_at": 时间}
                （现货币种用流式解析 exchangeInfo 原文 19.6MB，只保留 USDT 交易对里 TRADING 的币种，
                 约 4KB；不把整份 JSON 读进内存，避免 512MB VPS 上峰值 109MB。每天只在 04:10 跑一次。）
  hist.json     币安 USDT 永续 30 天历史资金费率：{"at": 时间, "days": 30,
                "rows": {symbol: [[fundingTime毫秒, fundingRate], ...]}}
                （只请求有结算周期的 USDT 永续；每个合约一次 /fapi/v1/fundingRate，流式写盘，
                 约 4~6MB；每天 04:40 跑一次，约 26 分钟，错开 LOF 的 02:00~03:00、05:30 等批次。
                 每条约间隔 2 秒逐条请求；每次 limit 用 200（实测 2026-12-19 被币安边缘 WAF 限流时
                 limit=500/1000 返回 403、limit<=200 仍 200；1h 结算的币翻页补全约 4 页）。
                 遇到 403/418/429 时等 300 秒重试，连续 12 次仍被限流才中止并保留旧文件。）
  status.json   每次运行的结果：{"at","job","ok","secs","error"}，本机据此判断采集是否健康
  collector.log 运行日志（超过 200KB 自动轮转一次）

安全底线：不读取、不保存、不接收任何密钥、Token、Cookie；只请求公开接口。
依赖：只用 Python 标准库（urllib / json），不装第三方包。
"""
import argparse
import codecs
import json
import os
import sys
import time
import urllib.request
import zlib

FAPI = "https://fapi.binance.com"   # 合约（U 本位 + USDC 本位）
SPOT = "https://api.binance.com"    # 现货（另一个域名）
UA = "crypto-arb-collector/1.0"
TIMEOUT = 60
LOG_MAX = 200_000


def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read().decode("utf-8"))


def write_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def log(outdir, msg):
    p = os.path.join(outdir, "collector.log")
    try:
        if os.path.exists(p) and os.path.getsize(p) > LOG_MAX:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n")
    except OSError:
        pass


def to_premium_payload(prem, tick, now):
    """纯函数：把原始响应压成本机需要的最小字段（字段名尽量短，省流量）。"""
    rows = []
    for x in prem or []:
        s = x.get("symbol")
        if not s:
            continue
        rows.append({"s": s, "r": x.get("lastFundingRate"), "n": x.get("nextFundingTime"), "m": x.get("markPrice")})
    vol = {}
    for x in tick or []:
        s = x.get("symbol")
        if s:
            vol[s] = x.get("quoteVolume")
    return {"at": now, "premium": rows, "vol": vol}


def to_daily_payload(finfo, now):
    """纯函数。fundingInfo：symbol -> 结算周期（小时）。缺周期或不是数字的丢弃。"""
    fi = {}
    for x in finfo or []:
        s = x.get("symbol")
        try:
            fi[s] = float(x.get("fundingIntervalHours"))
        except (TypeError, ValueError):
            pass
    return {"at": now, "fundingInfo": fi}


def run_premium(outdir, now):
    prem = http_json(FAPI + "/fapi/v1/premiumIndex")
    tick = http_json(FAPI + "/fapi/v1/ticker/24hr")
    payload = to_premium_payload(prem, tick, now)
    if not payload["premium"]:
        raise RuntimeError("premiumIndex 返回 0 条")
    write_atomic(os.path.join(outdir, "premium.json"), payload)
    return f"premium {len(payload['premium'])} 合约，成交额 {len(payload['vol'])} 个"


def _iter_symbol_objects(chunks, key="symbols"):
    """流式从 exchangeInfo 响应里逐个产出 symbols 数组里的对象（不把 19.6MB 整份 json.load）。
    chunks 是 bytes 迭代器；按块增量解码，用 JSONDecoder.raw_decode 一次解析一个对象。"""
    dec = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")()
    buf = ""
    started = False
    pos = 0

    def drain(final=False):
        nonlocal buf, pos
        while True:
            n = len(buf)
            while pos < n and buf[pos] in " \t\r\n,":
                pos += 1
            if pos >= n:
                break
            if buf[pos] == "]":
                return True
            try:
                obj, end = dec.raw_decode(buf, pos)
            except json.JSONDecodeError:
                if final:
                    raise
                break
            pos = end
            yield obj
        if pos > 0:
            buf = buf[pos:]
            pos = 0
        return False

    for chunk in chunks:
        buf += utf8.decode(chunk)
        if not started:
            k = buf.find('"' + key + '"')
            if k < 0:
                if len(buf) > 128:
                    buf = buf[-64:]
                continue
            arr = buf.find("[", k + len(key) + 2)
            if arr < 0:
                if len(buf) > 256:
                    buf = buf[k:]
                continue
            buf = buf[arr + 1:]
            pos = 0
            started = True
        done = yield from drain()
        if done:
            return
    buf += utf8.decode(b"", final=True)
    if not started:
        raise ValueError(f"exchangeInfo 响应里没找到 {key}")
    done = yield from drain(final=True)
    if not done:
        # 容忍结尾空白/逗号后已到卷尾；若确实没闭合也算解析失败
        n = len(buf)
        while pos < n and buf[pos] in " \t\r\n,":
            pos += 1
        if pos < n and buf[pos] != "]":
            raise ValueError("exchangeInfo symbols 数组未正常结束")


def _http_chunks(url, size=65536):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        enc = (r.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc:
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            while True:
                b = r.read(size)
                if not b:
                    break
                out = dec.decompress(b)
                if out:
                    yield out
            tail = dec.flush()
            if tail:
                yield tail
        else:
            while True:
                b = r.read(size)
                if not b:
                    break
                yield b


def _norm_spot_base(base, own):
    """与 core/binance.py 的 to_base 保持一致：去 1000 前缀；自己已有 X 则保留 1000X。"""
    if base.startswith("1000") and len(base) > 4:
        stripped = base[4:]
        if stripped in own:
            return base
        return stripped
    return base


def extract_spot_bases(chunks):
    """纯函数：从 exchangeInfo 的 chunk 流里提取 USDT 交易对、TRADING 的基础币名（规范化、排序）。"""
    pairs = []
    for obj in _iter_symbol_objects(chunks):
        if isinstance(obj, dict) and obj.get("quoteAsset") == "USDT":
            b = obj.get("baseAsset")
            if b:
                pairs.append((b, obj.get("status")))
    own = {b for b, _ in pairs}
    return sorted({_norm_spot_base(b, own) for b, st in pairs if st == "TRADING"})


def fetch_spot_bases():
    return extract_spot_bases(_http_chunks(SPOT + "/api/v3/exchangeInfo"))


def run_daily(outdir, now):
    finfo = http_json(FAPI + "/fapi/v1/fundingInfo")
    payload = to_daily_payload(finfo, now)
    if not payload["fundingInfo"]:
        raise RuntimeError("fundingInfo 返回 0 条")
    spot_err = ""
    try:
        bases = fetch_spot_bases()
        if not bases:
            raise RuntimeError("现货币种解析后 0 个")
        payload["spot_bases"] = bases
        payload["spot_at"] = now
    except Exception as e:  # noqa: BLE001  现货失败不能把已取到的 fundingInfo 丢掉，沿用旧列表
        spot_err = f"{type(e).__name__}: {str(e)[:200]}"
        old = {}
        try:
            with open(os.path.join(outdir, "daily.json"), encoding="utf-8") as f:
                old = json.load(f)
        except Exception:  # noqa: BLE001
            old = {}
        payload["spot_bases"] = old.get("spot_bases") or []
        payload["spot_at"] = old.get("spot_at")
        payload["spot_error"] = spot_err
    write_atomic(os.path.join(outdir, "daily.json"), payload)
    if spot_err:
        raise RuntimeError(f"现货列表取失败（fundingInfo 已写 {len(payload['fundingInfo'])} 个，"
                           f"沿用旧现货 {len(payload['spot_bases'])} 个）：{spot_err}")
    return f"daily 周期 {len(payload['fundingInfo'])} 个，现货 {len(payload['spot_bases'])} 个"


HIST_DAYS = 30
HIST_DELAY_S = 2.0                 # 每次成功请求后等 2 秒（约 0.5 req/s，776 条约 26 分钟）
HIST_PAGE_LIMIT = 200              # 单次 limit 用 200：实测被币安边缘 WAF 限流时 limit=500/1000 返回 403，limit<=200 仍 200
HIST_MAX_PAGES = 10                # 1h 结算的币 30 天约 720 条，最多分 4 页；这里留余量
HIST_RATE_CODES = (403, 418, 429)
HIST_RATE_TRIES = 12                # 连续被限流最多重试 12 次（每次等 300 秒，约 1 小时冷却上限）
HIST_RATE_SLEEP_S = 300.0


def usdt_perp_symbols(finfo):
    """纯函数：从 fundingInfo 里挑出有结算周期的 USDT 永续合约（与 core/binance.py 进榜口径一致）。"""
    syms = set()
    for x in finfo or []:
        s = x.get("symbol")
        if not isinstance(s, str) or not s.endswith("USDT") or "_" in s:
            continue
        try:
            float(x.get("fundingIntervalHours"))
        except (TypeError, ValueError):
            continue
        syms.add(s)
    return sorted(syms)


def _hist_rows_from_funding(d):
    """纯函数：fundingRate 原始响应 -> [[fundingTime毫秒, rate], ...]，按时间升序。"""
    rows = []
    for x in d or []:
        try:
            rows.append([int(x["fundingTime"]), float(x["fundingRate"])])
        except (KeyError, TypeError, ValueError):
            pass
    rows.sort(key=lambda r: r[0])
    return rows


def fetch_hist_rows(symbol, now_ms, days=HIST_DAYS):
    """取一个合约最近 days 天历史费率。一次 limit=200（避免被 WAF 403），
    条数满一页时用最后一条 fundingTime+1 作下一页 startTime，直到不满一页（1h 币约 4 页）。"""
    import urllib.parse
    sym_q = urllib.parse.quote(symbol)     # 中文币名（如 币安人生USDT）必须转义，否则 urllib 抛 UnicodeEncodeError
    cur = int(now_ms - days * 86400 * 1000)
    got = {}
    for _ in range(HIST_MAX_PAGES):
        url = FAPI + f"/fapi/v1/fundingRate?symbol={sym_q}&startTime={cur}&limit={HIST_PAGE_LIMIT}"
        d = http_json(url)
        if not isinstance(d, list) or not d:
            break
        page = _hist_rows_from_funding(d)
        for t, r in page:
            got[t] = r
        if len(d) < HIST_PAGE_LIMIT or not page:
            break
        last_t = max(t for t, _ in page)
        if last_t + 1 <= cur:
            break
        cur = last_t + 1
        if cur >= now_ms:
            break
    return [[t, r] for t, r in sorted(got.items())]


def run_hist(outdir, now):
    """30 天历史资金费率：逐个合约请求，流式写 hist.json（不在内存里攒全量）。
    遇到 403/418/429 等限流先等 30 秒重试一次；再次被限流就中止（保留旧 hist.json），
    不继续猛打币安，也不让 VPS 长时间忙等。"""
    import urllib.error
    finfo = http_json(FAPI + "/fapi/v1/fundingInfo")
    syms = usdt_perp_symbols(finfo)
    if not syms:
        raise RuntimeError("fundingInfo 里没有可用的 USDT 永续合约")
    now_ms = int(now * 1000)
    path = os.path.join(outdir, "hist.json")
    tmp = path + ".tmp"
    ok = fail = 0
    errs = []
    t0 = time.time()

    def _abort(msg):
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError(msg)

    with open(tmp, "w", encoding="utf-8") as f:
        f.write('{"at": %d, "days": %d, "rows": {' % (int(now), HIST_DAYS))
        first = True
        for idx, sym in enumerate(syms, 1):
            rows = None
            last_err = None
            rate_tries = 0
            attempt = 0
            while attempt < 2:
                attempt += 1
                try:
                    rows = fetch_hist_rows(sym, now_ms)
                    break
                except urllib.error.HTTPError as e:
                    last_err = e
                    if e.code in HIST_RATE_CODES:
                        rate_tries += 1
                        if rate_tries >= HIST_RATE_TRIES:
                            _abort(f"被币安限流 HTTP {e.code}（{sym}，已采 {ok}/{len(syms)}），中止并保留旧 hist.json")
                        print(f"hist RATE_LIMIT http={e.code} at {sym} (idx {idx}/{len(syms)}), sleep {HIST_RATE_SLEEP_S:.0f}s", flush=True)
                        time.sleep(HIST_RATE_SLEEP_S)
                        attempt -= 1   # 限流重试不消耗普通错误次数
                        continue
                    if attempt == 1:
                        time.sleep(2.0)
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    if attempt == 1:
                        time.sleep(2.0)
            if rows is None:
                fail += 1
                if len(errs) < 10:
                    errs.append(f"{sym}:{type(last_err).__name__}:{str(last_err)[:60]}")
            else:
                if not first:
                    f.write(",")
                first = False
                f.write(json.dumps(sym))
                f.write(":")
                f.write(json.dumps(rows, separators=(",", ":")))
                ok += 1
                time.sleep(HIST_DELAY_S)
            if idx % 50 == 0 or idx == len(syms):
                print(f"hist progress {idx}/{len(syms)} ok={ok} fail={fail} secs={int(time.time() - t0)}", flush=True)
        f.write("}}")
    if ok == 0:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise RuntimeError(f"hist 全部失败（{len(syms)} 个合约）：{', '.join(errs[:3])}")
    os.replace(tmp, path)
    if fail:
        raise RuntimeError(f"hist 部分失败：成功 {ok}/{len(syms)}，失败 {fail}（{', '.join(errs[:5])}）")
    return f"hist {ok} 个合约 × {HIST_DAYS} 天"


JOBS = {"premium": run_premium, "daily": run_daily, "hist": run_hist}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("job", choices=sorted(JOBS))
    ap.add_argument("--out", required=True, help="输出目录（与 LOFarb 的 data 目录分开）")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    now = time.time()
    t0 = time.time()
    ok, msg, err = False, "", ""
    try:
        msg = JOBS[a.job](a.out, now)
        ok = True
    except Exception as e:  # noqa: BLE001  采集失败不能崩，要记下来让本机知道
        err = f"{type(e).__name__}: {str(e)[:200]}"
    secs = round(time.time() - t0, 2)
    write_atomic(os.path.join(a.out, "status.json"), {
        "at": now, "job": a.job, "ok": ok, "secs": secs, "msg": msg, "error": err,
    })
    log(a.out, f"[{a.job}] {'ok' if ok else 'FAIL'} {secs}s {msg or err}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
