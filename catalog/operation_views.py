from subprocess import TimeoutExpired
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import F, OuterRef, Prefetch, Subquery
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe
from PIL import Image

from .previews import live_thumbnail
from .models import ExactReview, OperationBatch, Photo
from .operation_batches import (
    FileStatus,
    Kind,
    Status,
    asset_files,
    batch_roots,
    change_batch,
    create_followup,
    create_isolation,
    current_group,
    endpoints,
)
from .operation_paths import OperationConflict, library_path, path_parts
from .scan_sources import SHARED_SOURCE

PERMISSION = "catalog.approve_photo_operations"


def operation_navigation(request):
    return {
        "operation_preview_only": not settings.PHOTO_OPERATION_ROOTS,
        "exercise_enabled": bool(settings.PHOTO_EXERCISE_ROOT),
        "finder_trial": settings.PHOTO_FINDER_LINKS and not settings.PHOTO_EXECUTION_ENABLED,
    }


def saved_previews(user):
    return (
        ExactReview.objects.filter(reviewer=user, exercise=False)
        .exclude(removed_ids=[])
        .order_by("-updated_at", "-pk")
    )


@login_required
@require_safe
def batches(request):
    exercise_enabled = bool(settings.PHOTO_EXERCISE_ROOT)
    if not settings.PHOTO_OPERATION_ROOTS or (
        exercise_enabled and not request.user.has_perm(PERMISSION)
    ):
        reviews = saved_previews(request.user)
        return render(
            request,
            "catalog/operation_previews.html",
            {
                "page": Paginator(reviews, 30).get_page(
                    request.GET.get("page")
                ),
            },
        )
    if not request.user.has_perm(PERMISSION):
        raise PermissionDenied
    rows = OperationBatch.objects.all()
    if exercise_enabled:
        rows = rows.filter(review__exercise=True)
    latest_followup = rows.filter(parent_id=OuterRef("pk")).order_by("-pk")
    groups = (
        rows.filter(parent__isnull=True)
        .annotate(
            latest_batch=Coalesce(Subquery(latest_followup.values("pk")[:1]), F("pk"))
        )
        .order_by("-latest_batch", "-pk")
        .prefetch_related(
            Prefetch("followups", queryset=rows.order_by("pk"), to_attr="ordered_followups")
        )
    )
    return render(
        request,
        "catalog/operations.html",
        {
            "page": Paginator(groups, 30).get_page(request.GET.get("page")),
            "previews": (
                saved_previews(request.user)[:12] if exercise_enabled else None
            ),
        },
    )


@login_required
@require_safe
def isolation_preview(request, review_id):
    if settings.PHOTO_OPERATION_ROOTS and not settings.PHOTO_EXERCISE_ROOT:
        raise Http404
    review = get_object_or_404(
        saved_previews(request.user),
        pk=review_id,
    )
    try:
        photos = current_group(review)
        selected = set(review.removed_ids)
        available = {photo.pk for photo in photos}
        if not selected <= available or (
            selected == available and not settings.PHOTO_ALLOW_WHOLE_GROUP_ISOLATION
        ):
            raise OperationConflict("审核选择已变化，请回到重复审核重新选择")
        isolated, retained = [], []
        for photo in photos:
            plan = isolated if photo.pk in selected else retained
            plan.extend(asset_files(photo))
    except OperationConflict as error:
        return render(
            request,
            "catalog/operation_preview.html",
            {"error": str(error)},
            status=409,
        )
    return render(
        request,
        "catalog/operation_preview.html",
        {
            "isolated": isolated,
            "retained": retained,
            "total_bytes": sum(member["size"] for member in isolated),
        },
    )


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_POST
def new_isolation(request, review_id):
    review = get_object_or_404(ExactReview, pk=review_id)
    try:
        batch = create_isolation(review.pk, request.user)
    except OperationConflict as error:
        messages.error(request, str(error))
        return redirect("operation_batches")
    return redirect("operation_detail", pk=batch.pk)


def finder_path(root, parts, thumbnail=None):
    if settings.PHOTO_FOLDER_ROOT:
        return {"thumbnail": thumbnail, "label": "/".join(parts)}
    path = "/".join((root.share, *parts))
    return {
        "thumbnail": thumbnail,
        "label": f"smb://{root.server}/{path}",
        "url": f"smb://{root.server}/{quote(path)}",
    }


