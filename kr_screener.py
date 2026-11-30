# -*- coding: utf-8 -*-
"""
국내 주식 매매 스크리너 (market_dashboard.py 에서 불러 씀) — 무료 데이터(네이버 금융)만 사용
================================================================================
조건(각각 켜고 끄며 조합)
  ① 외국인·기관 5일 연속 순매수  (외국인/기관 각각의 연속 순매수 일수도 표시)
  ② 컨센서스 상향               (목표주가 평균 또는 올해 영업이익 추정치가 직전 기록 대비 상승)
  ③ 이동평균 정배열             (5일 > 10일 > 20일 > 60일, 전환 후 경과일 표시)
  ④ 거래량 급증                 (당일 거래량 ≥ 직전 10거래일(2주) 평균의 2배)

대상: 코스피 시가총액 상위 UNIV_KOSPI + 코스닥 상위 UNIV_KOSDAQ (우선주·스팩·ETF·ETN 제외)
섹터: 네이버 금융 업종 분류

컨센서스 '상향'은 무료 소스가 과거 목표가 추이를 주지 않아, 매일 실행할 때마다 목표가·추정치를
대시보드에 기록해 두고(_SCR.hist) 약 1개월(최대 CONS_LOOKBACK일) 전 기록과 비교합니다.
→ 처음 며칠은 비교 기간이 짧고, 기록이 쌓일수록 '1개월 변화'에 가까워집니다.
"""
import concurrent.futures as cf
import datetime as dt
import json
import re
import time

import numpy as np
import pandas as pd
import requests

UNIV_KOSPI = 300
UNIV_KOSDAQ = 200
WORKERS = 6
TIME_BUDGET = 14 * 60        # 초 — 넘으면 남은 종목은 건너뜀
STREAK_N = 5                 # 연속 순매수 기준 일수
VOL_MULT = 2.0               # 거래량 배수 기준
VOL_WIN = 10                 # 2주 = 10거래일
CONS_LOOKBACK = 31           # 컨센서스 비교 기간(일)
HIST_KEEP = 45               # 기록 보관 기간(일)
CHART_MAX = 120              # 차트 데이터를 싣는 종목 수 상한(충족 조건 많은 순)

KST = dt.timezone(dt.timedelta(hours=9))
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
MOB = {"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148",
       "Referer": "https://m.stock.naver.com/", "Accept": "application/json, text/plain, */*"}
_DIAG = {}


def _diag(kind, msg):
    """같은 종류의 오류는 3번까지만 출력"""
    n = _DIAG.get(kind, 0)
    if n < 3:
        print(f"    [스크리너 진단] {kind}: {msg}")
    _DIAG[kind] = n + 1


def _get(url, tries=2, timeout=(10, 30), **kw):
    for i in range(tries):
        try:
            r = S.get(url, timeout=timeout, **kw)
            r.raise_for_status()
            return r
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(1.5 * (i + 1))


def _dec(content):
    for enc in ("utf-8", "cp949"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            pass
    return content.decode("cp949", errors="replace")


def _num(x):
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = re.sub(r"[^\d.+\-]", "", str(x))
    try:
        return float(s) if s not in ("", "+", "-", ".") else None
    except ValueError:
        return None


_txt = lambda h: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)).strip()
_EXCL = re.compile(r"(우[A-C]?$|우\(전환\)$|스팩|SPAC|ETN|KODEX|TIGER|KBSTAR|RISE |ACE |SOL |HANARO|KOSEF|ARIRANG|PLUS |리츠$)")


# ---------------------------------------------------------------------------
# 1. 수집
# ---------------------------------------------------------------------------
KIND = {}  # 종목코드 → (회사명, KRX 업종)


