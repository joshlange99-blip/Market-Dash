"""Keep yields.json current with the official U.S. Treasury daily par yield curve.

Primary source: home.treasury.gov daily par yield curve XML feed (no key); its CSV as a second try.
Backup: FRED constant-maturity series (no key; usually a day behind).

The outside timer runs this every 15 minutes, but the curve changes once a day, so:
  * it does nothing (no network at all) when the file already has the latest curve;
  * when a new curve is due, it checks at most once an hour;
  * new data is merged in by date, so a backup source can never replace newer
    official numbers with older ones;
  * it only fails (which makes GitHub send an email) when the data is genuinely
    going stale, not on a one-off hiccup.
"""
import argparse, csv, io, json, re, sys, datetime as dt, urllib.request
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.5 Safari/605.1.15")
TENORS = ["1M", "2M", "3M", "4M", "6M", "1Y", "2Y", "3Y", "5Y", "7Y", "10Y", "20Y", "30Y"]
KEEP_DAYS = 400
POSTED_BY = 17 * 60  # Treasury normally posts the day's curve by about 5 PM ET
STALE_DAYS = 3       # fail (and email) only if this many weekdays behind

try:  # Treasury's site rejects plain server requests; curl_cffi looks like a real browser
    from curl_cffi import requests as creq
    _S = creq.Session(impersonate="chrome")
except Exception:  # noqa: BLE001
    _S = None


