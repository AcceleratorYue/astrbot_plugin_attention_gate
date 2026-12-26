"""v0.10.0 Phase 0 请求追踪存储（SQLite）。

设计要点：
- 写路径不阻塞事件循环：record_* 只把记录放入 ``queue.Queue``，
  由后台 daemon 线程按批提交；
- 读路径使用短连接，WAL 模式下多读者可并发读取；
- 默认不落聊天正文：``content``/``text``/``prompt``/``completion_text``
  统一转成 ``content_hash``（sha256 前 16 位）与 ``content_len``；
- 图片 URL 去掉 query 参数后保留；
- 任何异常只记 debug 日志，绝不向调用方抛出；
- ``trace_enable=false`` 时全部写方法为空操作。

``get_trace`` / ``list_traces`` 返回的 trace dict 形状::

    {
        # traces 表固定列
        "trace_id", "ts", "mode", "umo", "group_id", "sender_id", "kind",
        "target_message_id", "action", "score", "released_at", "sent_at",
        "send_ok", "error",
        # JSON 列解析结果
        "hard_vetoes", "soft_vetoes", "extra",
        # extra 内容平铺（如 content_hash / content_len）
        ...,
        # 仅 get_trace 包含，按写入顺序排列
        "events": [{"id", "ts", "stage", "data"}, ...],
    }
"""

from __future__ import annotations

import hashlib
import json
import math
import queue
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

__all__ = ["TraceStore"]

_LOG_PREFIX = "[trace-store]"
_DB_FILENAME = "trace.db"

_DEFAULT_TRACE_ENABLE = True
_DEFAULT_STORE_CONTENT = False
_DEFAULT_RETENTION_DAYS = 3

_MAX_CONTENT_CHARS = 500
_MAX_REPR_CHARS = 1000
_MAX_SANITIZE_DEPTH = 6
_MAX_QUEUE_SIZE = 10000
_BATCH_SIZE = 200
_WRITE_TIMEOUT = 5.0
_READ_TIMEOUT = 2.0
_FLUSH_TIMEOUT = 2.0

_TEXT_FIELDS = frozenset({"content", "text", "prompt", "completion_text"})
_IMAGE_FIELD_HINTS = ("image", "img", "pic", "photo")
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "ok", "成功", "是", "开"})
_FALSE_STRINGS = frozenset(
    {"0", "false", "no", "off", "fail", "failed", "error", "否", "关"}
)

_TRACE_COLUMNS = (
    "trace_id",
    "ts",
    "mode",
    "umo",
    "group_id",
    "sender_id",
    "kind",
    "target_message_id",
    "action",
    "score",
    "hard_vetoes_json",
    "soft_vetoes_json",
    "released_at",
    "sent_at",
    "send_ok",
    "error",
    "extra_json",
)
_TRACE_COLUMN_SET = frozenset(_TRACE_COLUMNS)
_COLUMNS_SQL = ", ".join(_TRACE_COLUMNS)

_JSON_COLUMN_ALIASES = {
    "hard_vetoes": "hard_vetoes_json",
    "hard_vetoes_json": "hard_vetoes_json",
    "soft_vetoes": "soft_vetoes_json",
    "soft_vetoes_json": "soft_vetoes_json",
}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    ts REAL,
    mode TEXT,
    umo TEXT,
    group_id TEXT,
    sender_id TEXT,
    kind TEXT,
    target_message_id TEXT,
    action TEXT,
    score REAL,
    hard_vetoes_json TEXT,
    soft_vetoes_json TEXT,
    released_at REAL,
    sent_at REAL,
    send_ok INTEGER,
    error TEXT,
    extra_json TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT,
    ts REAL,
    stage TEXT,
    data_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(ts);
