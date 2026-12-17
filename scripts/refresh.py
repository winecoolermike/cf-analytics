#!/usr/bin/env python3
"""Refresh data/analytics.json for the cf-analytics dashboard from the Cloudflare API.

Token: read from environment variables only (never printed or written).
Order: CF_ANALYTICS_TOKEN, CLOUDFLARE_API_TOKEN, then CF_ESB_TOKEN (the only box token found with
Account Analytics read, which Web Analytics/RUM and zone analytics need),
then CLOUDFLARE_API_TOKEN. A candidate is used only if it can read the
Web Analytics (RUM) dataset or zone analytics for the configured zone.

Usage: python3 scripts/refresh.py [--no-git]
"""
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "data", "analytics.json")
API = "https://api.cloudflare.com/client/v4"
PT = ZoneInfo("America/Los_Angeles")

# Domains to track. Add more entries here later (zone_id optional; looked up by name).
DOMAINS = [
    {"domain": "whatceosbuy.com", "zone_id": "112b55e97c7679e27f5cc9c8491bc82b"},
]
WINDOWS = {"7d": 7, "30d": 30}
TOKEN_CANDIDATES = ["CF_ANALYTICS_TOKEN", "CLOUDFLARE_API_TOKEN", "CF_ESB_TOKEN", "CF_WCB_TOKEN"]

errors = []  # list of {call, token_var, error}


def record(call, token_var, err):
    errors.append({"call": call, "token_var": token_var, "error": err})


def http(method, url, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"errors": [{"message": "HTTP %s" % e.code}]}
    except Exception as e:  # network
        return 0, {"errors": [{"message": str(e)}]}


def err_text(status, d):
    errs = d.get("errors") or []
    msgs = "; ".join(str(x.get("message", x)) + ((" (code %s)" % x["code"]) if isinstance(x, dict) and x.get("code") else "") for x in errs)
    return "HTTP %s: %s" % (status, msgs or "unknown error")


def gql(token, token_var, query, variables, label, log=True):
    status, d = http("POST", API + "/graphql", token, {"query": query, "variables": variables})
    if status != 200 or d.get("errors"):
        if log:
            record(label, token_var, err_text(status, d))
        return None, err_text(status, d)
    return d["data"]["viewer"], None


def iso(t):
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def pick_token(now):
    """Return (token, var) of the first candidate that can read analytics."""
    probe_log = []
    s = iso(now - dt.timedelta(days=1))
    e = iso(now)
    for var in TOKEN_CANDIDATES:
        tok = os.environ.get(var, "").strip()
        if not tok:
            probe_log.append({"token_var": var, "result": "not set"})
            continue
        status, d = http("GET", API + "/user/tokens/verify", tok)
        if not d.get("success"):
            msg = err_text(status, d)
            probe_log.append({"token_var": var, "result": "verify failed: " + msg})
            record("GET /user/tokens/verify", var, msg)
            continue
        # accounts
        status, a = http("GET", API + "/accounts", tok)
        accts = [x["id"] for x in (a.get("result") or [])] if a.get("success") else []
        if not a.get("success"):
            record("GET /accounts", var, err_text(status, a))
        rum_ok = False
        for acct in accts:
            _, err = gql(tok, var, "query($a:String!,$s:Time!,$e:Time!){viewer{accounts(filter:{accountTag:$a}){rumPageloadEventsAdaptiveGroups(limit:1,filter:{datetime_geq:$s,datetime_leq:$e}){count}}}}",
                         {"a": acct, "s": s, "e": e}, "GraphQL rumPageloadEventsAdaptiveGroups (probe)", log=False)
            rum_ok = err is None
        zone_ok = False
        zid = DOMAINS[0].get("zone_id")
        if zid:
            _, err = gql(tok, var, "query($z:String!,$s:Date!,$e:Date!){viewer{zones(filter:{zoneTag:$z}){httpRequests1dGroups(limit:1,filter:{date_geq:$s,date_leq:$e}){sum{requests}}}}}",
                         {"z": zid, "s": s[:10], "e": e[:10]}, "GraphQL httpRequests1dGroups (probe)", log=False)
            zone_ok = err is None
        probe_log.append({"token_var": var, "result": "valid", "accounts_readable": len(accts),
                          "web_analytics_readable": rum_ok, "zone_analytics_readable": zone_ok})
        if rum_ok or zone_ok:
            return tok, var, accts, probe_log
    return None, None, [], probe_log


