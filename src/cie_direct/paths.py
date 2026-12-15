"""运行时文件（会话、缓存、调试输出）统一放在系统临时目录下的 cie-direct/。

tempfile.gettempdir()：macOS 为 $TMPDIR（每个用户独立），Linux 为 /tmp，Windows 为 %TEMP%。
"""

import tempfile
from pathlib import Path

STATE_DIR = Path(tempfile.gettempdir()) / "cie-direct"
STATE_DIR.mkdir(mode=0o700, exist_ok=True)

SESSION_FILE = STATE_DIR / "session.json"
CACHE_DIR = STATE_DIR / "cache"
DEBUG_DIR = STATE_DIR / "debug"
