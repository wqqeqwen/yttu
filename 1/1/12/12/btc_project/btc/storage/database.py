"""
数据库模块 - SQLite持久化存储
记录所有交易、决策日志、账户快照
"""
import sqlite3
import json
from datetime import datetime, timezone
from utils.logger import get_logger

logger = get_logger("btc_trader.db")


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn = None

    def initialize(self):
        """创建表结构"""
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")  # 写入优化

        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT,
                action TEXT,
                price REAL,
                quantity REAL,
                pnl REAL,
                reason TEXT,
                confidence INTEGER DEFAULT 0,
                stop_loss REAL,
                take_profit REAL
            );

            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                trigger TEXT,
                input_json TEXT,
                output_json TEXT,
                actions_executed TEXT,
                risk_filtered TEXT
            );

            CREATE TABLE IF NOT EXISTS account_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                total_balance REAL,
                unrealized_pnl REAL,
                position_value REAL,
                daily_pnl REAL,
                margin_ratio REAL
            );

            CREATE TABLE IF NOT EXISTS position_episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                opened_at TEXT NOT NULL,
                side TEXT NOT NULL,
                peak_qty REAL NOT NULL,
                status TEXT DEFAULT 'open',
                closed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(timestamp);
            CREATE INDEX IF NOT EXISTS idx_decisions_ts ON decisions(timestamp);
            CREATE INDEX IF NOT EXISTS idx_snapshots_ts ON account_snapshots(timestamp);
        """)
        self.conn.commit()
        logger.info(f"数据库初始化完成: {self.db_path}")

    def insert_trade(self, symbol: str, side: str, action: str,
                     price: float, quantity: float,
                     reason: str = "", confidence: int = 0,
                     pnl: float = None, stop_loss: float = None,
                     take_profit: float = None):
        """插入交易记录"""
        ts = datetime.now(timezone.utc).isoformat()
        try:
            self.conn.execute(
                """INSERT INTO trades
                   (timestamp, symbol, side, action, price, quantity,
                    pnl, reason, confidence, stop_loss, take_profit)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ts, symbol, side, action, price, quantity,
                 pnl, reason, confidence, stop_loss, take_profit)
            )
            self.conn.commit()
        except Exception as e:
            logger.error(f"插入交易记录失败: {e}")

    def insert_decision(self, trigger: str, input_json: str,
                        output_json: str, actions_executed: str,
                        risk_filtered: str):
        """插入决策日志"""
        ts = datetime.now(timezone.utc).isoformat()
        try:
            self.conn.execute(
                """INSERT INTO decisions
                   (timestamp, trigger, input_json, output_json,
                    actions_executed, risk_filtered)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (ts, trigger, input_json, output_json,
                 actions_executed, risk_filtered)
            )
            self.conn.commit()
        except Exception as e:
            logger.error(f"插入决策日志失败: {e}")

    def insert_snapshot(self, total_balance: float, unrealized_pnl: float,
                        position_value: float, daily_pnl: float,
                        margin_ratio: float):
        """插入账户快照"""
        ts = datetime.now(timezone.utc).isoformat()
        try:
            self.conn.execute(
                """INSERT INTO account_snapshots
                   (timestamp, total_balance, unrealized_pnl,
                    position_value, daily_pnl, margin_ratio)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (ts, total_balance, unrealized_pnl,
                 position_value, daily_pnl, margin_ratio)
            )
            self.conn.commit()
        except Exception as e:
            logger.error(f"插入快照失败: {e}")

    def get_recent_trades(self, limit: int = 10) -> list[dict]:
        """获取最近N笔交易"""
        try:
            cursor = self.conn.execute(
                "SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,)
            )
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"查询交易记录失败: {e}")
            return []

    def get_daily_stats(self) -> dict:
        """获取今日交易统计"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        try:
            cursor = self.conn.execute(
                """SELECT
                     COUNT(*) as trade_count,
                     SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) as wins,
                     SUM(CASE WHEN pnl < 0 THEN 1 ELSE 0 END) as losses,
                     SUM(COALESCE(pnl, 0)) as total_pnl
                   FROM trades
                   WHERE timestamp >= ?""",
                (today,)
            )
            row = cursor.fetchone()
            return {
                "trade_count": row[0] or 0,
                "wins": row[1] or 0,
                "losses": row[2] or 0,
                "total_pnl": row[3] or 0,
            }
        except Exception as e:
            logger.error(f"查询日统计失败: {e}")
            return {"trade_count": 0, "wins": 0, "losses": 0, "total_pnl": 0}

    def get_recent_decisions_summary(self, limit: int = 3) -> list[dict]:
        """获取最近N轮决策摘要（只取actions_executed），供LLM了解近期操作历史"""
        try:
            cursor = self.conn.execute(
                """SELECT timestamp, trigger, actions_executed
                   FROM decisions
                   WHERE actions_executed != '[]'
                   ORDER BY id DESC LIMIT ?""",
                (limit,)
            )
            results = []
            for row in cursor.fetchall():
                actions_raw = json.loads(row[2]) if row[2] else []
                actions_brief = []
                for a in actions_raw:
                    brief = a.get("action", "")
                    if a.get("quantity"):
                        brief += f" qty={a['quantity']}"
                    if a.get("price"):
                        brief += f" @{a['price']}"
                    actions_brief.append(brief)
                results.append({
                    "time": row[0],
                    "trigger": row[1],
                    "actions": actions_brief,
                })
            return results
        except Exception as e:
            logger.error(f"查询决策摘要失败: {e}")
            return []

    def get_open_episode(self) -> dict:
        """获取当前进行中的持仓生命周期记录（无则返回空dict）"""
        try:
            cur = self.conn.execute(
                "SELECT id, opened_at, side, peak_qty FROM position_episodes "
                "WHERE status='open' ORDER BY id DESC LIMIT 1"
            )
            row = cur.fetchone()
            if not row:
                return {}
            return {"id": row[0], "opened_at": row[1],
                    "side": row[2], "peak_qty": row[3]}
        except Exception as e:
            logger.error(f"查询持仓episode失败: {e}")
            return {}

    def open_episode(self, side: str, qty: float) -> int:
        """开启新的持仓生命周期"""
        try:
            cur = self.conn.execute(
                "INSERT INTO position_episodes (opened_at, side, peak_qty, status) "
                "VALUES (?, ?, ?, 'open')",
                (datetime.now(timezone.utc).isoformat(), side, qty),
            )
            self.conn.commit()
            return cur.lastrowid
        except Exception as e:
            logger.error(f"创建持仓episode失败: {e}")
            return -1

    def update_episode_peak(self, episode_id: int, peak_qty: float):
        """更新episode的峰值数量（加仓后峰值上移）"""
        try:
            self.conn.execute(
                "UPDATE position_episodes SET peak_qty=? WHERE id=?",
                (peak_qty, episode_id),
            )
            self.conn.commit()
        except Exception as e:
            logger.error(f"更新episode峰值失败: {e}")

    def close_episode(self, episode_id: int):
        """关闭持仓生命周期（仓位已全平或方向已切换）"""
        try:
            self.conn.execute(
                "UPDATE position_episodes SET status='closed', closed_at=? WHERE id=?",
                (datetime.now(timezone.utc).isoformat(), episode_id),
            )
            self.conn.commit()
        except Exception as e:
            logger.error(f"关闭episode失败: {e}")

    def get_last_market_type_info(self) -> dict:
        """获取上一轮state中的market_type_info（raw/confirmed），
        供本轮做双轮迟滞确认。旧数据无此字段时返回空dict。"""
        try:
            cursor = self.conn.execute(
                """SELECT input_json FROM decisions
                   ORDER BY id DESC LIMIT 1"""
            )
            row = cursor.fetchone()
            if not row or not row[0]:
                return {}
            state = json.loads(row[0])
            info = state.get("market_type_info", {})
            return {
                "raw": info.get("raw", ""),
                "confirmed": info.get("confirmed", ""),
            }
        except Exception as e:
            logger.error(f"查询上轮market_type_info失败: {e}")
            return {}

    def get_last_decision_context(self) -> dict:
        """获取上一轮决策的关键上下文（market_type、confidence、direction、
        已执行动作类型），供LLM及校验层判断行情切换和防止重复减仓/加仓"""
        try:
            cursor = self.conn.execute(
                """SELECT output_json, actions_executed FROM decisions
                   ORDER BY id DESC LIMIT 1"""
            )
            row = cursor.fetchone()
            if not row or not row[0]:
                return {}
            output = json.loads(row[0])
            analysis = output.get("analysis", {})
            executed = []
            try:
                executed = [a.get("action", "") for a in json.loads(row[1] or "[]")]
            except Exception:
                pass
            return {
                "last_market_type": analysis.get("market_type", ""),
                "last_direction": analysis.get("direction", ""),
                "last_confidence": analysis.get("confidence", 0),
                "last_executed_actions": executed,
            }
        except Exception as e:
            logger.error(f"查询上轮决策上下文失败: {e}")
            return {}

    def close(self):
        if self.conn:
            self.conn.close()