def top(rows, key, metric, n=10):
    agg = {}
    for r in rows:
        k = r["dimensions"].get(key)
        k = "(direct / none)" if k in ("", None) else k
        a = agg.setdefault(k, {"name": k, "pageviews": 0, "visits": 0})
        a["pageviews"] += r["count"]
        a["visits"] += r["sum"]["visits"]
    out = sorted(agg.values(), key=lambda x: (-x[metric], -x["pageviews"], x["name"]))
    return out[:n]


def rum_window(tok, var, acct, site_tag, hosts, start, end, days, label):
    q = """query($a:String!,$s:Time!,$e:Time!){viewer{accounts(filter:{accountTag:$a}){
      rumPageloadEventsAdaptiveGroups(limit:5000,filter:{datetime_geq:$s,datetime_leq:$e}){
        count sum{visits} dimensions{datetimeHour requestHost requestPath refererHost countryName}}}}}"""
    v, err = gql(tok, var, q, {"a": acct, "s": iso(start), "e": iso(end)}, "GraphQL rumPageloadEventsAdaptiveGroups " + label)
    if v is None:
        return {"ok": False, "error": err}
    rows = [r for r in v["accounts"][0]["rumPageloadEventsAdaptiveGroups"] if r["dimensions"]["requestHost"] in hosts]
    # daily series by Pacific calendar day, zero-filled
    daily = {}
    d0 = start.astimezone(PT).date()
    d1 = end.astimezone(PT).date()
    d = d0
    while d <= d1:
        daily[d.isoformat()] = {"date": d.isoformat(), "pageviews": 0, "visits": 0}
        d += dt.timedelta(days=1)
    for r in rows:
        h = dt.datetime.fromisoformat(r["dimensions"]["datetimeHour"].replace("Z", "+00:00")).astimezone(PT).date().isoformat()
        if h in daily:
            daily[h]["pageviews"] += r["count"]
            daily[h]["visits"] += r["sum"]["visits"]
    return {
        "ok": True,
        "pageviews": sum(r["count"] for r in rows),
        "visits": sum(r["sum"]["visits"] for r in rows),
        "daily": list(daily.values()),
        "top_pages": top(rows, "requestPath", "pageviews"),
        "referrers": top(rows, "refererHost", "pageviews"),
        "countries": top(rows, "countryName", "pageviews"),
    }


