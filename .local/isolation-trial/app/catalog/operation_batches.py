from contextlib import ExitStack, contextmanager
from itertools import groupby

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from smbprotocol.exceptions import SMBException

from .exercise import in_scope
from .media_lock import media_lock
from .models import ExactReview, OperationBatch, OperationFile, Photo
from .operation_paths import (
    OperationConflict,
    OperationRetry,
    check_selected_paths,
    library_path,
    mapping_digest,
    operation_roots,
    path_parts,
    quarantine_path,
)
from .scanner import json_digest
from .smb_operations import MISSING, WindowsSMB

Kind = OperationBatch.Kind
Status = OperationBatch.Status
FileStatus = OperationFile.Status
ACTIVE = [
    Status.DRAFT,
    Status.QUEUED,
    Status.RUNNING,
    Status.RETRY,
    Status.PARTIAL,
]


def reviewable_photos(exercise=False, source=""):
    photos = in_scope(
        Photo.objects.filter(present=True, issue=""), exercise
    ).exclude(asset_digest="")
    return photos.filter(source=source) if source else photos


def group_revision(photos):
    return json_digest(
        [
            [
                photo.pk,
                photo.relative_path,
                [member["path"] for member in photo.companions],
            ]
            for photo in photos
        ]
    )


def current_group(review):
    photos = list(
        reviewable_photos(review.exercise, review.source_scope)
        .filter(asset_digest=review.asset_digest)
        .order_by("source", "relative_path")
    )
    if len(photos) < 2 or group_revision(photos) != review.revision:
        raise OperationConflict("重复组已变化，请重新审核")
    return photos


def asset_files(photo):
    members = [
        {
            "path": photo.relative_path,
            "size": photo.size,
            "sha256": photo.sha256,
        },
        *photo.companions,
    ]
    for member in members:
        path_parts(member["path"])
        if len(member["sha256"]) != 64:
            raise OperationConflict("资产成员缺少完整文件指纹，请重新扫描")
        yield {
            "source": photo.source,
            "relative_path": member["path"],
            "size": member["size"],
            "sha256": member["sha256"],
        }


@transaction.atomic
def create_isolation(review_id, user):
    review = ExactReview.objects.select_for_update().get(pk=review_id)
    if settings.PHOTO_EXERCISE_ROOT and not review.exercise:
        raise OperationConflict("真实照片来源只开放清单预览")
    active = OperationBatch.objects.select_for_update().filter(
        review=review, kind=Kind.ISOLATE, status__in=ACTIVE
    ).first()
    if active:
        if set(active.files.values_list("photo_id", flat=True)) == set(review.removed_ids):
            return active
        if active.status != Status.DRAFT:
            raise OperationConflict("该组已有执行中的批次，请先处理该批次")
        active.status = Status.CANCELLED
        active.save(update_fields=["status", "updated_at"])
    photos = current_group(review)
    wanted = set(review.removed_ids)
    kept = [photo for photo in photos if photo.pk not in wanted]
    if not wanted or not wanted <= {photo.pk for photo in photos}:
        raise OperationConflict("请核对并保存拟隔离照片")
    if not kept and not settings.PHOTO_ALLOW_WHOLE_GROUP_ISOLATION:
        raise OperationConflict("请先保存至少一份保留照片和一份拟隔离照片")
    retained = list(asset_files(kept[0])) if kept else []
    files = [
        OperationFile(photo=photo, **member)
        for photo in photos
        if photo.pk in wanted
        for member in asset_files(photo)
    ]
    roots = operation_roots(
        [item.source for item in files] + [member["source"] for member in retained]
    )
    check_selected_paths(roots, [(item.source, item.relative_path) for item in files])
    batch = OperationBatch.objects.create(
        kind=Kind.ISOLATE,
        review=review,
        created_by=user,
        retained=retained,
        mapping_digest=mapping_digest(roots),
    )
    for item in files:
        path_parts(item.source)
        item.batch = batch
    OperationFile.objects.bulk_create(files)
    batch.kept_photos.set(kept)
    return batch


