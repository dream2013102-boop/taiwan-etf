#!/usr/bin/env python3
"""Generate data.json + detail.json for Taiwan ETF site from TWSE/TPEx/Yahoo public data.

data.json  : light payload for cards / overview / calculator
detail.json: heavy per-ETF series (price, KD/RSI/MACD, dividend history, holdings),
loaded on demand. Holdings (成分股權重) come from MoneyDJ ETF 持股明細
(Basic0007B, full list with weight % and shares, dated per ETF); ETFs MoneyDJ
has no rows for stay 尚無資料 in the UI rather than invented.

Cold-ETF filter (規模太小、流動性差不列入): an ETF is flagged excluded when
estimated AUM < NT$1bn (10億) OR 20-trading-day average turnover < NT$1m/day.
AUM ≈ TWSE all_etf.txt 已發行單位數 × 前一營業日淨值, with MoneyDJ Basic0004
ETF規模 as fallback for codes missing from that file. Excluded ETFs stay in
data.json (flagged) so the calculator can still value existing holdings; the
UI lists/searches/calculates only included ETFs by default.
"""
import json, urllib.request, concurrent.futures, time, datetime, os, re, html as htmlmod
UA = {'User-Agent': 'Mozilla/5.0 (compatible; TaiwanETF/1.0)'}

def get_json(url, timeout=40):
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8', 'replace'))
        except Exception as e:
            last = e; time.sleep(2 + attempt * 2)
    raise last

def fnum(x):
    try: return float(str(x).replace(',', '').replace('+', '').strip())
    except Exception: return None

def roc_date(s):
    """1151211 / 115/12/11 -> 2026-12-11 ; already-ISO passes through."""
    if not s: return None
    s = str(s).strip().replace('/', '').replace('.', '').replace('-', '')
    if len(s) == 8 and s.isdigit() and int(s[:4]) > 1911:
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    if len(s) == 7 and s.isdigit():
        return f"{int(s[:3]) + 1911}-{s[3:5]}-{s[5:]}"
    return None

def classify(code, name):
    suf = code[-1] if code and code[-1].isalpha() else ''
    if suf == 'A': return '主動股票'
    if suf == 'D': return '主動債券'
    if suf in ('B', 'C'): return '債券'
    if suf in ('L', 'R'): return '槓桿反向'
    if suf == 'U': return '期貨'
    if suf == 'T': return '多資產'
    if suf == 'K': return '外幣級別'
    if '債' in name: return '債券'
    return '股票'

def universe():
    out = {}
    tw = get_json('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL')
    for x in tw:
        c = x['Code'].strip()
        if c.startswith('00') and len(c) <= 6:
            out[c] = {'code': c, 'name': x['Name'].strip(), 'market': '上市',
                      'price': fnum(x['ClosingPrice']), 'change': fnum(x['Change']),
                      'volume': fnum(x['TradeVolume']), 'date': x['Date']}
    tp = get_json('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes')
    seen = set()
    for x in tp:
        c = str(x['SecuritiesCompanyCode']).strip()
        if c.startswith('00') and len(c) <= 6 and c not in out and c not in seen:
            seen.add(c)
            out[c] = {'code': c, 'name': str(x['CompanyName']).strip(), 'market': '上櫃',
                      'price': fnum(x['Close']), 'change': fnum(x['Change']),
                      'volume': fnum(x['TradingShares']), 'date': x['Date']}
    # TWSE ETF list: listing date / issuer / tracked index (listed ETFs)
    try:
        lst = get_json('https://www.twse.com.tw/rwd/zh/ETF/list?response=json')
        for row in lst.get('data', []):
            listed, codes, name, issuer, index = (row + [None] * 5)[:5]
            for c in re.findall(r'00[0-9A-Z]{2,4}', codes or ''):
                if c in out:
                    out[c]['listed'] = roc_date(listed)
                    out[c]['issuer'] = issuer
                    if index: out[c]['index'] = index
    except Exception as e:
        print('twse etf list failed', e, flush=True)
    # Fund basic info (listed): type / founded / listed / index
    try:
        for x in get_json('https://openapi.twse.com.tw/v1/opendata/t187ap47_L'):
            c = str(x.get('基金代號', '')).strip()
            if c in out:
                out[c]['fund_type'] = x.get('基金類型')
                out[c]['founded'] = roc_date(x.get('成立日期'))
                out[c]['listed'] = out[c].get('listed') or roc_date(x.get('上市日期'))
                idx = x.get('標的指數/追蹤指數名稱')
                if idx and idx != '不適用': out[c]['index'] = out[c].get('index') or idx
    except Exception as e:
        print('t187ap47_L failed', e, flush=True)
    for e in out.values():
        e['category'] = classify(e['code'], e['name'])
    return list(out.values())

