# 目的：boatrace.jp から当日レースデータをスクレイピングする
# 作成日：2026-05-19
# 対象OS：Linux（Render）/ macOS
# 依存ライブラリ：requests, beautifulsoup4

import re
import threading
import time
import unicodedata
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup

_JST = timezone(timedelta(hours=9))


def today_jst() -> str:
    """Renderサーバー（UTC）でも日本時間の今日の日付を返す。"""
    return datetime.now(_JST).strftime("%Y%m%d")

BASE_URL = "https://www.boatrace.jp"
HEADERS = {
    "User-Agent": "kyotei-yosou-tool/1.0"
}
SLEEP_SEC = 0.8

_session = requests.Session()
_session.headers.update(HEADERS)

VENUE_CODES = {
    "桐生": "01", "戸田": "02", "江戸川": "03", "平和島": "04",
    "多摩川": "05", "浜名湖": "06", "蒲郡": "07", "常滑": "08",
    "津": "09", "三国": "10", "びわこ": "11", "住之江": "12",
    "尼崎": "13", "鳴門": "14", "丸亀": "15", "児島": "16",
    "宮島": "17", "徳山": "18", "下関": "19", "若松": "20",
    "芦屋": "21", "福岡": "22", "からつ": "23", "大村": "24",
}
VENUE_NAMES = {v: k for k, v in VENUE_CODES.items()}


def _fetch(url: str, skip_sleep: bool = False) -> BeautifulSoup | None:
    try:
        if not skip_sleep:
            time.sleep(SLEEP_SEC)
        resp = _session.get(url, timeout=30)
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "html.parser")
    except Exception as e:
        print(f"[WARN] fetch failed: {url} → {e}")
        return None


def _norm(text: str) -> str:
    """全角英数字を半角に正規化する。"""
    return unicodedata.normalize("NFKC", text).strip()


