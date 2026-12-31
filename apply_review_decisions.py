"""Apply the reviewer's decisions from audit_review_list.xlsx to the database.

Every row's 人工审核意见 is translated into one action:

- switch: re-match the row to a TMDB entry (candidate id, or the entry behind
  an IMDb link) and refresh metadata + poster from it;
- refresh: keep the linked entry but overwrite the stored fields from it;
- keep: leave the row untouched.

Run dry first (default), then with --apply. A database backup is written before
any change.
"""
import json
import os
import re
import sqlite3
import sys
import time

import openpyxl

import audit_fix_matches as a

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(APP_DIR, "movies.db")
CACHE = "/tmp/tmdb_details_cache.json"
XLSX = "/Users/shanfu/Desktop/audit_review_list.xlsx"

details = json.load(open(CACHE, encoding="utf-8"))


def entry(tmdb_id):
    key = str(tmdb_id)
    if key not in details:
        d = a.fetch_entry(tmdb_id)
        if d:
            details[key] = d
    return details.get(key)


def resolve_imdb(imdb_id):
    d = a.get_json(f"find/{imdb_id}", external_source="imdb_id")
    for key in ("movie_results", "tv_results"):
        for item in (d or {}).get(key) or []:
            return str(item["id"])
    return None


def year_of(text):
    m = re.search(r"(19|20)\d{2}", text or "")
    return int(m.group(0)) if m else None


def _norm(text):
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", (text or "").lower())


def switch_is_safe(db_row, target, filename):
    """A switch needs the candidate's name in the filename or equal to a stored
    title; matching only the year is not enough (same-year remakes exist)."""
    titles = a.entry_titles(target)
    fn = _norm(filename)
    if fn:
        for t in titles:
            nt = _norm(t)
            if nt and nt in fn:
                return True
    stored = {_norm(db_row["title"]), _norm(db_row["title_zh"]), _norm(db_row["original_title"])}
    return any(_norm(t) in stored for t in titles if _norm(t))


def parse_action(opinion, advice, candidate_text, current_id):
    """Return (action, target_tmdb_id_or_None, note)."""
    opinion = (opinion or "").strip()
    advice = advice or ""
    cand_match = re.match(r"(\d+)", candidate_text or "")
    candidate_id = cand_match.group(1) if cand_match else None

    if "应该是一个" in opinion or "以库中的为准" in opinion or opinion.startswith("按库中"):
        return "keep", None, "同一部片或以库中为准"

    imdb = re.search(r"(tt\d{7,8})", opinion)
    if imdb:
        target = resolve_imdb(imdb.group(1))
        return ("switch", target, f"IMDb {imdb.group(1)}") if target else ("keep", None, "IMDb 无法解析")

    if opinion.startswith("同意建议"):
        opinion = advice

    if "改用候选" in opinion:
        m = re.search(r"改用候选\s*(\d+)", opinion)
        target = m.group(1) if m else candidate_id
        return ("switch", target, "改用候选") if target else ("keep", None, "未找到候选编号")

    if "保留当前条目" in opinion:
        return "refresh", None, "保留当前条目并刷新字段"

    target_year = year_of(opinion)
    if target_year and re.search(r"应|按", opinion):
        cur = entry(current_id)
        cand = entry(candidate_id) if candidate_id else None
        if cur and a.entry_year(cur) == target_year:
            return "refresh", None, f"当前条目即 {target_year} 年"
        if cand and a.entry_year(cand) == target_year:
            return "switch", candidate_id, f"候选为 {target_year} 年"
        return "search-year", target_year, f"需搜索 {target_year} 年条目"

    return "keep", None, "未识别的意见，保持不动"


def main():
    apply = "--apply" in sys.argv
    wb = openpyxl.load_workbook(XLSX)
    ws = wb.active
    header = [c.value for c in ws[1]]
    idx = {h: i for i, h in enumerate(header)}
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    plan = []
    for row in ws.iter_rows(min_row=2):
        movie_id = row[idx["id"]].value
        opinion = row[idx["人工审核意见"]].value
        if not opinion:
            continue
        db_row = dict(conn.execute(
            "select id, title, original_title, title_zh, year, runtime, original_language, "
            "languages, country, director, imdb_id, tmdb_id, douban_id, douban_rating "
            "from movies where id = ?", (movie_id,)).fetchone())
        action, target, note = parse_action(
            opinion, row[idx["建议操作"]].value, row[idx["候选条目"]].value, db_row["tmdb_id"])
        plan.append((db_row, action, target, note, row[idx["文件名"]].value or ""))

    from collections import Counter
    print("actions:", Counter(p[1] for p in plan))
    for db_row, action, target, note, filename in plan:
        if action != "keep":
            safe = ""
            if action == "switch":
                det = entry(target) if target else None
                safe = "" if det and switch_is_safe(db_row, det, filename) else "  [UNSAFE]"
            print(f"  {db_row['id']:>5} {db_row['title_zh'] or db_row['title']:<16} "
                  f"{action:<11} {target or '-':<9} {note}{safe}")

    if not apply:
        print("dry run only; pass --apply to write")
        return

    backup = f"/tmp/movies.db.pre-decisions-{time.strftime('%Y%m%d-%H%M%S')}"
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(backup)
    src.backup(dst)
    dst.close()
    src.close()
    print(f"backup: {backup}")

    switched = refreshed = 0
    for db_row, action, target, note, filename in plan:
        if action == "keep":
            continue
        if action == "search-year":
            d = a.get_json("search/movie", query=db_row["title_zh"] or db_row["title"],
                           year=target, language="zh-CN")
            results = (d or {}).get("results") or []
            if not results:
                print(f"  skip {db_row['id']}: no entry for {target}")
                continue
            target = str(results[0]["id"])
            action = "switch"
        tmdb_id = target if action == "switch" else db_row["tmdb_id"]
        det_en = entry(tmdb_id)
        if not det_en:
            print(f"  skip {db_row['id']}: entry {tmdb_id} unavailable")
            continue
        if action == "switch" and not switch_is_safe(
                db_row, det_en, filename):
            print(f"  skip {db_row['id']} {db_row['title_zh'] or db_row['title']}: "
                  f"candidate {tmdb_id} name not in filename/stored titles")
            continue
        det_zh = a.fetch_zh(tmdb_id, det_en.get("_kind"))
        updates = a.build_update(db_row, det_en, det_zh)
        poster = (det_zh or {}).get("poster_path") or det_en.get("poster_path")
        if poster:
            a.download_poster(poster, db_row["id"])
        sets = ", ".join(f"{k} = ?" for k in updates)
        conn.execute(f"update movies set {sets}, updated_at = CURRENT_TIMESTAMP where id = ?",
                     list(updates.values()) + [db_row["id"]])
        if action == "switch":
            switched += 1
        else:
            refreshed += 1
    conn.commit()
    conn.close()
    json.dump(details, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)
    print(f"switched: {switched} | refreshed: {refreshed}")


if __name__ == "__main__":
    main()
