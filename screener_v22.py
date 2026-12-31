"""A股沪深主板强势股盘后初筛 V2.2：V2.1 五项信号打分 + 四重确认过滤。

V2.2 规则（2026-12-17 切换）：100 分之上再过四重确认——收盘站上 5 日线、
2 日回调浅于 -3%、距 20 日高点 5% 以内、20 日涨幅 <30%；输出 CSV 的
「V2.2合格」列为最终名单。单日 100 分 >60 只视为信号饱和、区分度低。
回测（2026-09-17~12-10，55 个交易日）：100 分票持有 5 天等权 -2.26%，
四重过滤后 -1.41%（样本期大盘偏弱，仍未转正）。

数据源二选一（--source）：
- sqlite（默认）：读本地 SQLite（baostock 前复权数据，见 data_layer.py），
  由每天收盘后自动同步任务保持最新。原版用 AKShare 前复权，口径一致；
  2026-12-04 全量 Diff 已验证：2928 只全对上，13 只 100 分票一致，
  收盘价 0 差异，仅 601618 一只评分分歧（两源均线信号边缘差异）。
- akshare：原版路径（ak.stock_zh_a_daily，qfq），保留作对照与退路。
  用此模式时建议加 --limit 和 --pause 0.2，避免触发接口限流。

原版文件：~/workspace/screener-runs/2026-12-04/screener_v21.py（未改动，留作 12-04 运行记录）。
本文件是合并后唯一的选股程序，2026-12-04 晚由 screener_v21_sqlite.py 更名而来。

《韭菜修行记》融合（2026-12-19）：①输出当日上涨家数环境标注，
上涨家数 <1300 标注「环境差慎做」；②退出纪律改为跌破前日最低价即走
（CSV 含「前日最低价」列）。回测 2026-09-17~12-11，V2.2 合格 406 只次：
基线 5 天 -1.38%；上涨家数>=1300 组 -1.09%（<1300 组 -1.64%）；
跌破前日最低退出 -0.49%（原跌破10日线或-5% 为 -1.30%）。仍未转正。

《市值沉浮》《逐利天机》融合（2026-12-19）：①上涨家数 >2200 标注
「过热慎追」（回测 1300-2200 组 5 天 -0.72%，>2200 组 -1.77%）；
②退出叠加涨5%止盈（CSV 含「止盈价(+5%)」列；上涨>=1300 子集
跌破前日低+涨5%止盈 -0.30%，单跌破前日低 -0.56%）。仍未转正。
收盘已跌破前日最低价的票在 CSV「已跌破前日低」列标注（2026-12-19
鱼批准，只标注不剔除；回测该组 26 只次 5 天 -2.56%/胜率27%，
未跌破组 380 只次 -1.30%）。

强势股笔记融合（2026-12-30 鱼拍板，先回测后融合）：①多头排列
（MA5>MA10>MA20）与收盘不破 MA10 在合格票中必然满足（467/467），
CSV 明示「多头排列」「不破MA10」列；②大盘跌日抗跌标注（扫描池
等权平均作大盘代理，代理<0 时个股涨幅>代理一半标抗跌否则未抗跌，
代理>=0 不标，只标注不剔除；回测抗跌组 5 日 -0.87% vs 未抗跌
-1.44%，少亏未转正）；③量价齐升近3日口径回测更差，不硬过滤，
只作盘中盯盘提醒。详见 annotate_results。
"""
import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

from data_layer import DataLayer

DB_DEFAULT = str(Path(__file__).parent / "data" / "v21.db")


def stock_pool_akshare():
    import akshare as ak

    # akshare 1.20.46 起改名：stock_zh_a_spot -> stock_zh_a_spot_sina；老版本用旧名
    spot = getattr(ak, "stock_zh_a_spot_sina", None) or ak.stock_zh_a_spot
    df = spot()
    df = df.rename(columns={"代码": "code", "名称": "name"})
    df["code"] = df["code"].astype(str).str.replace(r"^(sh|sz)", "", regex=True)
    if not {"code", "name"}.issubset(df.columns):
        raise ValueError(f"股票列表字段变化: {list(df.columns)}")
    df = df[["code", "name"]].copy()
    df["code"] = df["code"].astype(str).str.zfill(6)
    df["name"] = df["name"].astype(str)
    prefix = ("000", "001", "002", "003", "600", "601", "603", "605")
    ok = df["code"].str.startswith(prefix)
    ok &= ~df["name"].str.contains(r"ST|退", case=False, regex=True)
    return df[ok].drop_duplicates("code").reset_index(drop=True)


