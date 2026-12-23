from django.conf import settings
from django.db import models
from django.db.models import Q

from .capture_time import capture_values


class ScanSelection(models.Model):
    folders = models.JSONField(default=list)


class ScanJob(models.Model):
    class Mode(models.TextChoices):
        INCREMENTAL = "incremental", "增量扫描"
        FULL = "full", "全量测速"

    class Status(models.TextChoices):
        QUEUED = "queued", "等待扫描"
        RUNNING = "running", "扫描中"
        PAUSED = "paused", "已暂停"
        COMPLETE = "complete", "已完成"
        FAILED = "failed", "扫描失败"

    status = models.CharField(
        max_length=12, choices=Status, default=Status.QUEUED
    )
    mode = models.CharField(
        max_length=12, choices=Mode, default=Mode.INCREMENTAL
    )
    slot = models.PositiveSmallIntegerField(default=1, editable=False)
    exercise = models.BooleanField(default=False)
    folders = models.JSONField(null=True, blank=True)
    pause_requested = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    current_path = models.TextField(blank=True)
    photos_seen = models.PositiveIntegerField(default=0)
    duration_ms = models.PositiveBigIntegerField(null=True, blank=True)
    hashed_files = models.PositiveIntegerField(default=0)
    hashed_bytes = models.PositiveBigIntegerField(default=0)
    detail = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["slot"],
                condition=Q(status__in=["queued", "running", "paused"]),
                name="only_one_active_scan",
            )
        ]

    @property
    def duration_seconds(self):
        return (self.duration_ms or 0) / 1000

    @property
    def photos_per_second(self):
        return (
            self.photos_seen / self.duration_seconds if self.duration_ms else 0
        )


    def status_data(self):
        return {
            "status": self.status,
            "label": self.get_status_display(),
            "photos_seen": self.photos_seen,
            "current_path": self.current_path,
            "hashed_files": self.hashed_files,
            "duration_ms": self.duration_ms or 0,
        }


class Photo(models.Model):
    class CaptureStatus(models.TextChoices):
        AVAILABLE = "available", "有拍摄时间"
        MISSING = "missing", "缺少拍摄时间"
        INVALID = "invalid", "时间无法解析"
    source = models.CharField(max_length=80)
    relative_path = models.TextField()
    size = models.PositiveBigIntegerField(default=0)
    mtime_ns = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)
    asset_digest = models.CharField(max_length=64, blank=True)
    metadata = models.JSONField(default=dict)
    capture_local = models.CharField(max_length=19, blank=True, default="")
    capture_status = models.CharField(
        max_length=9, choices=CaptureStatus, default=CaptureStatus.MISSING
    )
    companions = models.JSONField(default=list)
    issue = models.CharField(max_length=400, blank=True)
    present = models.BooleanField(default=True)
    last_seen = models.ForeignKey(ScanJob, on_delete=models.PROTECT)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "relative_path"],
                name="unique_source_photo_path",
            )
        ]
        indexes = [
            models.Index(
                fields=["asset_digest"],
                condition=Q(present=True, issue="") & ~Q(asset_digest=""),
                name="exact_photo_digest_idx",
            ),
            models.Index(
                fields=["source", "last_seen"], name="photo_source_scan_idx"
            ),
            models.Index(
                fields=["source", "capture_status", "relative_path"],
                condition=Q(present=True),
                name="photo_capture_status_idx",
            ),
        ]

    @property
    def capture_display(self):
        _, local, offset = capture_values(self.metadata)
        return {"text": local, "offset": offset} if local else None

    @property
    def filename(self):
        return self.relative_path.rsplit("/", 1)[-1]


class ScanIssue(models.Model):
    job = models.ForeignKey(
        ScanJob, on_delete=models.CASCADE, related_name="issues"
    )
    source = models.CharField(max_length=80)
    relative_path = models.TextField()
    reason = models.TextField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["job", "source", "relative_path"],
                name="unique_scan_issue_path",
            )
        ]


class ExactReview(models.Model):
    source_scope = models.CharField(max_length=80, blank=True, default="")
    exercise = models.BooleanField(default=False)
    asset_digest = models.CharField(max_length=64)
    revision = models.CharField(max_length=64)
    removed_ids = models.JSONField(default=list)
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["asset_digest", "revision", "source_scope"],
                name="unique_exact_review_scope",
            )
        ]


class OperationBatch(models.Model):
    class Kind(models.TextChoices):
        ISOLATE = "isolate", "隔离"
        RESTORE = "restore", "恢复"
        PURGE = "purge", "永久删除"

    class Status(models.TextChoices):
        DRAFT = "draft", "待确认"
        QUEUED = "queued", "等待执行"
        RUNNING = "running", "执行中"
        RETRY = "retry", "等待重试"
        PARTIAL = "partial", "部分完成"
        CONFLICT = "conflict", "需要重审"
        COMPLETE = "complete", "已完成"
        CANCELLED = "cancelled", "已取消"
        REVERTED = "reverted", "已恢复"

    kind = models.CharField(max_length=12, choices=Kind)
    status = models.CharField(
        max_length=12, choices=Status, default=Status.DRAFT
    )
    review = models.ForeignKey(ExactReview, on_delete=models.PROTECT)
    parent = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="followups",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    retained = models.JSONField()
    kept_photos = models.ManyToManyField(
        Photo, related_name="retention_batches", blank=True
    )
    mapping_digest = models.CharField(max_length=64)
    detail = models.TextField(blank=True)
    retryable = models.BooleanField(default=False)

    class Meta:
        permissions = [("approve_photo_operations", "可以审批照片文件操作")]
        constraints = [
            models.UniqueConstraint(
                fields=["review"],
                condition=Q(
                    kind="isolate",
                    status__in=[
                        "draft",
                        "queued",
                        "running",
                        "retry",
                        "partial",
                    ],
                ),
                name="one_active_isolation_per_review",
            ),
            models.UniqueConstraint(
                fields=["parent"],
                condition=Q(parent__isnull=False) & ~Q(status="cancelled"),
                name="one_followup_per_isolation",
            ),
        ]


class OperationFile(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "待执行"
        INTENT = "intent", "等待复核"
        DONE = "done", "已核实"

    batch = models.ForeignKey(
        OperationBatch, on_delete=models.PROTECT, related_name="files"
    )
    photo = models.ForeignKey(Photo, on_delete=models.PROTECT)
    source = models.CharField(max_length=80)
    relative_path = models.TextField()
    size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    identity = models.CharField(max_length=80, blank=True)
    status = models.CharField(
        max_length=12, choices=Status, default=Status.PENDING
    )
    detail = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)