def ema(vals, n):
    k = 2 / (n + 1); e = vals[0]; res = [e]
    for v in vals[1:]:
        e = v * k + e * (1 - k); res.append(e)
    return res

def indicators(closes, highs, lows):
    n = len(closes); r = {}; series = {}
    def ret(d): return round((closes[-1] / closes[-1 - d] - 1) * 100, 2) if n > d and closes[-1 - d] else None
    r['ret1'] = ret(1); r['ret20'] = ret(20); r['ret60'] = ret(60)
    r['ret250'] = ret(250); r['ret750'] = ret(750)
    r['ret1250'] = ret(1250) if n > 1250 else (round((closes[-1] / closes[0] - 1) * 100, 2) if n > 1000 else None)
    r['ret_all'] = round((closes[-1] / closes[0] - 1) * 100, 2) if closes[0] else None
    r['hist_days'] = n
    if n >= 9:  # KD 9,3,3 with series
        k = d = 50.0; ks = [None] * 8; ds = [None] * 8; pk = pd = None
        for i in range(8, n):
            hh = max(highs[i - 8:i + 1]); ll = min(lows[i - 8:i + 1])
            rsv = 50 if hh == ll else (closes[i] - ll) / (hh - ll) * 100
            pk, pd = k, d; k = k * 2 / 3 + rsv / 3; d = d * 2 / 3 + k / 3
            ks.append(round(k, 1)); ds.append(round(d, 1))
        r['k'] = round(k, 1); r['d'] = round(d, 1)
        r['kd_cross'] = bool(pk is not None and pk <= pd and k > d)
        series['k'] = ks[-300:]; series['d'] = ds[-300:]
    if n > 15:  # RSI14 Wilder with series
        gains = []; losses = []
        for i in range(1, 15):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0)); losses.append(max(-diff, 0))
        ag = sum(gains) / 14; al = sum(losses) / 14
        rsis = [None] * 14 + [round(100 if al == 0 else 100 - 100 / (1 + ag / al), 1)]
        for i in range(15, n):
            diff = closes[i] - closes[i - 1]
            ag = (ag * 13 + max(diff, 0)) / 14; al = (al * 13 + max(-diff, 0)) / 14
            rsis.append(round(100 if al == 0 else 100 - 100 / (1 + ag / al), 1))
        r['rsi'] = rsis[-1]; series['rsi'] = rsis[-300:]
    if n > 35:  # MACD 12,26,9 with series
        e12 = ema(closes, 12); e26 = ema(closes, 26)
        dif = [a - b for a, b in zip(e12, e26)]; dea = ema(dif, 9)
        hist = [(a - b) * 2 for a, b in zip(dif, dea)]
        r['macd_hist'] = round(hist[-1], 3); r['macd_prev'] = round(hist[-2], 3)
        r['macd_flip'] = bool(hist[-2] < 0 <= hist[-1] or (hist[-1] < 0 and hist[-1] > hist[-2] and hist[-2] < hist[-3]))
        series['macd'] = [round(x, 3) for x in hist[-300:]]
    for ma in (5, 10, 20, 60, 120, 240):
        if n >= ma:
            v = sum(closes[-ma:]) / ma
            r[f'ma{ma}'] = round(v, 2); r[f'ma{ma}_dev'] = round((closes[-1] / v - 1) * 100, 2)
    return r, series

