import re
from dataclasses import dataclass

from django.conf import settings

from .exercise import SOURCE as EXERCISE_SOURCE

from .scanner import json_digest
from .scan_sources import SHARED_SOURCE, protected_folder, selected_folders


class OperationConflict(ValueError):
    pass


class OperationRetry(OSError):
    pass


def path_parts(path):
    if not isinstance(path, str) or not path:
        raise OperationConflict("文件路径无效")
    parts = tuple(path.split("/"))
    for part in parts:
        if (
            not part
            or part.endswith((" ", "."))
            or re.search(r'[\\:<>"|?*\x00-\x1f]', part)
            or re.fullmatch(
                r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])",
                part.split(".")[0].rstrip(),
            )
        ):
            raise OperationConflict("文件路径含 Windows 保留名称或字符")
    return parts


@dataclass(frozen=True)
class OperationRoot:
    server: str
    share: str
    library: tuple
    quarantine: tuple


def operation_roots(sources, *, legacy_quarantine=None):
    roots = {}
    for source in sorted(set(sources)):
        if settings.PHOTO_EXERCISE_ROOT and source != EXERCISE_SOURCE:
            raise OperationConflict("真实照片来源只开放清单预览")
        data = settings.PHOTO_OPERATION_ROOTS.get(source)
        if not isinstance(data, dict):
            raise OperationConflict(f"来源 {source} 未启用 Windows 文件操作")
        server, share = data.get("server", ""), data.get("share", "")
        if (
            not isinstance(server, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", server)
            or not isinstance(share, str)
            or len(path_parts(share)) != 1
            or re.fullmatch(r"(?i:[a-z]|admin|ipc)\$", share)
        ):
            raise OperationConflict("请配置明确的 Windows 主机和照片操作共享")
        share_root = (
            settings.PHOTO_OPERATIONS_FOLLOW_SELECTION
            and source == SHARED_SOURCE
            and data.get("library") == ""
        )
        library = () if share_root else path_parts(data.get("library"))
        quarantine = path_parts(legacy_quarantine or data.get("quarantine"))
        if not share_root and paths_overlap(library, quarantine):
            raise OperationConflict("照片目录和隔离区必须是互不重叠的目录")
        roots[source] = OperationRoot(server, share, library, quarantine)
    return roots


def mapping_digest(roots):
    return json_digest(
        [
            [source, root.server, root.share, root.library, root.quarantine]
            for source, root in sorted(roots.items())
        ]
    )


def path_key(parts):
    return tuple(part.casefold() for part in parts)


def paths_overlap(left, right):
    shared = min(len(left), len(right))
    return path_key(left[:shared]) == path_key(right[:shared])


def library_path(root, relative_path):
    parts = (*root.library, *path_parts(relative_path))
    if paths_overlap(parts, root.quarantine):
        raise OperationConflict("隔离区不能作为照片来源")
    return parts


def check_selected_paths(roots, members):
    if not settings.PHOTO_OPERATIONS_FOLLOW_SELECTION:
        return
    folders = [path_key(path_parts(folder)) for folder in selected_folders()]
    for source, relative_path in members:
        parts = library_path(roots[source], relative_path)
        if protected_folder("/".join(parts)) or not any(
            len(parts) > len(folder) and path_key(parts[:len(folder)]) == folder
            for folder in folders
        ):
            raise OperationConflict("照片已移出所选目录，请重新选择目录后再操作")


def quarantine_path(root, batch_id, item):
    return (
        *root.quarantine,
        str(batch_id),
        *path_parts(item.source),
        *path_parts(item.relative_path),
    )
