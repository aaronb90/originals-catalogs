"""Statische Nuvio/Stremio-add-on met originals-catalogi per streamingdienst."""
import csv, glob, gzip, io, json, os, shutil, time, datetime as dt, requests
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

TODAY = dt.datetime.now(ZoneInfo("Europe/Amsterdam")).date()
SIZE = 100                      # titels per pagina
MIN_TRENDING = 30
WEIGHT_VOTES, AVERAGE = 1000, 6.0      # weging voor Top Rated: weinig stemmen trekt naar het gemiddelde

def S(name, slug, net=(), comp=(), prov=(), since=None, strict=False):
    return dict(name=name, slug=slug, net=list(net), comp=list(comp), prov=list(prov), since=since, strict=strict)

# netwerk-id's (series), eigen filmlabels van de dienst, aanbiedernamen (NL/US),
# since = vanaf welk jaar een exclusieve film zonder bioscooprelease als original kan tellen
SERVICES = [
    S("Netflix", "netflix", [213], ["Netflix", "Netflix Studios", "Netflix Animation"], ["Netflix"], 2015),
    S("Prime Video", "prime", [1024], ["Amazon Studios", "Amazon MGM Studios", "Prime Video", "Amazon Prime Video"],
      ["Amazon Prime Video"], 2015),
    S("HBO Max", "hbomax", [49, 3186, 6783], ["HBO", "HBO Films", "HBO Max", "HBO Documentary Films", "Max Original Films"],
      ["HBO Max", "Max"], 2020),
    S("Apple TV+", "appletv", [2552], ["Apple Studios", "Apple Original Films", "Apple TV+"],
      ["Apple TV+", "Apple TV"], 2019),
    S("SkyShowtime", "skyshowtime", [5944], ["SkyShowtime"], ["SkyShowtime"], 2022),
    S("Viaplay", "viaplay", [1585], ["Viaplay", "Viaplay Studios", "Viaplay Group"], ["Viaplay"], 2018),
    S("Disney+", "disneyplus", [2739], ["Disney+"], ["Disney Plus", "Disney+"], 2019),
    S("Discovery+", "discoveryplus", [4353], ["Discovery+"], ["Discovery+", "Discovery +"], 2021),
    S("National Geographic", "natgeo", [43], ["National Geographic", "National Geographic Documentary Films",
      "National Geographic Films", "National Geographic Studios"]),
    S("Hulu", "hulu", [453], ["Hulu", "Hulu Originals", "Hulu Documentary Films"], ["Hulu"], 2017),
    S("Peacock", "peacock", [3353], ["Peacock", "Peacock Original Films"],
      ["Peacock Premium", "Peacock Premium Plus"], 2020),
    S("Mgm+", "mgmplus", [6219, 922], ["MGM+", "MGM+ Studios", "EPIX", "EPIX Studios"], ["MGM Plus", "MGM+"], 2019),
    S("Paramount+", "paramountplus", [4330], ["Paramount+", "Paramount+ Original Movies"],
      ["Paramount Plus", "Paramount+", "Paramount Plus Premium", "Paramount Plus Essential"], 2021),
    S("Starz", "starz", [318], ["Starz", "Starz Originals"], ["Starz"], 2018),
    S("Canal+", "canalplus", [285], ["Canal+"], ["Canal+"], strict=True),
    S("Britbox", "britbox", [4025], ["BritBox", "BritBox Originals"], ["BritBox"], 2019),
    S("Mubi", "mubi", [], ["MUBI"], ["MUBI", "Mubi"]),
]
SESSION = requests.Session()
DETAILS = {}

def get(path, **p):
    for attempt in range(5):
        try:
            r = SESSION.get("https://api.themoviedb.org/3" + path, timeout=30,
                            params={"api_key": os.environ["TMDB_API_KEY"], "language": "en-US", **p})
        except requests.RequestException:
            r = None
        if r is not None and r.status_code == 200:
            return r.json()
        if r is not None and r.status_code in (401, 404):
            break
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"TMDB-aanvraag mislukt: {path}")     # geen URL met sleutel loggen

