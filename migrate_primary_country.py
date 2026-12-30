"""One-off normalization of the country field.

A film has one primary country: the first credit of the stored list. For
co-productions the stored order comes from TMDB production_countries, which is
not guaranteed to put the origin country first, so this script reorders the
list using TMDB origin_country[0]. It also fills missing original_language /
languages from TMDB so the language filter stays self-consistent.

The app exposes the first credit as the generated column country_primary;
reordering the list is therefore enough to change the primary country.

Run:  /Users/shanfu/cc/.venv/bin/python migrate_primary_country.py
"""
import ast
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(APP_DIR, "movies.db")

src = open(os.path.join(APP_DIR, "app.py"), encoding="utf-8").read()
COUNTRY_MAP_ZH = {}
COUNTRY_MATCH_ALIASES = {}
for node in ast.walk(ast.parse(src)):
    if isinstance(node, ast.Assign):
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id == "COUNTRY_MAP_ZH":
                COUNTRY_MAP_ZH = ast.literal_eval(node.value)
            if isinstance(tgt, ast.Name) and tgt.id == "COUNTRY_MATCH_ALIASES":
                COUNTRY_MATCH_ALIASES = ast.literal_eval(node.value)


def entity(name):
    v = (name or "").strip()
    for k in (v, v.title(), v.lower(), v.upper()):
        if k in COUNTRY_MAP_ZH:
            return COUNTRY_MAP_ZH[k]
    return v

def match_entity(name):
    e = entity(name)
    return COUNTRY_MATCH_ALIASES.get(e, e)


def tokens(country):
    return [p.strip() for p in re.split(r"[,/]", country or "") if p.strip()]


def load_key():
    if os.environ.get("TMDB_API_KEY"):
        return os.environ["TMDB_API_KEY"]
    for line in open(os.path.join(APP_DIR, ".env"), encoding="utf-8"):
        if line.startswith("TMDB_API_KEY="):
            return line.split("=", 1)[1].strip()
    return ""


KEY = load_key()
MISSING_LANG = {"", "none", "null", "unknown"}


def fetch(tmdb_id):
    for kind in ("movie", "tv"):
        for attempt in range(3):
            try:
                r = requests.get(
                    f"https://api.themoviedb.org/3/{kind}/{tmdb_id}",
                    params={"api_key": KEY, "language": "en-US"},
                    timeout=20,
                )
                if r.status_code == 200:
                    return r.json()
                if r.status_code == 404:
                    break
            except Exception:
                pass
            time.sleep(1 + attempt)
    return None


def plan(row):
    """Return (new_country, new_orig_lang, new_languages) or None if unchanged."""
    toks = tokens(row["country"])
    need_lang = (row["original_language"] or "").strip().lower() in MISSING_LANG
    if len(toks) == 1 and not need_lang:
        return None
    if not row["tmdb_id"]:
        return ("skip-no-tmdb", None, None)
    d = fetch(row["tmdb_id"])
    if not d:
        return ("skip-fetch-failed", None, None)

    new_country = row["country"]
    pc = d.get("production_countries") or []
    origin = (d.get("origin_country") or [])
    primary_name = None
    if origin:
        primary_name = next((c.get("name") for c in pc if c.get("iso_3166_1") == origin[0]), None)
    if not primary_name and pc:
        primary_name = pc[0].get("name")

    if not toks:
        if pc:
            ordered = [primary_name] + [c.get("name") for c in pc if c.get("name") != primary_name]
            new_country = ", ".join(n for n in ordered if n)
    elif primary_name:
        want = match_entity(primary_name)
        idx = next((i for i, t in enumerate(toks) if match_entity(t) == want), None)
        if idx is not None:
            toks = [toks[idx]] + toks[:idx] + toks[idx + 1:]
        else:
            # Stale credit list omits the origin country: put it first and keep
            # the existing credits as co-productions.
            toks = [primary_name] + [t for t in toks if match_entity(t) != want]
        new_country = ", ".join(toks)

    new_lang = row["original_language"]
    new_audio = row["languages"]
    if need_lang and d.get("original_language"):
        new_lang = d["original_language"]
        if not (row["languages"] or "").strip():
            spoken = d.get("spoken_languages") or []
            new_audio = ", ".join(s.get("english_name") for s in spoken if s.get("english_name")) or row["languages"]

    if new_country == row["country"] and new_lang == row["original_language"] and new_audio == row["languages"]:
        return None
    return (new_country, new_lang, new_audio)


def main():
    backup = f"/tmp/movies.db.pre-primary-{time.strftime('%Y%m%d-%H%M%S')}"
    src_conn = sqlite3.connect(DB)
    dst_conn = sqlite3.connect(backup)
    src_conn.backup(dst_conn)
    dst_conn.close()
    print(f"backup: {backup}")

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cols = [r[1] for r in conn.execute("PRAGMA table_xinfo(movies)")]
    if "country_primary" not in cols:
        norm = "REPLACE(REPLACE(REPLACE(REPLACE(country, ',', '/'), ' / ', '/'), '/ ', '/'), ' /', '/')"
        conn.execute(f"""
            ALTER TABLE movies ADD COLUMN country_primary TEXT
            GENERATED ALWAYS AS (TRIM(SUBSTR({norm} || '/', 1, INSTR({norm} || '/', '/') - 1))) VIRTUAL
        """)
        conn.commit()

    rows = [dict(r) for r in conn.execute(
        "SELECT id, title, country, original_language, languages, tmdb_id FROM movies")]
    targets = [r for r in rows
               if len(tokens(r["country"])) != 1
               or (r["original_language"] or "").strip().lower() in MISSING_LANG]
    print(f"rows to inspect: {len(targets)}")

    results = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = {pool.submit(plan, r): r for r in targets}
        for fut in as_completed(futs):
            results[futs[fut]["id"]] = fut.result()

    changed = skipped = healed = 0
    skip_reasons = {}
    for row in targets:
        res = results.get(row["id"])
        if res is None:
            continue
        if isinstance(res[0], str) and res[0].startswith("skip-"):
            skipped += 1
            skip_reasons[res[0]] = skip_reasons.get(res[0], 0) + 1
            print(f"  SKIP {row['id']} {row['title']}: {res[0]}")
            continue
        new_country, new_lang, new_audio = res
        conn.execute(
            "UPDATE movies SET country = ?, original_language = ?, languages = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (new_country, new_lang, new_audio, row["id"]),
        )
        changed += 1
        if new_lang != row["original_language"]:
            healed += 1
    conn.commit()
    conn.close()
    print(f"updated rows: {changed} | language healed: {healed} | skipped: {skipped} {skip_reasons}")


if __name__ == "__main__":
    sys.exit(main())
