# 目的：2連単・3連単の確率の計算と、実績に合わせた補正の割合の算出
# 作成日：2026-12-28
# 対象OS：Linux（Render）/ macOS
# 依存ライブラリ：pandas

import pandas as pd

# 補正の割合を決めるのに必要な最小レース数。これより少なければ補正しない（1.0）
_MIN_RACES = 1000


def _group(top_boat: int) -> str:
    """本命の艇番で補正の区分を返す。外側の艇が本命のときは、連単の確率のずれが大きいため分ける。"""
    return "inner" if top_boat <= 2 else "outer"


def raw_combo_prob(probs: list):
    """
    着順どおりに並べた1着確率（2艇分か3艇分）から、連単の確率を近似計算する（補正前）。
      2連単: P(A) × P(B)/(1-P(A))
      3連単: P(A) × P(B)/(1-P(A)) × P(C)/(1-P(A)-P(B))
    数値でも、レースごとに並べた Series でも計算できる。
    """
    result = probs[0]
    rest = 1.0 - probs[0]
    for p in probs[1:]:
        # 分母が0にならないよう下限を設ける
        denom = rest.clip(lower=1e-6) if isinstance(rest, pd.Series) else max(rest, 1e-6)
        result = result * (p / denom)
        rest = rest - p
    return result


def combo_prob(probs: list[float], boats: list[int], scale: dict) -> float:
    """
    補正後の連単の確率を返す。boats は1着確率の高い順の2艇か3艇、probs はその確率。
    補正の割合は確率上位の1点で決めているため、ほかの買い目には使わないこと。
    """
    factor = scale.get(f"{_group(boats[0])}_{len(boats)}", 1.0)
    return min(raw_combo_prob(probs) * factor, 1.0)


def fit_combo_scale(df: pd.DataFrame) -> dict:
    """
    確率上位の1点について、実際に当たった割合 ÷ 予測の平均 を求める。
    df は race_id・boat_no・pred_prob（モデルの出力）・rank（着順）を持つ、学習に使っていないデータ。
    返り値の例：{"inner_2": 0.92, "inner_3": 0.80, "outer_2": 0.71, "outer_3": 0.52}
    """
    if "rank" not in df.columns:
        return {}
    d = df[["race_id", "boat_no", "pred_prob", "rank"]].copy()
    # 予想時と同じく、レース内の合計を1にそろえる
    d["prob"] = d["pred_prob"] / d.groupby("race_id")["pred_prob"].transform("sum")
    d = d.sort_values(["race_id", "prob"], ascending=[True, False])
    d["place"] = d.groupby("race_id").cumcount() + 1
    d = d[d["place"] <= 3]
    prob = d.pivot(index="race_id", columns="place", values="prob")
    rank = d.pivot(index="race_id", columns="place", values="rank")
    group = d[d["place"] == 1].set_index("race_id")["boat_no"].map(_group)

    scale = {}
    for size in (2, 3):
        if size not in prob.columns:
            continue
        places = list(range(1, size + 1))
        predicted = raw_combo_prob([prob[i] for i in places])
        hit = (rank[places] == places).all(axis=1)
        for name in ("inner", "outer"):
            target = (group == name) & predicted.notna()
            if target.sum() >= _MIN_RACES:
                scale[f"{name}_{size}"] = float(hit[target].sum() / predicted[target].sum())
    return scale