def zone_window(tok, var, zid, start, end, label):
    out = {"ok": True}
    # totals + countries + paths from adaptive groups (rolling window, includes bots)
    base = "datetime_geq:$s,datetime_leq:$e"
    q = """query($z:String!,$s:Time!,$e:Time!){viewer{zones(filter:{zoneTag:$z}){
      total: httpRequestsAdaptiveGroups(limit:1,filter:{%s}){count sum{visits edgeResponseBytes}}
      paths: httpRequestsAdaptiveGroups(limit:15,filter:{%s},orderBy:[sum_visits_DESC]){count sum{visits edgeResponseBytes} dimensions{clientRequestPath}}
      countriesV: httpRequestsAdaptiveGroups(limit:15,filter:{%s},orderBy:[sum_visits_DESC]){count sum{visits edgeResponseBytes} dimensions{clientCountryName}}
      countriesR: httpRequestsAdaptiveGroups(limit:15,filter:{%s},orderBy:[count_DESC]){count sum{visits edgeResponseBytes} dimensions{clientCountryName}}
    }}}""" % (base, base, base, base)
    v, err = gql(tok, var, q, {"z": zid, "s": iso(start), "e": iso(end)}, "GraphQL httpRequestsAdaptiveGroups " + label)
    if v is None:
        out["ok"] = False
        out["error"] = err
    else:
        z = v["zones"][0]
        t = z["total"][0] if z["total"] else {"count": 0, "sum": {"visits": 0, "edgeResponseBytes": 0}}
        out["requests"] = t["count"]
        out["visits"] = t["sum"]["visits"]
        out["bytes_adaptive"] = t["sum"]["edgeResponseBytes"]
        out["top_pages_by_visits"] = [{"path": r["dimensions"]["clientRequestPath"], "requests": r["count"], "visits": r["sum"]["visits"]} for r in z["paths"] if r["sum"]["visits"] > 0][:10]
        out["countries_by_visits"] = [{"country": r["dimensions"]["clientCountryName"], "requests": r["count"], "visits": r["sum"]["visits"]} for r in z["countriesV"] if r["sum"]["visits"] > 0][:10]
        out["countries_by_requests"] = [{"country": r["dimensions"]["clientCountryName"], "requests": r["count"], "visits": r["sum"]["visits"]} for r in z["countriesR"]][:10]
    # referrers: try, record plan limitation if not available
    qr = """query($z:String!,$s:Time!,$e:Time!){viewer{zones(filter:{zoneTag:$z}){
      httpRequestsAdaptiveGroups(limit:10,filter:{datetime_geq:$s,datetime_leq:$e},orderBy:[count_DESC]){count dimensions{clientRefererHost}}}}}"""
    v, err = gql(tok, var, qr, {"z": zid, "s": iso(start), "e": iso(end)}, "GraphQL httpRequestsAdaptiveGroups clientRefererHost " + label)
    if v is None:
        out["referrers"] = {"ok": False, "error": err}
    else:
        out["referrers"] = {"ok": True, "rows": [{"referrer": r["dimensions"]["clientRefererHost"] or "(direct / none)", "requests": r["count"]} for r in v["zones"][0]["httpRequestsAdaptiveGroups"]]}
    # daily series (UTC days) from httpRequests1dGroups: pageviews, uniques, bandwidth
    sd = start.date().isoformat()
    ed = end.date().isoformat()
    qd = """query($z:String!,$s:Date!,$e:Date!){viewer{zones(filter:{zoneTag:$z}){
      httpRequests1dGroups(limit:60,filter:{date_geq:$s,date_leq:$e},orderBy:[date_ASC]){dimensions{date} sum{requests pageViews bytes threats} uniq{uniques}}}}}"""
    v, err = gql(tok, var, qd, {"z": zid, "s": sd, "e": ed}, "GraphQL httpRequests1dGroups " + label)
    if v is None:
        out["daily_ok"] = False
        out["daily_error"] = err
    else:
        rows = v["zones"][0]["httpRequests1dGroups"]
        out["daily_ok"] = True
        out["daily"] = [{"date": r["dimensions"]["date"], "requests": r["sum"]["requests"], "pageviews": r["sum"]["pageViews"],
                         "uniques": r["uniq"]["uniques"], "bytes": r["sum"]["bytes"], "threats": r["sum"]["threats"]} for r in rows]
        out["daily_note"] = "UTC calendar days from %s to %s (first and last day may be partial relative to the rolling window)." % (sd, ed)
        out["pageviews"] = sum(r["sum"]["pageViews"] for r in rows)
        out["bytes"] = sum(r["sum"]["bytes"] for r in rows)
        out["requests_daily_sum"] = sum(r["sum"]["requests"] for r in rows)
        out["threats"] = sum(r["sum"]["threats"] for r in rows)
        out["daily_uniques_sum"] = sum(r["uniq"]["uniques"] for r in rows)
    return out


