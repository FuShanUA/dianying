"""Human-readable review sheet for suspicious TMDB matches.

For every row that still disagrees with its TMDB entry, this lists each
conflict as "field: stored value vs entry value", the best alternative found by
search, and what the reviewer has to decide. Nothing is written to the
database.

Candidate search needs network access; without it the sheet still lists every
conflict but leaves the candidate column empty.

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


def verdict_and_advice(row, current, best, best_score, file_year=None):
    """Decide which side is wrong and say it in plain language."""
    current_score = a.score(row, current) if current else 0
    current_title = (current.get("title") or current.get("name") or "") if current else ""
    current_year = a.entry_year(current) if current else None
    current_title_score = max(
        (a.title_sim(x, y) for x in a.row_titles(row) for y in a.entry_titles(current)), default=0
    ) if current else 0
    current_year_ok = bool(row["year"] and current_year and abs(int(row["year"]) - current_year) <= 1)

    best_title = (best.get("title") or best.get("name") or "") if best else ""
    best_year = a.entry_year(best) if best else None
    best_title_score = max(
        (a.title_sim(x, y) for x in a.row_titles(row) for y in a.entry_titles(best)), default=0
    ) if best else 0
    best_year_ok = bool(row["year"] and best_year and abs(int(row["year"]) - best_year) <= 1)
    best_label = f"{best.get('id')}《{best_title}》({best_year})" if best else ""

    if (best and str(best.get("id")) != str(row["tmdb_id"])
            and best_score >= current_score + 60 and best_title_score >= 95 and best_year_ok):
        verdict = "TMDB条目错，库中信息正确"
        advice = f"改用候选 {best_label}"
        note = (f"库中记录的是《{row['title_zh'] or row['title']}》({row['year']})，"
                f"但当前关联的条目是《{current_title}》({current_year})，不是同一部片；"
                f"候选条目与库中的片名、年份一致。")
    elif current_title_score >= 95 and current_year_ok:
        verdict = "库中字段旧，TMDB条目正确"
        advice = "保留当前条目，按条目值更新库中字段"
        note = (f"当前关联条目《{current_title}》({current_year}) 与库中的片名、年份一致，"
                f"冲突的是语言、国别、导演等字段，库中记录较旧。")
    else:
        verdict = "需人工确认"
        advice = "请对照文件名确认后告知处理方式"
        note = "库中信息与当前条目部分一致、部分冲突，搜索也没有找到明显更优的候选。"

    if file_year and row["year"] and str(file_year) != str(row["year"]):
        note += f" 另外文件名年份为 {file_year}，与库中 {row['year']} 不一致，先确认影片本身是哪一部。"
    return verdict, advice, note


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
        w.writerow(["id", "中文名", "英文名", "年份", "文件名", "文件名年份",
                    "当前关联的TMDB条目", "冲突概要（库中 / 条目）", "判断", "建议操作",
                    "说明", "候选条目"])
        for row, d, best, best_score in evaluated:
            filename = os.path.basename(
                (row["physical_path_mac"] or row["physical_path"] or "").replace("\\", "/")
            ) or "无"
            file_year_match = re.search(r"[\[\(\.]((?:19|20)\d{2})[\]\)\.]", filename)
            file_year = file_year_match.group(1) if file_year_match else ""
            current_label = f"{d.get('title') or d.get('name')} ({d.get('id')}, {a.entry_year(d)})"
            conflicts = describe_conflicts(row, d)
            summary = "\n".join(
                f"{field}：库中 {stored} / 条目 {entry}" for field, stored, entry in conflicts
            )
            verdict, advice, note = verdict_and_advice(row, d, best, best_score, file_year)
            if any(field == "IMDb编号" for field, _, _ in conflicts) and verdict.startswith("TMDB条目错"):
                note += " 条目值里的 IMDb 编号属于错配的那部片，不是本片的。"
            candidate_label = ""
            if best and str(best.get("id")) != str(row["tmdb_id"]):
                candidate_label = (f"{best.get('id')}《{best.get('title') or best.get('name')}》"
                                   f"({a.entry_year(best)})")
            w.writerow([row["id"], row["title_zh"] or row["title"], row["title"], row["year"],
                        filename, file_year, current_label, summary, verdict, advice, note,
                        candidate_label])
    print(f"written: {OUT}")


if __name__ == "__main__":
    main()
