"""Audit stored TMDB matches and repair the wrong ones.

Each row is compared with its TMDB entry on year, title (including alternative
and Chinese titles), original language, country, director and IMDb id. Rows
that disagree are re-searched on TMDB; the stored entry is replaced only when
a candidate scores clearly higher, so correct matches are left untouched.

Run:  /Users/shanfu/cc/.venv/bin/python audit_fix_matches.py
"""
import ast
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(APP_DIR, "movies.db")
COVERS = os.path.join(APP_DIR, "covers")
CACHE = "/tmp/tmdb_details_cache.json"
ZH_CHAIN = ("zh-CN", "zh-TW", "zh-HK", "zh-SG")
MISSING_LANG = {"", "none", "null", "unknown", "no language"}


def _load_maps():
    src = open(os.path.join(APP_DIR, "app.py"), encoding="utf-8").read()
    maps = {}
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id in (
                    "COUNTRY_MAP_ZH", "LANGUAGE_MAP_ZH", "COUNTRY_MATCH_ALIASES"
                ):
                    maps[tgt.id] = ast.literal_eval(node.value)
    return maps


MAPS = _load_maps()
COUNTRY_MAP_ZH = MAPS["COUNTRY_MAP_ZH"]
LANGUAGE_MAP_ZH = MAPS["LANGUAGE_MAP_ZH"]
COUNTRY_ALIASES = MAPS["COUNTRY_MATCH_ALIASES"]


def _entity(name, table):
    v = (name or "").strip()
    for k in (v, v.title(), v.lower(), v.upper()):
        if k in table:
            return table[k]
    return v


def country_entity(name):
    e = _entity(name, COUNTRY_MAP_ZH)
    return COUNTRY_ALIASES.get(e, e)


def lang_entity(name):
    return _entity(name, LANGUAGE_MAP_ZH).lower()


def contains_chinese(text):
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def norm(text):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (text or "").lower())