def main():
    no_git = "--no-git" in sys.argv
    now = dt.datetime.now(dt.timezone.utc)
    tok, var, accts, probes = pick_token(now)
    if not tok:
        print("No usable Cloudflare token found. Probes:", json.dumps(probes))
        return 2
    # account id
    status, a = http("GET", API + "/accounts", tok)
    accounts = a.get("result") or [] if a.get("success") else []
    if not accounts:
        record("GET /accounts", var, err_text(status, a))
    # zones
    status, z = http("GET", API + "/zones?per_page=50", tok)
    zones = {x["name"]: x for x in (z.get("result") or [])} if z.get("success") else {}
    if not z.get("success"):
        record("GET /zones", var, err_text(status, z))
    acct = accounts[0]["id"] if accounts else (next(iter(zones.values()))["account"]["id"] if zones else None)

    # RUM site list (needs Account Settings read)
    rum_sites = None
    if acct:
        status, rl = http("GET", API + "/accounts/%s/rum/site_info/list?per_page=100" % acct, tok)
        if rl.get("success"):
            rum_sites = rl.get("result")
        else:
            record("GET /accounts/{account_id}/rum/site_info/list", var, err_text(status, rl))

    # map hosts -> siteTag from RUM data itself (works without site_info list)
    host_tags = {}
    s90 = iso(now - dt.timedelta(days=90))
    if acct:
        v, err = gql(tok, var, """query($a:String!,$s:Time!,$e:Time!){viewer{accounts(filter:{accountTag:$a}){
          rumPageloadEventsAdaptiveGroups(limit:200,filter:{datetime_geq:$s,datetime_leq:$e}){count dimensions{siteTag requestHost}}}}}""",
                     {"a": acct, "s": s90, "e": iso(now)}, "GraphQL rumPageloadEventsAdaptiveGroups siteTag/requestHost map")
        if v is not None:
            for r in v["accounts"][0]["rumPageloadEventsAdaptiveGroups"]:
                host_tags.setdefault(r["dimensions"]["siteTag"], set()).add(r["dimensions"]["requestHost"])

    sites = []
    for cfg in DOMAINS:
        dom = cfg["domain"]
        zid = cfg.get("zone_id") or (zones.get(dom) or {}).get("id")
        hosts = {dom, "www." + dom}
        tag = next((t for t, hs in host_tags.items() if hs & hosts), None)
        site = {"domain": dom, "zone_id": zid, "rum_site_tag": tag, "windows": {}}
        for label, days in WINDOWS.items():
            start = now - dt.timedelta(days=days)
            w = {}
            if acct and tag:
                w["web_analytics"] = rum_window(tok, var, acct, tag, hosts, start, now, days, label)
            else:
                w["web_analytics"] = {"ok": False, "error": "No Web Analytics siteTag found for " + dom}
            if zid:
                w["zone"] = zone_window(tok, var, zid, start, now, label)
            else:
                w["zone"] = {"ok": False, "error": "Zone id unknown"}
            site["windows"][label] = w
        sites.append(site)

    result = {
        "generated_at_utc": iso(now),
        "generated_at_pacific": now.astimezone(PT).strftime("%b %d, %Y %I:%M %p ") + now.astimezone(PT).tzname(),
        "account_id": acct,
        "token_var_used": var,
        "token_probes": probes,
        "rum_site_list_available": rum_sites is not None,
        "rum_site_tags_seen_90d": {t: sorted(h) for t, h in host_tags.items()},
        "sites": sites,
        "errors": errors,
        "notes": [
            "Web Analytics (RUM) counts come from the browser beacon; Cloudflare applies sampling, so small numbers are estimates.",
            "Web Analytics 'visits' counts pageloads that start a visit (entry pages); used here as the visitors figure.",
            "Zone HTTP analytics counts every request that reached Cloudflare, including bots, crawlers and vulnerability scans.",
            "Daily Web Analytics buckets are Pacific calendar days; zone daily buckets are UTC calendar days.",
        ],
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, OUT)
    # safety: make sure no token value leaked into the output
    blob = open(OUT).read()
    for v in TOKEN_CANDIDATES:
        tv = os.environ.get(v, "").strip()
        if tv and tv in blob:
            os.remove(OUT)
            print("ABORT: token value found in output")
            return 3
    for s in sites:
        for label in WINDOWS:
            wa = s["windows"][label]["web_analytics"]
            zo = s["windows"][label]["zone"]
            print("%s %s: web visits=%s pageviews=%s | zone visits=%s requests=%s pageviews=%s bytes=%s" % (
                s["domain"], label, wa.get("visits"), wa.get("pageviews"), zo.get("visits"), zo.get("requests"), zo.get("pageviews"), zo.get("bytes")))
    print("token used:", var, "| errors recorded:", len(errors))

    if not no_git:
        subprocess.run(["git", "add", "data/analytics.json"], cwd=ROOT, check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode != 0:
            subprocess.run(["git", "commit", "-m", "Refresh analytics data " + result["generated_at_pacific"]], cwd=ROOT, check=True)
            subprocess.run(["git", "push", "origin", "HEAD:main"], cwd=ROOT, check=True)
            print("committed and pushed")
        else:
            print("no data changes to commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