def fetch_history(etf):
    suffix = '.TW' if etf['market'] == '上市' else '.TWO'
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{etf['code']}{suffix}?range=5y&interval=1d&events=div"
    for attempt in range(3):
        try:
            data = get_json(url, timeout=25)
            res = data['chart']['result'][0]
            ts = res['timestamp']; q = res['indicators']['quote'][0]
            closes = []; highs = []; lows = []; dates = []; vols = []
            for i, t in enumerate(ts):
                c = q['close'][i]
                if c is None: continue
                closes.append(float(c))
                highs.append(float(q['high'][i] or c)); lows.append(float(q['low'][i] or c))
                vols.append(float((q.get('volume') or [None]*len(ts))[i] or 0))
                dates.append(datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%d'))
            if len(closes) < 2: raise ValueError('short')
            ind, series = indicators(closes, highs, lows)
            etf.update(ind)
            recent = [(c, v) for c, v in zip(closes, vols) if v > 0][-20:]
            if recent:
                etf['avg_volume_20'] = round(sum(v for _, v in recent) / len(recent))
                etf['avg_turnover_20'] = round(sum(c * v for c, v in recent) / len(recent))
                etf['turnover_days'] = len(recent)
            etf['hist_date'] = dates[-1]
            if not etf.get('listed'):
                etf['listed'] = dates[0]  # earliest available bar (approx. for OTC)
                etf['listed_approx'] = True
            divs = []
            ev = (res.get('events') or {}).get('dividends') or {}
            for v in ev.values():
                divs.append((v['date'], float(v['amount'])))
            divs.sort()
            now = time.time(); last_year = [a for t, a in divs if t > now - 370 * 86400]
            etf['div_count_1y'] = len(last_year)
            etf['div_annual'] = round(sum(last_year), 3) if last_year else 0
            etf['div_last'] = round(divs[-1][1], 3) if divs else None
            etf['div_last_date'] = datetime.datetime.fromtimestamp(divs[-1][0], datetime.timezone.utc).strftime('%Y-%m-%d') if divs else None
            cnt = len(last_year)
            etf['div_freq'] = '月配' if cnt >= 10 else '季配' if cnt >= 3 else '半年配' if cnt == 2 else '年配' if cnt == 1 else '近一年無配息'
            price = etf.get('price') or closes[-1]
            etf['yield'] = round(etf['div_annual'] / price * 100, 2) if price and etf['div_annual'] else 0
            weekly = closes[::5]
            if weekly[-1] != closes[-1]: weekly.append(closes[-1])
            detail = {
                'closes': [round(x, 2) for x in closes[-750:]],
                'dates': dates[-750:],
                'weekly': [round(x, 2) for x in weekly],
                'weekly_start': dates[0],
                'series': series,
                'div_history': [[datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%d'), round(a, 3)]
                                for t, a in divs if t > now - 760 * 86400],
            }
            return etf, detail
        except Exception as e:
            if attempt == 2:
                etf['error'] = str(e)[:80]
                etf.setdefault('div_freq', '近一年無配息')
                etf.setdefault('div_annual', 0)
                etf.setdefault('div_count_1y', 0)
                etf.setdefault('yield', 0)
                return etf, {'closes': [], 'dates': [], 'weekly': [], 'weekly_start': None,
                             'series': {}, 'div_history': []}
            time.sleep(1 + attempt)
    return etf, None


def fetch_holdings(etf):
    """Full holdings list from MoneyDJ Basic0007B: [code, name, weight%, shares]."""
    for suf in ('TW', 'TWO'):
        url = f"https://www.moneydj.com/ETF/X/Basic/Basic0007B.xdjhtm?etfid={etf['code']}.{suf}"
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=25) as r:
                    page = r.read().decode('utf-8', 'replace')
                m = re.search(r'資料日期：([\d/]+)', page)
                rows = re.findall(
                    r'<td class="col05">(?:<a[^>]*>)?(.*?)(?:</a>)?</td>'
                    r'<td class="col06">([\d\.\-]+)</td>'
                    r'<td class="col07">(-?[\d,\.]+|N/A)</td>', page, re.S)
                items = []
                for raw_name, weight, shares in rows:
                    name = htmlmod.unescape(re.sub(r'<[^>]+>', '', raw_name)).strip()
                    code = ''
                    mm = re.match(r'^(.*?)\(([^()]+)\)$', name)
                    if mm:
                        name, code = mm.group(1).strip(), mm.group(2).strip()
                    items.append([code, name, float(weight),
                                  None if shares == 'N/A' else float(shares.replace(',', ''))])
                if items:
                    items.sort(key=lambda x: -x[2])
                    return etf['code'], {'date': m.group(1).replace('/', '-') if m else None,
                                          'source': 'MoneyDJ 持股明細', 'items': items}
                break  # page loaded but no rows: try other suffix
            except Exception:
                if attempt == 2:
                    break
                time.sleep(1 + attempt)
    return etf['code'], None

AUM_MIN_YI = 10          # 規模門檻：10 億元
TURNOVER_MIN = 1_000_000 # 流動性門檻：近20日日均成交額 100 萬元

def fetch_aum_twse():
    """AUM estimate from TWSE MIS all_etf.txt: 已發行單位數 c × 前一營業日淨值 h."""
    req = urllib.request.Request('https://mis.twse.com.tw/stock/data/all_etf.txt',
        headers={**UA, 'Referer': 'https://mis.twse.com.tw/stock/etf_nav.jsp'})
    with urllib.request.urlopen(req, timeout=40) as r:
        data = json.loads(r.read().decode('utf-8', 'replace'))
    out = {}
    for g in data.get('a1', []):
        for m in g.get('msgArray') or []:
            units, nav = fnum(m.get('c')), fnum(m.get('h'))
            if m.get('a') and units and nav:
                out[m['a']] = {'aum_yi': round(units * nav / 1e8, 2),
                               'aum_date': roc_date(m.get('i'))}
    return out

def fetch_aum_moneydj(etf):
    """Fallback AUM from MoneyDJ Basic0004 ETF規模 (百萬台幣) for missing codes."""
    for suf in ('tw', 'two'):
        url = f"https://www.moneydj.com/etf/x/basic/basic0004.xdjhtm?etfid={etf['code'].lower()}.{suf}"
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=25) as r:
                page = r.read().decode('utf-8', 'replace')
            m = re.search(r'ETF規模.{0,120}?([\d,]+(?:\.\d+)?)\(百萬台幣\)\(([\d/]+)\)', page, re.S)
            if m:
                return etf['code'], {'aum_yi': round(float(m.group(1).replace(',', '')) / 100, 2),
                                      'aum_date': m.group(2).replace('/', '-')}
        except Exception:
            pass
    return etf['code'], None