def get(url):
    if _S is not None:
        r = _S.get(url, timeout=45)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.content.decode("utf-8-sig", "replace")
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/csv,*/*"})
    with urllib.request.urlopen(req, timeout=45) as r:
        return r.read().decode("utf-8-sig")


def tenor_from_header(h):
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(mo|month|yr|year)", h.strip().lower())
    if not m or "." in m.group(1):
        return None
    return f"{m.group(1)}{'M' if m.group(2).startswith('mo') else 'Y'}"


XML_TENORS = {"BC_1MONTH": "1M", "BC_2MONTH": "2M", "BC_3MONTH": "3M", "BC_4MONTH": "4M", "BC_6MONTH": "6M",
              "BC_1YEAR": "1Y", "BC_2YEAR": "2Y", "BC_3YEAR": "3Y", "BC_5YEAR": "5Y", "BC_7YEAR": "7Y",
              "BC_10YEAR": "10Y", "BC_20YEAR": "20Y", "BC_30YEAR": "30Y"}


def from_treasury_xml(months):
    """Treasury's XML feed (the format it documents for programs), one request per month (YYYYMM)."""
    rows = {}
    for ym in months:
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml"
               f"?data=daily_treasury_yield_curve&field_tdr_date_value_month={ym}")
        text = get(url)
        if "<feed" not in text[:2000] and "<entry" not in text:
            raise RuntimeError("reply was not the yield-curve feed")
        for props in re.findall(r"<m:properties>([\s\S]*?)</m:properties>", text):
            f = dict(re.findall(r"<d:(\w+)[^>]*>([^<]*)</d:\1>", props))
            d = (f.get("NEW_DATE") or "")[:10]
            if not re.match(r"\d{4}-\d{2}-\d{2}$", d):
                continue
            vals = {}
            for k, t in XML_TENORS.items():
                try:
                    vals[t] = round(float(f[k]), 3)
                except (KeyError, ValueError):
                    pass  # Treasury omits an element when the value is null
            if vals:
                rows[d] = vals
    return rows


def from_treasury(years):
    """Older CSV download, kept as a second try."""
    rows = {}
    for y in years:
        url = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               f"daily-treasury-rates.csv/{y}/all?type=daily_treasury_yield_curve"
               f"&field_tdr_date_value={y}&page&_format=csv")
        text = get(url)
        if "Date" not in text[:200]:
            raise RuntimeError("reply was not the yield-curve CSV")
        for rec in csv.DictReader(io.StringIO(text)):
            d = rec.get("Date") or rec.get("date")
            if not d:
                continue
            date = dt.datetime.strptime(d.strip(), "%m/%d/%Y").date().isoformat()
            vals = {}
            for k, v in rec.items():
                t = tenor_from_header(k or "")
                if t in TENORS and v not in (None, "", "N/A"):
                    try:
                        vals[t] = round(float(v), 3)
                    except ValueError:
                        pass
            if vals:
                rows[date] = vals
    return rows


def from_fred(start):
    ids = {"1M": "DGS1MO", "3M": "DGS3MO", "6M": "DGS6MO", "1Y": "DGS1", "2Y": "DGS2", "3Y": "DGS3",
           "5Y": "DGS5", "7Y": "DGS7", "10Y": "DGS10", "20Y": "DGS20", "30Y": "DGS30"}
    rows = {}
    for t, sid in ids.items():
        text = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}")
        for rec in csv.reader(io.StringIO(text)):
            if len(rec) < 2 or not re.match(r"\d{4}-\d{2}-\d{2}", rec[0]):
                continue
            try:
                rows.setdefault(rec[0], {})[t] = round(float(rec[1]), 3)
            except ValueError:
                pass
    return rows


def expected_latest(now):
    """Most recent weekday whose curve should already be posted."""
    d = now.date()
    if d.weekday() >= 5 or now.hour * 60 + now.minute < POSTED_BY:
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def weekdays_between(a, b):
    n, d = 0, a
    while d < b:
        d += dt.timedelta(days=1)
        n += d.weekday() < 5
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="fetch even if the file looks current")
    a = ap.parse_args()
    now = dt.datetime.now(ET)
    try:
        with open("yields.json") as f:
            old = json.load(f)
    except (FileNotFoundError, ValueError):
        old = {"series": []}
    have = {r["date"]: {k: v for k, v in r.items() if k != "date"} for r in old.get("series", [])}
    latest = max(have) if have else "0000-00-00"
    want = expected_latest(now)

    if not a.force:
        if latest >= str(want):
            print(f"Up to date: have {latest}, latest expected {want}. Nothing to fetch.")
            return 0
        if now.minute >= 15:
            print(f"Behind (have {latest}, expected {want}); checking once an hour, next at :00.")
            return 0

    errors, got, source = [], {}, ""
    official = "U.S. Department of the Treasury — Daily Par Yield Curve Rates"
    prev_month = (now.date().replace(day=1) - dt.timedelta(days=1))
    try:
        got = from_treasury_xml([prev_month.strftime("%Y%m"), now.strftime("%Y%m")])
        source = official if got else ""
    except Exception as e:  # noqa: BLE001
        errors.append(f"Treasury XML: {type(e).__name__}: {str(e)[:120]}")
    if not got:
        try:
            years = [now.year] + ([now.year - 1] if now.month == 1 or not have else [])
            got = from_treasury(sorted(years))
            source = official if got else ""
        except Exception as e:  # noqa: BLE001
            errors.append(f"Treasury CSV: {type(e).__name__}: {str(e)[:120]}")
    if not got or max(got) < str(want):
        try:
            start = (now.date() - dt.timedelta(days=KEEP_DAYS + 10)).isoformat() if not have else latest
            fred = from_fred(start)
            new = {d: v for d, v in fred.items() if d not in got and d not in have}
            if new:
                got.update(new)
                source = source or "Federal Reserve Bank of St. Louis (FRED), Treasury constant maturity yields"
        except Exception as e:  # noqa: BLE001
            errors.append(f"FRED: {type(e).__name__}: {str(e)[:120]}")
    for msg in errors:
        print(f"::warning::{msg}")

    merged = dict(have)
    merged.update({d: v for d, v in got.items() if "2Y" in v and "10Y" in v})
    cutoff = (now.date() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    series = [{"date": d, **merged[d]} for d in sorted(merged) if d >= cutoff]
    if series and series != old.get("series"):
        out = {"source": source or old.get("source", ""), "latest_date": series[-1]["date"], "tenors": TENORS, "series": series,
               "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}
        with open("yields.json", "w") as f:
            json.dump(out, f, separators=(",", ":"))
        print(f"Updated: latest {out['latest_date']} ({len(series)} days) from {out['source']}")
        latest = out["latest_date"]
    else:
        print(f"No new data yet (have {latest}, expected {want}).")

    behind = weekdays_between(dt.date.fromisoformat(latest), want) if latest[0] != "0" else 99
    if behind >= STALE_DAYS:
        print(f"::error::Yields are {behind} weekdays behind ({latest}); both sources are failing.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
