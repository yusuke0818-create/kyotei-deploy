# 目的：同じレースの相手と比べた指標の計算と、学習時に項目を空欄にする処理
# 作成日：2026-12-28
# 対象OS：Linux（Render）/ macOS
# 依存ライブラリ：pandas, numpy

import numpy as np
import pandas as pd

BOAT_COLS = [f"boat_no_{i}" for i in range(1, 7)]

# 他艇の平均との差（d_）とレース内の順位（r_）を計算する項目
_COMPARE_COLS = [
    "racer_grade_num", "win_rate", "local_win_rate", "national_2rate",
    "st_avg", "motor_rate", "exhibition_time", "exhibition_st",
]
# 1号艇との差（i_）を計算する項目
_INNER_COLS = ["racer_grade_num", "win_rate", "st_avg"]

RELATIVE_FEATURES = (
    [f"{prefix}{col}" for col in _COMPARE_COLS for prefix in ("d_", "r_")]
    + [f"i_{col}" for col in _INNER_COLS]
)

# 学習時に空欄にする項目の組と、空欄にするレースの割合
# 直前情報の4項目は、公開前にまとめて空欄になるため多めにする
_LIVE_COLS = ["exhibition_time", "exhibition_st", "tilt", "wind_speed"]
_MASK_GROUPS: list[tuple[list[str], float]] = [
    (_LIVE_COLS, 0.30),
    *[([col], 0.05) for col in _LIVE_COLS],
    (BOAT_COLS, 0.05),
    *[([col], 0.05) for col in (
        "venue_code", "racer_grade_num", "win_rate", "local_win_rate",
        "national_2rate", "local_2rate", "st_avg", "fly_count",
        "motor_rate", "is_night",
    )],
]


def add_relative_features(df: pd.DataFrame, race_ids) -> pd.DataFrame:
    """
    同じレースの相手と比べた指標（RELATIVE_FEATURES）を加えた DataFrame を返す。
    race_ids は行ごとのレース番号。学習と予想の両方で必ずこの関数を使い、計算をそろえる。
    値が空欄の艇や、比べる相手がいない場合は空欄（NaN）になる。
    """
    races = np.asarray(race_ids)
    # 小数の計算誤差で同着が崩れないよう、小数第4位に丸めてから比べる
    values = df[_COMPARE_COLS].astype(float).round(4)
    grouped = values.groupby(races)
    count = grouped.transform("count")
    others_count = (count - values.notna()).where(lambda x: x > 0)
    others_mean = (grouped.transform("sum") - values.fillna(0)) / others_count
    diff = values - others_mean
    # 順位は小さい値が1位。比べる相手がいない艇は空欄にする
    rank = grouped.rank(method="average").where(others_count.notna())

    # 1号艇の行だけ値を残し、レース内の全艇に配る（1号艇がいなければ空欄）
    is_inner = df["boat_no_1"] == 1
    inner = values.loc[:, _INNER_COLS].where(is_inner, axis=0).groupby(races).transform("max")

    added = {}
    for col in _COMPARE_COLS:
        added[f"d_{col}"] = diff[col]
        added[f"r_{col}"] = rank[col]
    for col in _INNER_COLS:
        added[f"i_{col}"] = values[col] - inner[col]
    base = df.drop(columns=[c for c in RELATIVE_FEATURES if c in df.columns])
    return pd.concat([base, pd.DataFrame(added, index=df.index)], axis=1)


def mask_for_training(df: pd.DataFrame, race_ids, seed: int = 42) -> pd.DataFrame:
    """
    学習用に、一部のレースで項目を空欄にした DataFrame を返す（元の df は変えない）。
    展示の公開前や、設定で項目をオフにした場合でも、確率がずれないようにするため。
    add_relative_features() より先に使う（空欄にした項目が比較の指標に残らないように）。
    """
    codes, unique_races = pd.factorize(np.asarray(race_ids))
    rng = np.random.default_rng(seed)
    masked = df.astype(float)
    for cols, rate in _MASK_GROUPS:
        chosen = (rng.random(len(unique_races)) < rate)[codes]
        masked.loc[chosen, cols] = np.nan
    return masked
