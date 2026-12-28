# 目的：XGBoostモデルの学習・保存・予測・的中率計算
# 作成日：2026-05-19
# 対象OS：Linux（GitHub Actions）/ macOS
# 依存ライブラリ：xgboost, scikit-learn, pandas, joblib

import os
from datetime import datetime

import joblib
import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split
from xgboost import XGBClassifier

from combo_prob import fit_combo_scale
from race_features import RELATIVE_FEATURES, add_relative_features, mask_for_training

MODEL_PATH = "data/model.pkl"
MERGED_CSV = "data/merged_data.csv"

# 外から渡す20特徴量
# boat_noはone-hot化（コース位置ごとに独立した重みを学習するため）
# venue_codeを追加（会場ごとにインコース有利度が異なるため）
# XGBoostはNaNをネイティブで処理するため欠損値補完は不要
FEATURES = [
    "boat_no_1",        # 1号艇フラグ (0/1)
    "boat_no_2",        # 2号艇フラグ (0/1)
    "boat_no_3",        # 3号艇フラグ (0/1)
    "boat_no_4",        # 4号艇フラグ (0/1)
    "boat_no_5",        # 5号艇フラグ (0/1)
    "boat_no_6",        # 6号艇フラグ (0/1)
    "venue_code",       # 会場コード整数値 (1-24)
    "racer_grade_num",  # 選手グレード数値化 (A1=4, A2=3, B1=2, B2=1)
    "win_rate",         # 全国勝率
    "local_win_rate",   # 当地勝率
    "national_2rate",   # 全国2連率（小数: 14.14% → 0.1414）
    "local_2rate",      # 当地2連率（小数）
    "st_avg",           # 平均スタートタイミング
    "fly_count",        # フライング件数
    "motor_rate",       # モーター2連率（小数）
    "exhibition_time",  # 展示タイム（直前情報。未公開時はNaN）
    "exhibition_st",    # 展示スタートタイミング（未公開時はNaN）
    "tilt",             # チルト角（未公開時はNaN）
    "is_night",         # ナイター開催フラグ（0/1）
    "wind_speed",       # 風速（m/s。未取得時はNaN）
]

# 学習と予想に使う39特徴量（同じレースの相手と比べた19指標を加える）
MODEL_FEATURES = FEATURES + RELATIVE_FEATURES


def _new_model() -> XGBClassifier:
    """未学習のモデルを返す。測定用と本番用で学習設定をそろえるため、ここだけで設定する。"""
    return XGBClassifier(
        n_estimators=300,
        max_depth=4,
        learning_rate=0.05,
        subsample=0.8,
        colsample_bytree=0.8,
        eval_metric="logloss",
        n_jobs=-1,
        random_state=42,
    )


def _fit_model(df: pd.DataFrame) -> XGBClassifier:
    """df（FEATURES・is_first・race_id を持つ）で学習したモデルを返す。"""
    # 6艇そろったレースだけを使う。2025-07-14 以前は失格などの艇が記録されておらず、
    # 残った艇だけで比べるとレースの結果が学習に混じるため
    full = df[df.groupby("race_id")["race_id"].transform("size") == 6]
    if full.empty:
        full = df
    X = mask_for_training(full[FEATURES], full["race_id"])
    X = add_relative_features(X, full["race_id"])
    model = _new_model()
    model.fit(X[MODEL_FEATURES], full["is_first"])
    return model


