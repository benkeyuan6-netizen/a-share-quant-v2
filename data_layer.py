"""V2.1 数据层：baostock + SQLite（改编自 Sequoia-X 的 data/engine.py）。

改动（相对原版）：
1. get_all_symbols() 增加 V2.1 股票池过滤：主板前缀 000/001/002/003/600/601/603/605，
   名称不含 ST/退；同时返回名称，存入 stock_meta 表。
2. backfill() 起始日由配置传入（V2.1 计分只需最近 45 根 K 线，默认回填 120 个自然日）。

其余原样保留：前复权（adjustflag="2"）、单只失败重试 3 次、每 200 只重连、
已入库跳过、断点续跑、8 进程增量同步。
"""

import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

MAIN_PREFIXES = ("000", "001", "002", "003", "600", "601", "603", "605")

_CREATE_DAILY_SQL = """
CREATE TABLE IF NOT EXISTS stock_daily (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol   TEXT    NOT NULL,
    date     TEXT    NOT NULL,
    open     REAL,
    high     REAL,
    low      REAL,
    close    REAL,
    volume   REAL,
    turnover REAL,
    UNIQUE (symbol, date)
);
"""

_CREATE_META_SQL = """
CREATE TABLE IF NOT EXISTS stock_meta (
    code       TEXT PRIMARY KEY,
    name       TEXT,
    updated_at TEXT
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_symbol_date ON stock_daily (symbol, date);
"""


def _to_baostock_code(symbol: str) -> str:
    """纯数字代码转 baostock 格式：6/9 开头 -> sh，其余 -> sz。"""
    prefix = "sh" if symbol.startswith(("6", "9")) else "sz"
    return f"{prefix}.{symbol}"


def _bs_fetch_batch(tasks: list) -> list:
    """多进程 worker：独立 login，批量拉取 baostock 数据（前复权）。"""
    import baostock as bs

    bs.login()
    results = []
    for symbol, bs_code, start, end in tasks:
        rs = bs.query_history_k_data_plus(
            bs_code,
            "date,open,high,low,close,volume,amount",
            start_date=start,
            end_date=end,
            frequency="d",
            adjustflag="2",  # 前复权
        )
        if rs.error_code != "0":
            continue
        while rs.next():
            results.append([symbol] + rs.get_row_data())
    bs.logout()
    return results


