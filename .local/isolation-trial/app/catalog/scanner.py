import hashlib
import json
import logging
import os
import stat
import subprocess
import time
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.db import transaction
from PIL import Image
from pillow_heif import register_heif_opener

from .capture_time import capture_values
from .exercise import SOURCE as EXERCISE_SOURCE
from .models import Photo, ScanIssue, ScanJob
from .scan_sources import SHARED_SOURCE, scan_targets, within

logger = logging.getLogger(__name__)
register_heif_opener()

PHOTO_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".heic",
    ".heif",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
    ".dng",
}
COMPANION_EXTENSIONS = {".mov", ".aae", ".xmp"}
UNSUPPORTED_IMAGE_EXTENSIONS = {
    ".arw",
    ".avif",
    ".bmp",
    ".cr2",
    ".cr3",
    ".gif",
    ".jxl",
    ".nef",
    ".orf",
    ".pef",
    ".psd",
    ".raf",
    ".raw",
    ".rw2",
}
EXIF_TAGS = (
    "-DateTimeOriginal",
    "-OffsetTimeOriginal",
    "-ContentIdentifier",
    "-ImageWidth",
    "-ImageHeight",
    "-FileType",
    "-Error",
    "-PreviewImage",
    "-JpgFromRaw",
)


def source_path(source, relative_path):
    if source == EXERCISE_SOURCE and settings.PHOTO_EXERCISE_ROOT:
        directory = settings.PHOTO_EXERCISE_ROOT
    elif source == SHARED_SOURCE and settings.PHOTO_FOLDER_ROOT:
        directory = settings.PHOTO_FOLDER_ROOT
    else:
        directory = settings.PHOTO_SOURCES[source]
    root = Path(directory).resolve(strict=True)
    path = root / relative_path
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise OSError("路径位于照片来源之外，或经过符号链接")
    return path


def fingerprint(stat_result):
    return stat_result.st_size, stat_result.st_mtime_ns


def file_digest(path, expected):
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as file:
        before = os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode) or fingerprint(before) != expected:
            raise OSError("文件在扫描期间变化")
        digest = hashlib.file_digest(file, "sha256").hexdigest()
        if fingerprint(os.fstat(file.fileno())) != expected:
            raise OSError("文件在读取期间变化")
    after = path.stat(follow_symlinks=False)
    if before.st_ino != after.st_ino or before.st_dev != after.st_dev:
        raise OSError("文件在读取期间被替换")
    if fingerprint(after) != expected:
        raise OSError("文件在读取期间变化")
    return digest


class ScanMetrics:
    def __init__(self, job):
        self.started_ns = time.monotonic_ns()
        self.previous_ms = job.duration_ms or 0
        self.hashed_files = job.hashed_files
        self.hashed_bytes = job.hashed_bytes

    def digest(self, path, expected):
        digest = file_digest(path, expected)
        self.hashed_files += 1
        self.hashed_bytes += expected[0]
        return digest

    def values(self):
        elapsed_ms = (time.monotonic_ns() - self.started_ns) // 1_000_000
        return {
            "duration_ms": self.previous_ms + elapsed_ms,
            "hashed_files": self.hashed_files,
            "hashed_bytes": self.hashed_bytes,
        }


