"""Background synchronization state managers for DB and market overview."""

from __future__ import annotations

import datetime as dt
import os
import threading
import time

from market_data import sync_market_overview
from stock_db import db_session
from sync_data import sync_last_n_trading_days


class SyncManager:
    """Manage background synchronization threads and status logs."""

    def __init__(self, *, db_path: str, cache_dir: str) -> None:
        self.db_path = db_path
        self.cache_dir = cache_dir
        self._sync_lock = threading.Lock()
        self.sync_state: dict[str, object] = {
            "running": False,
            "started_at": None,
            "finished_at": None,
            "latest": None,
            "error": None,
            "logs": [],
        }
        self._market_lock = threading.Lock()
        self.market_sync_state: dict[str, object] = {
            "running": False,
            "error": None,
            "latest": None,
            "logs": [],
        }

    def _log(self, line: str) -> None:
        logs: list[str] = self.sync_state["logs"]  # type: ignore[assignment]
        ts = dt.datetime.now().strftime("%H:%M:%S")
        logs.append(f"[{ts}] {line}")
        if len(logs) > 500:
            del logs[: len(logs) - 500]

    def _market_log(self, line: str) -> None:
        logs = self.market_sync_state.get("logs")
        if isinstance(logs, list):
            logs.append(line)

    def start_db_sync(self) -> None:
        """Start a background market-data sync if none is already running."""
        with self._sync_lock:
            if bool(self.sync_state.get("running")):
                return
            self.sync_state["running"] = True
            self.sync_state["started_at"] = dt.datetime.now().isoformat(
                timespec="seconds"
            )
            self.sync_state["finished_at"] = None
            self.sync_state["latest"] = None
            self.sync_state["error"] = None
            self.sync_state["logs"] = []
            self._log("開始更新 DB…")

        def runner() -> None:
            t0 = time.time()
            try:
                self._log("同步近 101 個交易日（含自動補齊/刪除舊資料）")
                with db_session(self.db_path) as conn:
                    latest = sync_last_n_trading_days(
                        conn,
                        end_date=dt.date.today(),
                        keep_trading_days=101,
                        cache_dir=self.cache_dir,
                        use_cache=True,
                        per_day_delay=float(
                            os.environ.get("STOCK_FETCH_DELAY", "1.2")
                        ),
                        on_log=self._log,
                    )
                self._log(f"完成，同步至：{latest.isoformat()}")
                self.sync_state["latest"] = latest.isoformat()
            except Exception as exc:  # noqa: BLE001
                self._log(f"失敗：{exc}")
                self.sync_state["error"] = str(exc)
            finally:
                self.sync_state["running"] = False
                self.sync_state["finished_at"] = dt.datetime.now().isoformat(
                    timespec="seconds"
                )
                self._log(f"總耗時 {time.time() - t0:.1f}s")

        threading.Thread(target=runner, daemon=True).start()

    def start_market_sync(self) -> None:
        """Start a background market-overview sync if none is running."""
        with self._market_lock:
            if bool(self.market_sync_state.get("running")):
                return
            self.market_sync_state.update(
                running=True, error=None, latest=None, logs=[]
            )

        def runner() -> None:
            try:
                with db_session(self.db_path) as conn:
                    latest, errors = sync_market_overview(
                        conn,
                        end_date=dt.date.today(),
                        calendar_days=60,
                        recent_days=14,
                        cache_dir=self.cache_dir,
                        on_log=self._market_log,
                    )
                self.market_sync_state["latest"] = (
                    latest.isoformat() if latest else None
                )
                self.market_sync_state["error"] = (
                    "；".join(errors[-10:]) if errors else None
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                self.market_sync_state["error"] = str(exc)
            finally:
                self.market_sync_state["running"] = False

        threading.Thread(target=runner, daemon=True).start()

    def sync_state_snapshot(self) -> dict[str, object]:
        """Return a shallow JSON-serializable copy of the DB sync state."""
        return {
            "running": bool(self.sync_state.get("running")),
            "started_at": self.sync_state.get("started_at"),
            "finished_at": self.sync_state.get("finished_at"),
            "latest": self.sync_state.get("latest"),
            "error": self.sync_state.get("error"),
            "logs": list(self.sync_state.get("logs") or []),
        }