def title_sim(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 0
    if na == nb:
        return 100
    if na in nb or nb in na:
        return 80
    ta = set(re.findall(r"[a-z0-9]+", (a or "").lower()))
    tb = set(re.findall(r"[a-z0-9]+", (b or "").lower()))
    if ta and tb:
        return 60 * len(ta & tb) / max(len(ta), len(tb))
    return 0


def load_key():
    if os.environ.get("TMDB_API_KEY"):
        return os.environ["TMDB_API_KEY"]
    for line in open(os.path.join(APP_DIR, ".env"), encoding="utf-8"):
        if line.startswith("TMDB_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


KEY = load_key()
BASE = "https://api.themoviedb.org/3"


def get_json(path, **params):
    params["api_key"] = KEY
    for attempt in range(3):
        try:
            r = requests.get(f"{BASE}/{path}", params=params, timeout=20)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return None
        except Exception:
            pass
        time.sleep(1 + attempt)
    return None


APPEND = "alternative_titles,translations,credits,external_ids"


def fetch_entry(tmdb_id):
    """Movie details, falling back to the TV endpoint for legacy entries."""
    d = get_json(f"movie/{tmdb_id}", language="en-US", append_to_response=APPEND)
    if d:
        d["_kind"] = "movie"
        return d
    d = get_json(
        f"tv/{tmdb_id}",
        language="en-US",
        append_to_response="alternative_titles,translations,aggregate_credits,external_ids",
    )
    if d:
        d["_kind"] = "tv"
    return d


def fetch_zh(tmdb_id, kind):
    endpoint = "movie" if kind != "tv" else "tv"
    for lang in ZH_CHAIN:
        d = get_json(f"{endpoint}/{tmdb_id}", language=lang, append_to_response="credits")
        if d and contains_chinese(d.get("title") or d.get("name") or ""):
            return d
    return None


def entry_titles(d):
    titles = [d.get("title") or d.get("name"), d.get("original_title") or d.get("original_name")]
    titles += [t.get("title") or t.get("name") for t in (d.get("alternative_titles") or {}).get("titles", [])]
    for tr in (d.get("translations") or {}).get("translations", []):
        if tr.get("iso_639_1") == "zh":
            titles.append((tr.get("data") or {}).get("title"))
    return [t for t in titles if t]


def entry_directors(d):
    credits = d.get("credits") or d.get("aggregate_credits") or {}
    return [c.get("name") for c in credits.get("crew", []) if c.get("job") == "Director" and c.get("name")]


def entry_year(d):
    rd = d.get("release_date") or d.get("first_air_date") or ""
    try:
        return int(rd.split("-")[0]) if rd else None
    except ValueError:
        return None


def entry_countries(d):
    return [c.get("name") for c in (d.get("production_countries") or []) if c.get("name")]


def row_titles(row):
    return [row[k] for k in ("title", "original_title", "title_zh") if row[k]]


def score(row, d):
    """How well a TMDB entry matches the stored row (higher is better)."""
    s = 0.0
    y = entry_year(d)
    if row["year"] and y:
        diff = abs(int(row["year"]) - y)
        s += 60 if diff == 0 else 30 if diff == 1 else 0
    s += max((title_sim(a, b) for a in row_titles(row) for b in entry_titles(d)), default=0)
    if row["original_language"] and d.get("original_language"):
        if lang_entity(row["original_language"]) == lang_entity(d["original_language"]):
            s += 25
    db_countries = {country_entity(c) for c in re.split(r"[,/]", row["country"] or "") if c.strip()}
    if db_countries & {country_entity(c) for c in entry_countries(d)}:
        s += 15
    db_director = {t.lower() for t in re.split(r"[,/]", row["director"] or "") if t.strip()}
    if db_director and db_director & {n.lower() for n in entry_directors(d)}:
        s += 25
    tmdb_imdb = (d.get("external_ids") or {}).get("imdb_id")
    if row["imdb_id"] and tmdb_imdb and row["imdb_id"] == tmdb_imdb:
        s += 25
    return s


def flag_reasons(row, d):
    reasons = []
    tmdb_imdb = (d.get("external_ids") or {}).get("imdb_id")
    if row["imdb_id"] and tmdb_imdb and row["imdb_id"] != tmdb_imdb:
        reasons.append("imdb-conflict")
    y = entry_year(d)
    if row["year"] and y and abs(int(row["year"]) - y) > 1:
        reasons.append("year-mismatch")
    title = max((title_sim(a, b) for a in row_titles(row) for b in entry_titles(d)), default=0)
    if title < 60:
        reasons.append("title-mismatch")
    lang_ok = (not row["original_language"] or not d.get("original_language")
               or lang_entity(row["original_language"]) == lang_entity(d["original_language"]))
    db_countries = {country_entity(c) for c in re.split(r"[,/]", row["country"] or "") if c.strip()}
    country_ok = bool(db_countries & {country_entity(c) for c in entry_countries(d)})
    if not lang_ok and not country_ok:
        reasons.append("language-country-mismatch")
    db_director = {t.lower() for t in re.split(r"[,/]", row["director"] or "") if t.strip()}
    if db_director and entry_directors(d) and not (db_director & {n.lower() for n in entry_directors(d)}) and title < 80:
        reasons.append("director-mismatch")
    if row["runtime"] and d.get("runtime") and abs(int(row["runtime"]) - int(d["runtime"])) > 25 and title < 80:
        reasons.append("runtime-mismatch")
    return reasons


def search_candidates(row):
    queries = []
    if row["title_zh"]:
        queries.append((row["title_zh"], "zh-CN"))
    for q in (row["title"], row["original_title"]):
        if q and q not in [x[0] for x in queries]:
            queries.append((q, "en-US"))
    ids = []
    for q, lang in queries:
        params = {"query": q, "language": lang}
        if row["year"]:
            params["year"] = row["year"]
        d = get_json("search/movie", **params)
        for m in (d or {}).get("results", [])[:5]:
            if m.get("id") not in ids:
                ids.append(m.get("id"))
    return ids


def repair_verdict(row, current, best, current_score, best_score):
    """Replace a stored match only on hard evidence.

    The candidate must outscore the current entry by a clear margin, match a
    stored title exactly, be within one year, and agree with at least two of
    language / country / director. Stored IMDb ids are not used as an anchor:
    they can come from an earlier wrong match, and trusting them produced
    sequel and same-title mistakes.
    """
    if not best or str(best.get("id")) == str(row["tmdb_id"]):
        return None
    if best_score < current_score + 60:
        return None
    best_title = max((title_sim(a, b) for a in row_titles(row) for b in entry_titles(best)), default=0)
    if best_title < 95:
        return None
    year = entry_year(best)
    if not row["year"] or not year or abs(int(row["year"]) - year) > 1:
        return None

    votes = 0
    if (row["original_language"] and best.get("original_language")
            and lang_entity(row["original_language"]) == lang_entity(best["original_language"])):
        votes += 1
    db_countries = {country_entity(c) for c in re.split(r"[,/]", row["country"] or "") if c.strip()}
    if db_countries & {country_entity(c) for c in entry_countries(best)}:
        votes += 1
    db_director = {t.lower() for t in re.split(r"[,/]", row["director"] or "") if t.strip()}
    if db_director and db_director & {n.lower() for n in entry_directors(best)}:
        votes += 1
    return "score+title" if votes >= 2 else None


def fetch_wmdb(imdb_id):
    if not imdb_id:
        return None
    try:
        r = requests.get(
            "https://api.wmdb.tv/api/v1/movie",
            params={"id": imdb_id},
            timeout=(3, 5),
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, list) and data:
                return data[0]
    except Exception:
        pass
    return None


def download_poster(poster_path, movie_id):
    if not poster_path:
        return False
    source = f"https://image.tmdb.org/t/p/w500{poster_path}"
    fallback = f"https://wsrv.nl/?url={urllib.parse.quote(source, safe=':/')}"
    for url in (source, fallback):
        try:
            r = requests.get(url, timeout=(5, 20), headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and r.content:
                with open(os.path.join(COVERS, f"{movie_id}.jpg"), "wb") as f:
                    f.write(r.content)
                return True
        except Exception:
            continue
    return False


def order_countries(d):
    pc = d.get("production_countries") or []
    names = [c.get("name") for c in pc if c.get("name")]
    origin = d.get("origin_country") or []
    primary = next((c.get("name") for c in pc if c.get("iso_3166_1") == origin[0]), None) if origin else None
    if not primary and names:
        primary = names[0]
    if primary:
        names = [primary] + [n for n in names if country_entity(n) != country_entity(primary)]
    return names


def build_update(row, det_en, det_zh):
    zh = det_zh or {}
    countries = order_countries(det_en)
    country = ", ".join(countries)
    country = re.sub(r"(?<!中国)台湾", "中国台湾", country)
    country = re.sub(r"(?<!China )Taiwan", "China Taiwan Province", country)

    spoken = det_en.get("spoken_languages") or []
    languages = ", ".join(s.get("english_name") for s in spoken if s.get("english_name"))

    title_zh = zh.get("title") or zh.get("name") or ""
    if not contains_chinese(title_zh):
        title_zh = row["title_zh"] or ""
    director_zh = ", ".join(entry_directors(zh)) if zh else ""
    actors_zh = ", ".join(
        c.get("name") for c in ((zh.get("credits") or {}).get("cast") or [])[:15] if c.get("name")
    ) if zh else ""
    plot_zh = zh.get("overview") or ""
    if not contains_chinese(director_zh):
        director_zh = ""
    if not contains_chinese(actors_zh):
        actors_zh = ""
    if not contains_chinese(plot_zh):
        plot_zh = ""

    imdb_id = (det_en.get("external_ids") or {}).get("imdb_id") or row["imdb_id"]
    wmdb = fetch_wmdb(imdb_id)
    douban_id = wmdb.get("doubanId") if wmdb else row["douban_id"]
    douban_rating = wmdb.get("doubanRating") if wmdb else row["douban_rating"]
    imdb_rating = (wmdb.get("imdbRating") if wmdb else None) or det_en.get("vote_average")

    return {
        "tmdb_id": str(det_en.get("id")),
        "imdb_id": imdb_id,
        "title": det_en.get("title") or det_en.get("name") or row["title"],
        "original_title": det_en.get("original_title") or det_en.get("original_name") or row["original_title"],
        "title_zh": title_zh,
        "year": entry_year(det_en) or row["year"],
        "runtime": det_en.get("runtime") or row["runtime"],
        "genres": ", ".join(g.get("name") for g in (det_en.get("genres") or []) if g.get("name")),
        "director": ", ".join(entry_directors(det_en)),
        "actors": ", ".join(
            c.get("name") for c in ((det_en.get("credits") or {}).get("cast") or [])[:15] if c.get("name")
        ),
        "plot": det_en.get("overview") or "",
        "plot_zh": plot_zh,
        "director_zh": director_zh,
        "actors_zh": actors_zh,
        "country": country,
        "original_language": det_en.get("original_language") or row["original_language"],
        "languages": languages or row["languages"],
        "imdb_rating": imdb_rating,
        "douban_id": douban_id,
        "douban_rating": douban_rating,
    }


def main():
    backup = f"/tmp/movies.db.pre-audit-{time.strftime('%Y%m%d-%H%M%S')}"
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    dst.close()
    src.close()
    print(f"backup: {backup}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT id, title, original_title, title_zh, year, runtime, original_language, "
        "languages, country, director, imdb_id, tmdb_id, douban_id, douban_rating "
        "FROM movies WHERE tmdb_id IS NOT NULL AND tmdb_id != ''")]
    print(f"rows with tmdb_id: {len(rows)}")

    details = {}
    if os.path.exists(CACHE):
        try:
            details = json.load(open(CACHE, encoding="utf-8"))
            print(f"cached entries: {len(details)}")
        except Exception:
            details = {}
    flagged = {}
    with ThreadPoolExecutor(max_workers=16) as pool:
        futs = {pool.submit(fetch_entry, r["tmdb_id"]): r for r in rows
                if str(r["tmdb_id"]) not in details}
        for row in rows:
            cached = details.get(str(row["tmdb_id"]))
            if cached:
                reasons = flag_reasons(row, cached)
                if reasons:
                    flagged[row["id"]] = reasons
        for fut in as_completed(futs):
            row = futs[fut]
            d = fut.result()
            if not d:
                continue
            details[row["tmdb_id"]] = d
            reasons = flag_reasons(row, d)
            if reasons:
                flagged[row["id"]] = reasons
    json.dump(details, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"flagged: {len(flagged)}")
    for mid, reasons in sorted(flagged.items())[:40]:
        row = next(r for r in rows if r["id"] == mid)
        print(f"  {mid} {row['title_zh'] or row['title']}: {','.join(reasons)}")

    def evaluate(mid):
        row = next(r for r in rows if r["id"] == mid)
        current = details.get(row["tmdb_id"])
        best, best_score = None, -1
        for cid in search_candidates(row):
            d = details.get(str(cid)) or fetch_entry(cid)
            if not d:
                continue
            details[str(cid)] = d
            s = score(row, d)
            if s > best_score:
                best, best_score = d, s
        return row, current, best, best_score, repair_verdict(
            row, current, best, score(row, current) if current else 0, best_score
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        evaluated = list(pool.map(evaluate, sorted(flagged)))

    repairs = []
    for row, current, best, best_score, verdict in evaluated:
        mid = row["id"]
        if not verdict:
            if best and str(best.get("id")) != str(row["tmdb_id"]):
                print(f"  keep {mid} {row['title_zh'] or row['title']}: "
                      f"best {best.get('title')} ({best_score:.0f}) not enough evidence")
            continue
        det_zh = fetch_zh(best.get("id"), best.get("_kind"))
        updates = build_update(row, best, det_zh)
        poster = (det_zh or {}).get("poster_path") or best.get("poster_path")
        if poster:
            download_poster(poster, mid)
        sets = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(
            f"UPDATE movies SET {sets}, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            list(updates.values()) + [mid],
        )
        repairs.append({
            "id": mid,
            "title": row["title_zh"] or row["title"],
            "old_tmdb": row["tmdb_id"],
            "new_tmdb": updates["tmdb_id"],
            "new_title_zh": updates["title_zh"],
            "year": updates["year"],
            "reasons": flagged[mid],
            "verdict": verdict,
        })
        print(f"  FIXED {mid} {row['title_zh'] or row['title']}: "
              f"tmdb {row['tmdb_id']} -> {updates['tmdb_id']} "
              f"({updates['title_zh']}, {updates['year']}, {verdict})")
    conn.commit()
    conn.close()
    json.dump(details, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)

    report = os.path.join(APP_DIR, "audit_fix_report.json")
    with open(report, "w", encoding="utf-8") as f:
        json.dump({"flagged": len(flagged), "repairs": repairs}, f, ensure_ascii=False, indent=2)
    print(f"repairs: {len(repairs)} | report: {report}")


if __name__ == "__main__":
    sys.exit(main())
