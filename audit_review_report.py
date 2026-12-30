"""Human-readable review sheet for suspicious TMDB matches.

For every row that still disagrees with its TMDB entry, this lists each
conflict as "field: stored value vs entry value", the best alternative found by
search, and what the reviewer has to decide. Nothing is written to the
database.

Run:  /Users/shanfu/cc/.venv/bin/python audit_review_report.py
"""
import csv
import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import audit_fix_matches as a

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(APP_DIR, "movies.db")
CACHE = "/tmp/tmdb_details_cache.json"
OUT = os.path.join(APP_DIR, "audit_review_list.csv")


def describe_conflicts(row, d):
    """One (field, stored value, entry value) tuple per disagreement."""
    out = []
    year = a.entry_year(d)
    if row["year"] and year and abs(int(row["year"]) - year) > 1:
        out.append(("年份", str(row["year"]), str(year)))

    entry_imdb = (d.get("external_ids") or {}).get("imdb_id")
    if row["imdb_id"] and entry_imdb and row["imdb_id"] != entry_imdb:
        out.append(("IMDb编号", row["imdb_id"], entry_imdb))

    title_score = max(
        (a.title_sim(x, y) for x in a.row_titles(row) for y in a.entry_titles(d)), default=0
    )
    if title_score < 60:
        out.append(("片名", row["title_zh"] or row["title"], d.get("title") or d.get("name") or ""))

    if (row["original_language"] and d.get("original_language")
            and a.lang_entity(row["original_language"]) != a.lang_entity(d["original_language"])):
        out.append(("语言", row["original_language"], d["original_language"]))

    stored_countries = {a.country_entity(c) for c in re.split(r"[,/]", row["country"] or "") if c.strip()}
    entry_countries = {a.country_entity(c) for c in a.entry_countries(d)}
    if stored_countries and entry_countries and not (stored_countries & entry_countries):
        out.append(("国别", row["country"], ", ".join(a.entry_countries(d)) or "无"))

    stored_directors = {t.lower() for t in re.split(r"[,/]", row["director"] or "") if t.strip()}
    if stored_directors and a.entry_directors(d) and not (
            stored_directors & {n.lower() for n in a.entry_directors(d)}):
        out.append(("导演", row["director"], ", ".join(a.entry_directors(d))))

    if row["runtime"] and d.get("runtime") and abs(int(row["runtime"]) - int(d["runtime"])) > 25:
        out.append(("片长", f"{row['runtime']}分钟", f"{d['runtime']}分钟"))
    return out


def find_candidate(row, details):
    """Best alternative entry for the row, with its score."""
    best, best_score = None, -1
    for cid in a.search_candidates(row):
        d = details.get(str(cid)) or a.fetch_entry(cid)
        if not d:
            continue
        details[str(cid)] = d
        s = a.score(row, d)
        if s > best_score:
            best, best_score = d, s
    return best, best_score


def suggestion(row, current, best, best_score, file_year=None):
    if not best or str(best.get("id")) == str(row["tmdb_id"]):
        advice = "未找到更优候选，请人工确认库中信息或当前条目"
    else:
        current_score = a.score(row, current) if current else 0
        best_title = max(
            (a.title_sim(x, y) for x in a.row_titles(row) for y in a.entry_titles(best)), default=0
        )
        year = a.entry_year(best)
        year_ok = bool(row["year"] and year and abs(int(row["year"]) - year) <= 1)
        label = f"{best.get('id')}《{best.get('title') or best.get('name')}》({year})"
        if best_score >= current_score + 60 and best_title >= 95 and year_ok:
            advice = f"疑似当前条目匹配错，建议改用候选 {label}"
        elif best_score > current_score:
            advice = f"候选 {label} 可能更合适，请对比后确认"
        else:
            advice = f"未找到更优候选（最佳 {label}），请人工确认"
    if file_year and row["year"] and str(file_year) != str(row["year"]):
        advice += f"；注意文件名年份为 {file_year}，与库中 {row['year']} 不一致，先确认影片本身是哪一部"
    return advice


def main():
    details = json.load(open(CACHE, encoding="utf-8"))
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT id, title, original_title, title_zh, year, runtime, original_language, "
        "languages, country, director, imdb_id, tmdb_id, physical_path_mac, physical_path "
        "FROM movies WHERE tmdb_id IS NOT NULL AND tmdb_id != ''")]
    conn.close()

    flagged = []
    for row in rows:
        d = details.get(str(row["tmdb_id"]))
        if d and a.flag_reasons(row, d):
            flagged.append((row, d))
    print(f"rows to review: {len(flagged)}")

    def work(item):
        row, d = item
        best, best_score = find_candidate(row, details)
        return row, d, best, best_score

    with ThreadPoolExecutor(max_workers=8) as pool:
        evaluated = list(pool.map(work, flagged))

    with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["id", "中文名", "英文名", "年份", "文件名", "文件名年份", "当前TMDB条目",
                    "冲突字段", "库中值", "条目值", "候选条目", "建议操作"])
        for row, d, best, best_score in evaluated:
            filename = os.path.basename(
                (row["physical_path_mac"] or row["physical_path"] or "").replace("\\", "/")
            ) or "无"
            file_year_match = re.search(r"[\[\(\.]((?:19|20)\d{2})[\]\)\.]", filename)
            file_year = file_year_match.group(1) if file_year_match else ""
            current_label = f"{d.get('title') or d.get('name')} ({d.get('id')}, {a.entry_year(d)})"
            conflicts = describe_conflicts(row, d)
            advice = suggestion(row, d, best, best_score, file_year)
            candidate_label = ""
            if best and str(best.get("id")) != str(row["tmdb_id"]):
                candidate_label = (f"{best.get('id')}《{best.get('title') or best.get('name')}》"
                                   f"({a.entry_year(best)})")
            for field, stored, entry in conflicts:
                w.writerow([row["id"], row["title_zh"] or row["title"], row["title"], row["year"],
                            filename, file_year, current_label, field, stored, entry,
                            candidate_label, advice])
    print(f"written: {OUT}")


if __name__ == "__main__":
    main()