class DataLayer:
    """V2.1 行情数据层：SQLite 存储 + baostock 同步。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_db()

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(_CREATE_DAILY_SQL)
            conn.execute(_CREATE_META_SQL)
            conn.execute(_CREATE_INDEX_SQL)
            conn.commit()

    # ── 股票池 ──

    def get_pool(self) -> pd.DataFrame:
        """通过 baostock 拿全市场 A 股，按 V2.1 口径过滤，返回 code/name。"""
        import baostock as bs

        lg = bs.login()
        if lg.error_code != "0":
            raise RuntimeError(f"baostock 登录失败: {lg.error_msg}")
        try:
            rs = bs.query_stock_basic(code_name="", code="")
            rows = []
            while rs.next():
                row = rs.get_row_data()
                code = row[0].split(".")[1]  # "sh.600000" -> "600000"
                name = row[1]
                status = row[4]  # "1" = 上市
                stock_type = row[5]  # "1" = 股票
                if status != "1" or stock_type != "1":
                    continue
                if not code.startswith(MAIN_PREFIXES):
                    continue
                if "ST" in name.upper() or "退" in name:
                    continue
                rows.append((code, name))
        finally:
            bs.logout()
        df = pd.DataFrame(rows, columns=["code", "name"]).drop_duplicates("code")
        with sqlite3.connect(self.db_path) as conn:
            df.assign(updated_at=date.today().isoformat()).to_sql(
                "stock_meta", conn, if_exists="replace", index=False
            )
        return df

    def get_local_pool(self) -> pd.DataFrame:
        """从本地 stock_meta 读股票池（离线可用）。"""
        with sqlite3.connect(self.db_path) as conn:
            return pd.read_sql("SELECT code, name FROM stock_meta", conn)

    # ── 读数 ──

    def get_ohlcv(self, symbol: str) -> pd.DataFrame:
        """读一只票的全部本地日 K，按日期升序。列：date/open/high/low/close/volume。"""
        with sqlite3.connect(self.db_path) as conn:
            df = pd.read_sql(
                "SELECT date, open, high, low, close, volume FROM stock_daily"
                " WHERE symbol = ? ORDER BY date",
                conn,
                params=(symbol,),
            )
        return df

    def _get_last_date(self, symbol: str) -> str | None:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT MAX(date) FROM stock_daily WHERE symbol = ?",
                (symbol,),
            ).fetchone()
        return row[0] if row and row[0] else None

    # ── 同步 ──

    def backfill(self, symbols: list[str], start_date: str) -> dict:
        """回填历史日 K（前复权）。单只失败重试 3 次，每 200 只重连，已入库跳过。"""
        import baostock as bs

        today_str = date.today().strftime("%Y-%m-%d")

        def _login() -> bool:
            lg = bs.login()
            if lg.error_code != "0":
                print(f"baostock 登录失败: {lg.error_msg}", flush=True)
                return False
            return True

        if not _login():
            return {"成功": 0, "跳过": 0, "失败": len(symbols)}

        success = skipped = failed = 0
        since_reconnect = 0
        try:
            for i, symbol in enumerate(symbols):
                last_date = self._get_last_date(symbol)
                if last_date and last_date >= today_str:
                    skipped += 1
                    continue
                since_reconnect += 1
                if since_reconnect >= 200:
                    bs.logout()
                    time.sleep(1)
                    if not _login():
                        print("重连失败，终止回填", flush=True)
                        return {"成功": success, "跳过": skipped, "失败": failed}
                    since_reconnect = 0
                start = start_date
                if last_date:
                    start = (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")
                bs_code = _to_baostock_code(symbol)
                rows, query_ok = [], False
                for attempt in range(3):
                    try:
                        rs = bs.query_history_k_data_plus(
                            bs_code,
                            "date,open,high,low,close,volume,amount",
                            start_date=start,
                            end_date=today_str,
                            frequency="d",
                            adjustflag="2",
                        )
                        if rs.error_code != "0":
                            raise RuntimeError(rs.error_msg)
                        rows = []
                        while rs.next():
                            rows.append(rs.get_row_data())
                        query_ok = True
                        break
                    except Exception as exc:
                        if attempt < 2:
                            time.sleep(2 ** (attempt + 1))
                            bs.logout()
                            time.sleep(1)
                            _login()
                        else:
                            print(f"[{symbol}] 3次重试均失败: {exc}", flush=True)
                if not query_ok:
                    failed += 1
                    continue
                if not rows:
                    skipped += 1
                    continue
                df = pd.DataFrame(rows, columns=["date", "open", "high", "low", "close", "volume", "amount"])
                for col in ["open", "high", "low", "close", "volume", "amount"]:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
                df = df.dropna(subset=["close"])
                df = df[df["volume"] > 0]
                if df.empty:
                    skipped += 1
                    continue
                df["symbol"] = symbol
                df = df.rename(columns={"amount": "turnover"})
                df = df[["symbol", "date", "open", "high", "low", "close", "volume", "turnover"]]
                try:
                    with sqlite3.connect(self.db_path) as conn:
                        df.to_sql("stock_daily", conn, if_exists="append", index=False, method="multi", chunksize=500)
                except sqlite3.IntegrityError:
                    pass
                success += 1
                if (i + 1) % 500 == 0:
                    print(f"已处理 {i + 1}/{len(symbols)}，成功 {success} 跳过 {skipped} 失败 {failed}", flush=True)
        finally:
            bs.logout()
        print(f"回填完成 — 成功: {success} | 跳过: {skipped} | 失败: {failed}", flush=True)
        return {"成功": success, "跳过": skipped, "失败": failed}

    def sync_today_bulk(self) -> int:
        """8 进程并行拉取增量数据（只拉本地 MAX(date) 之后的部分），写入 SQLite。"""
        from multiprocessing import Pool

        today_str = date.today().strftime("%Y-%m-%d")
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute("SELECT symbol, MAX(date) FROM stock_daily GROUP BY symbol").fetchall()
        if not rows:
            print("本地无股票数据，请先回填", flush=True)
            return 0
        tasks = []
        for symbol, last_date in rows:
            if last_date and last_date >= today_str:
                continue
            start = today_str
            if last_date:
                start = (date.fromisoformat(last_date) + timedelta(days=1)).strftime("%Y-%m-%d")
            tasks.append((symbol, _to_baostock_code(symbol), start, today_str))
        if not tasks:
            print("所有股票已是最新，无需更新", flush=True)
            return 0
        print(f"需要更新 {len(tasks)} 只股票，启动多进程并行拉取...", flush=True)
        n_workers = min(8, len(tasks))
        chunks = [tasks[i::n_workers] for i in range(n_workers)]
        # 2026-12-09 修：baostock 断线时 worker 会在 query 里无限挂起，旧的
        # pool.map() 没有任何超时，12月7日、12月9日两次同步都卡死在这里、
        # 日志停在上一行、最后被 cron 的 30 分钟超时杀掉。改成逐组取回 +
        # 总预算 1500 秒（12月8日成功那次约 18 分钟，留有余量），超时即
        # 终止进程池并报明确失败，不再无声卡住；每组完成都打印进度。
        import multiprocessing as mp

        deadline = time.time() + 1500
        batch_results = []
        with Pool(n_workers) as pool:
            it = pool.imap_unordered(_bs_fetch_batch, chunks)
            try:
                while len(batch_results) < n_workers:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise mp.TimeoutError("baostock 拉取超过 1500 秒总预算")
                    batch_results.append(it.next(timeout=remaining))
                    done_rows = sum(len(r) for r in batch_results)
                    print(
                        f"拉取进度 {len(batch_results)}/{n_workers} 组完成，累计 {done_rows} 条",
                        flush=True,
                    )
            except mp.TimeoutError as exc:
                pool.terminate()
                print(
                    f"同步失败：baostock 拉取超时（已完成 {len(batch_results)}/{n_workers} 组），"
                    f"进程池已终止，未写入任何新数据。原因：{exc}",
                    flush=True,
                )
                raise RuntimeError(
                    f"sync_today_bulk 超时：{len(batch_results)}/{n_workers} 组完成，"
                    "baostock 连接挂起"
                ) from exc
        all_rows = [r for batch in batch_results for r in batch]
        if not all_rows:
            print("无新数据（可能非交易日）", flush=True)
            return 0
        df = pd.DataFrame(all_rows, columns=["symbol", "date", "open", "high", "low", "close", "volume", "turnover"])
        for col in ["open", "high", "low", "close", "volume", "turnover"]:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        df = df.dropna(subset=["close"])
        df = df[df["volume"] > 0]
        count = len(df)
        # 2026-12-10 修：旧逻辑按日期全删（DELETE WHERE date = ?），但拉回的
        # 某日数据只覆盖 last_date 落后的少数票（如停牌后复牌），会把该日
        # 已入库的其余 2900 多只票整日删光只剩几十条（2026-12-07 即因此
        # 从 2994 条掉到 59 条）。改为只删本次拉回的 (symbol, date) 对。
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "DELETE FROM stock_daily WHERE symbol = ? AND date = ?",
                df[["symbol", "date"]].drop_duplicates().values.tolist(),
            )
            df.to_sql("stock_daily", conn, if_exists="append", index=False, method="multi", chunksize=500)
            conn.commit()
        print(f"sync_today_bulk: 写入 {count} 条数据", flush=True)
        return count
