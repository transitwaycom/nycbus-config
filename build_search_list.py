#!/usr/bin/env python3
"""Builds the NYC Bus Time search list (routes + stops) from the MTA Bus Time API.

Publishes nothing by itself. It writes a new search/Search_<version>.db and raises
dbVersion in config.json ONLY when something changed and every safety check passed.
The API key comes from the MTA_API_KEY environment variable and is never printed.
"""
import argparse, gzip, json, os, re, sqlite3, sys, time
import urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

HOST = "https://bustime-classic.mta.info/api/where/"
AGENCIES = ["MTA NYCT", "MTABC"]
DB_BASE_URL = "https://github.com/transitwaycom/nycbus-config/raw/main/"
MIN_ROUTES, MIN_STOPS = 300, 11000     # far below today's numbers: catches half answers
MAX_REMOVED = 0.05                     # more than 5% gone at once needs a person to look


class Stop(Exception):
    pass


def call(path, params, key, tries, pause):
    url = HOST + path + "?" + urllib.parse.urlencode(dict(params, key=key, version=2))
    why = ""
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=120) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
            data = json.loads(body)
            if data is None:             # how the MTA answers a wrong key
                raise Stop("the MTA did not accept the key. Check the MTA_API_KEY secret")
            if data.get("code") == 200 and data.get("data"):
                return data
            why = "answer code %s" % data.get("code")
        except Stop:
            raise
        except urllib.error.HTTPError as e:
            why = "HTTP %d" % e.code
        except Exception as e:
            why = type(e).__name__          # never the URL: it contains the key
        if n + 1 < tries:
            time.sleep(pause * (n + 1))
    raise Stop("%s failed: %s" % (path, why))


def clean(s):
    return re.sub(r"\s+", " ", s or "").strip()


def fetch(key, cache, tries, pause, workers):
    def cached(name, path, params):
        f = cache and os.path.join(cache, re.sub(r"[^A-Za-z0-9]", "_", name.replace("+", "PLUS")) + ".json")
        if f and os.path.exists(f):
            with open(f, encoding="utf8") as fh:
                return json.load(fh)
        data = call(path, params, key, tries, pause)
        if f:
            with open(f, "w", encoding="utf8") as fh:
                json.dump(data, fh)
        return data

    routes, stops = {}, {}
    for a in AGENCIES:
        d = cached("agency " + a, "routes-for-agency/%s.json" % urllib.parse.quote(a), {})
        if d["data"].get("limitExceeded"):
            raise Stop("route list of %s is cut short" % a)
        found = d["data"]["list"]
        if not found:
            raise Stop("no routes for " + a)
        for r in found:
            short = clean(r.get("shortName")) or r["id"].split("_", 1)[1]
            routes[r["id"]] = (clean(r.get("longName")) or short, short)

    def one(rid):
        if not cache:
            time.sleep(1)                        # riders use the same key: go gently
        d = cached(rid, "stops-for-route/%s.json" % urllib.parse.quote(rid), {"includePolylines": "false"})
        return d["data"]["references"]["stops"]

    with ThreadPoolExecutor(workers) as ex:      # any route that fails stops the whole run
        for n, found in enumerate(ex.map(one, sorted(routes)), 1):
            for s in found:
                if re.fullmatch(r"MTA_\d{6}", s["id"]) and clean(s.get("name")):
                    stops[s["id"]] = clean(s["name"])
            if n % 50 == 0:
                print("%d of %d routes read" % (n, len(routes)), flush=True)
    return routes, stops


def read_list(path):
    c = sqlite3.connect(path)
    try:
        rows = c.execute("SELECT dataid, longname, shortname, datatype FROM Search").fetchall()
    finally:
        c.close()
    return ({r[0]: (r[1], r[2]) for r in rows if r[3] == "1"}, {r[0]: r[1] for r in rows if r[3] == "2"})


def write_list(path, routes, stops):
    """Same table as the app's built-in Search_v3.1.db."""
    if os.path.exists(path):
        os.remove(path)
    c = sqlite3.connect(path)
    c.execute("PRAGMA user_version = 1")
    c.execute("CREATE TABLE android_metadata (locale TEXT)")
    c.execute("INSERT INTO android_metadata VALUES ('en_US')")
    c.execute("CREATE TABLE Search ( id INTEGER PRIMARY KEY AUTOINCREMENT, longname TEXT, agencyid TEXT, "
              "shortname TEXT, dataid TEXT, datatype TEXT, issynced TEXT )")
    rows = [(l, None, s, i, "1", "0") for i, (l, s) in sorted(routes.items())]
    rows += [(n, None, i[4:], i, "2", "0") for i, n in sorted(stops.items())]
    c.executemany("INSERT INTO Search (longname, agencyid, shortname, dataid, datatype, issynced) "
                  "VALUES (?,?,?,?,?,?)", rows)
    c.commit()
    c.execute("VACUUM")
    ok = c.execute("PRAGMA integrity_check").fetchone()[0]
    c.close()
    if ok != "ok" or read_list(path) != (routes, stops):
        raise Stop("the new file did not read back correctly")