def fetch_kind():
    """KRX KIND 상장법인 목록(회사명·업종) — 업종·한글명 보조용"""
    for mt in ("stockMkt", "kosdaqMkt"):
        try:
            r = _get("https://kind.krx.co.kr/corpgeneral/corpList.do", timeout=(10, 60),
                     params={"method": "download", "searchType": "13", "marketType": mt})
            html = _dec(r.content)
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
                tds = [_txt(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
                if len(tds) >= 4:
                    code = next((t for t in tds[1:4] if re.fullmatch(r"\d{6}", t)), None)
                    if code:
                        i = tds.index(code)
                        KIND[code] = (tds[0], tds[i + 1] if i + 1 < len(tds) else "")
        except Exception as e:  # noqa
            _diag("KIND", f"{mt} {str(e)[:80]}")
    print(f"  KIND 상장법인 {len(KIND)}개")


def _univ_mobile(mk, n):
    """① 네이버 증권 모바일 시가총액 순위 API"""
    out = []
    for page in range(1, 10):
        js = _get(f"https://m.stock.naver.com/api/stocks/marketValue/{mk}", params={"page": page, "pageSize": 100}, headers=MOB).json()
        lst = js.get("stocks") if isinstance(js, dict) else js
        if not lst and isinstance(js, dict):
            lst = next((v for v in js.values() if isinstance(v, list)), [])
        if not lst:
            if page == 1:
                _diag("시총API", f"{mk} 구조={str(js)[:120]}")
            break
        for x in lst:
            code = str(x.get("itemCode") or x.get("code") or "")
            name = x.get("stockName") or x.get("name") or ""
            typ = str(x.get("stockEndType") or x.get("stockType") or "stock").lower()
            if not re.fullmatch(r"\d{6}", code) or (typ and typ not in ("stock", "")) or _EXCL.search(name):
                continue
            cap = _num(x.get("marketValue"))
            if cap and cap > 1e10:  # 원 단위로 온 경우 → 억원
                cap /= 1e8
            out.append((code, name, cap))
            if len(out) >= n:
                return out
    return out


def _univ_pc(sosok, n):
    """② 네이버 금융 PC 시가총액 페이지"""
    out = []
    for page in range(1, 40):
        r = _get("https://finance.naver.com/sise/sise_market_sum.naver", params={"sosok": sosok, "page": page},
                 headers={"Referer": "https://finance.naver.com/sise/"})
        html = _dec(r.content)
        rows = 0
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
            m = re.search(r'/item/main\.naver\?code=(\d{6})[^>]*>(.*?)</a>', tr)
            if not m:
                continue
            rows += 1
            name = _txt(m.group(2))
            tds = [_txt(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if not _EXCL.search(name):
                out.append((m.group(1), name, _num(tds[6]) if len(tds) > 6 else None))
            if len(out) >= n:
                return out
        if rows == 0:
            if page == 1:
                snip = re.sub(r"\s+", " ", html[:150])
                _diag("시총PC", f"주소={r.url[:80]} 길이={len(html)} 내용={snip!r}")
            break
        time.sleep(0.15)
    return out


_YC = {}


def _univ_yahoo(exch, n):
    """③ Yahoo Finance 스크리너(시총 순) + KIND 한글명"""
    if "c" not in _YC:
        try:
            S.get("https://fc.yahoo.com", timeout=20)
        except Exception:
            pass
        _YC["c"] = S.get("https://query2.finance.yahoo.com/v1/test/getcrumb", timeout=20).text.strip()
    out, off = [], 0
    while len(out) < n and off < 1500:
        body = {"size": 250, "offset": off, "sortField": "intradaymarketcap", "sortType": "DESC", "quoteType": "EQUITY",
                "query": {"operator": "AND", "operands": [{"operator": "eq", "operands": ["region", "kr"]},
                                                          {"operator": "eq", "operands": ["exchange", exch]}]},
                "userId": "", "userIdType": "guid"}
        r = S.post("https://query2.finance.yahoo.com/v1/finance/screener", params={"crumb": _YC["c"], "lang": "en-US", "region": "US"},
                   json=body, timeout=30)
        q = ((r.json().get("finance") or {}).get("result") or [{}])[0].get("quotes") or []
        if not q:
            if off == 0:
                _diag("야후스크리너", f"{exch} {r.status_code} {r.text[:120]!r}")
            break
        for x in q:
            code = str(x.get("symbol", "")).split(".")[0]
            if not re.fullmatch(r"\d{6}", code):
                continue
            name = (KIND.get(code) or (None,))[0] or x.get("shortName") or code
            if KIND and code not in KIND:
                continue  # KIND 목록에 없는 것(ETF·우선주 등) 제외
            if _EXCL.search(name):
                continue
            out.append((code, name, (x.get("marketCap") or 0) / 1e8 or None))
            if len(out) >= n:
                break
        off += 250
    return out


def fetch_universe():
    """시가총액 상위 종목 → [(code, name, mkt, 시총억)] — 네이버 모바일 → 네이버 PC → Yahoo+KIND 순으로 시도"""
    out = []
    for mk, sosok, exch, mkt, n in (("KOSPI", 0, "KSC", "코스피", UNIV_KOSPI), ("KOSDAQ", 1, "KOE", "코스닥", UNIV_KOSDAQ)):
        got, src = [], ""
        for name, fn in (("네이버 모바일", lambda: _univ_mobile(mk, n)), ("네이버 PC", lambda: _univ_pc(sosok, n)),
                         ("Yahoo+KIND", lambda: _univ_yahoo(exch, n))):
            try:
                got = fn()
            except Exception as e:  # noqa
                _diag("시총순위", f"{mkt} {name} 실패 {str(e)[:80]}")
                got = []
            if len(got) >= min(30, n):
                src = name
                break
        print(f"  스크리너 대상 {mkt} {len(got)}종목 ({src or '실패'})")
        out += [(c, nm, mkt, cap) for c, nm, cap in got]
    if len(out) < 50:
        raise RuntimeError(f"시가총액 순위 수집 부족({len(out)})")
    return out


def fetch_ohlcv(code, days=230):
    """일봉(날짜, 시가, 고가, 저가, 종가, 거래량) — ① 네이버 siseJson ② 네이버 fchart"""
    end = dt.datetime.now(KST).date()
    st = end - dt.timedelta(days=days)
    try:
        r = _get("https://api.finance.naver.com/siseJson.naver",
                 params={"symbol": code, "requestType": 1, "startTime": st.strftime("%Y%m%d"),
                         "endTime": end.strftime("%Y%m%d"), "timeframe": "day"})
        rows = re.findall(r'\[\s*"?(\d{8})"?\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)', r.text)
        if len(rows) >= 30:
            return _ohlcv_df(rows)
        _diag("siseJson", f"{code} {len(rows)}행 {r.text[:80]!r}")
    except Exception as e:  # noqa
        _diag("siseJson", f"{code} {str(e)[:80]}")
    r = _get("https://fchart.stock.naver.com/sise.nhn", params={"symbol": code, "timeframe": "day", "count": 160, "requestType": 0})
    rows = [tuple(x.split("|")) for x in re.findall(r'data="([^"]+)"', r.text)]
    rows = [x for x in rows if len(x) >= 6]
    if len(rows) < 30:
        raise RuntimeError("일봉 부족")
    return _ohlcv_df(rows)


def _ohlcv_df(rows):
    df = pd.DataFrame([(pd.Timestamp(str(a[0])[:8]), *map(float, a[1:6])) for a in rows],
                      columns=["d", "o", "h", "l", "c", "v"]).set_index("d").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    return df[df["c"] > 0]


def _pick_key(d, *must):
    for k in d:
        kl = k.lower()
        if all(m in kl for m in must):
            return k
    return None


def fetch_flows(code):
    """투자자별 순매매(주) DataFrame[index=날짜, f=외국인, i=기관] — ① 네이버 증권 모바일 ② 네이버 금융 PC"""
    try:
        js = _get(f"https://m.stock.naver.com/api/stock/{code}/trend", params={"pageSize": 20}, headers=MOB).json()
        lst = js if isinstance(js, list) else next((v for v in js.values() if isinstance(v, list)), [])
        if lst and isinstance(lst[0], dict):
            k0 = lst[0]
            kd = _pick_key(k0, "date") or _pick_key(k0, "bizdate")
            kf = _pick_key(k0, "foreign", "pure") or _pick_key(k0, "foreigner")
            ki = _pick_key(k0, "organ", "pure") or _pick_key(k0, "organ")
            if kd and kf and ki:
                rec = [(pd.Timestamp(re.sub(r"\D", "", str(x[kd]))[:8]), _num(x[kf]), _num(x[ki])) for x in lst]
                df = pd.DataFrame(rec, columns=["d", "f", "i"]).dropna().set_index("d").sort_index()
                if len(df) >= STREAK_N:
                    return df
            _diag("수급API", f"{code} 키={list(k0)[:10]}")
        else:
            _diag("수급API", f"{code} 구조={str(js)[:80]}")
    except Exception as e:  # noqa
        _diag("수급API", f"{code} {str(e)[:80]}")
    r = _get("https://finance.naver.com/item/frgn.naver", params={"code": code, "page": 1},
             headers={"Referer": f"https://finance.naver.com/item/main.naver?code={code}"})
    html = _dec(r.content)
    rec = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        tds = [_txt(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) >= 7 and re.fullmatch(r"20\d{2}\.\d{2}\.\d{2}", tds[0]):
            # 날짜, 종가, 전일비, 등락률, 거래량, 기관 순매매량, 외국인 순매매량, 보유주수, 보유율
            rec.append((pd.Timestamp(tds[0].replace(".", "-")), _num(tds[6]), _num(tds[5])))
    df = pd.DataFrame(rec, columns=["d", "f", "i"]).dropna().set_index("d").sort_index()
    df = df[~df.index.duplicated(keep="first")]
    if len(df) < STREAK_N:
        raise RuntimeError("수급 표 파싱 실패")
    return df


def fetch_profile(code):
    """업종명 · 목표주가(평균) · 올해/내년 영업이익 추정치(억원) — 네이버 금융 종목 메인(+모바일 API 대체)"""
    out = {"sec": None, "tp": None, "op0": None, "op1": None}
    try:
        rr = _get("https://finance.naver.com/item/main.naver", params={"code": code})
        html = _dec(rr.content)
        if "cop_analysis" not in html and "upjong" not in html:
            _diag("종목메인형식", f"{code} 주소={rr.url[:70]} 길이={len(html)}")
        m = re.search(r"type=upjong&(?:amp;)?no=\d+\"[^>]*>([^<]+)</a>", html)
        if m:
            out["sec"] = m.group(1).strip()
        m = re.search(r"목표주가.{0,200}?</th>\s*<td[^>]*>(.*?)</td>", html, re.S)
        if m:
            ems = [_num(x) for x in re.findall(r"<em[^>]*>([\d,.]+)</em>", m.group(1))]
            ems = [x for x in ems if x and x > 50]
            if ems:
                out["tp"] = ems[-1]
        i = html.find("cop_analysis")
        if i >= 0:
            tb = html[i: html.find("</table>", i)]
            hdr = []
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S):
                cells = [_txt(x) for x in re.findall(r"<th[^>]*>(.*?)</th>", tr, re.S)]
                ps = [c for c in cells if re.search(r"20\d{2}\.\d{2}", c)]
                if len(ps) >= 6:
                    hdr = ps
                    break
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, re.S):
                th = re.search(r"<th[^>]*>(.*?)</th>", tr, re.S)
                if th and _txt(th.group(1)).replace(" ", "").startswith("영업이익") and "률" not in _txt(th.group(1)):
                    vals = [_num(_txt(x)) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
                    y = dt.datetime.now(KST).year
                    for j, h in enumerate(hdr[:4]):  # 앞 4칸 = 연간
                        if j < len(vals) and "E" in h:
                            yy = int(re.search(r"(20\d{2})", h).group(1))
                            if yy == y:
                                out["op0"] = vals[j]
                            elif yy == y + 1:
                                out["op1"] = vals[j]
                    break
    except Exception as e:  # noqa
        _diag("종목메인", f"{code} {str(e)[:80]}")
    if out["sec"] is None and code in KIND and KIND[code][1]:
        out["sec"] = KIND[code][1]
    if out["tp"] is None or out["sec"] is None:
        try:
            js = _get(f"https://m.stock.naver.com/api/stock/{code}/integration", headers=MOB).json()
            ci = js.get("consensusInfo") or {}
            k = _pick_key(ci, "pricetarget")
            if out["tp"] is None and k:
                out["tp"] = _num(ci[k])
            if out["sec"] is None:
                for kk in ("industryName", "industryCodeName"):
                    if js.get(kk):
                        out["sec"] = js[kk]
        except Exception as e:  # noqa
            _diag("모바일종합", f"{code} {str(e)[:80]}")
    return out


# ---------------------------------------------------------------------------
# 2. 계산
# ---------------------------------------------------------------------------
def streak(x):
    """최근일부터 거꾸로 세어 양수(순매수)가 이어진 일수"""
    n = 0
    for v in reversed(list(x)):
        if v is not None and v > 0:
            n += 1
        else:
            break
    return n


def tech(df):
    """이평 정배열·거래량 배수 계산"""
    c, v = df["c"], df["v"]
    ma = {n: c.rolling(n).mean() for n in (5, 10, 20, 60)}
    al = (ma[5] > ma[10]) & (ma[10] > ma[20]) & (ma[20] > ma[60])
    al = al & ma[60].notna()
    run = 0
    for x in reversed(al.tolist()):
        if x:
            run += 1
        else:
            break
    prev = v.iloc[-VOL_WIN - 1:-1]
    vr = float(v.iloc[-1] / prev.mean()) if len(prev) == VOL_WIN and prev.mean() > 0 else None
    chg = float(c.iloc[-1] / c.iloc[-2] - 1) * 100 if len(c) > 1 else None
    return {"al": run, "vr": vr, "chg": chg, "ma": ma,
            "gap20": float(c.iloc[-1] / ma[20].iloc[-1] - 1) * 100 if pd.notna(ma[20].iloc[-1]) else None}


def cons_change(hist_rows, today_ord, tp, op0):
    """직전 기록(최대 CONS_LOOKBACK일 전 중 가장 오래된 것)과 비교한 목표가·추정치 변화율(%)"""
    old = [h for h in hist_rows if today_ord - h[0] <= CONS_LOOKBACK and h[0] < today_ord]
    if not old:
        return None, None, 0
    o = old[0]
    tpc = (tp / o[1] - 1) * 100 if tp and o[1] else None
    opc = (op0 / o[2] - 1) * 100 if op0 and o[2] and o[2] > 0 else None
    return tpc, opc, today_ord - o[0]


def one(code, name, mkt, cap):
    df = fetch_ohlcv(code)
    fl = None
    try:
        fl = fetch_flows(code)
    except Exception as e:  # noqa
        _diag("수급", f"{code} {str(e)[:60]}")
    pf = fetch_profile(code)
    return code, name, mkt, cap, df, fl, pf


def run(prev=None):
    """스크리닝 실행 → (대시보드에 실을 dict, 차트용 시계열 dict)"""
    prev = prev or {}
    t0 = time.time()
    today = dt.datetime.now(KST).date()
    tord = (pd.Timestamp(today) - pd.Timestamp("1970-01-01")).days
    fetch_kind()
    try:
        univ = fetch_universe()
    except Exception as e:  # noqa
        print("  [실패] 스크리너 대상(시총 순위):", str(e)[:80])
        univ = [(r["c"], r["n"], r["m"], r.get("cap")) for r in prev.get("rows", [])]
        if not univ:
            raise
        print("  → 이전 대시보드의 종목 목록 사용", len(univ))
    hist = {k: list(v) for k, v in (prev.get("hist") or {}).items()}
    secmap = dict(prev.get("sec") or {})
    rows, series, fails = [], {}, 0
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(one, *u): u for u in univ}
        for f in cf.as_completed(futs):
            if time.time() - t0 > TIME_BUDGET:
                for x in futs:
                    x.cancel()
                print("  [참고] 스크리너 시간 초과 — 일부 종목 생략")
                break
            try:
                code, name, mkt, cap, df, fl, pf = f.result()
            except Exception as e:  # noqa
                fails += 1
                _diag("종목", f"{futs[f][0]} {str(e)[:60]}")
                continue
            tc = tech(df)
            last = df.index[-1]
            px = float(df["c"].iloc[-1])
            fs = is_ = None
            f5 = i5 = None
            fdate = None
            if fl is not None and len(fl):
                fl = fl[fl.index <= last]
                fs, is_ = streak(fl["f"]), streak(fl["i"])
                cl = df["c"].reindex(fl.index).ffill().fillna(px)
                f5 = float((fl["f"] * cl).iloc[-5:].sum() / 1e8)
                i5 = float((fl["i"] * cl).iloc[-5:].sum() / 1e8)
                fdate = fl.index[-1].strftime("%m.%d")
            sec = pf["sec"] or secmap.get(code) or "기타"
            secmap[code] = sec
            h = [x for x in hist.get(code, []) if tord - x[0] <= HIST_KEEP]
            tpc, opc, cdays = cons_change(h, tord, pf["tp"], pf["op0"])
            if pf["tp"] or pf["op0"]:
                h = [x for x in h if x[0] != tord] + [[tord, pf["tp"], pf["op0"]]]
            hist[code] = h
            up = (tpc is not None and tpc > 0.05) or (opc is not None and opc > 1)
            down = (tpc is not None and tpc < -0.05) or (opc is not None and opc < -1)
            row = {"c": code, "n": name, "m": mkt, "s": sec, "cap": cap, "px": px,
                   "chg": None if tc["chg"] is None else round(tc["chg"], 2),
                   "fs": fs, "is": is_, "f5": None if f5 is None else round(f5, 1), "i5": None if i5 is None else round(i5, 1),
                   "fd": fdate, "tp": pf["tp"], "tpc": None if tpc is None else round(tpc, 2),
                   "opc": None if opc is None else round(opc, 2), "cd": cdays,
                   "ud": None if not pf["tp"] else round((pf["tp"] / px - 1) * 100, 1),
                   "al": tc["al"], "g20": None if tc["gap20"] is None else round(tc["gap20"], 1),
                   "vr": None if tc["vr"] is None else round(tc["vr"], 2),
                   "d": last.strftime("%y.%m.%d")}
            row["k"] = [int(bool(fs and is_ and fs >= STREAK_N and is_ >= STREAK_N)), int(bool(up and not down)),
                        int(row["al"] > 0), int(bool(row["vr"] and row["vr"] >= VOL_MULT))]
            rows.append(row)
            series[code] = (df, tc["ma"])
    print(f"  스크리너: {len(rows)}종목 계산 · 실패 {fails} · {time.time() - t0:.0f}초 · 수급 {sum(r['fs'] is not None for r in rows)} · "
          f"목표가 {sum(bool(r['tp']) for r in rows)} · 업종 {sum(r['s'] != '기타' for r in rows)}")
    if not rows:
        raise RuntimeError("스크리너 결과 없음")
    # 차트: 조건을 많이 충족하고(같으면 시총 큰) 종목 위주로 CHART_MAX개
    pri = sorted(rows, key=lambda r: (-(sum(r["k"]) + ((r["fs"] or 0) >= STREAK_N) * .3 + ((r["is"] or 0) >= STREAK_N) * .3), -(r["cap"] or 0)))
    charts = {}
    for r in pri[:CHART_MAX]:
        df, ma = series[r["c"]]
        cut = df.index[-1] - pd.Timedelta(days=200)
        charts[r["c"]] = {"c": df["c"][df.index > cut], "m5": ma[5][df.index > cut], "m20": ma[20][df.index > cut],
                          "m60": ma[60][df.index > cut], "v": df["v"][df.index > cut] / 1000}
        r["ch"] = 1
    asof = max(r["d"] for r in rows)
    hist = {k: v for k, v in hist.items() if v}
    return {"asof": asof, "made": dt.datetime.now(KST).strftime("%y.%m.%d %H:%M"), "rows": rows, "hist": hist, "sec": secmap,
            "cfg": {"n": STREAK_N, "vm": VOL_MULT, "vw": VOL_WIN, "lb": CONS_LOOKBACK}}, charts


# ---------------------------------------------------------------------------
# 3. 화면
# ---------------------------------------------------------------------------
def html_section(scr):
    if not scr or not scr.get("rows"):
        return ('<section id="screen"><div class="sh"><div><div class="en">SCREENER</div><h2>국내주식 스크리너</h2></div></div>'
                '<div class="panel" style="padding:24px;color:var(--sub)">오늘은 스크리너 데이터를 받지 못했습니다.</div></section>')
    cfg = scr.get("cfg", {})
    n, vm, vw = cfg.get("n", 5), cfg.get("vm", 2), cfg.get("vw", 10)
    cd = max((r.get("cd") or 0) for r in scr["rows"])
    cnote = f"직전 기록 대비 · 현재 비교 기간 최대 {cd}일" if cd else "기록 수집 시작 — 내일부터 비교"
    chips = [("k0", f"외국인·기관 {n}일 연속 순매수"), ("fs", f"외국인 {n}일 연속"), ("is", f"기관 {n}일 연속"),
             ("k1", "컨센서스 상향"), ("k2", "이평 정배열(5>10>20>60)"), ("nw", "정배열 전환 5일 이내"), ("k3", f"거래량 {vm:g}배↑")]
    chip_html = "".join(f'<button data-f="{k}">{lab}</button>' for k, lab in chips)
    return f"""
<section id="screen"><div class="sh"><div><div class="en">SCREENER</div><h2>국내주식 스크리너<small>코스피·코스닥 시가총액 상위 {len(scr['rows'])}종목 · {scr['asof']} 종가 기준 · 조건을 눌러 켜고 끔(켠 조건은 모두 충족)</small></h2></div></div>
<div class="panel scr">
 <div class="sfl"><span class="lb">조건</span><div class="chips">{chip_html}</div></div>
 <div class="sfl"><span class="lb">최소 충족</span><div class="per sm" id="smin"><button data-v="0">전체</button><button data-v="1">1개↑</button><button data-v="2" class="on">2개↑</button><button data-v="3">3개↑</button><button data-v="4">4개</button></div>
  <span class="lb">시장</span><div class="per sm" id="smkt"><button data-v="" class="on">전체</button><button data-v="코스피">코스피</button><button data-v="코스닥">코스닥</button></div>
  <span class="lb">보기</span><div class="per sm" id="sview"><button data-v="g" class="on">섹터별</button><button data-v="f">전체 순위</button></div>
  <input id="sq" type="search" placeholder="종목·섹터 검색"></div>
 <div class="ssec" id="ssec"></div>
 <div class="scnt" id="scnt"></div>
 <div class="stw"><table class="stb" id="stb"><thead><tr>
  <th class="l" data-s="n">종목</th><th data-s="chg">등락률</th><th data-s="fs" title="외국인 연속 순매수 일수">외인<br>연속</th><th data-s="is" title="기관 연속 순매수 일수">기관<br>연속</th>
  <th data-s="f5" title="최근 5일 외국인 순매수 금액(억원, 근사)">외인 5일<br>(억)</th><th data-s="i5" title="최근 5일 기관 순매수 금액(억원, 근사)">기관 5일<br>(억)</th>
  <th data-s="tpc" title="{cnote}">목표가<br>변화</th><th data-s="opc" title="올해 영업이익 추정치 변화">이익E<br>변화</th><th data-s="ud">상승<br>여력</th>
  <th data-s="al" title="정배열 유지 일수">정배열</th><th data-s="g20" title="20일선 대비 이격">20일선<br>이격</th><th data-s="vr" title="당일 거래량 ÷ 직전 {vw}거래일 평균">거래량<br>배수</th><th data-s="sc">충족</th>
 </tr></thead><tbody></tbody></table></div>
 <div class="sdet" id="sdet" hidden><div class="sdh"><b id="sdn"></b><span id="sdi"></span><span class="slg"><i style="background:var(--c1)"></i>종가<i style="background:var(--up)"></i>5일<i style="background:var(--c3)"></i>20일<i class="d" style="border-color:var(--c4)"></i>60일</span><div class="per sm" id="sdp"><button data-v="1M">1개월</button><button data-v="3M" class="on">3개월</button><button data-v="6M">6개월</button></div><button class="sdx" id="sdx">닫기 ✕</button></div>
  <div id="sdw" data-p="3M"><div class="panel scrc" data-id="scr_px"><div class="plot" data-h="250"></div></div><div class="panel scrc" data-id="scr_vol"><div class="plot" data-h="110"></div></div></div></div>
 <div class="snote">· 수급(외국인·기관 순매매량)·주가·업종·목표주가: 네이버 금융. 순매수 금액은 순매매량×당일 종가 근사치. 아침(08:45) 실행분은 전 거래일, 저녁(18:40) 실행분은 당일 확정 수급 기준.<br>
 · 컨센서스 상향: 증권사 평균 목표주가(또는 올해 영업이익 추정치)가 {cnote.replace('직전 기록 대비 · ', '')} 전 기록보다 높아진 종목(대시보드가 매일 기록을 쌓아 최대 {cfg.get('lb', 31)}일 전과 비교). 목표가 0.05%·이익 1% 미만 변화는 무시.<br>
 · 정배열: 5·10·20·60일 이동평균이 위에서부터 차례로 놓인 상태, 숫자는 유지 일수. 거래량 배수: 당일 거래량 ÷ 직전 {vw}거래일(2주) 평균. 종목을 누르면 주가·이평선·거래량 차트(충족 조건이 많은 상위 종목만).<br>
 · 기술적·수급 조건 기반의 기계적 선별 결과로 매매 권유가 아니며, 데이터 지연·누락이 있을 수 있습니다.</div>
</div></section>"""


CSS = r"""
.scr{padding:14px 16px}
.sfl{display:flex;align-items:center;flex-wrap:wrap;gap:8px 10px;margin-bottom:10px}.sfl .lb{font-size:11.5px;color:var(--mute);font-weight:700;margin-left:4px}
.chips{display:flex;flex-wrap:wrap;gap:6px}.chips button,.ssec button{font:inherit;font-size:12.5px;font-weight:600;padding:6px 11px;border:1px solid var(--bd);background:var(--panel);color:var(--sub);cursor:pointer;border-radius:16px}
.chips button.on{background:var(--c2);border-color:var(--c2);color:var(--badge)}
#sq{font:inherit;font-size:12.5px;padding:6px 10px;border:1px solid var(--bd);background:var(--panel);color:var(--tx);min-width:150px;margin-left:auto}
.ssec{display:flex;flex-wrap:wrap;gap:5px;margin:4px 0 8px}.ssec button{font-size:11.5px;padding:4px 9px;border-radius:3px}
.ssec button b{margin-left:5px;color:var(--c2)}.ssec button.on{border-color:var(--c2);color:var(--tx);box-shadow:inset 0 -2px 0 var(--c2)}
.scnt{font-size:12px;color:var(--sub);margin:2px 0 6px}
.stw{overflow-x:auto;-webkit-overflow-scrolling:touch;max-height:720px;overflow-y:auto;border:1px solid var(--bd2)}
table.stb{width:100%;border-collapse:collapse;font-size:12.5px;min-width:980px}
.stb th{position:sticky;top:0;z-index:2;background:var(--bd2);color:var(--sub);font-size:11px;font-weight:700;padding:6px 6px;text-align:right;white-space:nowrap;border-bottom:1px solid var(--bd);cursor:pointer;line-height:1.25}
.stb th.l,.stb td.l{text-align:left}.stb th.on{color:var(--tx);box-shadow:inset 0 -2px 0 var(--acc)}
.stb td{padding:6px 6px;border-bottom:1px solid var(--bd2);text-align:right;white-space:nowrap;font-weight:600}
.stb td.l{min-width:150px}.stb td.l b{font-weight:700}.stb td.l small{color:var(--mute);font-size:10.5px;margin-left:5px;font-weight:500}
.stb tr.gh td{background:var(--bg);font-weight:800;text-align:left;font-size:12.5px;color:var(--tx);border-bottom:1px solid var(--bd);position:sticky;top:30px;z-index:1}
.stb tr.gh td small{color:var(--mute);font-weight:500;margin-left:6px}
.stb tbody tr.r{cursor:pointer}.stb tbody tr.r:hover td{background:var(--bd2)}.stb tr.sel td{background:color-mix(in srgb,var(--c2) 12%,var(--panel))}
.stb td.hit{background:color-mix(in srgb,var(--c2) 16%,var(--panel));color:var(--tx)}
.stb .dots i{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--bd);margin-left:2px}.stb .dots i.y{background:var(--c2)}
.stb td.mu{color:var(--mute);font-weight:500}
.sdet{margin-top:12px;border:1px solid var(--bd);padding:10px 12px;background:var(--panel)}
.sdh{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:6px}.sdh b{font-size:15px}.sdh span{font-size:12px;color:var(--sub)}
.sdx{margin-left:auto;font:inherit;font-size:12px;border:1px solid var(--bd);background:var(--panel);color:var(--sub);padding:4px 9px;cursor:pointer}
.slg{font-size:11.5px;color:var(--sub);display:inline-flex;align-items:center;gap:3px}.slg i{display:inline-block;width:14px;height:3px;margin-left:8px}.slg i.d{height:0;border-top:2px dashed}
.scrc{border:0;box-shadow:none;padding:0;margin:0}
.snote{font-size:11.5px;color:var(--mute);line-height:1.7;margin-top:12px}
"""

JS = r"""
(function(){const SC=DATA._SCR;if(!SC||!SC.rows)return;const R=SC.rows,N=SC.cfg.n;
const st={f:new Set(),min:2,mkt:'',sec:'',view:'g',q:'',sort:'sc',dir:-1,sel:null};
try{Object.assign(st,JSON.parse(localStorage.getItem('scr')||'{}'));st.f=new Set(st.f||[]);st.sel=null}catch(e){st.f=new Set()}
const save=()=>{try{localStorage.setItem('scr',JSON.stringify({...st,f:[...st.f],sel:null}))}catch(e){}};
R.forEach(r=>{r.sc=r.k.reduce((a,b)=>a+b,0);r.nw=r.al>0&&r.al<=5?1:0});
const pass=r=>{for(const f of st.f){if(f==='fs'){if(!(r.fs>=N))return 0}else if(f==='is'){if(!(r.is>=N))return 0}else if(f==='nw'){if(!r.nw)return 0}else if(!r.k[+f[1]])return 0}
 return r.sc>=st.min&&(!st.mkt||r.m===st.mkt)&&(!st.q||(r.n+r.s+r.c).toLowerCase().includes(st.q.toLowerCase()))};
const nf=(v,d=0)=>v==null?'-':v.toLocaleString('ko-KR',{minimumFractionDigits:d,maximumFractionDigits:d});
const sg=(v,d=1,u='%')=>v==null?'<td class="mu">-</td>':`<td class="${v>0?'up':v<0?'dn':''}">${v>0?'+':''}${nf(v,d)}${u}</td>`;
const hit=(c,on)=>on?' class="hit"':'';
function row(r){const k=r.k;return `<tr class="r${st.sel===r.c?' sel':''}" data-c="${r.c}"><td class="l"><b>${r.n}</b><small>${r.c} · ${r.m}${st.view==='f'?' · '+r.s:''}</small><br><small style="margin:0">${nf(r.px)}원${r.cap?' · 시총 '+nf(r.cap/1e4,1)+'조':''}</small></td>`+
 sg(r.chg,2)+`<td${hit(0,r.fs>=N)}>${r.fs==null?'-':r.fs+'일'}</td><td${hit(0,r.is>=N)}>${r.is==null?'-':r.is+'일'}</td>`+sg(r.f5,0,'')+sg(r.i5,0,'')+
 (r.tpc==null?`<td class="mu" title="${r.tp?'목표가 '+nf(r.tp)+'원 · 비교 기록 없음':'목표가 없음'}">${r.tp?'기록중':'-'}</td>`:`<td class="${k[1]?'hit ':''}${r.tpc>0?'up':r.tpc<0?'dn':''}" title="목표가 ${nf(r.tp)}원 · ${r.cd}일 전 대비">${r.tpc>0?'+':''}${nf(r.tpc,1)}%</td>`)+
 sg(r.opc,1)+sg(r.ud,1)+`<td${hit(0,k[2])}>${r.al?r.al+'일':'-'}</td>`+sg(r.g20,1)+`<td${hit(0,k[3])}>${r.vr==null?'-':nf(r.vr,1)+'배'}</td>`+
 `<td class="dots" title="수급·컨센·정배열·거래량">${k.map(x=>`<i class="${x?'y':''}"></i>`).join('')}</td></tr>`}
const cmp=(a,b)=>{const s=st.sort;let x=s==='n'?a.n:a[s],y=s==='n'?b.n:b[s];if(x==null&&y==null)return 0;if(x==null)return 1;if(y==null)return -1;
 if(s==='n')return x.localeCompare(y,'ko')*-st.dir;return (x-y)*st.dir||((b.cap||0)-(a.cap||0))};
function paint(){const L=R.filter(pass);
 const cnt={};L.forEach(r=>cnt[r.s]=(cnt[r.s]||0)+1);const secs=Object.keys(cnt).sort((a,b)=>cnt[b]-cnt[a]||a.localeCompare(b,'ko'));
 if(st.sec&&!cnt[st.sec])st.sec='';
 document.getElementById('ssec').innerHTML=`<button data-s="" class="${st.sec?'':'on'}">전체 섹터<b>${L.length}</b></button>`+secs.map(s=>`<button data-s="${s}" class="${st.sec===s?'on':''}">${s}<b>${cnt[s]}</b></button>`).join('');
 document.querySelectorAll('#ssec button').forEach(b=>b.onclick=()=>{st.sec=b.dataset.s;save();paint()});
 const V=L.filter(r=>!st.sec||r.s===st.sec).sort(cmp);
 document.getElementById('scnt').textContent=`조건 충족 ${V.length}종목 / 전체 ${R.length}종목`+(st.f.size?` · 켠 조건 ${st.f.size}개`:'');
 let h='';if(st.view==='g'){const G={};V.forEach(r=>(G[r.s]=G[r.s]||[]).push(r));
  Object.keys(G).sort((a,b)=>G[b].length-G[a].length||a.localeCompare(b,'ko')).forEach(s=>{h+=`<tr class="gh"><td colspan="13">${s}<small>${G[s].length}종목</small></td></tr>`+G[s].map(row).join('')})}
 else h=V.map(row).join('');
 const tb=document.querySelector('#stb tbody');tb.innerHTML=h||'<tr><td colspan="13" style="text-align:center;padding:30px;color:var(--mute)">조건에 맞는 종목이 없습니다</td></tr>';
 tb.querySelectorAll('tr.r').forEach(tr=>tr.onclick=()=>pick(tr.dataset.c));
 document.querySelectorAll('#stb th').forEach(th=>th.classList.toggle('on',th.dataset.s===st.sort));
 document.querySelectorAll('.chips button').forEach(b=>b.classList.toggle('on',st.f.has(b.dataset.f)));
 [['smin',String(st.min)],['smkt',st.mkt],['sview',st.view]].forEach(([id,v])=>document.querySelectorAll('#'+id+' button').forEach(b=>b.classList.toggle('on',b.dataset.v===v)))}
function drawS(){RCS();document.querySelectorAll('#sdet:not([hidden]) .scrc').forEach(draw)}
function pick(c){const r=R.find(x=>x.c===c);st.sel=c;document.querySelectorAll('#stb tr.r').forEach(tr=>tr.classList.toggle('sel',tr.dataset.c===c));
 const d=document.getElementById('sdet');d.hidden=false;document.getElementById('sdn').textContent=`${r.n} (${r.c})`;
 document.getElementById('sdi').textContent=`${r.s} · ${r.m} · 종가 ${nf(r.px)}원`+(r.tp?` · 목표가 ${nf(r.tp)}원`:'')+(r.fd?` · 수급 ${r.fd} 기준`:'');
 if(!DATA['SCP_'+c]){CH.scr_px.series=[];CH.scr_vol.series=[]}else{
 CH.scr_px.series=[{k:'SCP_'+c,n:'종가',c:'--c1',w:2.6},{k:'SC5_'+c,n:'5일선',c:'--up',w:1.4,nolabel:1},{k:'SC20_'+c,n:'20일선',c:'--c3',w:1.6,nolabel:1},{k:'SC60_'+c,n:'60일선',c:'--c4',w:1.6,dash:'5 3',nolabel:1}];
 CH.scr_vol.series=[{k:'SCV_'+c,n:'거래량(천주)',c:'--cp',bar:1,mono:1}]}
 drawS();if(window.innerWidth<900)d.scrollIntoView({behavior:'smooth',block:'nearest'})}
document.querySelectorAll('.chips button').forEach(b=>b.onclick=()=>{const f=b.dataset.f;st.f.has(f)?st.f.delete(f):st.f.add(f);if(st.f.size)st.min=0;save();paint()});
document.querySelectorAll('#smin button').forEach(b=>b.onclick=()=>{st.min=+b.dataset.v;save();paint()});
document.querySelectorAll('#smkt button').forEach(b=>b.onclick=()=>{st.mkt=b.dataset.v;save();paint()});
document.querySelectorAll('#sview button').forEach(b=>b.onclick=()=>{st.view=b.dataset.v;save();paint()});
document.getElementById('sq').oninput=e=>{st.q=e.target.value.trim();paint()};
document.querySelectorAll('#stb th').forEach(th=>th.onclick=()=>{const s=th.dataset.s;if(st.sort===s)st.dir*=-1;else{st.sort=s;st.dir=s==='n'?1:-1}save();paint()});
document.querySelectorAll('#sdp button').forEach(b=>b.onclick=()=>{document.getElementById('sdw').dataset.p=b.dataset.v;document.querySelectorAll('#sdp button').forEach(x=>x.classList.toggle('on',x===b));drawS()});
document.getElementById('sdx').onclick=()=>{document.getElementById('sdet').hidden=true;st.sel=null;document.querySelectorAll('#stb tr.sel').forEach(x=>x.classList.remove('sel'))};
document.getElementById('thm').addEventListener('click',()=>setTimeout(drawS,0));
window.addEventListener('resize',()=>setTimeout(drawS,200));
document.getElementById('sq').value=st.q||'';paint()})();
"""


def attach(scr, charts_raw, charts, data, pack):
    """build_html 에서 호출: 차트 설정과 데이터 키를 채움"""
    charts["scr_px"] = {"title": "", "src": "", "dec": 0, "unit": "", "series": []}
    charts["scr_vol"] = {"title": "", "src": "", "dec": 0, "unit": "", "series": []}
    if not scr:
        return
    data["_SCR"] = scr
    for code, s in (charts_raw or {}).items():
        data["SCP_" + code] = pack(s["c"], True, 0)
        data["SC5_" + code] = pack(s["m5"], True, 0)
        data["SC20_" + code] = pack(s["m20"], True, 0)
        data["SC60_" + code] = pack(s["m60"], True, 0)
        data["SCV_" + code] = pack(s["v"], True, 0)
