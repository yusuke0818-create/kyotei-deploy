import argparse
import asyncio
import json
import os
import re
import ssl
import unicodedata
from datetime import date, datetime, timedelta
from typing import Optional

import aiohttp
import certifi
import pandas as pd
from bs4 import BeautifulSoup

from constants import GRADE_MAP, NIGHT_VENUES

# Boatrace Open API v1：1日1ファイルに出走表・直前情報・結果が入っている（非公式・認証不要）
# 本体は前年1月1日以降、それより前は api-archive にある（JSON の形は同じ）
OPEN_API_URL = "https://boatraceopenapi.github.io/{repo}/v1/{year}/{date_str}.json"
API_GRADE_MAP = {1: 4, 2: 3, 3: 2, 4: 1}  # rank_number（1=A1〜4=B2）→ GRADE_MAP と同じ数値
# 1日分のデータで、値が入っている割合の下限。下回る日は取り込まずに止まる
MIN_FILL_RATE = {
    "racer_grade_num": 0.98, "win_rate": 0.98, "local_win_rate": 0.98,
    "national_2rate": 0.98, "local_2rate": 0.98, "motor_rate": 0.98,
    "st_avg": 0.85, "exhibition_time": 0.90, "exhibition_st": 0.90, "tilt": 0.90,
}
# 以下の boatrace.jp のページは --fallback でだけ使う（2026年11月から 403 で拒否されている）
ENTRY_URL = "https://www.boatrace.jp/owpc/pc/race/racelist?rno={race_no}&jcd={venue_code}&hd={date_str}"
BEFORE_URL = "https://www.boatrace.jp/owpc/pc/race/beforeinfo?rno={race_no}&jcd={venue_code}&hd={date_str}"
RESULT_URL = "https://www.boatrace.jp/owpc/pc/race/raceresult?rno={race_no}&jcd={venue_code}&hd={date_str}"
INDEX_URL = "https://www.boatrace.jp/owpc/pc/race/index?hd={date_str}"
HEADERS = {"User-Agent": "kyotei-yosou-tool/1.0 (contact: yusuke0818@gmail.com)"}

TRAINING_CSV = "data/training_data.csv"
STATE_FILE = "data/collection_state.json"
FALLBACK_CSV = "data/fallback_data.csv"
FALLBACK_STATE_FILE = "data/fallback_state.json"
FALLBACK_BOUNDARY = date(2025, 7, 14)
FALLBACK_OLDEST = date(2016, 1, 1)
ROLLING_DAYS = 730
MAX_CONCURRENCY = 10
SLEEP_SEC = 0.5


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def _is_night_race(venue_code: str, race_no: int) -> int:
    return 1 if venue_code in NIGHT_VENUES and race_no >= 9 else 0


async def _fetch_json(session: aiohttp.ClientSession, url: str) -> Optional[dict]:
    try:
        async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status == 200:
                return await resp.json(content_type=None)
            return None
    except Exception as e:
        print(f"[WARN] JSON fetch failed: {url} -> {e}")
        return None


async def _fetch_html(
    session: aiohttp.ClientSession, url: str, semaphore: asyncio.Semaphore
) -> Optional[str]:
    async with semaphore:
        await asyncio.sleep(SLEEP_SEC)
        try:
            async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status == 200:
                    return await resp.text(encoding="utf-8", errors="replace")
                return None
        except Exception as e:
            print(f"[WARN] HTML fetch failed: {url} -> {e}")
            return None


