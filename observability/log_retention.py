"""按保留期清理插件数据目录下的按日 JSONL 日志。

决策日志、候选池记录、发送门控记录都是「一天一个文件」的追加写入，
没有内置清理会让目录无限增长。这里按文件名里的日期做保留期清理：

- 只处理已知的三类按日日志，不碰模型目录、SQLite、配置等其它文件；
- 文件名解析不出日期就跳过，宁可留着也不误删；
- 保留期 ``0`` 表示不清理。
"""

from __future__ import annotations

import datetime as _dt
import re
from pathlib import Path
from typing import Iterable

#: 三类按日日志的文件名前缀。
DAILY_LOG_PATTERNS = (
    "decisions_*.jsonl",
    "candidate_pool_*.jsonl",
    "send_gate_dryrun_*.jsonl",
)
_DATE_SUFFIX = re.compile(r"_(\d{8})\.jsonl$")


def _file_date(path: Path) -> _dt.date | None:
    match = _DATE_SUFFIX.search(path.name)
    if not match:
        return None
    try:
        return _dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def cleanup_daily_logs(
    root: Path,
    retention_days: int,
    *,
    patterns: Iterable[str] = DAILY_LOG_PATTERNS,
    today: _dt.date | None = None,
) -> list[Path]:
    """删除超过保留期的按日日志，返回被删除的文件路径。

    ``retention_days`` 小于等于 0 时不做任何事。
    """

    if retention_days <= 0:
        return []
    root = Path(root)
    if not root.is_dir():
        return []
    cutoff = (today or _dt.date.today()) - _dt.timedelta(days=max(1, retention_days))
    removed: list[Path] = []
    seen: set[Path] = set()
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            file_date = _file_date(path)
            if file_date is None or file_date >= cutoff:
                continue
            try:
                path.unlink()
            except OSError:
                # 被占用或权限不足时保留，下次启动再试。
                continue
            removed.append(path)
    return removed