def _score_frame(code, name, d):
    """计分核心：与 V2.1 原版 score_one 的后半段逐行一致，只入参是已取好的 DataFrame。"""
    d = d.sort_values("date").tail(45).copy()
    for col in ("close", "open", "high", "low", "volume"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=["close", "open", "high", "low", "volume"])
    if len(d) < 30:
        return None, "有效数据不足"
    c, v = d["close"], d["volume"]
    price = float(c.iloc[-1])
    if not 0 < price < 50 or v.iloc[-1] <= 0:
        return None, None
    ma5, ma10, ma20 = [float(c.tail(n).mean()) for n in (5, 10, 20)]
    # 前3个交易日上涨，最近2个交易日缩量回调
    rise = d.iloc[-5:-2]
    pull = d.iloc[-2:]
    rise_gain = float(rise["close"].iloc[-1] / d["close"].iloc[-6] - 1)
    pull_gain = float(pull["close"].iloc[-1] / rise["close"].iloc[-1] - 1)
    rise_vol = float(rise["volume"].mean())
    pull_vol = float(pull["volume"].mean())
    vol_ratio = pull_vol / rise_vol if rise_vol > 0 else 999
    baseline_vol = float(d["volume"].iloc[-15:-5].mean())
    expansion = rise_vol / baseline_vol if baseline_vol > 0 else 0
    trend = ma5 > ma10 > ma20
    launch = rise_gain >= 0.03 and expansion >= 1.2
    correction = -0.06 <= pull_gain <= 0.015
    shrink = 0.25 <= vol_ratio <= 0.75
    support = price >= ma10 * 0.98
    score = 30 * trend + 25 * launch + 20 * correction + 15 * shrink + 10 * support
    # V2.2 确认过滤（2026-12-17 鱼批准切换）：满分之上再过四重确认，
    # 回测 2026-09-17~12-10：5 天等权 -2.26% -> -1.41%。
    gain20 = float(c.iloc[-1] / c.iloc[-21] - 1) if len(c) >= 21 else 0.0
    high20 = float(d["high"].tail(20).max())
    from_high20 = price / high20 - 1 if high20 > 0 else 0.0
    v22 = bool(score == 100 and price > ma5 and pull_gain > -0.03
               and from_high20 > -0.05 and gain20 < 0.30)
    return {
        "代码": code, "名称": name, "日期": str(d["date"].iloc[-1])[:10],
        "收盘价": round(price, 2), "评分": score,
        "均线多头": trend, "放量启动": launch, "温和回调": correction,
        "缩量整理": shrink, "守住支撑": support,
        "5日均线": round(ma5, 2), "10日均线": round(ma10, 2),
        "20日均线": round(ma20, 2), "启动涨幅%": round(rise_gain * 100, 2),
        "回调涨幅%": round(pull_gain * 100, 2),
        "回调量比": round(vol_ratio, 3), "启动放量倍数": round(expansion, 2),
        "20日涨幅%": round(gain20 * 100, 2), "距20日高点%": round(from_high20 * 100, 2),
        "当日涨跌幅%": round(float(c.iloc[-1] / c.iloc[-2] - 1) * 100, 2) if len(c) >= 2 else 0.0,
        "前日最低价": round(float(d["low"].iloc[-2]), 2) if len(d) >= 2 else round(price, 2),
        "止盈价(+5%)": round(price * 1.05, 2),
        "已跌破前日低": bool(len(d) >= 2 and price < float(d["low"].iloc[-2])),
        "V2.2合格": v22,
    }, None