def discover(kind, pages, **p):
    found = []
    for page in range(1, pages + 1):
        data = get(f"/discover/{kind}", page=page, include_adult="false", **p)
        found += data["results"]
        if page >= data.get("total_pages", page):
            break
    return [(kind, x["id"]) for x in found]

def details(key):
    if key not in DETAILS:
        kind, ident = key
        extra = "external_ids,release_dates,watch/providers" if kind == "movie" else "external_ids"
        try:
            DETAILS[key] = get(f"/{kind}/{ident}", append_to_response=extra)
        except RuntimeError:
            DETAILS[key] = None
    return DETAILS[key]

def company_ids(names):
    ids = []
    for n in names:
        ids += [str(c["id"]) for c in get("/search/company", query=n)["results"]
                if c["name"].lower() == n.lower()]
    return ids

def provider_ids(kind, region, names):
    wanted = {n.lower() for n in names}
    return [p["provider_id"] for p in get(f"/watch/providers/{kind}", watch_region=region)["results"]
            if p["provider_name"].lower() in wanted]

def made_for_service(key, s, own_ids):
    """Per film beoordeeld: exclusief voor de dienst en niet via de bioscoop uitgebracht."""
    d = details(key)
    if not d:
        return False
    names = [n.lower().replace("+", "") for n in s["prov"]]
    premiere, online, cinema = False, False, False
    for country in d["release_dates"]["results"]:
        for r in country["release_dates"]:
            note = (r.get("note") or "").lower()
            if r["type"] in (4, 6):                       # digitaal of tv
                online = True
                premiere = premiere or any(n in note for n in names)
            if r["type"] == 3:
                cinema = True
    if cinema:
        return False
    if s["strict"]:                                       # alleen echt door de dienst uitgebracht
        return premiere
    if not s["since"] or (d.get("release_date") or "") < str(s["since"]):
        return False
    where = d.get("watch/providers", {}).get("results", {})
    listed = False
    for region in ("NL", "US"):
        for p in where.get(region, {}).get("flatrate", []):
            own = p["provider_id"] in own_ids or any(n in p["provider_name"].lower().replace("+", "") for n in names)
            if not own:
                return False
            listed = True
    return premiere or (listed and online)

# alle netwerknamen die bij een dienst horen (ook dochterdiensten)
NETWORK_NAMES = {
    "netflix": ["Netflix"], "prime": ["Prime Video", "Amazon Prime Video", "Amazon", "Amazon Freevee", "Freevee"],
    "hbomax": ["HBO", "HBO Max"], "appletv": ["Apple TV", "Apple TV+"], "skyshowtime": ["SkyShowtime"],
    "viaplay": ["Viaplay"], "disneyplus": ["Disney+", "Disney Plus"],
    "discoveryplus": ["Discovery+", "discovery plus"],
    "natgeo": ["National Geographic", "National Geographic Channel", "Nat Geo", "Nat Geo Wild",
               "National Geographic Wild"],
    "hulu": ["Hulu"], "peacock": ["Peacock"], "mgmplus": ["MGM+", "EPIX"],
    "paramountplus": ["Paramount+", "Paramount Plus", "Paramount+ with Showtime"], "starz": ["Starz"],
    "canalplus": ["Canal+"], "britbox": ["BritBox"], "mubi": ["MUBI"],
}
# gelijknamige zenders uit andere landen weren
COUNTRIES = {"viaplay": {"", "SE", "NO", "DK", "FI", "NL", "US", "GB"}, "canalplus": {"", "FR"},
             "skyshowtime": {"", "US", "NL", "GB", "SE", "NO", "DK", "FI", "PL", "ES", "PT"}}

