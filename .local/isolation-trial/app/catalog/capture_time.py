import re
from datetime import datetime


CAPTURE_PATTERN = re.compile(
    r"(\d{4})[:-](\d{1,2})[:-](\d{1,2})[ T](\d{1,2}):(\d{1,2}):(\d{1,2})"
    r"(?:\.\d+)?(?:\s*(上午|下午))?\s*(Z|[+-]\d{2}:?\d{2})?"
)


def capture_values(metadata):
    """返回状态、相机当地时间和记录的时区偏移。"""
    raw = str(metadata.get("capture_time") or "").strip()
    if not raw:
        return "missing", "", ""
    match = CAPTURE_PATTERN.fullmatch(raw)
    if not match:
        return "invalid", "", ""
    try:
        local = datetime(*map(int, match.groups()[:6]))
    except ValueError:
        return "invalid", "", ""
    marker, offset = match.groups()[6:]
    # 只接受与原有 24 小时值一致的中文后缀。
    if (marker == "上午" and local.hour >= 12) or (
        marker == "下午" and local.hour < 12
    ):
        return "invalid", "", ""
    return (
        "available",
        local.isoformat(sep=" ", timespec="seconds"),
        metadata.get("offset") or offset or "",
    )