@transaction.atomic
def create_followup(parent_id, kind, user):
    parent = OperationBatch.objects.select_for_update().get(pk=parent_id)
    if kind == Kind.PURGE and not parent.retained:
        raise OperationConflict("整组隔离批次仅支持恢复")
    previous = parent.followups.exclude(status=Status.CANCELLED).first()
    if previous:
        if previous.kind != kind:
            raise OperationConflict(
                "这批隔离文件已有操作批次，请打开该批次查看"
            )
        return previous
    if parent.kind != Kind.ISOLATE or kind not in [Kind.RESTORE, Kind.PURGE]:
        raise OperationConflict("此批次不支持该操作")
    if parent.status != Status.COMPLETE and not (
        kind == Kind.RESTORE
        and parent.status == Status.PARTIAL
        and not parent.files.filter(status=FileStatus.INTENT).exists()
    ):
        raise OperationConflict("请先复核隔离结果")
    items = list(parent.files.filter(status=FileStatus.DONE))
    if not items:
        raise OperationConflict("当前没有已核实的隔离文件")
    batch = OperationBatch.objects.create(
        kind=kind,
        parent=parent,
        review=parent.review,
        created_by=user,
        retained=parent.retained,
        mapping_digest=parent.mapping_digest,
    )
    OperationFile.objects.bulk_create(
        [
            OperationFile(
                batch=batch,
                photo=item.photo,
                source=item.source,
                relative_path=item.relative_path,
                size=item.size,
                sha256=item.sha256,
                identity=item.identity,
            )
            for item in items
        ]
    )
    return batch


def batch_roots(batch, items):
    retained = batch.retained
    if not items:
        raise OperationConflict("批次缺少待操作文件")
    if not retained and (
        not settings.PHOTO_ALLOW_WHOLE_GROUP_ISOLATION or batch.kind == Kind.PURGE
    ):
        raise OperationConflict("批次缺少待操作文件或保留副本")
    sources = [item.source for item in items] + [
        member["source"] for member in retained
    ]
    # 恢复部分完成的资产时仍使用隔离批次的完整授权范围。
    if batch.parent_id:
        sources.extend(batch.parent.files.values_list("source", flat=True))
    roots = operation_roots(sources)
    if mapping_digest(roots) == batch.mapping_digest:
        return roots
    # 历史批次保留原隔离路径，且仍需通过原有映射校验。
    for quarantine in settings.PHOTO_LEGACY_QUARANTINES:
        legacy_roots = operation_roots(sources, legacy_quarantine=quarantine)
        if mapping_digest(legacy_roots) == batch.mapping_digest:
            return legacy_roots
    raise OperationConflict("Windows 目录映射已经变化，请恢复配置后重新核对")