def all_networks():
    """Dagelijkse TMDB-export met elk netwerk (geen API-sleutel nodig)."""
    for back in range(0, 5):
        day = TODAY - dt.timedelta(days=back)
        r = requests.get(f"https://files.tmdb.org/p/exports/tv_network_ids_{day:%m_%d_%Y}.json.gz", timeout=120)
        if r.status_code == 200:
            return [json.loads(x) for x in gzip.decompress(r.content).decode("utf-8").splitlines() if x]
    print("netwerklijst niet beschikbaar, alleen vaste nummers")
    return []

def add_networks():
    listing = all_networks()
    for s in SERVICES:
        wanted = {n.lower() for n in NETWORK_NAMES.get(s["slug"], [])}
        names = {}
        for n in listing:
            if n["name"].lower() in wanted and n["id"] not in s["net"]:
                try:
                    info = get(f"/network/{n['id']}")
                except RuntimeError:
                    continue
                if info.get("origin_country", "") in COUNTRIES.get(s["slug"], {"", "US", "NL", "GB"}):
                    s["net"].append(n["id"])
        for ident in s["net"]:
            names[ident] = next((n["name"] for n in listing if n["id"] == ident), "?")
        print(s["name"], "netwerken:", names, flush=True)

def check_gaps(s):
    """Controle in de log: welke andere netwerken hebben populaire series op deze dienst?"""
    other = Counter()
    for region in ("NL", "US"):
        ids = provider_ids("tv", region, s["prov"]) if s["prov"] else []
        if ids:
            found = discover("tv", 3, sort_by="popularity.desc", watch_region=region,
                             with_watch_providers="|".join(map(str, ids)),
                             with_watch_monetization_types="flatrate",
                             **{"first_air_date.gte": f"{TODAY.year - 2}-01-01"})
            for d in map(details, found):
                if d and not {n["id"] for n in d.get("networks", [])} & set(s["net"]):
                    other.update(f"{n['name']} ({n['id']})" for n in d.get("networks", []))
    if other:
        print("  controle, niet meegeteld:", other.most_common(6), flush=True)

def extra_titles():
    """extra.txt: 'slug | movie of series | titel | jaar'; een '-' ervoor verwijdert."""
    add, drop = {}, {}
    if not os.path.exists("extra.txt"):
        return add, drop
    for line in open("extra.txt", encoding="utf-8"):
        parts = [x.strip() for x in line.split("|")]
        if line.startswith("#") or len(parts) != 4:
            continue
        slug, kind, title, year = parts
        target = drop if slug.startswith("-") else add
        kind = "movie" if kind == "movie" else "tv"
        date = "primary_release_year" if kind == "movie" else "first_air_date_year"
        hits = get(f"/search/{kind}", query=title, **{date: year})["results"]
        exact = [h for h in hits if title.lower() in
                 {str(h.get(k, "")).lower() for k in ("title", "name", "original_title", "original_name")}]
        if hits:
            target.setdefault(slug.lstrip("- "), []).append((kind, (exact or hits)[0]["id"]))
        else:
            print("niet gevonden:", line.strip())
    return add, drop