def json_digest(value):
    encoded = json.dumps(
        value, ensure_ascii=False, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def image_metadata(path):
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            original = exif.get_ifd(34665)
            return {
                "capture_time": str(
                    original.get(36867) or exif.get(36867) or ""
                ),
                "offset": str(original.get(36881) or ""),
                "width": image.width,
                "height": image.height,
                "format": image.format or "",
            }
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return {"error": "无法读取照片元数据"}


def normalize_metadata(row):
    file_type = row.get("File:FileType", "")
    error = row.get("ExifTool:Error", "")
    if file_type == "DNG" and not any(
        key.endswith((":PreviewImage", ":JpgFromRaw")) for key in row
    ):
        error = error or "DNG 没有可用的内嵌预览"
    return {
        "capture_time": (
            row.get("ExifIFD:DateTimeOriginal")
            or row.get("IFD0:DateTimeOriginal")
            or row.get("XMP-exif:DateTimeOriginal", "")
        ),
        "offset": (
            row.get("ExifIFD:OffsetTimeOriginal")
            or row.get("IFD0:OffsetTimeOriginal", "")
        ),
        "content_id": row.get("Apple:ContentIdentifier")
        or row.get("Keys:ContentIdentifier", ""),
        "width": row.get("File:ImageWidth")
        or row.get("IFD0:ImageWidth")
        or row.get("QuickTime:ImageWidth"),
        "height": row.get("File:ImageHeight")
        or row.get("IFD0:ImageHeight")
        or row.get("QuickTime:ImageHeight"),
        "format": file_type,
        "error": error,
    }


def read_metadata(paths):
    if not settings.PHOTO_EXIFTOOL:
        return {
            path: image_metadata(path)
            for path in paths
            if path.suffix.lower() != ".mov"
        }

    try:
        process = subprocess.run(
            [
                settings.PHOTO_EXIFTOOL,
                "-json",
                "-G1",
                *EXIF_TAGS,
                *map(str, paths),
            ],
            capture_output=True,
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        return {path: {"error": "读取照片元数据超时"} for path in paths}
    try:
        rows = json.loads(process.stdout)
    except (ValueError, UnicodeError):
        rows = []
    result = {
        Path(row["SourceFile"]): normalize_metadata(row)
        for row in rows
        if "SourceFile" in row
    }
    for path in paths:
        result.setdefault(path, {"error": "无法读取照片元数据"})
    return result


def report_issue(job, source, path, reason):
    ScanIssue.objects.update_or_create(
        job=job,
        source=source,
        relative_path=str(path),
        defaults={"reason": reason},
    )


def photo_paths(job, source, root, folder, names):
    stats = {}
    complete = True
    for name in sorted(names):
        path = folder / name
        extension = path.suffix.lower()
        if extension in UNSUPPORTED_IMAGE_EXTENSIONS:
            report_issue(
                job, source, path.relative_to(root), "首版暂未支持此照片格式"
            )
        if extension not in PHOTO_EXTENSIONS | COMPANION_EXTENSIONS:
            continue
        try:
            stat_result = path.stat(follow_symlinks=False)
            if stat.S_ISREG(stat_result.st_mode):
                stats[path] = fingerprint(stat_result)
            else:
                report_issue(
                    job,
                    source,
                    path.relative_to(root),
                    "跳过符号链接或特殊文件",
                )
                complete = False
        except OSError as error:
            report_issue(job, source, path.relative_to(root), str(error))
            complete = False
    return stats, complete


def companions_for(
    path, stills_by_stem, companions_by_stem, paths_by_content_id, metadata
):
    same_stem = companions_by_stem[path.stem.casefold()]
    sidecars = [
        member for member in same_stem if member.suffix.lower() != ".mov"
    ]
    if sidecars and (
        len(stills_by_stem[path.stem.casefold()]) != 1
        or len(sidecars) != len({member.suffix.lower() for member in sidecars})
    ):
        return [], "附属文件归属不明确"

    content_id = metadata[path].get("content_id")
    if content_id:
        candidates = paths_by_content_id[content_id]
        movies = [
            member for member in candidates if member.suffix.lower() == ".mov"
        ]
        if len(candidates) != 2 or len(movies) != 1:
            return sidecars, "Live Photo 缺少唯一匹配的视频"
        return [*sidecars, *movies], ""
    if any(member.suffix.lower() == ".mov" for member in same_stem):
        return sidecars, "同名 MOV 需要确认是否属于 Live Photo"
    return sidecars, ""


def reusable_record(job, photo):
    # 全量测速从旧索引重新读取，续跑时仍可复用本批已经落库的结果。
    if photo and (
        job.mode != ScanJob.Mode.FULL or photo.last_seen_id == job.pk
    ):
        return photo
    return None


def index_photo(
    job,
    source,
    root,
    path,
    expected,
    previous,
    metadata,
    member_paths,
    stats,
    issue,
    metrics,
):
    relative = path.relative_to(root).as_posix()
    reusable = reusable_record(job, previous)
    prior_members = (
        {member["path"]: member for member in reusable.companions}
        if reusable
        else {}
    )
    sha256 = ""
    members = []
    try:
        if (
            reusable
            and (reusable.size, reusable.mtime_ns) == expected
            and reusable.sha256
        ):
            sha256 = reusable.sha256
        else:
            sha256 = metrics.digest(path, expected)
        for member_path in sorted(member_paths):
            member_relative = member_path.relative_to(root).as_posix()
            size, mtime_ns = stats[member_path]
            prior = prior_members.get(member_relative)
            if prior and (prior["size"], prior["mtime_ns"]) == (
                size,
                mtime_ns,
            ):
                member_sha = prior["sha256"]
            else:
                member_sha = metrics.digest(member_path, (size, mtime_ns))
            members.append(
                {
                    "path": member_relative,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "sha256": member_sha,
                    "type": member_path.suffix.lower().lstrip("."),
                }
            )
    except OSError as error:
        sha256 = ""
        issue = f"文件内容读取失败：{error}"

    issue = (issue or metadata.get("error", ""))[:400]
    digest = ""
    if sha256 and not issue:
        digest = json_digest(
            [sha256, sorted((m["type"], m["sha256"]) for m in members)]
        )
    capture_status, capture_local, _ = capture_values(metadata)
    return Photo(
        pk=previous.pk if previous else None,
        source=source,
        relative_path=relative,
        size=expected[0],
        mtime_ns=expected[1],
        sha256=sha256,
        asset_digest=digest,
        metadata=metadata,
        capture_status=capture_status,
        capture_local=capture_local,
        companions=members,
        issue=issue,
        present=True,
        last_seen=job,
    )


def save_scan_batch(job, new, changed, total_seen, metrics):
    with transaction.atomic():
        Photo.objects.bulk_create(new, batch_size=200)
        Photo.objects.bulk_update(
            changed,
            [
                "size",
                "mtime_ns",
                "sha256",
                "asset_digest",
                "metadata",
                "capture_status",
                "capture_local",
                "companions",
                "issue",
                "present",
                "last_seen",
            ],
            batch_size=200,
        )
        ScanJob.objects.filter(pk=job.pk).update(
            photos_seen=total_seen, **metrics.values()
        )


def scan_folder(job, source, root, folder, names, already_seen, metrics):
    stats, complete = photo_paths(job, source, root, folder, names)
    photos = [
        path for path in stats if path.suffix.lower() in PHOTO_EXTENSIONS
    ]
    if not photos:
        return 0, complete
    photo_set = set(photos)
    pending = []
    metadata = {}
    previous = {}
    for offset in range(0, len(photos), 400):
        relatives = [
            path.relative_to(root).as_posix()
            for path in photos[offset : offset + 400]
        ]
        previous.update(
            {
                root / row.relative_path: row
                for row in Photo.objects.filter(
                    source=source, relative_path__in=relatives
                )
            }
        )
    for path in photos:
        prior = reusable_record(job, previous.get(path))
        if (
            prior
            and (prior.size, prior.mtime_ns) == stats[path]
            and not prior.metadata.get("error")
        ):
            metadata[path] = prior.metadata
        else:
            pending.append(path)
    pending.extend(path for path in stats if path.suffix.lower() == ".mov")
    for offset in range(0, len(pending), 64):
        if ScanJob.objects.filter(pk=job.pk, pause_requested=True).exists():
            return 0, False
        metadata.update(read_metadata(pending[offset : offset + 64]))

    stills_by_stem = defaultdict(list)
    companions_by_stem = defaultdict(list)
    paths_by_content_id = defaultdict(list)
    for path in stats:
        by_stem = stills_by_stem if path in photo_set else companions_by_stem
        by_stem[path.stem.casefold()].append(path)
        content_id = metadata.get(path, {}).get("content_id")
        if content_id:
            paths_by_content_id[content_id].append(path)

    new, changed, seen = [], [], 0
    for path in photos:
        prior = previous.get(path)
        metadata.setdefault(path, {"error": "无法读取照片元数据"})
        members, issue = companions_for(
            path,
            stills_by_stem,
            companions_by_stem,
            paths_by_content_id,
            metadata,
        )
        row = index_photo(
            job,
            source,
            root,
            path,
            stats[path],
            prior,
            metadata[path],
            members,
            stats,
            issue,
            metrics,
        )
        (changed if row.pk else new).append(row)
        seen += 1
        if seen % 100 == 0:
            save_scan_batch(job, new, changed, already_seen + seen, metrics)
            new.clear()
            changed.clear()
            if ScanJob.objects.filter(
                pk=job.pk, pause_requested=True
            ).exists():
                break

    if new or changed:
        save_scan_batch(job, new, changed, already_seen + seen, metrics)
    return seen, complete and seen == len(photos)


def perform_scan(job, metrics):
    seen = 0
    incomplete_sources = 0
    targets = list(scan_targets(job))
    if job.exercise:
        if not settings.PHOTO_EXERCISE_ROOT:
            raise ValueError("尚未配置演示照片来源")
        root = Path(settings.PHOTO_EXERCISE_ROOT)
        targets = [(EXERCISE_SOURCE, root, root, ())]
    if not targets:
        raise ValueError("尚未配置照片来源")
    for source, root, target, excluded in targets:
        root_seen = 0
        walk_errors = []

        def walk_error(error):
            walk_errors.append(error)
            path = Path(error.filename) if error.filename else root
            relative = (
                path.relative_to(root)
                if path.is_relative_to(root)
                else Path(".")
            )
            report_issue(job, source, relative, str(error))

        if not target.is_dir() or target.resolve() != target:
            report_issue(
                job, source, target.relative_to(root), "照片来源不存在、不可访问或经过符号链接"
            )
            incomplete_sources += 1
            continue

        root_complete = True
        for folder, dirs, names in os.walk(target, onerror=walk_error):
            if ScanJob.objects.filter(
                pk=job.pk, pause_requested=True
            ).exists():
                return False, ""
            dirs[:] = sorted(
                name for name in dirs
                if all(
                    str(Path(folder) / name).casefold() != str(path).casefold()
                    for path in excluded
                )
            )
            relative = Path(folder).relative_to(root).as_posix()
            ScanJob.objects.filter(pk=job.pk).update(
                current_path=f"{source}/{relative}",
                photos_seen=seen,
                **metrics.values(),
            )
            count, complete = scan_folder(
                job, source, root, Path(folder), names, seen, metrics
            )
            seen += count
            root_seen += count
            root_complete = root_complete and complete

        if ScanJob.objects.filter(pk=job.pk, pause_requested=True).exists():
            return False, ""
        if walk_errors or not root_complete:
            incomplete_sources += 1
            continue
        unseen = Photo.objects.filter(source=source, present=True).exclude(
            last_seen=job
        )
        unseen = unseen.filter(within(target.relative_to(root).as_posix()))
        for path in excluded:
            unseen = unseen.exclude(within(path.relative_to(root).as_posix()))
        if root_seen:
            unseen.update(present=False)
        elif unseen.exists():
            report_issue(
                job,
                source,
                target.relative_to(root),
                "本次未读取到任何照片，已保留既有索引。请检查挂载",
            )
            incomplete_sources += 1

    ScanJob.objects.filter(pk=job.pk).update(photos_seen=seen)
    detail = (
        f"有 {incomplete_sources} 个来源未完整扫描，请检查异常并重试。"
        if incomplete_sources
        else ""
    )
    return True, detail


def run_queued_scan():
    from .media_lock import media_lock

    with media_lock() as acquired:
        if not acquired:
            return False
        return run_scan_with_lock()


def run_scan_with_lock():
    with transaction.atomic():
        job = (
            ScanJob.objects.select_for_update()
            .filter(status__in=[ScanJob.Status.QUEUED, ScanJob.Status.RUNNING])
            .first()
        )
        if job is None:
            return False
        job.status = ScanJob.Status.RUNNING
        job.detail = ""
        job.save(update_fields=["status", "detail", "updated_at"])
    metrics = ScanMetrics(job)
    try:
        completed, job.detail = perform_scan(job, metrics)
        job.status = (
            ScanJob.Status.COMPLETE if completed else ScanJob.Status.PAUSED
        )
    except Exception as error:
        logger.exception("照片扫描失败，批次 %s", job.pk)
        job.status = ScanJob.Status.FAILED
        job.detail = str(error)[:1500]
    updates = metrics.values()
    for field, value in updates.items():
        setattr(job, field, value)
    job.save(update_fields=["status", "detail", "updated_at", *updates])
    return True
