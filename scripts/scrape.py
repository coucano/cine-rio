#!/usr/bin/env python3
"""Récupère les séances de cinéma de Rio de Janeiro et de Niterói sur AdoroCinema
et écrit site/data/showtimes.json.

Usage : python3 scripts/scrape.py [--days 7] [--limit-theaters N]
"""
import argparse
import concurrent.futures as cf
import gzip
import datetime as dt
import html
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://www.adorocinema.com"
# Villes couvertes : identifiant AdoroCinema, nom, et zone imposée (None = zones de Rio)
CITIES = [
    ("296781", "Rio de Janeiro", None),
    ("296761", "Niterói", "Niterói"),
]
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "site", "data", "showtimes.json")
FR_CACHE = os.path.join(ROOT, "site", "data", "titres-fr.json")
CORRECTIONS = os.path.join(ROOT, "scripts", "corrections-letterboxd.json")
LB_CACHE = os.path.join(ROOT, "site", "data", "letterboxd-map.json")


# Quartier et zone de chaque cinéma (l'adresse d'AdoroCinema ne donne pas toujours le quartier)
ZS, CE, ZN, BJ, ZO, NT = "Zona Sul", "Centro", "Zona Norte", "Barra e Jacarepaguá", "Zona Oeste", "Niterói"
AREAS = {
    "UCI New York City Center": ("Barra da Tijuca", BJ),
    "Kinoplex West Shopping": ("Campo Grande", ZO),
    "Cinesystem Bangu Shopping": ("Bangu", ZO),
    "Kinoplex Sao Luiz": ("Catete", ZS),
    "Kinoplex Nova America": ("Del Castilho", ZN),
    "UCI ParkShopping Campo Grande": ("Campo Grande", ZO),
    "Kinoplex Shopping Boulevard RJ": ("Vila Isabel", ZN),
    "Kinoplex Tijuca": ("Tijuca", ZN),
    "Kinoplex Madureira": ("Madureira", ZN),
    "Cinesystem Via Brasil": ("Irajá", ZN),
    "Cinemark Carioca Shopping": ("Vila da Penha", ZN),
    "Kinoplex Via Parque": ("Barra da Tijuca", BJ),
    "Cinesystem Ilha Plaza Shopping": ("Ilha do Governador", ZN),
    "Cinemark Downtown": ("Barra da Tijuca", BJ),
    "Kinoplex RioSul": ("Botafogo", ZS),
    "Cinemark Botafogo": ("Botafogo", ZS),
    "Cinesystem Belas Artes Botafogo": ("Botafogo", ZS),
    "Cinemark Metropolitano Barra": ("Barra da Tijuca", BJ),
    "Cinesystem Recreio Shopping": ("Recreio", BJ),
    "CineCarioca Meier": ("Méier", ZN),
    "Estação Claro Rio": ("Botafogo", ZS),
    "Estação Claro Gávea": ("Gávea", ZS),
    "Kinoplex Shopping Leblon": ("Leblon", ZS),
    "Cinépolis Rio Design Barra": ("Barra da Tijuca", BJ),
    "Cinesystem Américas Shopping": ("Recreio", BJ),
    "Kinoplex Leblon (rua)": ("Leblon", ZS),
    "Kinoplex Fashion Mall": ("São Conrado", ZS),
    "Cinemark Village Mall": ("Barra da Tijuca", BJ),
    "Cinesystem Parque Shopping Sulacap": ("Sulacap", ZO),
    "Cine Santa": ("Santa Teresa", CE),
    "Ponto Cine": ("Guadalupe", ZN),
    "UCI ParkJacarepaguá": ("Jacarepaguá", BJ),
    "Centro Cultural Justiça Federal": ("Centro", CE),
    "Cineflix Center Shopping Rio": ("Jacarepaguá", BJ),
    "Cine Carioca José Wilker": ("Laranjeiras", ZS),
    # Niterói (« Centro » de Niterói distingué de celui de Rio : le filtre se fait par quartier)
    "Cinemark Plaza Shopping Niteroi": ("Centro (Niterói)", NT),
    "Cine Arte UFF": ("Icaraí", NT),
    "Planet Cinemas Itaipu Multicenter": ("Itaipu", NT),
    "Cinema Reserva Cultural Niterói": ("São Domingos", NT),
}


