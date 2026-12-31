"""Fill the review sheet's manual-opinion column with the rating rule.

Rows the reviewer already answered are left untouched. For the rest, the two
sides (currently linked TMDB entry vs the candidate entry) are compared:

1. the year parsed from the physical filename decides first, because a file
   from 1994 cannot be the 2019 entry no matter how it is rated;
2. when the filename year matches both entries (or is absent), the higher
   TMDB rating wins if either side is above 7;
3. otherwise the comparison is written into the explanation column and the
   opinion stays empty.

Ratings come from TMDB vote_average. The IMDb source used by the app
(api.wmdb.tv) currently rejects requests with HTTP 429, so both sides are
scored on the same TMDB scale instead of mixing sources.

Run:  /Users/shanfu/cc/.venv/bin/python apply_review_rule.py
"""
import csv
import json
import os
import re
import sqlite3
import sys

import openpyxl

import audit_fix_matches as a

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(APP_DIR, "movies.db")
CACHE = "/tmp/tmdb_details_cache.json"
XLSX = "/Users/shanfu/Desktop/audit_review_list.xlsx"
OUT_XLSX = "/tmp/audit_review_list_updated.xlsx"
OUT_CSV = os.path.join(APP_DIR, "audit_review_list.csv")

details = json.load(open(CACHE, encoding="utf-8"))


def entry_for(tmdb_id):
    key = str(tmdb_id)
    if key not in details:
        d = a.fetch_entry(tmdb_id)
        if d:
            details[key] = d
    return details.get(key)


def side_rating(tmdb_id):
    d = entry_for(tmdb_id)
    if not d:
        return None, None
    vote = d.get("vote_average")
    return (d.get("external_ids") or {}).get("imdb_id"), (float(vote) if vote else None)


def fmt(value):
    return f"{value:.1f}" if isinstance(value, float) else "未知"


def parse_file_year(filename):
    """Year from a release filename: bracketed/dotted first, else the last
    standalone four-digit year (so "Zahrada 1995 (The Garden)" still works)."""
    text = filename or ""
    m = re.search(r"[\[\(\.]((?:19|20)\d{2})[\]\)\.]", text)
    if m:
        return m.group(1)
    years = re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text)
    return years[-1] if years else None


def main():
    wb = openpyxl.load_workbook(XLSX)
    ws = wb.active
    header = [c.value for c in ws[1]]
    idx = {h: i for i, h in enumerate(header)}
    opinion_col = idx["人工审核意见"] + 1
    note_col = idx["说明"] + 1
    candidate_col = idx["候选条目"] + 1
    verdict_col = idx["判断"] + 1

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    decided = skipped = low = 0
    for row in ws.iter_rows(min_row=2):
        if row[opinion_col - 1].value not in (None, ""):
            continue
        movie_id = row[idx["id"]].value
        file_year = parse_file_year(row[idx["文件名"]].value) if "文件名" in idx else None
        if not file_year and "文件名年份" in idx:
            file_year = row[idx["文件名年份"]].value
        db_year = row[idx["年份"]].value
        db_row = conn.execute(
            "select tmdb_id from movies where id = ?", (movie_id,)
        ).fetchone()
        if not db_row:
            continue
        current_tid = db_row["tmdb_id"]
        verdict = row[verdict_col - 1].value or ""
        candidate_text = row[candidate_col - 1].value or ""
        cand_match = re.match(r"(\d+)", candidate_text)
        candidate_tid = cand_match.group(1) if cand_match else None

        if verdict.startswith("库中字段旧"):
            row[opinion_col - 1].value = "同意建议"
            decided += 1
            continue
        if not candidate_tid or str(candidate_tid) == str(current_tid):
            row[note_col - 1].value = (row[note_col - 1].value or "") + " 没有可对比的候选条目，未按评分判断。"
            skipped += 1
            continue

        _cur_imdb, cur_rating = side_rating(current_tid)
        _cand_imdb, cand_rating = side_rating(candidate_tid)
        cur_d, cand_d = entry_for(current_tid), entry_for(candidate_tid)
        cur_label = f"{current_tid}《{(cur_d or {}).get('title') or (cur_d or {}).get('name') or '?'}》"
        cand_label = f"{candidate_tid}《{(cand_d or {}).get('title') or (cand_d or {}).get('name') or '?'}》"
        comparison = (f"TMDB 评分：当前条目 {fmt(cur_rating)}，候选 {fmt(cand_rating)}。")

        cur_year = a.entry_year(cur_d) if cur_d else None
        cand_year = a.entry_year(cand_d) if cand_d else None
        # Only the filename year is a hard constraint: the stored year can be
        # part of the corrupted metadata (several rows carry a wrong year).
        target_year = None
        try:
            if file_year:
                target_year = int(file_year)
        except (TypeError, ValueError):
            target_year = None

        def year_ok(year):
            return bool(target_year and year and abs(int(target_year) - int(year)) <= 1)

        cur_year_ok, cand_year_ok = year_ok(cur_year), year_ok(cand_year)
        note = row[note_col - 1].value or ""

        if file_year and str(file_year) != str(db_year):
            note += f" 文件名年份 {file_year} 与库中 {db_year} 不一致，库中年份建议一并修正。"

        if target_year and cur_year_ok != cand_year_ok:
            if cand_year_ok:
                row[opinion_col - 1].value = f"按年份改用候选（文件名年份 {file_year or db_year}）"
            else:
                row[opinion_col - 1].value = f"按年份保留当前条目（文件名年份 {file_year or db_year}）"
            note += f" {comparison}"
            decided += 1
        elif cur_rating is not None and cand_rating is not None and cur_rating != cand_rating \
                and max(cur_rating, cand_rating) > 7:
            if cand_rating > cur_rating:
                row[opinion_col - 1].value = f"按评分改用候选（TMDB {fmt(cand_rating)} 高于当前 {fmt(cur_rating)}）"
            else:
                row[opinion_col - 1].value = f"按评分保留当前条目（TMDB {fmt(cur_rating)} 高于候选 {fmt(cand_rating)}）"
            note += f" {comparison}"
            decided += 1
        else:
            note += (f" {comparison}两边评分相同、均不高于 7 或无法获取，暂不自动判断。")
            low += 1
        row[note_col - 1].value = note

    conn.close()
    wb.save(OUT_XLSX)
    json.dump(details, open(CACHE, "w", encoding="utf-8"), ensure_ascii=False)

    with open(OUT_CSV, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        for row in ws.iter_rows(min_row=2, values_only=True):
            w.writerow(["" if v is None else v for v in row])
    print(f"decided: {decided} | both below 7: {low} | no candidate/rating: {skipped}")
    print(f"xlsx: {OUT_XLSX} | csv: {OUT_CSV}")


if __name__ == "__main__":
    sys.exit(main())