@transaction.atomic
def change_batch(batch_id, action, user, confirmation):
    batch = OperationBatch.objects.select_for_update().get(pk=batch_id)
    if action == "cancel" and batch.status == Status.DRAFT:
        batch.status = Status.CANCELLED
        batch.save(update_fields=["status", "updated_at"])
        return
    if (
        action == "retry"
        and batch.retryable
        and batch.status in (Status.RETRY, Status.PARTIAL)
    ):
        if batch.followups.exclude(status=Status.CANCELLED).exists():
            raise OperationConflict("此批次已有后续操作，请查看后续批次")
        if not settings.PHOTO_EXECUTION_ENABLED:
            raise OperationConflict("配置 Windows 操作账号后即可重试")
        if batch.kind in (Kind.ISOLATE, Kind.PURGE):
            items = list(batch.files.all())
            roots = batch_roots(batch, items)
            check_selected_paths(roots, [(item.source, item.relative_path) for item in items])
        batch.status = Status.QUEUED
    elif action == "approve" and batch.status == Status.DRAFT:
        if not settings.PHOTO_EXECUTION_ENABLED:
            raise OperationConflict("配置 Windows 操作账号后即可确认执行")
        if batch.kind == Kind.PURGE and confirmation != str(batch.pk):
            raise OperationConflict("请输入当前批次编号以确认永久删除")
        if batch.kind == Kind.ISOLATE and not batch.retained and confirmation != str(batch.pk):
            raise OperationConflict("请输入当前批次编号以确认整组隔离")
        items = list(batch.files.all())
        roots = batch_roots(batch, items)
        if batch.kind in (Kind.ISOLATE, Kind.PURGE):
            check_selected_paths(roots, [(item.source, item.relative_path) for item in items])
        if batch.kind == Kind.ISOLATE:
            current_group(batch.review)
            if set(batch.review.removed_ids) != {
                item.photo_id for item in items
            }:
                raise OperationConflict(
                    "拟隔离选择已变化，请取消这个草稿并生成新批次"
                )
        batch.approved_by = user
        batch.approved_at = timezone.now()
        batch.status = Status.QUEUED
    else:
        return
    batch.retryable = False
    batch.detail = ""
    batch.save(
        update_fields=[
            "status",
            "approved_by",
            "approved_at",
            "retryable",
            "detail",
            "updated_at",
        ]
    )


def endpoints(batch, item, root):
    original = library_path(root, item.relative_path)
    isolated = quarantine_path(root, batch.parent_id or batch.pk, item)
    if batch.kind == Kind.RESTORE:
        return isolated, original
    if batch.kind == Kind.PURGE:
        return isolated, None
    return original, isolated


def verify_file(stack, smb, root, path, size, digest, *, mutable=False):
    return stack.enter_context(
        smb.verified(root, path, size, digest, mutable=mutable)
    )


def operation_error(error):
    if isinstance(error, (OperationConflict, OperationRetry)):
        return str(error)
    if isinstance(error, MISSING):
        return "所需文件或目录缺失"
    return f"Windows 文件操作未确认（{type(error).__name__}）"


@contextmanager
def record_file_error(item):
    try:
        yield
    except (OperationConflict, OSError, SMBException) as error:
        item.detail = operation_error(error)
        item.save(update_fields=["detail", "updated_at"])
        raise


def file_done(batch, item):
    with transaction.atomic():
        item.status = FileStatus.DONE
        item.detail = ""
        item.save(update_fields=["status", "detail", "updated_at"])
        if batch.kind == Kind.ISOLATE:
            Photo.objects.filter(pk=item.photo_id).update(present=False)


def verify_outcome(batch, item, smb, root, source, destination):
    if smb.exists(root, source):
        raise OperationRetry("Windows 仍报告源文件存在，需要再次复核")
    if destination:
        with ExitStack() as stack:
            file = verify_file(
                stack, smb, root, destination, item.size, item.sha256
            )
            if file.identity != item.identity:
                raise OperationConflict("目标文件标识与已记录的文件不一致")
    file_done(batch, item)