def area_of(theater):
    name = re.sub(r"\s+", " ", theater["name"])
    if name in AREAS:
        return AREAS[name]
    # sinon : dernier morceau de l'adresse avant le code postal
    city, zone = theater.get("city") or "Rio de Janeiro", theater.get("cityZone") or "Autres"
    m = re.search(r"-\s*([^-\d][^-]*?)\s+\d{4,5}-?\d{0,3}\s+" + re.escape(city), theater.get("address") or "")
    bairro = m.group(1).strip() if m else "Autres"
    # un quartier homonyme d'un quartier de Rio (Centro…) garde le nom de sa ville
    if theater.get("cityZone") and bairro in {b for b, _ in AREAS.values()} | {"Autres"}:
        bairro = f"{bairro} ({city})"
    return (bairro, zone)


def get(url, tries=3):
    for i in range(tries):
        wait = 2 * (i + 1)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if i == tries - 1:
                raise
            if e.code == 429 or e.code >= 500:
                # site saturé : on attend nettement plus (ou le délai qu'il demande)
                retry_after = (e.headers.get("Retry-After") or "").strip()
                wait = int(retry_after) if retry_after.isdigit() else 5 * 2 ** i
                wait = min(wait, 60) + random.uniform(0, 2)
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(wait)


def list_theaters(city_id):
    theaters = {}
    page = 1
    while True:
        s = get(f"{BASE}/programacao/cinema/cidade-{city_id}/?page={page}")
        if not s:
            break
        found = 0
        for blob in re.findall(r'data-theater="([^"]*)"', s):
            t = json.loads(html.unescape(blob))
            if t["id"] not in theaters:
                theaters[t["id"]] = {"name": t["name"].strip()}
                found += 1
        # adresse : bloc qui suit chaque cinéma
        for tid, addr in re.findall(r'cinema-([A-Z]\d+)/".{0,3000}?<address[^>]*>(.*?)</address>', s, re.S):
            if tid in theaters and "address" not in theaters[tid]:
                theaters[tid]["address"] = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", addr))).strip()
        if page == 1:
            last = max([int(n) for n in re.findall(r"\?page=(\d+)", s)] or [1])
        if not found or page >= last:
            break
        page += 1
    return theaters


def version_of(key, movie):
    if key.startswith("dubbed"):
        return "dub"
    langs = movie.get("languages") or []
    if "PORTUGUESE" in langs:
        return "nac"
    return "vo"


def fetch_theater_day(tid, day):
    out = []
    page = 1
    while True:
        url = f"{BASE}/_/showtimes/theater-{tid}/d-{day}/" + (f"p-{page}/" if page > 1 else "")
        s = get(url, tries=5)
        if not s:
            break
        d = json.loads(s)
        out.extend(d.get("results") or [])
        pag = d.get("pagination") or {}
        if page >= int(pag.get("totalPages") or 1):
            break
        page += 1
    return out


def ingresso_session(st):
    """Numéro de session Ingresso.com de la séance (0 si aucun) : on reconstruit ensuite
    un lien d'achat propre, sans les codes de suivi commerciaux."""
    for t in (st.get("data") or {}).get("ticketing") or []:
        for u in t.get("urls") or []:
            m = re.search(r"checkout\.ingresso\.com/\?sessionId=(\d+)", u)
            if m:
                return int(m.group(1))
    return 0


def movie_info(m):
    year = (m.get("data") or {}).get("productionYear")
    # date de sortie en salles au Brésil (et non les sorties en VOD / streaming)
    release, rerelease = None, False
    for r in m.get("releases") or []:
        rd = (r.get("releaseDate") or {}).get("date")
        in_theaters = "THEATER" in ((r.get("releaseTags") or {}).get("tagTypes") or [])
        if r.get("name") == "ReRelease" and in_theaters:
            rerelease = True
        elif r.get("name") == "Released" and in_theaters and rd and len(rd) >= 10 and not release:
            release = rd[:10]
    this_year = dt.date.today().year
    # reprise : film sorti en salles il y a au moins deux ans (ou très ancien, sans date connue)
    reprise = bool(
        (release and int(release[:4]) <= this_year - 2)
        or (not release and year and year <= this_year - 3)
    )
    directors = [
        " ".join(filter(None, [c["person"].get("firstName"), c["person"].get("lastName")]))
        for c in m.get("credits") or []
        if (c.get("position") or {}).get("name") == "DIRECTOR" and c.get("person")
    ]
    return {
        "title": (m.get("title") or "").strip(),
        "original": (m.get("originalTitle") or "").strip(),
        "year": year,
        "release": release,
        "runtime": m.get("runtime"),
        "genres": [g.get("translate") for g in m.get("genres") or [] if g.get("translate")],
        "directors": directors,
        "countries": [c.get("localizedName") or c.get("name") for c in m.get("countries") or []],
        "langs": m.get("languages") or [],
        "reprise": reprise or (rerelease and bool(year) and year <= this_year - 2),
        "premiere": bool((m.get("customFlags") or {}).get("isPremiere")),
        "poster": (m.get("poster") or {}).get("url"),
        "url": f"{BASE}/filmes/filme-{m['internalId']}/",
    }