def check(routes, stops, old_routes, old_stops, allow_big):
    if len(routes) < MIN_ROUTES or len(stops) < MIN_STOPS:
        raise Stop("too few: %d routes, %d stops" % (len(routes), len(stops)))
    for name, old, new in (("routes", old_routes, routes), ("stops", old_stops, stops)):
        gone = len(set(old) - set(new))
        if old and gone > MAX_REMOVED * len(old) and not allow_big:
            raise Stop("%d of %d %s would disappear. If that is right, run the job by hand with "
                       "'allow_big_change' ticked." % (gone, len(old), name))


def summary(routes, stops, old_routes, old_stops, version):
    def part(title, old, new, label):
        add, gone = sorted(set(new) - set(old)), sorted(set(old) - set(new))
        ren = sum(old[k] != new[k] for k in set(old) & set(new))
        out = ["**%s:** %d now (%d added, %d removed, %d renamed)" % (title, len(new), len(add), len(gone), ren), ""]
        for word, ids, src in (("Added", add, new), ("Removed", gone, old)):
            if ids:
                out.append("- %s: %s%s" % (word, ", ".join(label(i, src[i]) for i in ids[:25]),
                                           " and %d more" % (len(ids) - 25) if len(ids) > 25 else ""))
        return out + [""]
    out = ["New search list, version %d. Merging this sends it to riders." % version, ""]
    out += part("Routes", old_routes, routes, lambda i, v: "%s (%s)" % (v[1], i.split("_")[0]))
    out += part("Stops", old_stops, stops, lambda i, v: "%s %s" % (i[4:], v))
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repo", default=".")
    p.add_argument("--summary", default="summary.md")
    p.add_argument("--allow-big-change", action="store_true")
    p.add_argument("--cache", help="for testing only")
    p.add_argument("--tries", type=int, default=6)
    p.add_argument("--pause", type=float, default=10)
    p.add_argument("--workers", type=int, default=1)
    a = p.parse_args()
    key = os.environ.get("MTA_API_KEY", "").strip()
    if not key:
        raise Stop("MTA_API_KEY is not set")
    if a.cache:
        os.makedirs(a.cache, exist_ok=True)

    cfg_path = os.path.join(a.repo, "config.json")
    with open(cfg_path, "rb") as fh:
        raw = fh.read().decode("utf-8")
    cfg = json.loads(raw)
    version, url = int(cfg["dbVersion"]), cfg["dbURL"]
    if not url.startswith(DB_BASE_URL):
        raise Stop("dbURL in config.json is not in this repository")
    old_routes, old_stops = read_list(os.path.join(a.repo, urllib.parse.unquote(url[len(DB_BASE_URL):])))

    routes, stops = fetch(key, a.cache, a.tries, a.pause, a.workers)
    print("MTA: %d routes, %d stops. Published now: %d routes, %d stops."
          % (len(routes), len(stops), len(old_routes), len(old_stops)))
    if (routes, stops) == (old_routes, old_stops):
        print("Nothing changed.")
        return
    check(routes, stops, old_routes, old_stops, a.allow_big_change)

    # A new file name each time: phones can never get an old copy from GitHub's cache.
    new = version + 1
    name = "search/Search_%d.db" % new
    os.makedirs(os.path.join(a.repo, "search"), exist_ok=True)
    write_list(os.path.join(a.repo, name), routes, stops)
    out, n1 = re.subn(r'("dbVersion"\s*:\s*)\d+', lambda m: m.group(1) + str(new), raw)
    out, n2 = re.subn(r'("dbURL"\s*:\s*")[^"]*', lambda m: m.group(1) + DB_BASE_URL + name, out)
    if n1 != 1 or n2 != 1 or json.loads(out) != dict(cfg, dbVersion=new, dbURL=DB_BASE_URL + name):
        raise Stop("config.json could not be changed safely")
    with open(cfg_path, "wb") as fh:
        fh.write(out.encode("utf-8"))
    text = summary(routes, stops, old_routes, old_stops, new)
    with open(a.summary, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(text)


if __name__ == "__main__":
    try:
        main()
    except Stop as e:
        print("STOPPED, nothing published: %s" % e)
        print("::error::Nothing published: %s" % e)     # shown on the run's page
        sys.exit(1)