def operate_asset(batch, items, smb, roots):
    ready = []
    with ExitStack() as stack:
        for item in items:
            if item.status == FileStatus.DONE:
                continue
            root = roots[item.source]
            with record_file_error(item):
                source, destination = endpoints(batch, item, root)
                if not smb.exists(root, source):
                    if item.status != FileStatus.INTENT:
                        raise OperationConflict("源文件已不在审核时的路径")
                    verify_outcome(batch, item, smb, root, source, destination)
                    continue
                if destination:
                    create_from = (
                        len(root.quarantine) + (0 if settings.PHOTO_CREATE_QUARANTINE else 1)
                        if batch.kind == Kind.ISOLATE
                        else None
                    )
                    stack.enter_context(
                        smb.directories(
                            root, destination[:-1], create_from=create_from
                        )
                    )
                    if smb.exists(root, destination):
                        raise OperationConflict("目标路径已被占用")
                handle = verify_file(
                    stack,
                    smb,
                    root,
                    source,
                    item.size,
                    item.sha256,
                    mutable=True,
                )
                if item.identity and item.identity != handle.identity:
                    raise OperationConflict("文件已被替换，请重新审核")
                ready.append((item, root, source, destination, handle))

        # 同一资产的全部文件先预检，再逐项执行并记录意图。
        for item, root, source, destination, handle in ready:
            item.identity = handle.identity
            item.status = FileStatus.INTENT
            item.save(update_fields=["identity", "status", "updated_at"])
            with record_file_error(item):
                if destination:
                    handle.move(destination)
                else:
                    handle.delete()

    for item, root, source, destination, _ in ready:
        with record_file_error(item):
            verify_outcome(batch, item, smb, root, source, destination)

    if batch.kind == Kind.RESTORE:
        photo_id = items[0].photo_id
        if (
            not batch.parent.files.filter(photo_id=photo_id)
            .exclude(status=FileStatus.DONE)
            .exists()
        ):
            Photo.objects.filter(pk=photo_id).update(present=True)


def execute_batch(batch, backend):
    items = list(batch.files.order_by("photo_id", "pk"))
    roots = batch_roots(batch, items)
    if batch.kind in (Kind.ISOLATE, Kind.PURGE):
        try:
            check_selected_paths(roots, [(item.source, item.relative_path) for item in items])
        except OperationConflict as error:
            raise OperationRetry(str(error)) from error
    if batch.kind == Kind.ISOLATE and all(
        item.status == FileStatus.PENDING for item in items
    ):
        current_group(batch.review)
        if set(batch.review.removed_ids) != {item.photo_id for item in items}:
            raise OperationConflict("拟隔离选择已变化，请重审")
    with backend() as smb, ExitStack() as retained_handles:
        if batch.kind != Kind.RESTORE:
            for member in batch.retained:
                root = roots[member["source"]]
                path = library_path(root, member["relative_path"])
                if not smb.exists(root, path):
                    raise OperationConflict("审核时选定的保留副本已不在原路径")
                verify_file(
                    retained_handles,
                    smb,
                    root,
                    path,
                    member["size"],
                    member["sha256"],
                )
        for _, members in groupby(items, key=lambda entry: entry.photo_id):
            operate_asset(batch, list(members), smb, roots)


def run_queued_operation(backend=WindowsSMB):
    with media_lock() as acquired:
        if not acquired:
            return False
        with transaction.atomic():
            batch = (
                OperationBatch.objects.select_for_update()
                .filter(
                    status__in=[Status.QUEUED, Status.RUNNING],
                    approved_by__isnull=False,
                    approved_at__isnull=False,
                )
                .order_by("pk")
                .first()
            )
            if not batch:
                return False
            batch.status = Status.RUNNING
            batch.save(update_fields=["status", "updated_at"])
        try:
            execute_batch(batch, backend)
        except (OperationConflict, *MISSING) as error:
            batch.retryable = False
            batch.detail = operation_error(error)
        except (OSError, SMBException) as error:
            batch.retryable = True
            batch.detail = operation_error(error)
        else:
            batch.status = Status.COMPLETE
            batch.retryable = False
            batch.detail = ""
        if batch.status != Status.COMPLETE:
            if batch.files.filter(
                status__in=[FileStatus.INTENT, FileStatus.DONE]
            ).exists():
                batch.status = Status.PARTIAL
            else:
                batch.status = (
                    Status.RETRY if batch.retryable else Status.CONFLICT
                )
        with transaction.atomic():
            batch.save(
                update_fields=["status", "detail", "retryable", "updated_at"]
            )
            if batch.kind == Kind.RESTORE and batch.status == Status.COMPLETE:
                OperationBatch.objects.filter(
                    pk=batch.parent_id, status=Status.PARTIAL
                ).update(status=Status.REVERTED, detail="已恢复确认移动的文件")
        return True