def candidates(s, kind):
    now = TODAY.isoformat()
    if kind == "tv":
        if not s["net"]:
            return []
        # alle pagina's: elke serie die ooit op het netwerk van de dienst begon
        return discover("tv", 500, sort_by="popularity.desc", with_networks="|".join(map(str, s["net"])),
                        **{"first_air_date.lte": now})
    comp = company_ids(s["comp"])
    own_label = []
    if comp:
        own_label = discover("movie", 500, sort_by="popularity.desc", with_companies="|".join(comp),
                             **{"primary_release_date.lte": now})
    found, extra, own = ([] if s["strict"] else own_label), (own_label if s["strict"] else []), set()
    for region in ("NL", "US"):
        ids = provider_ids("movie", region, s["prov"]) if s["prov"] else []
        own.update(ids)
        if not ids or not (s["since"] or s["strict"]):
            continue
        base = {"with_watch_providers": "|".join(map(str, ids)), "watch_region": region,
                "with_watch_monetization_types": "flatrate", "primary_release_date.lte": now,
                "primary_release_date.gte": f"{s['since'] or 1990}-01-01"}
        extra = extra + discover("movie", 25, sort_by="popularity.desc", **base)
        extra = extra + discover("movie", 8, sort_by="primary_release_date.desc", **base)
        if region == "NL":
            extra = extra + discover("movie", 10, sort_by="popularity.desc", **{**base, "with_original_language": "nl"})
    known = set(found)
    extra = [k for k in dict.fromkeys(extra) if k not in known]
    with ThreadPoolExecutor(8) as pool:
        ok = list(pool.map(lambda k: made_for_service(k, s, own), extra))
    return found + [k for k, good in zip(extra, ok) if good]

def released(kind, d):
    """Datum voor 'New': filmrelease, of start van het nieuwste seizoen."""
    if kind == "movie":
        return d.get("release_date") or ""
    dates = [x.get("air_date") or "" for x in d.get("seasons", []) if x.get("season_number", 0) > 0]
    dates.append(d.get("first_air_date") or "")
    return max([x for x in dates if x and x <= TODAY.isoformat()], default="")

def meta(kind, d, rating):
    imdb = d["external_ids"].get("imdb_id") or f"tmdb:{d['id']}"
    m = {"id": imdb, "type": "movie" if kind == "movie" else "series",
         "name": d.get("title") or d.get("name"), "description": (d.get("overview") or "")[:250],
         }
    if d.get("poster_path"):
        m["poster"] = "https://image.tmdb.org/t/p/w500" + d["poster_path"]
    if d.get("backdrop_path"):
        m["background"] = "https://image.tmdb.org/t/p/w1280" + d["backdrop_path"]
    if rating:
        m["imdbRating"] = str(rating[0])
    return m

def load_ratings():
    r = requests.get("https://datasets.imdbws.com/title.ratings.tsv.gz", timeout=180)
    r.raise_for_status()
    with gzip.open(io.BytesIO(r.content), "rt", encoding="utf-8") as f:
        return {x["tconst"]: (float(x["averageRating"]), int(x["numVotes"]))
                for x in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)}

def netflix_top10():
    """Officiele weeklijst voor NL en US: {(soort, titel): positie}."""
    ranks = {}
    try:
        r = requests.get("https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=180)
        r.raise_for_status()
        rows = [x for x in csv.DictReader(io.StringIO(r.content.decode("utf-8")), delimiter="\t")
                if x["country_iso2"] in ("NL", "US")]
        week = max(x["week"] for x in rows)
        for x in rows:
            if x["week"] == week:
                key = ("tv" if x["category"] == "TV" else "movie", x["show_title"].lower())
                rank = int(x["weekly_rank"]) - (0.5 if x["country_iso2"] == "NL" else 0)
                ranks[key] = min(rank, ranks.get(key, 99))
    except Exception as e:
        print("Netflix top 10 niet beschikbaar:", type(e).__name__)
    return ranks

def trends():
    order = {}
    for kind in ("movie", "tv"):
        for window in ("day", "week"):
            for page in range(1, 11):
                for x in get(f"/trending/{kind}/{window}", page=page)["results"]:
                    order.setdefault((kind, x["id"]), len(order))
    return order

def write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))