def lb_slugify(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = s.lower().replace("'", "").replace("’", "")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def lb_year(slug):
    """Année du film Letterboxd pour ce slug, ou None si la page n'existe pas."""
    try:
        s = get(f"https://letterboxd.com/film/{slug}/", tries=2)
    except Exception:
        return None
    if not s:
        return None
    m = re.search(r'<meta property="og:title" content="[^"]*\((\d{4})\)"', s)
    return int(m.group(1)) if m else None


def lb_details(slug):
    """Note moyenne Letterboxd, nombre de notes et identifiant IMDb d'un film."""
    try:
        s = get(f"https://letterboxd.com/film/{slug}/", tries=2) or ""
    except Exception:
        return {}
    out = {}
    m = re.search(r'"ratingValue":([0-9.]+)', s)
    if m:
        out["lbRating"] = round(float(m.group(1)), 2)
    m = re.search(r'"ratingCount":(\d+)', s)
    if m:
        out["lbVotes"] = int(m.group(1))
    m = re.search(r"imdb\.com/title/(tt\d+)", s)
    if m:
        out["imdb"] = m.group(1)
    return out


def allocine_title(fid):
    """Titre français : AlloCiné partage les identifiants de films d'AdoroCinema."""
    try:
        s = get(f"https://www.allocine.fr/film/fichefilm_gen_cfilm={fid}.html", tries=2)
    except Exception:
        return None
    m = s and re.search(r'<meta property="og:title" content="([^"]+)"', s)
    if not m:
        return None
    t = html.unescape(m.group(1))
    return re.sub(r"\s*-\s*(film|série)?\s*\d{4}.*$|\s*-\s*AlloCiné$", "", t).strip() or None


def add_imdb_ratings(films):
    """Notes IMDb depuis le fichier public d'IMDb (datasets.imdbws.com)."""
    wanted = {f["imdb"]: f for f in films.values() if f.get("imdb")}
    if not wanted:
        return
    try:
        req = urllib.request.Request("https://datasets.imdbws.com/title.ratings.tsv.gz", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=120) as r, gzip.open(r, "rt") as fh:
            for line in fh:
                tid, _, rest = line.partition("\t")
                if tid in wanted:
                    rating, votes = rest.strip().split("\t")
                    wanted[tid]["imdbRating"] = float(rating)
                    wanted[tid]["imdbVotes"] = int(votes)
    except Exception as e:
        print(f"Notes IMDb indisponibles : {e}")


def wikidata_letterboxd(fids):
    """Slugs Letterboxd via Wikidata : les films y sont reliés à leur fiche AlloCiné
    (mêmes numéros qu'AdoroCinema) et à Letterboxd, TMDB ou IMDb."""
    if not fids:
        return {}
    query = """SELECT ?ac ?lb ?tmdb ?imdb WHERE {
      VALUES ?ac { %s }
      ?f wdt:P1265 ?ac.
      OPTIONAL { ?f wdt:P6127 ?lb. } OPTIONAL { ?f wdt:P4947 ?tmdb. } OPTIONAL { ?f wdt:P345 ?imdb. }
    }""" % " ".join(f'"{f}"' for f in fids)
    try:
        req = urllib.request.Request(
            "https://query.wikidata.org/sparql",
            data=urllib.parse.urlencode({"query": query}).encode(),
            headers={"User-Agent": "cine-rio/1.0 (https://github.com/coucano/cine-rio)", "Accept": "application/sparql-results+json"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            rows = json.load(r)["results"]["bindings"]
    except Exception as e:
        print(f"Wikidata indisponible : {e}")
        return {}
    out = {}
    for row in rows:
        fid = row["ac"]["value"]
        if fid in out:
            continue
        if "lb" in row:
            out[fid] = row["lb"]["value"]
            continue
        # sinon, Letterboxd redirige /tmdb/<id>/ et /imdb/<id>/ vers la fiche du film
        for kind in ("tmdb", "imdb"):
            if kind in row:
                slug = lb_redirect(f"https://letterboxd.com/{kind}/{row[kind]['value']}/")
                if slug:
                    out[fid] = slug
                    break
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def lb_redirect(url):
    try:
        urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30)
    except urllib.error.HTTPError as e:
        m = re.search(r"/film/([^/]+)/", e.headers.get("Location") or "")
        return m.group(1) if m else None
    except Exception:
        return None
    return None


def resolve_letterboxd(film):
    """Devine le slug Letterboxd d'un film à partir de son titre original et de son année."""
    years = [film.get("year")]
    if film.get("release"):
        years.append(int(film["release"][:4]))
    years = {y for y in years if y}
    for title in dict.fromkeys([film["original"], film["title"]]):
        base = lb_slugify(title)
        if not base:
            continue
        cands = [f"{base}-{y}" for y in sorted(years)] + [base]
        for c in cands:
            y = lb_year(c)
            if y and (not years or any(abs(y - yy) <= 1 for yy in years)):
                return c
    return None


def sanity_problem(data, old, force):
    """Raison de refuser le résultat (AdoroCinema en panne ou modifié), ou None s'il paraît normal.
    On compare au fichier précédent, sans compter ses séances déjà passées."""
    if force:
        return None
    if not data["shows"]:
        return "aucune séance trouvée"
    since = min(data["days"])
    old_shows = sum(1 for s in old.get("shows") or [] if s[2] >= since)
    old_th = len(old.get("theaters") or {})
    if old_shows >= 200 and len(data["shows"]) < old_shows / 2:
        return f"{len(data['shows'])} séances contre {old_shows} au dernier passage"
    if old_th >= 10 and len(data["theaters"]) < old_th / 2:
        return f"{len(data['theaters'])} cinémas contre {old_th} au dernier passage"
    return None


def add_results(results, tid, films, shows):
    """Ajoute les séances d'un cinéma pour un jour. Une séance ou un film mal formé
    est ignoré (et compté) au lieu de faire échouer tout le passage."""
    bad = 0
    for r in results or []:
        m = r.get("movie") if isinstance(r, dict) else None
        if not m or not m.get("internalId"):
            bad += 1
            continue
        fid = str(m["internalId"])
        try:
            if fid not in films:
                films[fid] = movie_info(m)
        except Exception:
            bad += 1
            continue
        for key, lst in (r.get("showtimes") or {}).items():
            for st in lst or []:
                try:
                    starts = st.get("startsAt") or ""
                    if len(starts) < 16:
                        bad += 1
                        continue
                    tags = st.get("tags") or []
                    extra = [p for p in (st.get("projection") or []) if p and p != "DIGITAL"]
                    if any("3D" in t for t in tags if t):
                        extra.append("3D")
                    shows.append([fid, tid, starts[:16], version_of(key, m), sorted(set(extra)), ingresso_session(st)])
                except Exception:
                    bad += 1
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit-theaters", type=int, default=0)
    ap.add_argument("--force", action="store_true", help="enregistrer même si le résultat paraît anormal")
    args = ap.parse_args()
    try:
        old = json.load(open(OUT))
    except Exception:
        old = {}

    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=-3))).date()  # heure de Rio
    days = [(today + dt.timedelta(days=i)).isoformat() for i in range(args.days)]

    theaters = {}
    for city_id, city, zone in CITIES:
        found = list_theaters(city_id)
        print(f"{city} : {len(found)} cinémas")
        for tid, t in found.items():
            if tid in theaters:
                continue
            t["city"] = city
            if zone:
                t["cityZone"] = zone
            t["bairro"], t["zone"] = area_of(t)
            t.pop("cityZone", None)
            theaters[tid] = t
    print(f"{len(theaters)} cinémas trouvés")
    tids = list(theaters)[: args.limit_theaters or None]

    films, shows, bad = {}, [], 0
    jobs = [(t, d) for t in tids for d in days]
    # 1er passage à 3 requêtes en parallèle (AdoroCinema répond « 429 » au-delà),
    # puis on reprend un par un, après une pause, ce qui a échoué
    failed = []
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(fetch_theater_day, t, d): (t, d) for t, d in jobs}
        for f in cf.as_completed(futs):
            tid, day = futs[f]
            try:
                bad += add_results(f.result(), tid, films, shows)
            except Exception as e:
                failed.append((tid, day))
                print(f"  échec {tid} {day}: {e}")
    if failed:
        print(f"{len(failed)} requêtes en échec, nouvel essai dans 30 s")
        time.sleep(30)
        still = []
        for tid, day in failed:
            try:
                bad += add_results(fetch_theater_day(tid, day), tid, films, shows)
            except Exception as e:
                still.append((tid, day))
                print(f"  échec définitif {tid} {day}: {e}")
            time.sleep(1)
        failed = still
    # ce qui échoue encore : on garde les séances du passage précédent pour ce cinéma et ce jour
    if failed:
        lost = set(failed)
        kept = [s for s in old.get("shows") or [] if (s[1], s[2][:10]) in lost]
        for s in kept:
            if s[0] not in films and s[0] in (old.get("films") or {}):
                films[s[0]] = old["films"][s[0]]
        shows.extend(s for s in kept if s[0] in films)
        print(f"{len(failed)} cinéma-jours repris du passage précédent ({len(kept)} séances)")
    if bad:
        print(f"{bad} séances sans film ou mal formées ignorées")

    # Correspondance Letterboxd, en cache d'une exécution à l'autre
    try:
        cache = json.load(open(LB_CACHE))
    except Exception:
        cache = {}
    # 1) corrections manuelles, 2) Wikidata (correspondance exacte), 3) devinette par le titre
    try:
        corrections = json.load(open(CORRECTIONS))
    except Exception:
        corrections = {}
    wiki = wikidata_letterboxd(list(films))
    print(f"Wikidata : {len(wiki)} films reconnus")
    for fid, slug in list(wiki.items()) + [(k, v) for k, v in corrections.items() if k in films]:
        cache[fid] = slug
        cache[f"{fid}:t"] = int(time.time())
    todo = [fid for fid in films if fid not in cache or (cache[fid] is None and cache.get(f"{fid}:t", 0) < time.time() - 3 * 86400)]
    print(f"{len(films)} films, {len(todo)} à chercher sur Letterboxd")
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for fid, slug in zip(todo, ex.map(lambda i: resolve_letterboxd(films[i]), todo)):
            cache[fid] = slug
            cache[f"{fid}:t"] = int(time.time())
    for fid, f in films.items():
        f["lb"] = cache.get(fid)

    # Notes Letterboxd (et identifiant IMDb), relues à chaque exécution
    with_lb = [f for f in films.values() if f["lb"]]
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for f, info in zip(with_lb, ex.map(lambda f: lb_details(f["lb"]), with_lb)):
            f.update(info)
    add_imdb_ratings(films)

    # Titres français, en cache (ils ne changent pas)
    try:
        fr_cache = json.load(open(FR_CACHE))
    except Exception:
        fr_cache = {}
    todo = [fid for fid in films if fid not in fr_cache]
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for fid, t in zip(todo, ex.map(allocine_title, todo)):
            if t:
                fr_cache[fid] = t
    for fid, f in films.items():
        if fr_cache.get(fid):
            f["fr"] = fr_cache[fid]
    with open(FR_CACHE, "w") as fh:
        json.dump(fr_cache, fh, ensure_ascii=False, indent=0, sort_keys=True)

    if old.get("theaters"):
        for tid in {s[1] for s in shows} - set(theaters):
            if tid in old["theaters"]:
                theaters[tid] = old["theaters"][tid]
                tids.append(tid)
    used = {s[1] for s in shows}
    shows.sort(key=lambda s: (s[2], s[1]))
    data = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "days": days,
        "theaters": {t: theaters[t] for t in tids if t in used},
        "films": films,
        "shows": shows,
    }
    problem = sanity_problem(data, old, args.force or bool(args.limit_theaters))
    if problem:
        print(f"ERREUR : {problem}. Séances non enregistrées (relancer avec --force si c'est normal).")
        sys.exit(1)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
    with open(LB_CACHE, "w") as fh:
        json.dump(cache, fh, ensure_ascii=False, indent=0, sort_keys=True)
    print(f"OK : {len(shows)} séances, {len(films)} films, {len(data['theaters'])} cinémas")


if __name__ == "__main__":
    main()