CREATE INDEX IF NOT EXISTS idx_traces_group ON traces(group_id);
CREATE INDEX IF NOT EXISTS idx_traces_action ON traces(action);
CREATE INDEX IF NOT EXISTS idx_events_trace ON events(trace_id);
"""

_INSERT_TRACE_SQL = (
    f"INSERT OR REPLACE INTO traces ({_COLUMNS_SQL}) "
    f"VALUES ({', '.join('?' for _ in _TRACE_COLUMNS)})"
)

_SENTINEL = object()
_MISSING = object()


def _safe_repr(value: Any, limit: int = _MAX_REPR_CHARS) -> str:
    """尽量不抛异常地转成可读文本，并截断到 limit。"""
    try:
        text = repr(value)
    except Exception:
        text = f"<unrepr {type(value).__name__}>"
    if len(text) > limit:
        return text[:limit] + "..."
    return text


def _json_default(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return _safe_repr(value)


def _dumps(value: Any) -> str:
    """序列化成 JSON 文本；失败时退回截断 repr，绝不抛出。"""
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            default=_json_default,
            separators=(",", ":"),
        )
    except Exception:
        try:
            return json.dumps(_safe_repr(value), ensure_ascii=False)
        except Exception:
            return "null"


def _loads(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _content_hash(text: str) -> str:
    data = text.encode("utf-8", "surrogatepass")
    return hashlib.sha256(data).hexdigest()[:16]


def _strip_image_url(url: str) -> str:
    """去掉图片 URL 的 query 参数，其余部分保留。"""
    if not isinstance(url, str) or "?" not in url:
        return url
    try:
        parts = urlsplit(url)
    except Exception:
        return url
    if not parts.query:
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))


def _opt_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return result


def _opt_bool_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_STRINGS:
            return 1
        if text in _FALSE_STRINGS:
            return 0
    return None


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:
        return _safe_repr(value)


def _is_image_key(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in _IMAGE_FIELD_HINTS)


def _clamp_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 50
    if value <= 0:
        return 50
    return min(value, 1000)


def _retention_value(value: Any, default: int) -> int:
    try:
        days = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(1, days)


def _close_quiet(conn: sqlite3.Connection | None) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:
        pass


class TraceStore:
    """请求追踪的 SQLite 存储（Phase 0）。

    构造时同步建表，随后启动后台写入线程；构造失败只降级为
    ``enabled=False``，不向调用方抛异常。
    """

    def __init__(
        self,
        data_dir: str | Path,
        config_getter: Callable[[str, Any], Any] | None = None,
        logger: Any = None,
        now: Any = None,
    ) -> None:
        self._config_getter = config_getter
        self._logger = logger
        self._now = now
        self._store_content = _DEFAULT_STORE_CONTENT
        self._enabled = False
        self._closed = False
        self._db_path: Path | None = None
        self._queue: queue.Queue = queue.Queue(maxsize=_MAX_QUEUE_SIZE)
        self._thread: threading.Thread | None = None
        try:
            self._setup(data_dir)
        except Exception as exc:
            self._debug("初始化失败，已禁用 trace 存储: %s", exc)
            self._enabled = False
            self._db_path = None

    # ------------------------------------------------------------------
    # 初始化
    # ------------------------------------------------------------------

    def _setup(self, data_dir: str | Path) -> None:
        self._store_content = self._flag("trace_store_content", _DEFAULT_STORE_CONTENT)
        if not self._flag("trace_enable", _DEFAULT_TRACE_ENABLE):
            self._debug("trace_enable=false，跳过 trace 存储初始化")
            return
        if data_dir is None:
            raise ValueError("data_dir 为空")
        root = Path(data_dir)
        root.mkdir(parents=True, exist_ok=True)
        db_path = root / _DB_FILENAME
        self._db_path = db_path
        self._init_schema(db_path)
        self._enabled = True
        thread = threading.Thread(
            target=self._worker_main,
            name="trace-store-writer",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _init_schema(self, db_path: Path) -> None:
        conn = self._connect(db_path)
        try:
            conn.executescript(_SCHEMA_SQL)
            conn.commit()
        finally:
            _close_quiet(conn)

    def _connect(
        self,
        db_path: Path | None = None,
        timeout: float = _WRITE_TIMEOUT,
    ) -> sqlite3.Connection:
        path = self._db_path if db_path is None else db_path
        if path is None:
            raise sqlite3.OperationalError("trace 数据库未初始化")
        conn = sqlite3.connect(str(path), timeout=timeout)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        except Exception:
            _close_quiet(conn)
            raise
        return conn

    def _read_conn(self) -> sqlite3.Connection | None:
        path = self._db_path
        if path is None:
            return None
        try:
            if not path.exists():
                return None
            conn = sqlite3.connect(str(path), timeout=_READ_TIMEOUT)
            conn.execute(f"PRAGMA busy_timeout={int(_READ_TIMEOUT * 1000)}")
        except Exception as exc:
            self._debug("打开 trace 数据库读取失败: %s", exc)
            return None
        return conn

    # ------------------------------------------------------------------
    # 配置与时钟
    # ------------------------------------------------------------------

    def _get_config(self, key: str, default: Any) -> Any:
        getter = self._config_getter
        if getter is None:
            return default
        try:
            value = getter(key, default)
        except Exception as exc:
            self._debug("读取配置 %s 失败: %s", key, exc)
            return default
        return default if value is None else value

    def _flag(self, key: str, default: bool) -> bool:
        value = self._get_config(key, default)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            text = value.strip().lower()
            if text in _TRUE_STRINGS:
                return True
            if text in _FALSE_STRINGS:
                return False
            return default
        return bool(value)

    def _retention_days(self) -> int:
        value = self._get_config("trace_retention_days", _DEFAULT_RETENTION_DAYS)
        return _retention_value(value, _DEFAULT_RETENTION_DAYS)

    def _now_ts(self) -> float:
        source = self._now
        try:
            value = source() if callable(source) else source
            if value is None:
                return time.time()
            result = float(value)
            if not math.isfinite(result):
                return time.time()
            return result
        except Exception:
            return time.time()

    def _debug(self, message: str, *args: Any) -> None:
        logger = self._logger
        if logger is None:
            return
        try:
            logger.debug(f"{_LOG_PREFIX} {message}", *args)
        except Exception:
            pass

    @property
    def enabled(self) -> bool:
        return bool(self._enabled and not self._closed)

    @staticmethod
    def new_trace_id() -> str:
        return uuid.uuid4().hex

    # ------------------------------------------------------------------
    # 脱敏
    # ------------------------------------------------------------------

    def _sanitize_value(self, value: Any, depth: int = 0) -> Any:
        if depth > _MAX_SANITIZE_DEPTH:
            return _safe_repr(value)
        if isinstance(value, dict):
            return self._sanitize_mapping(value, depth)
        if isinstance(value, (list, tuple)):
            return [self._sanitize_value(item, depth + 1) for item in value]
        if isinstance(value, (set, frozenset)):
            ordered = sorted(value, key=_safe_repr)
            return [self._sanitize_value(item, depth + 1) for item in ordered]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return _safe_repr(value)

    def _sanitize_mapping(
        self,
        payload: dict,
        depth: int = 0,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        texts: list[str] = []
        for raw_key, value in payload.items():
            key = raw_key if isinstance(raw_key, str) else str(raw_key)
            if key in _TEXT_FIELDS and isinstance(value, str):
                texts.append(value)
                if self._store_content:
                    result[key] = value[:_MAX_CONTENT_CHARS]
                continue
            if key in _TEXT_FIELDS and value is not None:
                result[key] = self._sanitize_value(value, depth + 1)
                continue
            if _is_image_key(key):
                result[key] = self._sanitize_images(value, depth + 1)
                continue
            result[key] = self._sanitize_value(value, depth + 1)
        if texts:
            joined = "\n".join(texts)
            result["content_hash"] = _content_hash(joined)
            result["content_len"] = len(joined)
        return result

    def _sanitize_images(self, value: Any, depth: int) -> Any:
        if depth > _MAX_SANITIZE_DEPTH:
            return _safe_repr(value)
        if isinstance(value, str):
            return _strip_image_url(value)
        if isinstance(value, dict):
            return self._sanitize_mapping(value, depth)
        if isinstance(value, (list, tuple)):
            return [self._sanitize_images(item, depth + 1) for item in value]
        if isinstance(value, (set, frozenset)):
            ordered = sorted(value, key=_safe_repr)
            return [self._sanitize_images(item, depth + 1) for item in ordered]
        if value is None or isinstance(value, (int, float, bool)):
            return value
        return _safe_repr(value)

    def _coerce_extra(self, value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            parsed = _loads(value, _MISSING)
            if parsed is _MISSING:
                return {"extra_hash": _content_hash(value), "extra_len": len(value)}
            value = parsed
        sanitized = self._sanitize_value(value)
        if isinstance(sanitized, dict):
            return sanitized
        return {"value": sanitized}

    @staticmethod
    def _column_value(column: str, value: Any) -> Any:
        if column in ("ts", "score", "released_at", "sent_at"):
            return _opt_float(value)
        if column == "send_ok":
            return _opt_bool_int(value)
        if column in ("hard_vetoes_json", "soft_vetoes_json"):
            if value is None:
                return None
            if isinstance(value, str):
                parsed = _loads(value, _MISSING)
                if parsed is _MISSING:
                    return _dumps(_safe_repr(value))
                return _dumps(parsed)
            return _dumps(value)
        return _opt_str(value)

    def _split_trace_fields(
        self,
        payload: dict,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        sanitized = self._sanitize_mapping(payload)
        extra: dict[str, Any] = {}
        raw_extra = sanitized.pop("extra_json", None)
        if raw_extra is not None:
            extra.update(self._coerce_extra(raw_extra))
        explicit_extra = sanitized.pop("extra", None)
        if explicit_extra is not None:
            extra.update(self._coerce_extra(explicit_extra))
        columns: dict[str, Any] = {}
        for key, value in sanitized.items():
            column = _JSON_COLUMN_ALIASES.get(key)
            if column is not None:
                columns[column] = self._column_value(column, value)
            elif key in _TRACE_COLUMN_SET:
                columns[key] = self._column_value(key, value)
            else:
                extra[key] = value
        return columns, extra

    # ------------------------------------------------------------------
    # 写入（全部只入队）
    # ------------------------------------------------------------------

    def _enqueue(self, item: Any) -> None:
        try:
            self._queue.put_nowait(item)
        except queue.Full:
            self._debug("写入队列已满，丢弃一条 trace 记录")
        except Exception as exc:
            self._debug("trace 记录入队失败: %s", exc)

    def record_trace(self, trace: dict) -> str:
        trace_id = ""
        try:
            payload = trace if isinstance(trace, dict) else {"payload": trace}
            raw_id = payload.get("trace_id")
            trace_id = str(raw_id).strip() if raw_id else ""
            if not trace_id:
                trace_id = self.new_trace_id()
            if not self.enabled:
                return trace_id
            columns, extra = self._split_trace_fields(payload)
            columns.pop("trace_id", None)
            columns["trace_id"] = trace_id
            if columns.get("ts") is None:
                columns["ts"] = self._now_ts()
            row = {column: columns.get(column) for column in _TRACE_COLUMNS}
            row["extra_json"] = _dumps(extra)
            values = tuple(row[column] for column in _TRACE_COLUMNS)
            self._enqueue(("trace", values))
        except Exception as exc:
            self._debug("记录 trace 失败: %s", exc)
        return trace_id or self.new_trace_id()

    def update_trace(self, trace_id: str, **fields: Any) -> None:
        try:
            if not self.enabled or not fields:
                return
            tid = str(trace_id or "").strip()
            if not tid:
                return
            columns, extra_patch = self._split_trace_fields(fields)
            columns.pop("trace_id", None)
            columns.pop("extra_json", None)
            if not columns and not extra_patch:
                return
            self._enqueue(("update", tid, columns, extra_patch))
        except Exception as exc:
            self._debug("更新 trace 失败: %s", exc)

    def record_event(
        self,
        trace_id: str,
        stage: str,
        data: dict | None = None,
    ) -> None:
        try:
            if not self.enabled:
                return
            tid = str(trace_id or "").strip()
            if not tid:
                self._debug("record_event 缺少 trace_id，已忽略")
                return
            sanitized = self._sanitize_value({} if data is None else data)
            if not isinstance(sanitized, (dict, list)):
                sanitized = {"data": sanitized}
            record = (
                tid,
                self._now_ts(),
                _opt_str(stage) or "",
                _dumps(sanitized),
            )
            self._enqueue(("event", record))
        except Exception as exc:
            self._debug("记录 trace 事件失败: %s", exc)

    # ------------------------------------------------------------------
    # 后台写入线程
    # ------------------------------------------------------------------

    def _worker_main(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            try:
                conn = self._connect()
                self._auto_prune(conn)
            except Exception as exc:
                self._debug("写入线程初始化失败: %s", exc)
                self._enabled = False
                return
            while True:
                item = self._queue.get()
                if item is _SENTINEL:
                    return
                batch = [item]
                stop = False
                while len(batch) < _BATCH_SIZE:
                    try:
                        nxt = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is _SENTINEL:
                        stop = True
                        break
                    batch.append(nxt)
                self._apply_batch(conn, batch)
                if stop:
                    return
        except Exception as exc:
            self._debug("写入线程异常退出: %s", exc)
            self._enabled = False
        finally:
            _close_quiet(conn)
            self._release_pending_waiters()

    def _apply_batch(
        self,
        conn: sqlite3.Connection,
        batch: list[Any],
    ) -> None:
        for item in batch:
            try:
                self._apply_op(conn, item)
            except Exception as exc:
                self._debug("写入 trace 记录失败: %s", exc)
        try:
            conn.commit()
        except Exception as exc:
            self._debug("提交 trace 批量写入失败: %s", exc)
            try:
                conn.rollback()
            except Exception:
                pass
        for item in batch:
            if isinstance(item, tuple) and item and item[0] == "flush":
                try:
                    item[1].set()
                except Exception:
                    pass

    def _apply_op(self, conn: sqlite3.Connection, item: tuple) -> None:
        kind = item[0]
        if kind == "trace":
            conn.execute(_INSERT_TRACE_SQL, item[1])
        elif kind == "event":
            conn.execute(
                "INSERT INTO events (trace_id, ts, stage, data_json) "
                "VALUES (?, ?, ?, ?)",
                item[1],
            )
        elif kind == "update":
            self._apply_update(conn, item[1], item[2], item[3])
        elif kind == "prune":
            cutoff, box, done = item[1], item[2], item[3]
            removed = 0
            try:
                removed = self._prune_rows(conn, cutoff)
                conn.commit()
            except Exception as exc:
                self._debug("清理过期 trace 失败: %s", exc)
                try:
                    conn.rollback()
                except Exception:
                    pass
                removed = 0
            box[0] = int(removed)
            done.set()

    def _apply_update(
        self,
        conn: sqlite3.Connection,
        trace_id: str,
        columns: dict[str, Any],
        extra_patch: dict[str, Any],
    ) -> None:
        if columns:
            assignments = ", ".join(f"{column} = ?" for column in columns)
            values = [*columns.values(), trace_id]
            conn.execute(
                f"UPDATE traces SET {assignments} WHERE trace_id = ?",
                values,
            )
        if not extra_patch:
            return
        row = conn.execute(
            "SELECT extra_json FROM traces WHERE trace_id = ?",
            (trace_id,),
        ).fetchone()
        if row is None:
            return
        current = _loads(row[0], {})
        if not isinstance(current, dict):
            current = {"value": current}
        current.update(extra_patch)
        conn.execute(
            "UPDATE traces SET extra_json = ? WHERE trace_id = ?",
            (_dumps(current), trace_id),
        )

    def _prune_rows(self, conn: sqlite3.Connection, cutoff: float) -> int:
        cursor = conn.execute("DELETE FROM traces WHERE ts < ?", (float(cutoff),))
        removed = cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
        conn.execute(
            "DELETE FROM events WHERE trace_id NOT IN "
            "(SELECT trace_id FROM traces)"
        )
        return int(removed)

    def _auto_prune(self, conn: sqlite3.Connection) -> None:
        try:
            days = self._retention_days()
            cutoff = self._now_ts() - days * 86400.0
            removed = self._prune_rows(conn, cutoff)
            conn.commit()
            if removed:
                self._debug("启动清理过期 trace: %s 条", removed)
        except Exception as exc:
            self._debug("启动清理过期 trace 失败: %s", exc)
            try:
                conn.rollback()
            except Exception:
                pass

    def _release_pending_waiters(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return
            if not isinstance(item, tuple) or not item:
                continue
            try:
                if item[0] == "flush":
                    item[1].set()
                elif item[0] == "prune":
                    item[3].set()
            except Exception:
                continue

    # ------------------------------------------------------------------
    # 读取（短连接）
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_trace(row: tuple) -> dict[str, Any]:
        data: dict[str, Any] = dict(zip(_TRACE_COLUMNS, row))
        hard_raw = data.pop("hard_vetoes_json", None)
        soft_raw = data.pop("soft_vetoes_json", None)
        extra_raw = data.pop("extra_json", None)
        data["hard_vetoes"] = _loads(hard_raw, None)
        data["soft_vetoes"] = _loads(soft_raw, None)
        extra = _loads(extra_raw, {})
        if not isinstance(extra, dict):
            extra = {"value": extra}
        data["extra"] = extra
        if data.get("send_ok") is not None:
            data["send_ok"] = bool(data["send_ok"])
        for key, value in extra.items():
            if isinstance(key, str) and key not in data:
                data[key] = value
        return data

    @staticmethod
    def _row_to_event(row: tuple) -> dict[str, Any]:
        data = _loads(row[3], {})
        if not isinstance(data, (dict, list)):
            data = {"value": data}
        return {"id": row[0], "ts": row[1], "stage": row[2], "data": data}

    def get_trace(self, trace_id: str) -> dict | None:
        try:
            tid = str(trace_id or "").strip()
            if not tid:
                return None
            conn = self._read_conn()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    f"SELECT {_COLUMNS_SQL} FROM traces WHERE trace_id = ?",
                    (tid,),
                ).fetchone()
                if row is None:
                    return None
                trace = self._row_to_trace(row)
                event_rows = conn.execute(
                    "SELECT id, ts, stage, data_json FROM events "
                    "WHERE trace_id = ? ORDER BY id ASC",
                    (tid,),
                ).fetchall()
                trace["events"] = [self._row_to_event(item) for item in event_rows]
                return trace
            finally:
                _close_quiet(conn)
        except Exception as exc:
            self._debug("读取 trace 失败: %s", exc)
            return None

    def list_traces(
        self,
        limit: int = 50,
        group_id: str = "",
        action: str = "",
        since: float = 0.0,
    ) -> list[dict]:
        try:
            conn = self._read_conn()
            if conn is None:
                return []
            clauses = ["ts >= ?"]
            since_value = _opt_float(since)
            params: list[Any] = [0.0 if since_value is None else since_value]
            group_text = str(group_id or "").strip()
            if group_text:
                clauses.append("group_id = ?")
                params.append(group_text)
            action_text = str(action or "").strip()
            if action_text:
                clauses.append("action = ?")
                params.append(action_text)
            params.append(_clamp_limit(limit))
            sql = (
                f"SELECT {_COLUMNS_SQL} FROM traces "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY ts DESC, rowid DESC LIMIT ?"
            )
            try:
                rows = conn.execute(sql, params).fetchall()
                traces = [self._row_to_trace(row) for row in rows]
                self._resolve_candidate_reasons(conn, traces)
            finally:
                _close_quiet(conn)
            return traces
        except Exception as exc:
            self._debug("列出 trace 失败: %s", exc)
            return []

    def _resolve_candidate_reasons(
        self, conn: sqlite3.Connection, traces: list[dict[str, Any]]
    ) -> None:
        """回填候选占位 trace 的最终 reason（只读推导，不改库）。

        早期 deferred 主动候选在入队时写入 ``reason=candidate_waiting``，后续判定
        只追加了 decision/release 事件、未更新 ``extra.reason``，导致列表原因栏
        清一色 candidate_waiting。这里对仍是占位的行批量查一次终态事件回填：
        - 有终态事件：回填真实 reason / action / score；
        - 超过 180 秒仍无终态（历史上被外层预算取消的候选）：标记为 candidate_aborted；
        - 3 分钟以内仍在途：保留 candidate_waiting 并标记 pending_judge。
        """

        pending_ids = [
            str(row.get("trace_id") or "")
            for row in traces
            if row.get("reason") == "candidate_waiting" and row.get("trace_id")
        ]
        if not pending_ids:
            return
        latest: dict[str, dict[str, Any]] = {}
        for start in range(0, len(pending_ids), 400):
            chunk = pending_ids[start : start + 400]
            placeholders = ", ".join("?" for _ in chunk)
            sql = (
                "SELECT trace_id, stage, data_json FROM events "
                f"WHERE trace_id IN ({placeholders}) "
                "AND stage IN ('decision', 'release', 'precheck') "
                "ORDER BY id ASC"
            )
            for tid, stage, dj in conn.execute(sql, chunk).fetchall():
                data = _loads(dj, {})
                if not isinstance(data, dict):
                    continue
                reason = str(data.get("reason") or "").strip()
                if not reason:
                    continue
                if stage == "precheck" and str(data.get("action") or "") != "drop":
                    continue
                latest[str(tid)] = data

        now = time.time()
        for row in traces:
            if row.get("reason") != "candidate_waiting":
                continue
            tid = str(row.get("trace_id") or "")
            ev = latest.get(tid)
            extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
            row["extra"] = extra
            if ev is not None:
                rsn = str(ev.get("reason") or "").strip()
                extra["reason"] = rsn
                row["reason"] = rsn
                act = str(ev.get("action") or "").strip()
                if act in ("reply", "silence", "wait", "drop"):
                    row["action"] = act
                score = _opt_float(ev.get("score"))
                if score is not None and row.get("score") is None:
                    row["score"] = score
                continue
            age = now - (_opt_float(row.get("ts")) or now)
            if age > 180.0:
                extra["reason"] = "candidate_aborted"
                row["reason"] = "candidate_aborted"
                row["aborted_candidate"] = True
            else:
                row["pending_judge"] = True

    def stats(self, window_seconds: float = 86400.0) -> dict:
        try:
            window = _opt_float(window_seconds)
            since = 0.0 if window is None or window <= 0 else self._now_ts() - window
            conn = self._read_conn()
            if conn is None:
                return self._empty_stats()
            try:
                total = conn.execute(
                    "SELECT COUNT(*) FROM traces WHERE ts >= ?",
                    (since,),
                ).fetchone()[0]
                by_action: dict[str, int] = {}
                for name, count in conn.execute(
                    "SELECT action, COUNT(*) FROM traces "
                    "WHERE ts >= ? GROUP BY action",
                    (since,),
                ):
                    by_action["" if name is None else str(name)] = int(count)
                by_mode: dict[str, int] = {}
                for name, count in conn.execute(
                    "SELECT mode, COUNT(*) FROM traces "
                    "WHERE ts >= ? GROUP BY mode",
                    (since,),
                ):
                    by_mode["" if name is None else str(name)] = int(count)
                send_ok = conn.execute(
                    "SELECT COUNT(*) FROM traces WHERE ts >= ? AND send_ok = 1",
                    (since,),
                ).fetchone()[0]
                send_failed = conn.execute(
                    "SELECT COUNT(*) FROM traces WHERE ts >= ? AND send_ok = 0",
                    (since,),
                ).fetchone()[0]
                avg_raw = conn.execute(
                    "SELECT AVG(score) FROM traces "
                    "WHERE ts >= ? AND score IS NOT NULL",
                    (since,),
                ).fetchone()[0]
            finally:
                _close_quiet(conn)
            return {
                "total": int(total or 0),
                "by_action": by_action,
                "by_mode": by_mode,
                "send_ok": int(send_ok or 0),
                "send_failed": int(send_failed or 0),
                "avg_score": None if avg_raw is None else round(float(avg_raw), 4),
            }
        except Exception as exc:
            self._debug("统计 trace 失败: %s", exc)
            return self._empty_stats()

    @staticmethod
    def _empty_stats() -> dict:
        return {
            "total": 0,
            "by_action": {},
            "by_mode": {},
            "send_ok": 0,
            "send_failed": 0,
            "avg_score": None,
        }

    # ------------------------------------------------------------------
    # 维护
    # ------------------------------------------------------------------

    def prune(self, days: int | None = None) -> int:
        try:
            if not self.enabled:
                return 0
            if days is None:
                retention = self._retention_days()
            else:
                retention = _retention_value(days, self._retention_days())
            cutoff = self._now_ts() - float(retention) * 86400.0
            box: list[int] = [0]
            done = threading.Event()
            try:
                self._queue.put(("prune", cutoff, box, done), timeout=_WRITE_TIMEOUT)
            except queue.Full:
                self._debug("清理任务入队失败: 队列已满")
                return 0
            if not done.wait(_WRITE_TIMEOUT):
                self._debug("清理任务等待超时")
                return 0
            return int(box[0])
        except Exception as exc:
            self._debug("清理 trace 失败: %s", exc)
            return 0

    def flush(self, timeout: float = 2.0) -> None:
        try:
            thread = self._thread
            if not self._enabled or thread is None or not thread.is_alive():
                return
            wait_seconds = max(0.0, float(timeout))
            done = threading.Event()
            try:
                self._queue.put(("flush", done), timeout=wait_seconds)
            except queue.Full:
                self._debug("flush 入队失败: 队列已满")
                return
            if not done.wait(wait_seconds):
                self._debug("flush 等待超时")
        except Exception as exc:
            self._debug("flush 失败: %s", exc)

    def close(self) -> None:
        try:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
            if thread is None:
                return
            try:
                self.flush(_FLUSH_TIMEOUT)
            except Exception as exc:
                self._debug("close 前 flush 失败: %s", exc)
            try:
                self._queue.put(_SENTINEL, timeout=1.0)
            except Exception:
                pass
            try:
                thread.join(timeout=_WRITE_TIMEOUT)
            except Exception:
                pass
            self._thread = None
        except Exception as exc:
            self._debug("close 失败: %s", exc)
