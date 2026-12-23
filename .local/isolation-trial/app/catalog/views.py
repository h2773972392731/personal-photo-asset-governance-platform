from subprocess import TimeoutExpired

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, connection, transaction
from django.db.models.fields.json import KT
from django.db.models import Count, Exists, OuterRef, Q, Subquery
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import (
    require_POST,
    require_http_methods,
    require_safe,
)
from PIL import Image

from .exercise import in_scope, require_exercise
from .models import ExactReview, OperationBatch, Photo, ScanIssue, ScanJob, ScanSelection
from .previews import PREVIEW_SIZES, preview_file
from .operation_batches import create_isolation, group_revision, reviewable_photos
from .operation_paths import OperationConflict
from .operation_views import PERMISSION
from .scan_sources import (
    SHARED_SOURCE, photo_source_names, protected_folder, scan_targets, selected_folders, shared_folder, within,
)

ACTIVE_SCANS = (
    ScanJob.Status.QUEUED,
    ScanJob.Status.RUNNING,
    ScanJob.Status.PAUSED,
)


def exact_groups(exercise=False, source=""):
    return (
        reviewable_photos(exercise, source)
        .values("asset_digest")
        .annotate(photo_count=Count("pk"))
        .filter(photo_count__gt=1)
    )


@require_safe
def healthz(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return HttpResponse("ok", content_type="text/plain")


@login_required
@require_safe
def dashboard(request):
    latest = ScanJob.objects.filter(exercise=False).order_by("-pk").first()
    present = in_scope(Photo.objects.filter(present=True))
    return render(
        request,
        "catalog/dashboard.html",
        {
            "latest": latest,
            "sources": settings.PHOTO_SOURCES.keys(),
            "folder_picker": bool(settings.PHOTO_FOLDER_ROOT),
            "folders": selected_folders() if settings.PHOTO_FOLDER_ROOT else None,
            "photo_count": present.count(),
            "group_count": exact_groups().count(),
            "issue_count": present.exclude(issue="").count()
            + (latest.issues.count() if latest else 0),
            "active": bool(latest and latest.status in ACTIVE_SCANS),
            "scan_measurements": ScanJob.objects.filter(
                status=ScanJob.Status.COMPLETE,
                duration_ms__isnull=False,
                exercise=False,
            ).order_by("-pk")[:8],
        },
    )


@login_required
@require_POST
def start_scan(request):
    if not settings.PHOTO_SOURCES:
        messages.error(request, "尚未配置照片来源。")
    else:
        mode = request.POST.get("mode", ScanJob.Mode.INCREMENTAL)
        if mode not in ScanJob.Mode.values:
            messages.error(request, "请选择有效的扫描方式。")
            return redirect("dashboard")
        try:
            folders = selected_folders() if settings.PHOTO_FOLDER_ROOT else None
            if folders == []:
                messages.error(request, "请先选择至少一个照片目录。")
                return redirect("dashboard")
            ScanJob.objects.create(mode=mode, folders=folders)
        except IntegrityError:
            messages.info(request, "已有一项扫描正在执行或等待继续。")
    return redirect("dashboard")


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def scan_folders(request):
    if not settings.PHOTO_FOLDER_ROOT:
        raise Http404
    relative = request.GET.get("directory", "")
    error = ""
    children = []
    parent = ""
    try:
        if protected_folder(relative):
            raise ValueError("隔离区无法加入照片来源")
        directory = shared_folder(relative)
        parent = relative.rpartition("/")[0]
        root = shared_folder("")
        if request.method == "POST":
            with transaction.atomic():
                selection, _ = ScanSelection.objects.select_for_update().get_or_create(
                    pk=1, defaults={"folders": [settings.PHOTO_FOLDER_LEGACY]}
                )
                folders = set(selection.folders)
                if "remove" in request.POST:
                    folders.discard(request.POST["remove"])
                else:
                    additions = request.POST.getlist("folder")
                    for name in additions:
                        target = shared_folder(name)
                        if target == root or protected_folder(name) or (
                            target != directory and target.parent != directory
                        ):
                            raise ValueError("请选择当前目录或它的子目录")
                    folders.update(additions)
                # 父目录已包含子目录，合并以避免重复扫描。
                unique = []
                for name in sorted(folders, key=lambda x: (x.count("/"), x)):
                    if not any(name.casefold() == entry.casefold() or
                               name.casefold().startswith(entry.casefold() + "/")
                               for entry in unique):
                        unique.append(name)
                selection.folders = unique
                selection.save(update_fields=["folders"])
            messages.success(request, "照片来源已更新。")
        for child in directory.iterdir():
            name = child.relative_to(root).as_posix()
            if not protected_folder(name) and not child.is_symlink() and child.is_dir():
                children.append((child.name, name))
    except (OSError, ValueError) as exc:
        error = str(exc) if isinstance(exc, ValueError) else "当前目录无法读取，请检查 Windows 挂载和权限。"
    return render(request, "catalog/scan_folders.html", {
        "directory": relative,
        "parent": parent,
        "children": sorted(children, key=lambda child: child[0].casefold()),
        "folders": selected_folders(),
        "error": error,
    })


@login_required
@require_POST
def change_scan(request, pk, action):
    jobs = ScanJob.objects.filter(pk=pk)
    if action == "pause":
        if not jobs.filter(status=ScanJob.Status.QUEUED).update(
            status=ScanJob.Status.PAUSED
        ):
            jobs.filter(status=ScanJob.Status.RUNNING).update(
                pause_requested=True
            )
    elif action == "resume":
        jobs.filter(status=ScanJob.Status.PAUSED).update(
            status=ScanJob.Status.QUEUED, pause_requested=False
        )
    else:
        raise Http404
    return redirect("dashboard")


@login_required
@require_safe
def scan_status(request, pk):
    job = get_object_or_404(ScanJob, pk=pk)
    return JsonResponse(
        {
            "status": job.status,
            "label": job.get_status_display(),
            "photos_seen": job.photos_seen,
            "current_path": job.current_path,
            "hashed_files": job.hashed_files,
            "duration_ms": job.duration_ms or 0,
        }
    )


def duplicate_source(request, exercise, default=""):
    source = "" if exercise else request.GET.get("source", default)
    if source and source not in photo_source_names():
        raise Http404("照片来源无效")
    return source


@login_required
@require_safe
def duplicates(request, exercise=False):
    if exercise:
        require_exercise()
    default = SHARED_SOURCE if SHARED_SOURCE in photo_source_names() else ""
    source = duplicate_source(request, exercise, default)
    photos = (
        reviewable_photos(exercise, source)
        .filter(asset_digest=OuterRef("asset_digest"))
        .order_by("source", "relative_path")
    )
    records = ExactReview.objects.filter(
        asset_digest=OuterRef("asset_digest"), exercise=exercise, source_scope=source
    )
    groups = (
        exact_groups(exercise, source)
        .annotate(
            preview_id=Subquery(photos.values("pk")[:1]),
            sample_path=Subquery(photos.values("relative_path")[:1]),
            has_review=Exists(records),
        )
        .order_by("-photo_count", "asset_digest")
    )
    page = Paginator(groups, 24).get_page(request.GET.get("page"))
    return render(
        request,
        "catalog/duplicates.html",
        {
            "page": page,
            "exercise": exercise,
            "source": source,
            "sources": photo_source_names(),
        },
    )


@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def review_exact(request, digest, exercise=False):
    if exercise:
        require_exercise()
    source = duplicate_source(request, exercise)
    photos = list(
        reviewable_photos(exercise, source)
        .filter(asset_digest=digest)
        .order_by("source", "relative_path")
    )
    if len(photos) < 2:
        raise Http404("这组照片当前已不属于完全重复组")
    revision = group_revision(photos)
    records = ExactReview.objects.filter(
        asset_digest=digest, exercise=exercise, source_scope=source
    )
    saved = records.filter(revision=revision).first()
    selected = saved.removed_ids if saved else []
    error = ""
    preview_only = not settings.PHOTO_OPERATION_ROOTS or (
        bool(settings.PHOTO_EXERCISE_ROOT) and not exercise
    )
    allow_whole_group = settings.PHOTO_ALLOW_WHOLE_GROUP_ISOLATION

    if request.method == "POST":
        valid_ids = {str(photo.pk) for photo in photos}
        choice = set(request.POST.getlist("remove"))
        if request.POST.get("revision") != revision:
            error = "组内文件已变化，请重新选择。"
        elif not choice <= valid_ids or (not allow_whole_group and choice == valid_ids):
            error = (
                "请核对选择的文件。"
                if allow_whole_group else "请至少保留一份，并核对选择的文件。"
            )
            selected = sorted(int(pk) for pk in choice & valid_ids)
        else:
            review, _ = ExactReview.objects.update_or_create(
                asset_digest=digest,
                revision=revision,
                source_scope=source,
                defaults={
                    "removed_ids": sorted(int(pk) for pk in choice),
                    "reviewer": request.user,
                    "exercise": exercise,
                },
            )
            if choice and not preview_only and request.user.has_perm(PERMISSION):
                try:
                    batch = create_isolation(review.pk, request.user)
                except OperationConflict as conflict:
                    messages.warning(request, f"决定已保存。批次未生成。{conflict}")
                else:
                    messages.success(request, f"决定已保存。请核对批次 {batch.pk}。")
                    return redirect("operation_detail", pk=batch.pk)
            else:
                messages.success(request, "决定已保存。")
            url = reverse(
                "exercise_review" if exercise else "review_exact",
                kwargs={"digest": digest},
                query={"source": source} if source else None,
            )
            return redirect(url)

    return render(
        request,
        "catalog/review.html",
        {
            "photos": photos,
            "selected": selected,
            "saved": saved,
            "revision": revision,
            "error": error,
            "stale": not saved and records.exists(),
            "exercise": exercise,
            "review_preview_only": preview_only,
            "allow_whole_group": allow_whole_group,
            "source": source,
        },
        status=409 if error else 200,
    )


@login_required
@require_safe
def issues(request):
    latest = ScanJob.objects.filter(exercise=False).order_by("-pk").first()
    scan_issues = ScanIssue.objects.filter(job=latest).order_by(
        "source", "relative_path"
    )
    photos = (
        in_scope(Photo.objects.filter(present=True))
        .exclude(issue="")
        .order_by("source", "relative_path")
    )
    return render(
        request,
        "catalog/issues.html",
        {
            "scan_issues": Paginator(scan_issues, 30).get_page(
                request.GET.get("scan_page")
            ),
            "page": Paginator(photos, 50).get_page(request.GET.get("page")),
        },
    )


@login_required
@require_safe
def inventory(request, processed=False):
    sources = photo_source_names()
    default_source = SHARED_SOURCE if SHARED_SOURCE in sources else ""
    source = request.GET.get("source", default_source)
    photos = in_scope(Photo.objects.filter(present=True)).order_by(
        "source", "relative_path"
    )
    if processed:
        batches = (
            OperationBatch.objects.filter(
                kind=OperationBatch.Kind.ISOLATE,
                status=OperationBatch.Status.COMPLETE,
                review__exercise=False,
                review__asset_digest=OuterRef("asset_digest"),
                followups__kind=OperationBatch.Kind.PURGE,
                followups__status=OperationBatch.Status.COMPLETE,
            )
            .alias(
                kept_source=KT("retained__0__source"),
                kept_path=KT("retained__0__relative_path"),
                kept_sha256=KT("retained__0__sha256"),
            )
            .filter(
                Q(kept_photos=OuterRef("pk"))
                | Q(
                    kept_source=OuterRef("source"),
                    kept_path=OuterRef("relative_path"),
                    kept_sha256=OuterRef("sha256"),
                )
            )
            .order_by("-pk")
        )
        photos = photos.filter(Exists(batches)).annotate(
            isolation_batch_id=Subquery(batches.values("pk")[:1]),
            purge_batch_id=Subquery(batches.values("followups__pk")[:1]),
        ).order_by("-isolation_batch_id", "source", "relative_path")
    if source:
        photos = photos.filter(source=source)
    query = request.GET.get("q", "").strip() if processed else ""
    if query:
        photos = photos.filter(relative_path__icontains=query)
    return render(
        request,
        "catalog/inventory.html",
        {
            "page": Paginator(photos, 36).get_page(request.GET.get("page")),
            "sources": sources,
            "source": source,
            "processed": processed,
            "query": query,
        },
    )


@login_required
@require_safe
def capture_times(request):
    shared = bool(settings.PHOTO_FOLDER_ROOT)
    folders = selected_folders() if shared else list(settings.PHOTO_SOURCES)
    folder = request.GET.get("folder", "")
    if folder and folder not in folders:
        raise Http404("请选择已配置的照片目录")
    if shared:
        scope = Q(pk__in=[])
        job = ScanJob(folders=[folder] if folder else folders)
        for source, root, target, excluded in scan_targets(job):
            branch = Q(source=source) & within(target.relative_to(root).as_posix())
            for path in excluded:
                branch &= ~within(path.relative_to(root).as_posix())
            scope |= branch
    else:
        scope = Q(source__in=[folder] if folder else folders)

    photos = in_scope(Photo.objects.filter(scope, present=True))
    query = request.GET.get("q", "").strip()
    statuses = Photo.CaptureStatus
    status = request.GET.get("status", "")
    if status and status not in statuses.values:
        raise Http404("拍摄时间筛选无效")
    counts = photos.aggregate(
        total=Count("pk"),
        **{
            entry.value: Count("pk", filter=Q(capture_status=entry))
            for entry in statuses
        },
    )
    cards = [("", "已索引照片", counts["total"])] + [
        (entry.value, entry.label, counts[entry.value]) for entry in statuses
    ]
    if query:
        photos = photos.filter(relative_path__icontains=query)
    if status:
        photos = photos.filter(capture_status=status)
    photos = photos.order_by("source", "relative_path", "pk")
    return render(request, "catalog/capture_times.html", {
        "folders": folders,
        "folder": folder,
        "query": query,
        "status": status,
        "cards": cards,
        "total": counts["total"],
        "page": Paginator(photos, 50).get_page(request.GET.get("page")),
    })


@login_required
@require_safe
def preview(request, pk, preset):
    if preset not in PREVIEW_SIZES:
        raise Http404
    photo = get_object_or_404(
        Photo.objects.filter(present=True).exclude(sha256=""), pk=pk
    )
    try:
        result = preview_file(photo, preset)
    except (
        KeyError,
        OSError,
        ValueError,
        SyntaxError,
        TimeoutExpired,
        Image.DecompressionBombError,
    ) as error:
        raise Http404("当前无法生成照片预览") from error
    response = FileResponse(result, content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=300"
    return response
