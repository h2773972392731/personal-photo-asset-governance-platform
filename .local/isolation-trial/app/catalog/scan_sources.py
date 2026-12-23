from pathlib import Path, PurePosixPath

from django.conf import settings
from django.db.models import Q

from .models import ScanSelection

SHARED_SOURCE = "windows-shared"
LEGACY_SOURCE = "windows-test"


def photo_source_names():
    sources = list(settings.PHOTO_SOURCES)
    if settings.PHOTO_FOLDER_ROOT and SHARED_SOURCE not in sources:
        sources.append(SHARED_SOURCE)
    return sources


def selected_folders():
    saved = ScanSelection.objects.filter(pk=1).values_list(
        "folders", flat=True
    ).first()
    return [settings.PHOTO_FOLDER_LEGACY] if saved is None else saved


def shared_folder(relative):
    root = Path(settings.PHOTO_FOLDER_ROOT)
    if relative:
        parts = relative.split("/")
        if any(not part or part in {".", ".."} or "\\" in part for part in parts):
            raise ValueError("目录路径无效")
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_dir():
        raise ValueError("目录不可用")
    return path


def protected_folder(relative):
    path = PurePosixPath(relative.casefold())
    return any(
        path.is_relative_to(PurePosixPath(folder.casefold()))
        for folder in settings.PHOTO_FOLDER_EXCLUDED
    )


def scan_targets(job):
    if job.folders is None or not settings.PHOTO_FOLDER_ROOT:
        for source, path in settings.PHOTO_SOURCES.items():
            yield source, Path(path), Path(path), ()
        return

    shared = Path(settings.PHOTO_FOLDER_ROOT)
    legacy = shared / settings.PHOTO_FOLDER_LEGACY
    excluded = tuple(shared / name for name in settings.PHOTO_FOLDER_EXCLUDED)
    for relative in job.folders:
        target = shared / relative
        target_key = PurePosixPath(str(target).casefold())
        legacy_key = PurePosixPath(str(legacy).casefold())
        if target_key.is_relative_to(legacy_key):
            root = Path(settings.PHOTO_SOURCES[LEGACY_SOURCE])
            yield LEGACY_SOURCE, root, root.joinpath(*target.parts[len(legacy.parts):]), ()
        else:
            yield SHARED_SOURCE, shared, target, (*excluded, legacy)
            if legacy_key.is_relative_to(target_key):
                root = Path(settings.PHOTO_SOURCES[LEGACY_SOURCE])
                yield LEGACY_SOURCE, root, root, ()


def within(relative):
    return Q(relative_path__startswith=f"{relative}/") if relative != "." else Q()