def catalogs_for(s, kind, keys, ratings, trend, top10):
    with ThreadPoolExecutor(8) as pool:
        data = list(pool.map(details, keys))
    items = []
    for key, d in zip(keys, data):
        if not d:
            continue
        date = released(kind, d)
        if not date or date > TODAY.isoformat():
            continue
        items.append((key, d, date, ratings.get(d["external_ids"].get("imdb_id"))))
    new = sorted(items, key=lambda i: i[2], reverse=True)
    popular = sorted(items, key=lambda i: -i[1].get("popularity", 0))
    def score(i):
        if not i[3]:
            return (1, -i[1].get("popularity", 0))          # zonder score onderaan
        rating, votes = i[3]
        return (0, -(votes * rating + WEIGHT_VOTES * AVERAGE) / (votes + WEIGHT_VOTES))
    top = sorted(items, key=score)
    def heat(i):
        title = str(i[1].get("title") or i[1].get("name")).lower()
        if s["slug"] == "netflix" and (kind, title) in top10:
            return (0, top10[(kind, title)])
        return (1, trend[i[0]]) if i[0] in trend else (2, 0)
    hot = sorted([i for i in popular if heat(i)[0] < 2], key=heat)
    since = (TODAY - dt.timedelta(days=180)).isoformat()
    for i in [x for x in popular if x[2] >= since] + popular:      # eerst recent, dan alles
        if len(hot) >= MIN_TRENDING:
            break
        if i not in hot:
            hot.append(i)
    rows = {"new": new[:SIZE], "trending": hot[:SIZE], "popular": popular, "top": top}
    return {name: [meta(kind, i[1], i[3]) for i in found] for name, found in rows.items()}

LABELS = (("new", "New"), ("trending", "Trending"), ("popular", "Popular"), ("top", "Top Rated"))

def save_catalog(stype, ident, metas):
    """Eerste pagina plus vervolgpagina's (skip=100, skip=200, ...)."""
    shutil.rmtree(f"catalog/{stype}/{ident}", ignore_errors=True)
    write(f"catalog/{stype}/{ident}.json", {"metas": metas[:SIZE]})
    for skip in range(SIZE, len(metas), SIZE):
        write(f"catalog/{stype}/{ident}/skip={skip}.json", {"metas": metas[skip:skip + SIZE]})

def main():
    ratings, trend, top10 = load_ratings(), trends(), netflix_top10()
    add, drop = extra_titles()
    add_networks()
    catalogs, failed = [], []
    for path in glob.glob("catalog/*/all-*"):            # oude 'All'-catalogi opruimen
        shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
    for s in SERVICES:
        try:
            check_gaps(s)
        except Exception as e:
            print("  controle overgeslagen:", type(e).__name__)
        for kind, stype in (("movie", "movie"), ("tv", "series")):
            try:
                keys = candidates(s, kind) + [k for k in add.get(s["slug"], []) if k[0] == kind]
                keys = [k for k in dict.fromkeys(keys) if k not in set(drop.get(s["slug"], []))]
                result = catalogs_for(s, kind, keys, ratings, trend, top10)
                for key, metas in result.items():
                    save_catalog(stype, f"{key}-{s['slug']}", metas)
                print(s["name"], stype, {k: len(v) for k, v in result.items()}, flush=True)
            except Exception as e:                # oude bestanden blijven staan
                failed.append(f"{s['name']} {stype}: {type(e).__name__}")
            for key, label in LABELS:             # lege catalogi niet tonen
                path = f"catalog/{stype}/{key}-{s['slug']}.json"
                if os.path.exists(path) and json.load(open(path, encoding="utf-8"))["metas"]:
                    catalogs.append({"type": stype, "id": f"{key}-{s['slug']}",
                                     "name": f"{label} {s['name']} Originals", "extra": [{"name": "skip"}]})
    write("manifest.json", {"id": "nl.originals.catalogs", "version": f"3.0.{int(time.time() // 3600)}",
                            "name": "Streaming Originals",
                            "description": "Originals per streamingdienst, drie keer per dag bijgewerkt",
                            "resources": ["catalog"], "types": ["movie", "series"], "idPrefixes": ["tt", "tmdb:"],
                            "catalogs": catalogs})
    if failed:
        raise SystemExit("Mislukt: " + "; ".join(failed))

if __name__ == "__main__":
    main()