def train() -> float:
    """
    merge_csv.py で生成した merged_data.csv を読み込んでXGBoostを学習・model.pklに保存する。
    保存するのは全データで学習したモデル。的中率は、直近1年を除いて学習した測定用モデルの値。
    返り値：バックテスト単勝的中率（例：0.423 = 42.3%）
    """
    if not os.path.exists(MERGED_CSV):
        raise FileNotFoundError(f"学習データが見つかりません: {MERGED_CSV}")

    df = pd.read_csv(MERGED_CSV)
    # is_firstがNaNの行のみ除外。特徴量のNaNはXGBoostがネイティブ処理する
    df = df.dropna(subset=["is_first"])
    df = df.reset_index(drop=True)

    # boat_noをone-hotエンコーディング
    for i in range(1, 7):
        df[f"boat_no_{i}"] = (df["boat_no"] == i).astype(float)
    # venue_codeを整数に変換
    df["venue_code"] = pd.to_numeric(df["venue_code"], errors="coerce").fillna(0).astype(int)

    # FEATURES列が存在しない場合はNaNで補完
    for col in FEATURES:
        if col not in df.columns:
            df[col] = np.nan

    # レースごとの番号。レースを区別する列がなければ、従来どおり1行ずつ別のレースとして扱う
    race_cols = [c for c in ["date", "venue_code", "race_no"] if c in df.columns]
    df["race_id"] = df.groupby(race_cols).ngroup() if race_cols else df.index

    # 直近1年をテスト・それ以前を学習データとして時系列分割
    mask_test = None
    if "date" in df.columns:
        df_dates = df["date"].astype(int).astype(str)
        cutoff = df_dates.max()
        # うるう年（2/29等）に対応するため datetime で安全に1年引く
        cutoff_date = datetime.strptime(cutoff, "%Y%m%d").date()
        try:
            cutoff_1y_date = cutoff_date.replace(year=cutoff_date.year - 1)
        except ValueError:
            # 2/29 → 2/28 にフォールバック
            cutoff_1y_date = cutoff_date.replace(year=cutoff_date.year - 1, day=28)
        mask_test = df_dates >= cutoff_1y_date.strftime("%Y%m%d")
    if mask_test is None or mask_test.all():
        # 時系列分割できない場合はランダム分割（相手との比較が崩れないよう、レース単位で分ける）
        _, test_races = train_test_split(
            df["race_id"].unique(), test_size=0.2, random_state=42
        )
        mask_test = df["race_id"].isin(test_races)

    # 的中率の測定用モデル（直近1年を学習に含めない）
    eval_model = _fit_model(df[~mask_test])

    # バックテスト的中率: 各レースで最も確率が高い艇が実際の1着かを計算
    df_test = df[mask_test].copy()
    X_test = add_relative_features(df_test[FEATURES], df_test["race_id"])
    df_test["pred_prob"] = eval_model.predict_proba(X_test[MODEL_FEATURES])[:, 1]

    group_cols = [c for c in ["date", "venue_code", "race_no"] if c in df_test.columns]
    if group_cols:
        df_test["pred_first"] = (
            df_test.groupby(group_cols)["pred_prob"]
            .transform(lambda x: (x == x.max()).astype(int))
        )
        hit = (df_test["pred_first"] == 1) & (df_test["is_first"] == 1)
        races = df_test.groupby(group_cols).ngroups
    else:
        df_test["pred_first"] = (
            df_test["pred_prob"] == df_test["pred_prob"].max()
        ).astype(int)
        hit = (df_test["pred_first"] == 1) & (df_test["is_first"] == 1)
        races = max(len(df_test) // 6, 1)

    accuracy = float(hit.sum()) / races if races > 0 else 0.0

    # 連単の確率の補正割合も、学習に使っていない直近1年で決める
    combo_scale = fit_combo_scale(df_test)

    # 本番用モデル：直近1年も含む全データで学習し直す（最新の結果を予想に反映するため）
    model = _fit_model(df)

    os.makedirs("data", exist_ok=True)
    joblib.dump(
        {"model": model, "accuracy": accuracy, "combo_scale": combo_scale}, MODEL_PATH
    )
    print(f"モデル保存完了: {MODEL_PATH}")
    print(f"バックテスト単勝的中率: {accuracy:.1%}（{races}レース）")
    print(f"連単の補正割合: {combo_scale}")
    return accuracy


def load_model() -> tuple:
    """
    model.pkl をロードして (model, accuracy) を返す。
    ファイル未存在時は FileNotFoundError を raise する。
    """
    if not os.path.exists(MODEL_PATH):
        raise FileNotFoundError(f"モデルファイルが見つかりません: {MODEL_PATH}")
    payload = joblib.load(MODEL_PATH)
    return payload["model"], payload["accuracy"]


def load_combo_scale() -> dict:
    """model.pkl から連単の確率の補正割合を返す。古い形式で値がなければ空（補正なし）。"""
    return joblib.load(MODEL_PATH).get("combo_scale", {})


def predict_proba(model, features_df: pd.DataFrame) -> np.ndarray:
    """
    1レース分（通常6艇）の特徴量DataFrameを受け取り、各艇の1着確率配列を返す。
    返り値: shape(n,) の確率配列（合計≒1.0に正規化済み）
    """
    # FEATURES列が不足している場合はNaNで補完
    for col in FEATURES:
        if col not in features_df.columns:
            features_df = features_df.copy()
            features_df[col] = np.nan

    # 受け取った行を1つのレースとして、相手と比べた指標を加える
    features = add_relative_features(features_df[FEATURES], np.zeros(len(features_df)))
    probs = model.predict_proba(features[MODEL_FEATURES])[:, 1]
    total = probs.sum()
    if total > 0:
        probs = probs / total
    return probs


if __name__ == "__main__":
    acc = train()
    print(f"完了: 的中率 {acc:.1%}")