def annotate_results(data):
    """强势股笔记融合（2026-12-30 鱼拍板，回测见 yu-stock-notes/backtest-2026-12-30.md）：
    ①多头排列（MA5>MA10>MA20）与收盘不破 MA10 在 V2.2 合格票中必然满足
    （467/467 全过），CSV 明示「多头排列」「不破MA10」两列，不改变选股；
    ②大盘跌日抗跌标注：扫描池当日涨跌幅等权平均作大盘代理，代理<0 时
    个股当日涨幅>代理一半标「抗跌」、否则「未抗跌」，代理>=0 不标（空）。
    只标注不剔除（回测抗跌组 5 日 -0.87% vs 未抗跌 -1.44%，少亏未转正）。
    ③量价齐升近3日口径回测更差，不硬过滤，只作盘中盯盘提醒。
    返回 (data, 市场环境 dict)。"""
    breadth = {}
    if data.empty or "当日涨跌幅%" not in data.columns:
        return data, breadth
    data = data.copy()
    data["多头排列"] = data["均线多头"].astype(bool)
    data["不破MA10"] = data["收盘价"] >= data["10日均线"]
    latest = data["日期"].max()
    day_mask = data["日期"] == latest
    day = data[day_mask]
    adv = int((day["当日涨跌幅%"] > 0).sum())
    pool_mean = float(day["当日涨跌幅%"].mean())
    if pool_mean < 0:
        data["抗跌标注"] = ""
        data.loc[day_mask, "抗跌标注"] = [
            "抗跌" if x > pool_mean / 2 else "未抗跌"
            for x in day["当日涨跌幅%"]]
    else:
        data["抗跌标注"] = ""
    breadth = {"日期": str(latest), "扫描家数": int(len(day)), "上涨家数": adv,
               "环境标注": ("环境差慎做（上涨家数<1300）" if adv < 1300 else
                    "过热慎追（上涨家数>2200）" if adv > 2200 else "环境正常"),
               "扫描池等权涨跌幅%": round(pool_mean, 2),
               "抗跌标注口径": ("大盘代理(扫描池等权)<0时个股涨幅>代理一半标抗跌否则未抗跌；代理>=0不标；只标注不剔除"
                            if pool_mean < 0 else "大盘代理(扫描池等权)>=0，今日不标抗跌"),
               "退出纪律": "有效期1-3天；跌破前日最低价即走；涨5%止盈"}
    return data, breadth


def score_one(code, name, layer=None):
    if layer is not None:
        d = layer.get_ohlcv(code)
        if d is None or len(d) < 30:
            return None, "历史数据不足"
        return _score_frame(code, name, d)
    import akshare as ak

    symbol = ("sh" if code.startswith("6") else "sz") + code
    # akshare 1.20.46 起改名：stock_zh_a_daily -> stock_zh_a_hist_sina；老版本用旧名
    daily = getattr(ak, "stock_zh_a_hist_sina", None) or ak.stock_zh_a_daily
    d = daily(symbol=symbol, adjust="qfq")
    if d is None or len(d) < 30:
        return None, "历史数据不足"
    return _score_frame(code, name, d)


def run(limit, output, pause, source="sqlite", db=DB_DEFAULT):
    layer = DataLayer(db) if source == "sqlite" else None
    pool = layer.get_local_pool() if layer is not None else stock_pool_akshare()
    total = min(limit, len(pool)) if limit else len(pool)
    print(f"股票池 {len(pool)} 只，本次计划扫描 {total} 只（数据源: {source}）", flush=True)
    rows, errors = [], []
    for i, row in enumerate(pool.head(total).itertuples(index=False), 1):
        code, name = row.code, row.name
        try:
            result, warning = score_one(code, name, layer=layer)
            if result:
                rows.append(result)
            if warning:
                errors.append({"代码": code, "问题": warning})
        except Exception as exc:
            errors.append({"代码": code, "问题": str(exc)[:240]})
        if i % 10 == 0 or i == total:
            print(f"已扫描 {i}/{total}，有效 {len(rows)}，异常 {len(errors)}", flush=True)
        if pause and i < total:
            time.sleep(pause)
    out = Path(output)
    out.parent.mkdir(parents=True, exist_ok=True)
    data = pd.DataFrame(rows)
    if not data.empty:
        data = data.sort_values(["评分", "启动放量倍数"], ascending=[False, False])
    data, breadth = annotate_results(data)
    data.to_csv(out, index=False, encoding="utf-8-sig")
    # 市场环境/抗跌标注见 annotate_results（融合出处见其 docstring）。
    report = {"运行时间": datetime.now().isoformat(timespec="seconds"),
              "数据源": source, "计划扫描": total, "成功读取": len(rows), "异常数": len(errors),
              "市场环境": breadth,
              "错误样本": errors[:30], "结果文件": str(out),
              "说明": "技术初筛，非交易建议；成功读取不等于数据为最新交易日"}
    out.with_suffix(".status.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n扫描状态:", json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    if not data.empty:
        print("\n评分前10只（非买入推荐）:")
        print(data.head(10)[["代码", "名称", "日期", "收盘价", "评分", "均线多头", "放量启动", "缩量整理"]].to_string(index=False))
    else:
        print("无有效结果，请先检查错误记录，不能解释为市场没有候选股。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="扫描数量，0表示全部（默认）")
    parser.add_argument("--output", default="results/v2_candidates.csv")
    parser.add_argument("--pause", type=float, default=0.0, help="akshare 模式建议 0.2")
    parser.add_argument("--source", choices=["sqlite", "akshare"], default="sqlite")
    parser.add_argument("--db", default=DB_DEFAULT)
    args = parser.parse_args()
    run(args.limit, args.output, args.pause, args.source, args.db)