def preview_library_directory(source):
    if source == SHARED_SOURCE and settings.PHOTO_FOLDER_ROOT:
        return settings.PHOTO_FOLDER_ROOT
    return settings.PHOTO_SOURCES[source]


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_safe
@never_cache
def live_batch_thumbnail(request, pk, role, member_id):
    if not settings.PHOTO_FINDER_LINKS or role not in ("retained", "target"):
        raise Http404
    batch = get_object_or_404(OperationBatch, pk=pk)
    try:
        roots = batch_roots(batch, list(batch.files.only("source")))
        if role == "retained":
            if member_id >= len(batch.retained):
                raise Http404
            member = batch.retained[member_id]
            directory = preview_library_directory(member["source"])
            library_path(roots[member["source"]], member["relative_path"])
            parts = path_parts(member["relative_path"])
        else:
            item = get_object_or_404(batch.files, pk=member_id)
            root = roots[item.source]
            _, target = endpoints(batch, item, root)
            if target is None:
                raise Http404
            if batch.kind == Kind.ISOLATE:
                if settings.PHOTO_FOLDER_ROOT:
                    directory = settings.PHOTO_FOLDER_ROOT
                    parts = target
                else:
                    directory = settings.PHOTO_QUARANTINE_DIRS[item.source]
                    parts = target[len(root.quarantine):]
            else:
                directory = preview_library_directory(item.source)
                parts = target[len(root.library):]
        return HttpResponse(live_thumbnail(directory, parts), content_type="image/jpeg")
    except FileNotFoundError:
        return JsonResponse({"message": "该 Windows 路径下没有文件"}, status=404)
    except (KeyError, OperationConflict, PermissionError):
        return JsonResponse({"message": "该 Windows 路径当前无法访问"}, status=403)
    except (OSError, ValueError, TimeoutExpired, Image.DecompressionBombError):
        return JsonResponse({"message": "该文件无法生成图片预览"}, status=422)


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_safe
def batch_detail(request, pk):
    batch = get_object_or_404(
        OperationBatch.objects.select_related("parent", "approved_by", "review"), pk=pk
    )
    items = list(batch.files.order_by("photo_id", "pk"))
    next_batch = batch.followups.exclude(status=Status.CANCELLED).first()
    handled = set()
    if next_batch:
        handled = set(
            next_batch.files.exclude(status=FileStatus.PENDING)
            .values_list("source", "relative_path")
        )
    paths = []
    retained_photo = None
    retained_paths = []
    configuration_error = ""
    try:
        roots = batch_roots(batch, items)
        if settings.PHOTO_FINDER_LINKS:
            for index, file in enumerate(batch.retained):
                if index == 0:
                    retained_photo = Photo.objects.filter(
                        source=file["source"],
                        relative_path=file["relative_path"],
                        present=True,
                        sha256=file["sha256"],
                    ).first()
                root = roots[file["source"]]
                parts = library_path(root, file["relative_path"])
                retained_paths.append(finder_path(
                    root, parts, reverse("live_batch_thumbnail", args=[pk, "retained", index])
                ))
        for item in items:
            source, destination = endpoints(batch, item, roots[item.source])
            paths.append(
                (
                    item,
                    "/".join(source),
                    "/".join(destination) if destination else "",
                    finder_path(roots[item.source], source)
                    if settings.PHOTO_FINDER_LINKS else None,
                    finder_path(roots[item.source], destination, reverse(
                        "live_batch_thumbnail", args=[pk, "target", item.pk]
                    ))
                    if settings.PHOTO_FINDER_LINKS and destination else None,
                )
            )
    except OperationConflict as error:
        configuration_error = str(error)
        paths = [(item, item.relative_path, "", None, None) for item in items]
    return render(
        request,
        "catalog/operation.html",
        {
            "batch": batch,
            "paths": paths,
            "superseded_items": {
                item.pk for item in items
                if (item.source, item.relative_path) in handled
            },
            "retained_photo": retained_photo,
            "retained_path": retained_paths[0] if retained_paths else None,
            "retained_paths": retained_paths,
            "fixed_mount_preview": bool(settings.PHOTO_FOLDER_ROOT),
            "execution_enabled": settings.PHOTO_EXECUTION_ENABLED,
            "next_batch": next_batch,
            "configuration_error": configuration_error,
            "file_count": len(items),
            "total_bytes": sum(item.size for item in items),
            "done_count": sum(
                item.status == FileStatus.DONE for item in items
            ),
            "can_restore": batch.kind == Kind.ISOLATE
            and (
                batch.status == Status.COMPLETE
                or (
                    batch.status == Status.PARTIAL
                    and any(item.status == FileStatus.DONE for item in items)
                    and all(item.status != FileStatus.INTENT for item in items)
                )
            ),
            "can_purge": bool(batch.retained)
            and batch.kind == Kind.ISOLATE
            and batch.status == Status.COMPLETE,
        },
    )


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_safe
def batch_status(request, pk):
    batch = get_object_or_404(OperationBatch, pk=pk)
    return JsonResponse(
        {
            "status": batch.status,
            "done": batch.files.filter(status=FileStatus.DONE).count(),
        }
    )


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_POST
def modify_batch(request, pk, action):
    if action not in ("approve", "retry", "cancel"):
        raise Http404
    get_object_or_404(OperationBatch, pk=pk)
    if action != "cancel" and not settings.PHOTO_OPERATION_ROOTS:
        messages.error(request, "此实例未启用 Windows 文件操作")
        return redirect("operation_detail", pk=pk)
    try:
        change_batch(
            pk, action, request.user, request.POST.get("confirmation")
        )
    except OperationConflict as error:
        messages.error(request, str(error))
    return redirect("operation_detail", pk=pk)


@login_required
@permission_required(PERMISSION, raise_exception=True)
@require_POST
def followup(request, pk, kind):
    get_object_or_404(OperationBatch, pk=pk)
    if kind not in (Kind.RESTORE, Kind.PURGE):
        raise Http404
    try:
        batch = create_followup(pk, kind, request.user)
    except OperationConflict as error:
        messages.error(request, str(error))
        return redirect("operation_detail", pk=pk)
    return redirect("operation_detail", pk=batch.pk)