def get_race_entries(venue_code: str, race_no: int, date_str: str) -> list[dict]:
    """
    出走表をスクレイピングして6艇分の情報を返す。

    検証で確認した実際のHTML列構造:
      [0] 艇番（全角数字: '１'〜'６'）
      [1] 写真（空）
      [2] 登録番号/級別/選手名（結合セル）
      [3] F/L/ST
      [4] 全国 勝率/2連率/3連率
      [5] 当地 勝率/2連率/3連率
      [6] モーター 番号/2連率/3連率
    メイン行(td≧7)のみ対象。艇番セルが空のサブ行はスキップ。
    """
    url = f"{BASE_URL}/owpc/pc/race/racelist?rno={race_no}&jcd={venue_code}&hd={date_str}"
    soup = _fetch(url)
    if soup is None:
        return []

    entries = []
    seen_boats: set[int] = set()

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 7:
            continue

        # 艇番チェック（全角 → 半角に変換してから判定）
        boat_text = _norm(tds[0].get_text(strip=True))
        if not (boat_text.isdigit() and 1 <= int(boat_text) <= 6):
            continue
        boat_no = int(boat_text)

        # 本行判定: tds[2] に4桁の登録番号が含まれる行のみを本行とする
        # （節間成績の着順サブ行には4桁番号がなく誤認識されるため除外）
        cell2_text = tds[2].get_text(separator="\n", strip=True)
        if not re.search(r"\d{4}", cell2_text):
            continue

        if boat_no in seen_boats:
            continue
        seen_boats.add(boat_no)

        try:
            # ── tds[2]: 登録番号/級別/選手名（結合セル）────────────────
            # 実際の内容例: '3827\n/\nB1\n今泉\n　徹'
            cell_lines = [
                l.strip()
                for l in tds[2].get_text(separator="\n", strip=True).split("\n")
                if l.strip() and l.strip() != "/"
            ]
            racer_id = next((l for l in cell_lines if re.match(r"^\d{4}$", l)), "")
            racer_grade = next(
                (l for l in cell_lines if re.match(r"^[AB][12]$", l)), "B2"
            )
            name_parts = [
                l for l in cell_lines
                if l != racer_id
                and not re.match(r"^[AB][12]$", l)
                and not re.match(r"^[\d/]+$", l)
                # 支部/出身地（例: "群馬/群馬"）を除外
                and not re.match(r"^[一-鿿぀-ヿ]+/[一-鿿぀-ヿ]+$", l)
                # 年齢/体重（例: "52歳/52.0kg"）を除外
                and not re.match(r"^\d+歳", l)
            ]
            racer_name = "".join(name_parts) or f"{boat_no}号艇"

            # ── tds[3]: F/L/ST ───────────────────────────────────────
            fls_parts = [
                p.strip()
                for p in tds[3].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            fly_count = 0
            st_avg = None  # 取得失敗時はNaN → モデルが欠損として処理する
            for p in fls_parts:
                if p.startswith("F") and p[1:].isdigit():
                    fly_count = int(p[1:])
                elif re.match(r"^\d+\.\d+$", p):
                    st_avg = float(p)

            # ── tds[4]: 全国成績（勝率/2連率/3連率）────────────────────
            nat_parts = [
                p.strip()
                for p in tds[4].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            win_rate = float(nat_parts[0]) if nat_parts else None
            national_2rate = (
                float(nat_parts[1]) / 100.0 if len(nat_parts) > 1 else None
            )

            # ── tds[5]: 当地成績 ──────────────────────────────────────
            loc_parts = [
                p.strip()
                for p in tds[5].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            local_win_rate = float(loc_parts[0]) if loc_parts else None
            local_2rate = (
                float(loc_parts[1]) / 100.0 if len(loc_parts) > 1 else None
            )

            # ── tds[6]: モーター ──────────────────────────────────────
            mot_parts = [
                p.strip()
                for p in tds[6].get_text(separator="\n", strip=True).split("\n")
                if p.strip()
            ]
            motor_no = int(mot_parts[0]) if mot_parts and mot_parts[0].isdigit() else 0
            motor_rate = (
                float(mot_parts[1]) / 100.0 if len(mot_parts) > 1 else None
            )

            entries.append({
                "boat_no": boat_no,
                "racer_id": racer_id,
                "racer_name": racer_name,
                "racer_grade": racer_grade,
                "win_rate": win_rate,
                "national_2rate": national_2rate,
                "local_win_rate": local_win_rate,
                "local_2rate": local_2rate,
                "st_avg": st_avg,
                "fly_count": fly_count,
                "motor_no": motor_no,
                "motor_rate": motor_rate,
            })

        except (ValueError, IndexError):
            entries.append({
                "boat_no": boat_no,
                "racer_id": "",
                "racer_name": f"{boat_no}号艇",
                "racer_grade": "B2",
                "win_rate": None,
                "national_2rate": None,
                "local_win_rate": None,
                "local_2rate": None,
                "st_avg": None,
                "fly_count": 0,
                "motor_no": 0,
                "motor_rate": None,
            })

    entries.sort(key=lambda x: x["boat_no"])
    return entries


def get_before_info(venue_code: str, race_no: int, date_str: str) -> list[dict]:
    """
    直前情報（展示タイム・展示ST・チルト）を返す。
    未公開時は空リストを返す。

    beforeinfo ページの実際の列構造（2026-05-24 実機検証）:
      本行: [0]艇番 / [1]空 / [2]選手名 / [3]体重 / [4]展示タイム / [5]チルト
      サブ行（本行直後・tds[1]=="ST"）: [0]? / [1]"ST" / [2]展示ST（".09"形式）

    返り値例:
    [{"boat_no": 1, "exhibition_time": 6.78, "exhibition_st": 0.11,
      "tilt": 0.0, "parts_changed": None, "wind_speed": 2.0}, ...]
    wind_speed は全艇共通値。取得できない場合は None。
    """
    url = f"{BASE_URL}/owpc/pc/race/beforeinfo?rno={race_no}&jcd={venue_code}&hd={date_str}"
    soup = _fetch(url)
    if soup is None:
        return []

    # 水面気象情報から風速を抽出（全艇共通値。取得できない場合は None）
    m = re.search(r"風速[：:]\s*(\d+(?:\.\d+)?)", soup.get_text())
    wind_speed = float(m.group(1)) if m else None

    # 3列以上のTR行をすべて収集してペア処理する
    all_rows = [
        tr.find_all("td")
        for tr in soup.find_all("tr")
        if len(tr.find_all("td")) >= 3
    ]

    before_info = []
    seen_boats: set[int] = set()
    i = 0
    while i < len(all_rows):
        tds = all_rows[i]
        boat_text = _norm(tds[0].get_text(strip=True))
        if not (boat_text.isdigit() and 1 <= int(boat_text) <= 6):
            i += 1
            continue
        boat_no = int(boat_text)
        if boat_no in seen_boats:
            i += 1
            continue
        seen_boats.add(boat_no)

        # 本行: tds[4]=展示タイム, tds[5]=チルト
        try:
            ex_text = tds[4].get_text(strip=True) if len(tds) > 4 else ""
            exhibition_time = float(ex_text) if re.match(r"^\d+\.\d+$", ex_text) else None

            tilt_text = tds[5].get_text(strip=True) if len(tds) > 5 else ""
            tilt = (
                float(tilt_text)
                if re.match(r"^[+-]?\d+\.?\d*$", tilt_text) and tilt_text
                else None
            )
        except (ValueError, IndexError):
            exhibition_time = None
            tilt = None

        # サブ行: tds[1]=="ST" なら tds[2] が展示ST（".09" → 0.09）
        exhibition_st = None
        i += 1
        if i < len(all_rows):
            sub = all_rows[i]
            if len(sub) > 1 and sub[1].get_text(strip=True) == "ST":
                st_raw = sub[2].get_text(strip=True) if len(sub) > 2 else ""
                if st_raw:
                    try:
                        # ".09" 形式（先頭ドット）を "0.09" に補正
                        exhibition_st = float("0" + st_raw if st_raw.startswith(".") else st_raw)
                    except ValueError:
                        exhibition_st = None
                i += 1  # サブ行を消費

        before_info.append({
            "boat_no": boat_no,
            "exhibition_time": exhibition_time,
            "exhibition_st": exhibition_st,
            "tilt": tilt,
            "parts_changed": None,
            "wind_speed": wind_speed,
        })

    return sorted(before_info, key=lambda x: x["boat_no"])


# ── オッズ ──────────────────────────────────────────────────────
# boatrace.jp のオッズページの作り（2026-11-11 時点で確認）
#   ・各オッズ表の直前に見出し <span class="title7_mainLabel">○○オッズ</span> がある
#   ・オッズの値のセルには class="oddsPoint" が付く
#   単勝（oddstf）  : 1行 =「艇番 | 選手名 | オッズ」
#   2連単（odds2tf）: 横に1着の艇。各行は列ごとに「2着の艇 | オッズ」の組
#                     （同じページの後ろに2連複の表もある）
#   3連単（odds3t） : 2連単の形に、2着の艇のセル（rowspan で4行分）が加わる
#                     列ごとに「[2着の艇] | 3着の艇 | オッズ」


def _odds_table(soup: BeautifulSoup, label: str):
    """見出し（例: '単勝オッズ'）の直後にある表を返す。見つからなければ None。"""
    for span in soup.select("span.title7_mainLabel"):
        if span.get_text(strip=True) == label:
            return span.find_next("table")
    return None


def _to_odds(text: str) -> float | None:
    """オッズの文字列を数値にする。'欠場'・'-'・0 以下は None。"""
    try:
        val = float(_norm(text).replace(",", ""))
    except ValueError:
        return None
    return val if val > 0 else None


def _header_boats(table) -> list[int]:
    """表の見出し行から、1着の艇番を左から順に返す。"""
    boats = []
    for th in table.find_all("th"):
        text = _norm(th.get_text(strip=True))
        if text.isdigit() and 1 <= int(text) <= 6:
            boats.append(int(text))
    return boats


def parse_odds_tf(soup: BeautifulSoup) -> dict[str, float]:
    """単勝オッズのページから {"1": 1.8, ...} を返す。"""
    table = _odds_table(soup, "単勝オッズ")
    if table is None:
        return {}
    odds: dict[str, float] = {}
    for tr in table.find_all("tr"):
        tds = tr.find_all("td")
        point = tr.select_one("td.oddsPoint")
        if not tds or point is None:
            continue
        boat_text = _norm(tds[0].get_text(strip=True))
        if not (boat_text.isdigit() and 1 <= int(boat_text) <= 6):
            continue
        val = _to_odds(point.get_text(strip=True))
        if val is not None:
            odds[boat_text] = val
    return odds


def _parse_odds_matrix(table, with_second: bool) -> dict[str, float]:
    """
    2連単・3連単の表を読む。
    with_second=False（2連単）: 列ごとに「2着 | オッズ」
    with_second=True （3連単）: 列ごとに「[2着（rowspan）] | 3着 | オッズ」
    """
    firsts = _header_boats(table)
    if len(firsts) != 6:
        return {}
    seconds = [0] * 6  # 3連単用：列ごとの現在の2着艇
    odds: dict[str, float] = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all("td")
        if not any("oddsPoint" in (c.get("class") or []) for c in cells):
            continue  # 見出し行など
        col = 0
        i = 0
        while i < len(cells) and col < 6:
            if with_second and cells[i].get("rowspan"):
                text = _norm(cells[i].get_text(strip=True))
                seconds[col] = int(text) if text.isdigit() else 0
                i += 1
            if i + 1 >= len(cells):
                break
            boat_text = _norm(cells[i].get_text(strip=True))
            val = _to_odds(cells[i + 1].get_text(strip=True))
            i += 2
            first = firsts[col]
            second = seconds[col]
            col += 1
            if not boat_text.isdigit() or val is None:
                continue
            last = int(boat_text)
            combo = (first, second, last) if with_second else (first, last)
            if len(set(combo)) == len(combo) and all(1 <= b <= 6 for b in combo):
                odds["-".join(map(str, combo))] = val
    return odds


def parse_odds_2t(soup: BeautifulSoup) -> dict[str, float]:
    """2連単オッズのページから {"1-2": 5.1, ...} を返す（最大30通り）。"""
    table = _odds_table(soup, "2連単オッズ")
    return _parse_odds_matrix(table, with_second=False) if table else {}


def parse_odds_3t(soup: BeautifulSoup) -> dict[str, float]:
    """3連単オッズのページから {"1-2-3": 22.0, ...} を返す（最大120通り）。"""
    table = _odds_table(soup, "3連単オッズ")
    return _parse_odds_matrix(table, with_second=True) if table else {}


def get_odds(venue_code: str, race_no: int, date_str: str) -> dict[str, float]:
    """
    単勝オッズを返す。{"1": 1.8, "2": 4.5, ...}
    失敗時・発売前は空dictを返す。
    """
    url = f"{BASE_URL}/owpc/pc/race/oddstf?rno={race_no}&jcd={venue_code}&hd={date_str}"
    soup = _fetch(url)
    if soup is None:
        return {}
    odds = parse_odds_tf(soup)
    if not odds:
        print(f"[WARN] 単勝オッズ0件: {url}")
    return odds


def get_odds_2f(venue_code: str, race_no: int, date_str: str) -> dict[str, float]:
    """
    2連単オッズを返す。{"1-2": 5.1, "1-3": 8.2, ...}
    失敗時・発売前は空dictを返す。
    """
    url = f"{BASE_URL}/owpc/pc/race/odds2tf?rno={race_no}&jcd={venue_code}&hd={date_str}"
    soup = _fetch(url)
    if soup is None:
        return {}
    odds = parse_odds_2t(soup)
    if not odds:
        print(f"[WARN] 2連単オッズ0件: {url}")
    return odds


def get_odds_3f(venue_code: str, race_no: int, date_str: str) -> dict[str, float]:
    """
    3連単オッズを返す。{"1-2-3": 22.0, ...}
    失敗時・発売前は空dictを返す。
    """
    url = f"{BASE_URL}/owpc/pc/race/odds3t?rno={race_no}&jcd={venue_code}&hd={date_str}"
    soup = _fetch(url)
    if soup is None:
        return {}
    odds = parse_odds_3t(soup)
    if not odds:
        print(f"[WARN] 3連単オッズ0件: {url}")
    return odds


def _schedule_links(soup: BeautifulSoup, date_str: str):
    """一覧ページのリンクから、指定日の会場コードとレース番号を取り出す。
    返り値：(開催会場の集合, 結果リンクのある rno, 出走表リンクのある rno)
    """
    finished: dict[str, set[int]] = {}
    racelist_set: dict[str, set[int]] = {}
    active: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        # 指定日以外のリンク・日付のないリンク（会場紹介ページなど）は除外する
        # （深夜は日付なしの一覧が前日の内容のため、会場紹介リンクを数えると前日の会場になる）
        hd_match = re.search(r"hd=(\d{8})", href)
        if not hd_match or hd_match.group(1) != date_str:
            continue
        m = re.search(r"jcd=(\d{2})", href)
        if not m:
            continue
        code = m.group(1)
        active.add(code)
        rno_match = re.search(r"rno=(\d+)", href)
        if not rno_match:
            continue
        rno = int(rno_match.group(1))
        if "raceresult" in href:
            finished.setdefault(code, set()).add(rno)
        if "racelist" in href:
            racelist_set.setdefault(code, set()).add(rno)
    return active, finished, racelist_set


# ── 開催会場の記憶（サーバー全体で共有）──────────────────────────
# 一覧ページの応答は約8秒かかるため、開催会場だけはサーバーが先に取っておき、
# トップ画面を開いた瞬間に使えるようにする（レースの終了状況は毎回最新を読む）。
# 日付を指定すると翌日分も前日のうちに取れる（2026-11-11 確認）。
VENUE_REFRESH_SEC = 3600
_venue_cache: dict[str, set[str]] = {}  # "YYYYMMDD" -> 開催会場コードの集合
_venue_lock = threading.Lock()
_refresher_started = False


def _set_cached_venues(date_str: str, codes: set[str]) -> None:
    with _venue_lock:
        _venue_cache[date_str] = set(codes)
        # 前日以前の分は捨てる
        for d in [d for d in _venue_cache if d < today_jst()]:
            del _venue_cache[d]


def get_cached_venues(date_str: str | None = None) -> set[str] | None:
    """覚えている開催会場を返す。まだ取れていなければ None。"""
    with _venue_lock:
        codes = _venue_cache.get(date_str or today_jst())
        return set(codes) if codes is not None else None


def fetch_venues(date_str: str) -> set[str] | None:
    """指定日の開催会場を一覧ページから取得する。取得失敗・0会場は None。"""
    soup = _fetch(f"{BASE_URL}/owpc/pc/race/index?hd={date_str}", skip_sleep=True)
    if soup is None:
        return None
    active, _, _ = _schedule_links(soup, date_str)
    return active or None


def refresh_venue_cache() -> None:
    """今日と明日の開催会場を取り直して覚える。"""
    today = datetime.now(_JST)
    for d in (today, today + timedelta(days=1)):
        date_str = d.strftime("%Y%m%d")
        codes = fetch_venues(date_str)
        if codes:
            _set_cached_venues(date_str, codes)


def start_venue_refresher(interval_sec: int = VENUE_REFRESH_SEC) -> None:
    """起動時と、その後 interval_sec ごとに開催会場を取り直す（裏で動かす）。"""
    global _refresher_started
    if _refresher_started:
        return
    _refresher_started = True

    def _loop():
        while True:
            try:
                refresh_venue_cache()
            except Exception as e:
                print(f"[WARN] 開催会場の取得に失敗: {e}")
            time.sleep(interval_sec)

    threading.Thread(target=_loop, daemon=True).start()


def parse_current_races(soup: BeautifulSoup, date_str: str) -> dict[str, int | None]:
    """開催会場ごとに「次に買えるレース番号」を返す。これより前のレースは発売終了。
    全レースの発売が終わった会場は 13、判定できない会場は None。
    """
    active, finished, racelist_set = _schedule_links(soup, date_str)

    # 全レース終了後は出走表・結果のリンクがどちらも12Rを指し、リンクでは区別できない。
    # そのため「最終Ｒ発売終了」の表示で判定する（会場ごとに1つの tbody）
    closed: set[str] = set()
    for tbody in soup.find_all("tbody"):
        if "最終R発売終了" in re.sub(r"\s+", "", _norm(tbody.get_text())):
            closed |= _schedule_links(tbody, date_str)[0]

    current: dict[str, int | None] = {}
    for code in active:
        if code in closed:
            current[code] = 13
        elif racelist_set.get(code):
            # 出走表リンクは発売中のレースを指す（その前のレースは結果待ちでも締め切り済み）
            current[code] = min(racelist_set[code])
        elif finished.get(code):
            current[code] = max(finished[code]) + 1
        else:
            current[code] = None
    return current


def get_today_schedule() -> list[dict]:
    """本日の開催場一覧と、次に買えるレース番号を返す。取得失敗時は空リスト。
    [{"venue_code": "01", "venue_name": "桐生", "current_race": 5}, ...]
    current_race の意味は parse_current_races を参照。
    取得できた開催会場は記憶にも反映する（当日の中止などを取り込むため）。
    """
    today_str = today_jst()
    soup = _fetch(f"{BASE_URL}/owpc/pc/race/index", skip_sleep=True)
    if soup is None:
        return []

    current = parse_current_races(soup, today_str)
    if current:
        _set_cached_venues(today_str, set(current))
    return [
        {"venue_code": code, "venue_name": VENUE_NAMES.get(code, code), "current_race": cr}
        for code, cr in current.items()
    ]