def apply_cold_filter(etfs):
    excluded = 0
    for e in etfs:
        reasons = []
        if e.get('aum_yi') is not None and e['aum_yi'] < AUM_MIN_YI:
            reasons.append(f"規模約{e['aum_yi']:.1f}億<10億")
        turnover = e.get('avg_turnover_20')
        if turnover is None and e.get('volume') and e.get('price'):
            turnover = e['volume'] * e['price']  # single-day fallback
            e['avg_turnover_20'] = round(turnover); e['turnover_days'] = 1
        if turnover is None:
            reasons.append('成交額尚無資料')
        elif turnover < TURNOVER_MIN:
            reasons.append(f"日均成交額約{turnover/1e4:.0f}萬<100萬")
        e['excluded'] = bool(reasons)
        e['exclude_reasons'] = reasons
        excluded += e['excluded']
    return excluded

def fetch_div_events_moneydj(etf):
    """Dividend events (基準日/除息日/發放日/每單位金額) from MoneyDJ Basic0005 配息記錄.

    MoneyDJ lists announced upcoming events too (future 除息日/發放日), which
    TWSE/TPEx 除息預告 lacks 發放日 for. Rows that cannot be parsed are skipped;
    nothing is invented.
    """
    for suf in ('TW', 'TWO'):
        url = f"https://www.moneydj.com/ETF/X/Basic/Basic0005.xdjhtm?etfid={etf['code']}.{suf}"
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=25) as r:
                    page = r.read().decode('utf-8', 'replace')
                text = re.sub(r'<script.*?</script>', '', page, flags=re.S)
                text = htmlmod.unescape(re.sub(r'<[^>]+>', '|', text))
                text = re.sub(r'\|{2,}', '|', text)
                text = re.sub(r'\s+', ' ', text)
                i = text.find('配息基準日|除息日')
                if i < 0:
                    break
                seg = text[i:i + 4000]
                rows = re.findall(
                    r'(\d{4}/\d{2}/\d{2})\|(\d{4}/\d{2}/\d{2})\|[^|]*\|(\d{4}/\d{2}/\d{2})\|'
                    r'[^|]*\|([\d,]+(?:\.\d+)?)\|', seg)
                events = []
                for base_d, ex_d, pay_d, amount in rows:
                    events.append({'code': etf['code'], 'name': etf['name'],
                                   'base_date': base_d.replace('/', '-'),
                                   'ex_date': ex_d.replace('/', '-'),
                                   'pay_date': pay_d.replace('/', '-'),
                                   'amount': round(float(amount.replace(',', '')), 3),
                                   'source': 'MoneyDJ 配息記錄（實際以投信公告為準）'})
                if events:
                    return events
                break
            except Exception:
                if attempt == 2:
                    break
                time.sleep(1 + attempt)
    return []