def _parse_entry_page(html: str) -> dict[int, dict]:
    """出走表HTMLを解析してboat_no -> 選手・モーター情報のdictを返す。"""
    soup = BeautifulSoup(html, "html.parser")
    entries: dict[int, dict] = {}
    seen: set[int] = set()

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 7:
            continue
        boat_text = _norm(tds[0].get_text(strip=True))
        if not (boat_text.isdigit() and 1 <= int(boat_text) <= 6):
            continue
        boat_no = int(boat_text)
        if boat_no in seen:
            continue

        # モーターセルが空のサブ行はスキップ（データ行を待つ）
        mot_check = tds[6].get_text(strip=True) if len(tds) > 6 else ""
        if not mot_check:
            continue

        seen.add(boat_no)

        try:
            cell_lines = [
                l.strip()
                for l in tds[2].get_text(separator="\n", strip=True).split("\n")
                if l.strip() and l.strip() != "/"
            ]
            racer_grade = next(
                (l for l in cell_lines if re.match(r"^[AB][12]$", l)), "B2"
            )

            fls_parts = [
                p.strip()
                for p in tds[3].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            fly_count = 0
            st_avg = None
            for p in fls_parts:
                if p.startswith("F") and p[1:].isdigit():
                    fly_count = int(p[1:])
                elif re.match(r"^\d+\.\d+$", p):
                    st_avg = float(p)

            nat_parts = [
                p.strip()
                for p in tds[4].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            win_rate = float(nat_parts[0]) if nat_parts else None
            national_2rate = float(nat_parts[1]) / 100.0 if len(nat_parts) > 1 else None

            loc_parts = [
                p.strip()
                for p in tds[5].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            local_win_rate = float(loc_parts[0]) if loc_parts else None
            local_2rate = float(loc_parts[1]) / 100.0 if len(loc_parts) > 1 else None

            mot_parts = [
                p.strip()
                for p in tds[6].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            motor_rate = float(mot_parts[1]) / 100.0 if len(mot_parts) > 1 else None

            entries[boat_no] = {
                "racer_grade": racer_grade,
                "win_rate": win_rate,
                "national_2rate": national_2rate,
                "local_win_rate": local_win_rate,
                "local_2rate": local_2rate,
                "st_avg": st_avg,
                "fly_count": fly_count,
                "motor_rate": motor_rate,
            }
        except (ValueError, IndexError):
            entries[boat_no] = {
                "racer_grade": "B2",
                "win_rate": None,
                "national_2rate": None,
                "local_win_rate": None,
                "local_2rate": None,
                "st_avg": None,
                "fly_count": 0,
                "motor_rate": None,
            }

    return entries


def _parse_before_info(html: str) -> dict[int, dict]:
    """直前情報HTMLを解析してboat_no -> 展示タイム・展示ST・チルトのdictを返す。

    実際の列構造（2026年確認済み）:
      10列行: [0]艇番 [1]写真 [2]選手名 [3]体重 [4]展示タイム [5]チルト ...
       3列行: [0]展示ST値 [1]"ST" [2]空 ← 直前の10列行の艇番に対応
    """
    soup = BeautifulSoup(html, "html.parser")
    before: dict[int, dict] = {}
    last_boat_no: int | None = None

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")

        # 10列行: メインの艇データ行
        if len(tds) >= 8:
            boat_text = _norm(tds[0].get_text(strip=True))
            if boat_text.isdigit() and 1 <= int(boat_text) <= 6:
                boat_no = int(boat_text)
                last_boat_no = boat_no
                try:
                    ex_text = tds[4].get_text(strip=True)
                    exhibition_time = float(ex_text) if re.match(r"^\d+\.\d+$", ex_text) else None
                    tilt_text = tds[5].get_text(strip=True)
                    tilt = (
                        float(tilt_text)
                        if re.match(r"^[+-]?\d+\.?\d*$", tilt_text) and tilt_text
                        else None
                    )
                    before[boat_no] = {
                        "exhibition_time": exhibition_time,
                        "exhibition_st": None,
                        "tilt": tilt,
                    }
                except (ValueError, IndexError):
                    before[boat_no] = {"exhibition_time": None, "exhibition_st": None, "tilt": None}

        # 3列行: STサブ行（直前の艇番のST値）
        elif len(tds) == 3 and last_boat_no is not None:
            st_label = tds[1].get_text(strip=True)
            if st_label == "ST":
                st_text = tds[0].get_text(strip=True)
                try:
                    exhibition_st = float(st_text) if re.match(r"^\d+\.\d+$", st_text) else None
                    if last_boat_no in before:
                        before[last_boat_no]["exhibition_st"] = exhibition_st
                except (ValueError, IndexError):
                    pass
                last_boat_no = None  # ST行を読んだらリセット

    return before


async def _fetch_entry(
    session: aiohttp.ClientSession,
    venue_code: str,
    race_no: int,
    date_str: str,
    semaphore: asyncio.Semaphore,
) -> tuple[str, int, dict[int, dict]]:
    url = ENTRY_URL.format(race_no=race_no, venue_code=venue_code, date_str=date_str)
    html = await _fetch_html(session, url, semaphore)
    if html is None:
        return venue_code, race_no, {}
    return venue_code, race_no, _parse_entry_page(html)


async def _fetch_before(
    session: aiohttp.ClientSession,
    venue_code: str,
    race_no: int,
    date_str: str,
    semaphore: asyncio.Semaphore,
) -> tuple[str, int, dict[int, dict]]:
    url = BEFORE_URL.format(race_no=race_no, venue_code=venue_code, date_str=date_str)
    html = await _fetch_html(session, url, semaphore)
    if html is None:
        return venue_code, race_no, {}
    return venue_code, race_no, _parse_before_info(html)


def _parse_result_page(html: str) -> dict[int, int]:
    """raceresultページから {boat_no: rank} のdictを返す。"""
    soup = BeautifulSoup(html, "html.parser")
    ranks: dict[int, int] = {}
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        rank_text = _norm(tds[0].get_text(strip=True))
        boat_text = _norm(tds[1].get_text(strip=True))
        if rank_text.isdigit() and boat_text.isdigit():
            rank = int(rank_text)
            boat_no = int(boat_text)
            if 1 <= rank <= 6 and 1 <= boat_no <= 6:
                ranks[boat_no] = rank
    return ranks


async def _fetch_result_page(
    session: aiohttp.ClientSession,
    venue_code: str,
    race_no: int,
    date_str: str,
    semaphore: asyncio.Semaphore,
) -> tuple[str, int, dict[int, int]]:
    url = RESULT_URL.format(race_no=race_no, venue_code=venue_code, date_str=date_str)
    html = await _fetch_html(session, url, semaphore)
    if html is None:
        return venue_code, race_no, {}
    return venue_code, race_no, _parse_result_page(html)


async def _fetch_venue_codes(
    session: aiohttp.ClientSession,
    date_str: str,
    semaphore: asyncio.Semaphore,
) -> list[str]:
    """indexページから開催会場コード（2桁）のリストを返す。"""
    url = INDEX_URL.format(date_str=date_str)
    html = await _fetch_html(session, url, semaphore)
    if not html:
        return []
    return list(set(re.findall(r"raceindex\?jcd=(\d{2})", html)))


async def _collect_one_day_fallback(
    target_date: date,
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
) -> list[dict]:
    """Open API対象外（2025-07-14以前）用フォールバック収集。
    公式サイトのraceresult・出走表・直前情報ページからデータを取得する。
    """
    date_str = target_date.strftime("%Y%m%d")

    venue_codes = await _fetch_venue_codes(session, date_str, semaphore)
    if not venue_codes:
        return []

    race_keys = [(vc, rn) for vc in sorted(venue_codes) for rn in range(1, 13)]

    result_tasks = [_fetch_result_page(session, vc, rn, date_str, semaphore) for vc, rn in race_keys]
    entry_tasks = [_fetch_entry(session, vc, rn, date_str, semaphore) for vc, rn in race_keys]
    before_tasks = [_fetch_before(session, vc, rn, date_str, semaphore) for vc, rn in race_keys]

    result_results, entry_results, before_results = await asyncio.gather(
        asyncio.gather(*result_tasks),
        asyncio.gather(*entry_tasks),
        asyncio.gather(*before_tasks),
    )

    ranks_map: dict[tuple, dict[int, int]] = {(vc, rn): r for vc, rn, r in result_results}
    entries_map: dict[tuple, dict[int, dict]] = {(vc, rn): ent for vc, rn, ent in entry_results}
    before_map: dict[tuple, dict[int, dict]] = {(vc, rn): bi for vc, rn, bi in before_results}

    records = []
    for vc, rn in race_keys:
        ranks = ranks_map.get((vc, rn), {})
        if not ranks:
            continue
        entries = entries_map.get((vc, rn), {})
        before = before_map.get((vc, rn), {})
        is_night = _is_night_race(vc, rn)

        for boat_no, rank in ranks.items():
            entry = entries.get(boat_no, {})
            bi = before.get(boat_no, {})
            records.append({
                "date": date_str,
                "venue_code": vc,
                "race_no": rn,
                "boat_no": boat_no,
                "racer_grade_num": GRADE_MAP.get(entry.get("racer_grade", "B2"), 1),
                "win_rate": entry.get("win_rate"),
                "local_win_rate": entry.get("local_win_rate"),
                "national_2rate": entry.get("national_2rate"),
                "local_2rate": entry.get("local_2rate"),
                "st_avg": entry.get("st_avg"),
                "fly_count": entry.get("fly_count", 0),
                "motor_rate": entry.get("motor_rate"),
                "exhibition_time": bi.get("exhibition_time"),
                "exhibition_st": bi.get("exhibition_st"),
                "tilt": bi.get("tilt"),
                "is_night": is_night,
                "wind_speed": None,
                "rank": rank,
                "is_first": 1 if rank == 1 else 0,
            })

    return records


async def collect_one_day(
    target_date: date,
    session: aiohttp.ClientSession,
    semaphore: asyncio.Semaphore,
    use_fallback: bool = False,
) -> list[dict]:
    if use_fallback:
        return await _collect_one_day_fallback(target_date, session, semaphore)

    date_str = target_date.strftime("%Y%m%d")
    repo = "api" if target_date.year >= date.today().year - 1 else "api-archive"
    api_url = OPEN_API_URL.format(repo=repo, year=target_date.year, date_str=date_str)
    api_data = await _fetch_json(session, api_url)
    if not api_data:
        raise CollectError(f"{date_str}: APIからデータを取得できませんでした（{api_url}）")

    records = _parse_open_api(api_data, date_str)
    _check_records(records, date_str)
    return records


class CollectError(Exception):
    """取得の失敗やデータの欠けにより、その日を収集済みにできないことを表す。"""


def _rate(value: Optional[float]) -> Optional[float]:
    """% の値を小数にする（14.14 → 0.1414）。"""
    return None if value is None else round(value / 100.0, 4)


def _parse_open_api(api_data: dict, date_str: str) -> list[dict]:
    """Open API v1 の1日分のJSONを学習用レコードに変換する。中止レース（着順なし）は含めない。"""
    records = []
    for venue_key, stadium in api_data["programs"]["stadiums"].items():
        venue_code = f"{int(venue_key):02d}"
        for race_key, race in stadium["races"].items():
            race_no = int(race_key)
            result = race.get("result") or {}
            result_racers = result.get("racers") or {}
            preview_racers = (race.get("preview") or {}).get("racers") or {}

            for boat_key, entry in (race.get("racers") or {}).items():
                rank = (result_racers.get(boat_key) or {}).get("place_number")
                if not rank:
                    continue
                bi = preview_racers.get(boat_key) or {}
                records.append({
                    "date": date_str,
                    "venue_code": venue_code,
                    "race_no": race_no,
                    "boat_no": int(boat_key),
                    "racer_grade_num": API_GRADE_MAP.get(entry.get("rank_number")),
                    "win_rate": entry.get("national_win_rate"),
                    "local_win_rate": entry.get("local_win_rate"),
                    "national_2rate": _rate(entry.get("national_top_2_percent")),
                    "local_2rate": _rate(entry.get("local_top_2_percent")),
                    # 平均STの 0 は「記録なし」（新人など）なので欠損として扱う
                    "st_avg": entry.get("average_start_timing") or None,
                    "fly_count": entry.get("flying_count"),
                    "motor_rate": _rate(entry.get("motor_top_2_percent")),
                    "exhibition_time": bi.get("exhibition_time"),
                    "exhibition_st": bi.get("start_timing"),
                    "tilt": bi.get("tilt_adjustment"),
                    "is_night": _is_night_race(venue_code, race_no),
                    "wind_speed": result.get("wind_speed"),
                    "rank": rank,
                    "is_first": 1 if rank == 1 else 0,
                })
    return records


def _check_records(records: list[dict], date_str: str) -> None:
    """空欄が多すぎる日を見つけて止める（取得元の不調に気づかず学習データへ入れるのを防ぐ）。"""
    if not records:
        raise CollectError(f"{date_str}: 着順の入ったレースが1件もありません")
    for col, minimum in MIN_FILL_RATE.items():
        filled = sum(r[col] is not None for r in records) / len(records)
        if filled < minimum:
            raise CollectError(
                f"{date_str}: {col} が {filled:.1%} しか入っていません（下限 {minimum:.0%}）"
            )


def _load_state(state_file: str) -> dict:
    if os.path.exists(state_file):
        with open(state_file, encoding="utf-8") as f:
            return json.load(f)
    return {"forward_max": None, "reverse_min": None, "fallback_min": None}


def _save_state(state: dict, state_file: str) -> None:
    os.makedirs("data", exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f)


def collect_incremental(
    days: int = 14,
    reverse: bool = False,
    fallback: bool = False,
    output_csv: str = TRAINING_CSV,
    state_file: str = STATE_FILE,
) -> int:
    os.makedirs("data", exist_ok=True)
    today = date.today()
    state = _load_state(state_file)

    if fallback:
        # フォールバックモード: FALLBACK_BOUNDARYから過去へ向かって収集
        end_date = (
            datetime.strptime(state["fallback_min"], "%Y%m%d").date() - timedelta(days=1)
            if state.get("fallback_min")
            else FALLBACK_BOUNDARY
        )
        start_date = max(end_date - timedelta(days=days - 1), FALLBACK_OLDEST)
        if start_date > end_date:
            print("フォールバック収集完了済み")
            return 0
        date_range = [end_date - timedelta(days=i) for i in range((end_date - start_date).days + 1)]
        use_fallback = True
    elif reverse:
        oldest = date(today.year - 5, today.month, today.day)
        if state["reverse_min"]:
            cur_min = datetime.strptime(state["reverse_min"], "%Y%m%d").date()
            end_date = cur_min - timedelta(days=1)
        else:
            end_date = today - timedelta(days=1)
        start_date = max(end_date - timedelta(days=days - 1), oldest)
        if start_date > end_date:
            print(f"収集対象なし(reverse_min: {state['reverse_min']})")
            return 0
        # 新しい順に処理: 途中停止しても次回は停止日の翌日から再開できる
        date_range = [end_date - timedelta(days=i) for i in range((end_date - start_date).days + 1)]
        use_fallback = False
    else:
        oldest = date(today.year - 5, today.month, today.day)
        if state["forward_max"]:
            cur_max = datetime.strptime(state["forward_max"], "%Y%m%d").date()
            start_date = cur_max + timedelta(days=1)
        else:
            start_date = oldest
        end_date = min(start_date + timedelta(days=days - 1), today - timedelta(days=1))
        if start_date > end_date:
            print(f"収集対象なし(forward_max: {state['forward_max']})")
            return 0
        date_range = [start_date + timedelta(days=i) for i in range((end_date - start_date).days + 1)]
        use_fallback = False

    print(f"収集範囲: {date_range[-1]} 〜 {date_range[0]}({len(date_range)}日間)")

    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    total_records = 0

    async def run():
        nonlocal total_records
        # macOS の Python は標準の証明書を持たないことがあるため、certifi の証明書で検証する
        connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=certifi.where()))
        async with aiohttp.ClientSession(connector=connector) as session:
            for current in date_range:
                print(f"  収集中: {current.strftime('%Y-%m-%d')}")
                records = await collect_one_day(current, session, semaphore, use_fallback=use_fallback)

                if records:
                    df_day = pd.DataFrame(records)
                    if os.path.exists(output_csv):
                        df_day.to_csv(output_csv, mode="a", header=False, index=False)
                    else:
                        df_day.to_csv(output_csv, index=False)
                    total_records += len(records)

                # 1日ごとにstate保存（途中停止→次回から正しく再開）
                if fallback:
                    state["fallback_min"] = current.strftime("%Y%m%d")
                elif reverse:
                    state["reverse_min"] = current.strftime("%Y%m%d")
                else:
                    state["forward_max"] = current.strftime("%Y%m%d")
                _save_state(state, state_file)

    error = None
    try:
        asyncio.run(run())
    except CollectError as e:
        error = e  # 失敗した日より前に集めた分は保存済み。後始末をしてから知らせる

    if total_records == 0 and error is None:
        print("収集レコードなし")
        return 0
    if total_records == 0:
        raise SystemExit(f"[ERROR] {error}\n収集を中止しました（この日は収集済みにしていません）")

    df_all = pd.read_csv(output_csv)
    before_count = len(df_all)
    df_all = df_all.drop_duplicates(subset=["date", "venue_code", "race_no", "boat_no"])

    if not fallback:
        # ローリングウィンドウ: 2年超のデータ削除（通常モードのみ）
        cutoff = (today - timedelta(days=ROLLING_DAYS)).strftime("%Y%m%d")
        df_all = df_all[df_all["date"].astype(str) >= cutoff]

    df_all.to_csv(output_csv, index=False)
    removed = before_count - len(df_all)
    print(f"追記: {total_records}件  削除(重複/2年超): {removed}件  合計: {len(df_all)}件")
    if error is not None:
        raise SystemExit(f"[ERROR] {error}\nこの日の手前で収集を中止しました（次回はこの日から再開します）")
    return total_records


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--fallback", action="store_true")
    parser.add_argument("--output", type=str, default=TRAINING_CSV)
    parser.add_argument("--state", type=str, default=STATE_FILE)
    args = parser.parse_args()

    if args.fallback:
        output = args.output if args.output != TRAINING_CSV else FALLBACK_CSV
        state = args.state if args.state != STATE_FILE else FALLBACK_STATE_FILE
    else:
        output = args.output
        state = args.state

    collect_incremental(
        days=args.days,
        reverse=args.reverse,
        fallback=args.fallback,
        output_csv=output,
        state_file=state,
    )
