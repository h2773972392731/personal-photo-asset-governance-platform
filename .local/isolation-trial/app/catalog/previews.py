import os
import stat
import subprocess
import time
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

from django.conf import settings
from PIL import Image, ImageOps

from .scanner import PHOTO_EXTENSIONS, fingerprint, source_path

PREVIEW_SIZES = {"thumb": 480, "large": 1800, "full": None}


def open_preview_image(path, stream=None):
    if path.suffix.lower() != ".dng" or not settings.PHOTO_EXIFTOOL:
        return Image.open(stream if stream is not None else path)

    for tag in ("-PreviewImage", "-JpgFromRaw"):
        if stream is not None:
            stream.seek(0)
        process = subprocess.run(
            [settings.PHOTO_EXIFTOOL, "-b", tag, "-" if stream is not None else str(path)],
            stdin=stream,
            capture_output=True,
            check=False,
            timeout=20,
        )
        if process.stdout and process.returncode == 0:
            return Image.open(BytesIO(process.stdout))
    raise OSError("DNG 没有可用的内嵌预览")


def live_thumbnail(directory, parts):
    # 逐级打开目录，保证读取的是该 SMB 路径当前的普通文件。
    root = Path(directory)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("无效的预览挂载点")
    path = root.joinpath(*parts)
    if path.suffix.lower() not in PHOTO_EXTENSIONS:
        raise ValueError("附属文件不支持图片预览")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        parent = None
        for component in path.parent.parts:
            parent = os.open(component, flags | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(path.name, flags | os.O_NONBLOCK, dir_fd=parent)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("不是普通文件")
        image = stack.enter_context(open_preview_image(path, stream))
        image.draft("RGB", (480, 480))
        oriented = ImageOps.exif_transpose(image)
        oriented.thumbnail((480, 480), Image.Resampling.LANCZOS)
        output = BytesIO()
        oriented.convert("RGB").save(output, "JPEG", quality=86)
        return output.getvalue()


def prune_cache(directory, keep):
    checkpoint = directory / ".last-prune"
    try:
        if time.time() - checkpoint.stat().st_mtime < 60:
            return
    except FileNotFoundError:
        pass
    checkpoint.touch()

    total = 0
    entries = []
    for path in directory.glob("*.jpg"):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        total += info.st_size
        if path != keep:
            entries.append((info.st_mtime, info.st_size, path))
    for _, size, path in sorted(entries):
        if total <= settings.PHOTO_PREVIEW_LIMIT:
            break
        path.unlink(missing_ok=True)
        total -= size


def preview_file(photo, preset):
    directory = settings.PHOTO_DATA_DIR / "previews"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"{photo.sha256}-{preset}.jpg"
    try:
        cached = target.open("rb")
    except FileNotFoundError:
        pass
    else:
        try:
            os.utime(target)
        except FileNotFoundError:
            pass
        return cached

    if settings.PHOTO_SHARED_PREVIEW_DIR:
        try:
            return (Path(settings.PHOTO_SHARED_PREVIEW_DIR) / target.name).open("rb")
        except FileNotFoundError:
            pass

    source = source_path(photo.source, photo.relative_path)
    expected = (photo.size, photo.mtime_ns)
    if fingerprint(source.stat()) != expected:
        raise OSError("照片已变化，请重新扫描")

    temporary = None
    try:
        with open_preview_image(source) as image:
            oriented = ImageOps.exif_transpose(image)
            if limit := PREVIEW_SIZES[preset]:
                oriented.thumbnail((limit, limit), Image.Resampling.LANCZOS)
            with NamedTemporaryFile(dir=directory, delete=False) as output:
                temporary = Path(output.name)
                oriented.convert("RGB").save(output, "JPEG", quality=86)
        if fingerprint(source.stat()) != expected:
            raise OSError("照片在生成预览期间变化")
        temporary.replace(target)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)

    result = target.open("rb")
    try:
        prune_cache(directory, target)
    except OSError:
        pass
    return result