def fetch_div_calendar(etfs):
    """配息日曆 events: MoneyDJ (含發放日) merged with TWSE/TPEx 除息預告.

    Keeps events whose 除息日 or 發放日 falls in [today-75d, today+200d] so the
    calendar can show last month through announced upcoming months. TWSE/TPEx
    upcoming 除息預告 rows not yet on MoneyDJ are added with pay_date=None
    (發放日尚未公告) and amount=None when the exchange has not published it.
    """
    today = datetime.date.today()
    lo = (today - datetime.timedelta(days=75)).isoformat()
    hi = (today + datetime.timedelta(days=200)).isoformat()
    by_code = {e['code']: e for e in etfs}
    targets = [e for e in etfs if e.get('div_count_1y')]
    events = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for evs in ex.map(fetch_div_events_moneydj, targets):
            events.extend(evs)
    seen = {(e['code'], e['ex_date']) for e in events}
    # TWSE 除權除息預告 (upcoming listed)
    try:
        for x in get_json('https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL'):
            c = str(x.get('Code', '')).strip()
            ex_d = roc_date(x.get('Date'))
            if c in by_code and ex_d and (c, ex_d) not in seen and '息' in str(x.get('Exdividend', '')):
                amt = fnum(x.get('CashDividend'))
                events.append({'code': c, 'name': by_code[c]['name'], 'base_date': None,
                               'ex_date': ex_d, 'pay_date': None,
                               'amount': round(amt, 3) if amt else None,
                               'source': '證交所除權除息預告（發放日尚未公告）'})
                seen.add((c, ex_d))
    except Exception as e:
        print('twse div calendar failed', e, flush=True)
    # TPEx 除權除息預告 (upcoming OTC)
    try:
        for x in get_json('https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost'):
            c = str(x.get('SecuritiesCompanyCode', '')).strip()
            ex_d = roc_date(x.get('ExRrightsExDividendDate'))
            if c in by_code and ex_d and (c, ex_d) not in seen and '息' in str(x.get('ExRrightsExDividend', '')):
                amt = fnum(x.get('CashDividend'))
                events.append({'code': c, 'name': by_code[c]['name'], 'base_date': None,
                               'ex_date': ex_d, 'pay_date': None,
                               'amount': round(amt, 3) if amt else None,
                               'source': '櫃買中心除權除息預告（發放日尚未公告）'})
                seen.add((c, ex_d))
    except Exception as e:
        print('tpex div calendar failed', e, flush=True)
    for e in events:
        e['excluded'] = bool(by_code.get(e['code'], {}).get('excluded'))
    events = [e for e in events
              if (lo <= (e['ex_date'] or '') <= hi) or (lo <= (e['pay_date'] or '') <= hi)]
    events.sort(key=lambda e: (e['ex_date'] or '', e['code']))
    print('div calendar events', len(events),
          'with pay_date', sum(1 for e in events if e['pay_date']), flush=True)
    return events

