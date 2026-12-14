#!/usr/bin/env python3
"""Generate data.json for Taiwan ETF site from TWSE/TPEx/Yahoo public data."""
import json, urllib.request, concurrent.futures, time, datetime, math, os, sys
UA={'User-Agent':'Mozilla/5.0 (compatible; TaiwanETF/1.0)'}
def get_json(url, timeout=30):
    last=None
    for attempt in range(4):
        try:
            req=urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode('utf-8','replace'))
        except Exception as e:
            last=e; time.sleep(2+attempt*2)
    raise last
def fnum(x):
    try: return float(str(x).replace(',','').replace('+','').strip())
    except: return None

def universe():
    out={}
    tw=get_json('https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL')
    for x in tw:
        c=x['Code'].strip()
        if c.startswith('00') and len(c)<=6:
            out[c]={'code':c,'name':x['Name'].strip(),'market':'上市','price':fnum(x['ClosingPrice']),'change':fnum(x['Change']),'volume':fnum(x['TradeVolume']),'date':x['Date']}
    tp=get_json('https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes')
    seen=set()
    for x in tp:
        c=str(x['SecuritiesCompanyCode']).strip()
        if c.startswith('00') and len(c)<=6 and c not in out and c not in seen:
            # TPEx file has many rows; keep first (latest date first?)
            seen.add(c)
            out[c]={'code':c,'name':str(x['CompanyName']).strip(),'market':'上櫃','price':fnum(x['Close']),'change':fnum(x['Change']),'volume':fnum(x['TradingShares']),'date':x['Date']}
    return list(out.values())

def ema(vals, n):
    k=2/(n+1); e=vals[0]; res=[e]
    for v in vals[1:]: e=v*k+e*(1-k); res.append(e)
    return res
def indicators(closes, highs, lows):
    n=len(closes); r={}
    def ret(d): return round((closes[-1]/closes[-1-d]-1)*100,2) if n>d and closes[-1-d] else None
    r['ret1']=ret(1); r['ret20']=ret(20); r['ret60']=ret(60); r['ret250']=ret(250); r['ret750']=ret(750); r['ret1250']=ret(1250) if n>1250 else (round((closes[-1]/closes[0]-1)*100,2) if n>1000 else None)
    # KD 9,3,3
    if n>=9:
        k=d=50.0; pk=pd=None
        for i in range(8,n):
            hh=max(highs[i-8:i+1]); ll=min(lows[i-8:i+1])
            rsv=50 if hh==ll else (closes[i]-ll)/(hh-ll)*100
            pk,pd=k,d; k=k*2/3+rsv/3; d=d*2/3+k/3
        r['k']=round(k,1); r['d']=round(d,1); r['kd_cross']=bool(pk is not None and pk<=pd and k>d)
    # RSI14 Wilder
    if n>15:
        gains=[];losses=[]
        for i in range(1,15):
            diff=closes[i]-closes[i-1]; gains.append(max(diff,0)); losses.append(max(-diff,0))
        ag=sum(gains)/14; al=sum(losses)/14
        for i in range(15,n):
            diff=closes[i]-closes[i-1]; ag=(ag*13+max(diff,0))/14; al=(al*13+max(-diff,0))/14
        r['rsi']=round(100 if al==0 else 100-100/(1+ag/al),1)
    # MACD 12,26,9
    if n>35:
        e12=ema(closes,12); e26=ema(closes,26); dif=[a-b for a,b in zip(e12,e26)]; dea=ema(dif,9)
        hist=[(a-b)*2 for a,b in zip(dif,dea)]
        r['macd_hist']=round(hist[-1],3); r['macd_prev']=round(hist[-2],3)
        r['macd_flip']=bool(hist[-2]<0<=hist[-1] or (hist[-1]<0 and hist[-1]>hist[-2] and hist[-2]<hist[-3]))
    for ma in (5,10,20,60,120,240):
        if n>=ma:
            v=sum(closes[-ma:])/ma; r[f'ma{ma}']=round(v,2); r[f'ma{ma}_dev']=round((closes[-1]/v-1)*100,2)
    return r

def fetch_history(etf):
    suffix='.TW' if etf['market']=='上市' else '.TWO'
    url=f"https://query1.finance.yahoo.com/v8/finance/chart/{etf['code']}{suffix}?range=5y&interval=1d&events=div"
    for attempt in range(3):
        try:
            data=get_json(url, timeout=25)
            res=data['chart']['result'][0]
            ts=res['timestamp']; q=res['indicators']['quote'][0]
            closes=[];highs=[];lows=[];dates=[]
            for i,t in enumerate(ts):
                c=q['close'][i]
                if c is None: continue
                closes.append(float(c)); highs.append(float(q['high'][i] or c)); lows.append(float(q['low'][i] or c))
                dates.append(datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%d'))
            if len(closes)<2: raise ValueError('short')
            etf.update(indicators(closes,highs,lows))
            etf['hist_date']=dates[-1]
            etf['spark']=[round(x,2) for x in closes[-120:]]
            etf['spark_dates']=dates[-120:]
            # dividends
            divs=[]
            ev=(res.get('events') or {}).get('dividends') or {}
            for v in ev.values():
                divs.append((v['date'], float(v['amount'])))
            divs.sort()
            now=time.time(); last_year=[a for t,a in divs if t>now-370*86400]
            etf['div_count_1y']=len(last_year)
            etf['div_annual']=round(sum(last_year),3) if last_year else 0
            etf['div_last']=round(divs[-1][1],3) if divs else None
            etf['div_last_date']=datetime.datetime.fromtimestamp(divs[-1][0],datetime.timezone.utc).strftime('%Y-%m-%d') if divs else None
            cnt=len(last_year)
            etf['div_freq']='月配' if cnt>=10 else '季配' if cnt>=3 else '半年配' if cnt==2 else '年配' if cnt==1 else '近一年無配息'
            price=etf.get('price') or closes[-1]
            etf['yield']=round(etf['div_annual']/price*100,2) if price and etf['div_annual'] else 0
            return etf
        except Exception as e:
            if attempt==2:
                etf['error']=str(e)[:80]; return etf
            time.sleep(1+attempt)
    return etf

def main():
    etfs=universe()
    print('universe',len(etfs),flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        etfs=list(ex.map(fetch_history, etfs))
    ok=[e for e in etfs if 'k' in e]
    print('with indicators',len(ok),'errors',len(etfs)-len(ok),flush=True)
    for e in etfs:
        if e.get('price') and e.get('change') is not None and e['price']-e['change']!=0:
            e['change_pct']=round(e['change']/(e['price']-e['change'])*100,2)
        e.pop('error',None)
    etfs.sort(key=lambda x:x['code'])
    payload={'generated_at':datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec='seconds'),
             'source':'證交所、櫃買中心公開資料；歷史K線與配息事件 Yahoo Finance 延遲資料',
             'count':len(etfs),'etfs':etfs}
    out=os.path.join(os.path.dirname(os.path.abspath(__file__)),'data.json')
    with open(out,'w',encoding='utf-8') as fh: json.dump(payload,fh,ensure_ascii=False,separators=(',',':'))
    print('wrote',out,os.path.getsize(out))
if __name__=='__main__': main()
