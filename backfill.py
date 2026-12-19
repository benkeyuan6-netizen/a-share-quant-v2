"""首次回填：建主板股票池（baostock，含名称过滤）并回填最近 120 个自然日的日 K。

用法：
    venv/bin/python backfill.py            # 建池 + 回填
    venv/bin/python backfill.py --sync     # 之后每日：增量同步到最新交易日
"""
import argparse
from datetime import date, timedelta
from pathlib import Path

from data_layer import DataLayer

DB_DEFAULT = str(Path(__file__).parent / "data" / "v21.db")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DB_DEFAULT)
    parser.add_argument("--days", type=int, default=120, help="回填窗口（自然日）")
    parser.add_argument("--sync", action="store_true", help="只做增量同步，不回填")
    parser.add_argument("--skip", default="", help="跳过的代码，逗号分隔，如 600166,000001")
    args = parser.parse_args()

    layer = DataLayer(args.db)
    if args.sync:
        layer.sync_today_bulk()
        return
    pool = layer.get_pool()
    skip = {c.strip() for c in args.skip.split(",") if c.strip()}
    if skip:
        before = len(pool)
        pool = pool[~pool["code"].isin(skip)]
        print(f"跳过 {sorted(skip)}：{before} -> {len(pool)} 只", flush=True)
    print(f"主板股票池 {len(pool)} 只", flush=True)
    start = (date.today() - timedelta(days=args.days)).strftime("%Y-%m-%d")
    print(f"回填窗口：{start} 至今", flush=True)
    layer.backfill(pool["code"].tolist(), start)


if __name__ == "__main__":
    main()