def main():
    etfs = universe()
    print('universe', len(etfs), flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        pairs = list(ex.map(fetch_history, etfs))
    etfs = [p[0] for p in pairs]
    details = {p[0]['code']: p[1] for p in pairs if p[1]}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        holdings = dict(ex.map(fetch_holdings, etfs))
    covered = 0
    for code, h in holdings.items():
        if h and code in details:
            details[code]['holdings'] = h; covered += 1
    print('holdings covered', covered, '/', len(etfs), flush=True)
    ok = [e for e in etfs if 'k' in e]
    print('with indicators', len(ok), 'errors', len(etfs) - len(ok), flush=True)
    for e in etfs:
        if e.get('price') and e.get('change') is not None and e['price'] - e['change'] != 0:
            e['change_pct'] = round(e['change'] / (e['price'] - e['change']) * 100, 2)
        e.pop('error', None)
    try:
        aum = fetch_aum_twse()
    except Exception as e:
        print('twse aum failed', e, flush=True); aum = {}
    missing = [e for e in etfs if e['code'] not in aum]
    if missing:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for code, info in ex.map(fetch_aum_moneydj, missing):
                if info: aum[code] = info
    for e in etfs:
        if e['code'] in aum: e.update(aum[e['code']])
    print('aum covered', sum(1 for e in etfs if e.get('aum_yi') is not None), '/', len(etfs), flush=True)
    excluded = apply_cold_filter(etfs)
    print('excluded cold', excluded, 'included', len(etfs) - excluded, flush=True)
    etfs.sort(key=lambda x: x['code'])
    try:
        div_events = fetch_div_calendar(etfs)
    except Exception as e:
        print('div calendar failed', e, flush=True); div_events = []
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec='seconds')
    base = os.path.dirname(os.path.abspath(__file__))
    payload = {'generated_at': now,
               'source': '證交所、櫃買中心公開資料；歷史K線與配息事件 Yahoo Finance 延遲資料；成分股權重 MoneyDJ 持股明細；規模為證交所已發行單位數×前一營業日淨值估算（缺漏以 MoneyDJ 規模補）',
               'count': len(etfs), 'included_count': len(etfs) - excluded,
               'excluded_count': excluded,
               'filter': {'aum_min_yi': AUM_MIN_YI, 'turnover_min': TURNOVER_MIN,
                          'note': '規模<10億或近20日日均成交額<100萬元者不列入列表/試算/搜尋'},
               'div_calendar': {'generated_at': now,
                                'source': '除息日/發放日/每單位配息：MoneyDJ 配息記錄（實際以投信公告為準）；證交所、櫃買中心除權除息預告補尚未上 MoneyDJ 的除息日（發放日尚未公告者標示未公告）',
                                'events': div_events},
               'etfs': etfs}
    with open(os.path.join(base, 'data.json'), 'w', encoding='utf-8') as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(base, 'detail.json'), 'w', encoding='utf-8') as fh:
        json.dump({'generated_at': now, 'details': details}, fh, ensure_ascii=False, separators=(',', ':'))
    print('wrote data.json', os.path.getsize(os.path.join(base, 'data.json')),
          'detail.json', os.path.getsize(os.path.join(base, 'detail.json')))

if __name__ == '__main__':
    main()
