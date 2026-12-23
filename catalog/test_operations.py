import hashlib
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .models import ExactReview, OperationBatch, OperationFile, Photo, ScanJob, ScanSelection
from .operation_batches import (
    Kind,
    Status,
    group_revision,
    run_queued_operation,
)
from .operation_paths import OperationConflict, OperationRetry, check_selected_paths, operation_roots, path_parts
from .scanner import run_queued_scan


class LocalSMB:
    def __init__(self, root):
        self.root = root
        self.interrupt_move = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exists(self, root, path):
        return self.root.joinpath(*path).exists()

    @contextmanager
    def directories(self, root, path, create_from=None):
        for depth in range(1, len(path) + 1):
            name = self.root.joinpath(*path[:depth])
            if create_from is not None and depth >= create_from:
                name.mkdir(exist_ok=True)
            if not name.is_dir():
                raise OperationConflict("目录缺失")
        yield

    @contextmanager
    def verified(self, root, path, size, digest, *, mutable=False):
        backend = self
        current = self.root.joinpath(*path)
        data = current.read_bytes()
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            raise OperationConflict("指纹变化")

        class Handle:
            identity = str(current.stat().st_ino)

            def move(self, destination):
                assert mutable
                target = backend.root.joinpath(*destination)
                if target.exists():
                    raise OperationConflict("目标已占用")
                current.rename(target)
                if backend.interrupt_move:
                    backend.interrupt_move = False
                    raise OperationRetry("SMB 已断开")

            def delete(self):
                assert mutable
                current.unlink()

        yield Handle()


class OperationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.library = self.root / "library"
        self.library.mkdir()
        (self.root / "quarantine").mkdir()
        self.settings_override = self.settings(
            PHOTO_SOURCES={"test": str(self.library)},
            PHOTO_OPERATION_ROOTS={
                "test": {
                    "server": "fixture",
                    "share": "PhotosOps",
                    "library": "library",
                    "quarantine": "quarantine",
                }
            },
            PHOTO_EXIFTOOL="",
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.backend = LocalSMB(self.root)
        self.user = get_user_model().objects.create_superuser(
            username="approver"
        )
        self.client.force_login(self.user)

    def review(self, *, heic=False):
        extension = "heic" if heic else "jpg"
        self.keep = self.library / f"keep.{extension}"
        self.remove = self.library / f"remove.{extension}"
        Image.new("RGB", (64, 48), "blue").save(
            self.keep, "HEIF" if heic else "JPEG"
        )
        copyfile(self.keep, self.remove)
        self.keep.with_suffix(".aae").write_text("same edits")
        copyfile(
            self.keep.with_suffix(".aae"), self.remove.with_suffix(".aae")
        )
        ScanJob.objects.create()
        self.assertTrue(run_queued_scan())
        return self.save_review()

    def save_review(self):
        photos = list(
            Photo.objects.filter(present=True).order_by(
                "source", "relative_path"
            )
        )
        review, _ = ExactReview.objects.get_or_create(
            asset_digest=photos[0].asset_digest,
            revision=group_revision(photos),
            defaults={
                "removed_ids": [
                    Photo.objects.get(relative_path=self.remove.name).pk
                ],
                "reviewer": self.user,
            },
        )
        return review

    def isolate(self, review):
        response = self.client.post(reverse("new_isolation", args=[review.pk]))
        batch = OperationBatch.objects.latest("pk")
        self.assertRedirects(
            response, reverse("operation_detail", args=[batch.pk])
        )
        return batch

    def change(self, batch, action="approve", confirmation=""):
        url = reverse("operation_change", args=[batch.pk, action])
        self.assertEqual(
            self.client.post(url, {"confirmation": confirmation}).status_code,
            302,
        )
        batch.refresh_from_db()

    def run_worker(self):
        return run_queued_operation(backend=lambda: self.backend)

    def child(self, batch, kind):
        self.assertEqual(
            self.client.post(
                reverse("operation_followup", args=[batch.pk, kind])
            ).status_code,
            302,
        )
        return batch.followups.get()

    def test_heic_and_sidecar_isolate_restore_and_purge(self):
        review = self.review(heic=True)
        original = self.keep.read_bytes()
        first = self.isolate(review)
        self.assertNotContains(self.client.get(reverse("processed")), self.keep.name)
        self.assertFalse(self.run_worker())
        self.assertTrue(self.remove.exists())
        self.change(first)
        self.assertTrue(self.run_worker())
        first.refresh_from_db()
        self.assertEqual(first.status, Status.COMPLETE)
        self.assertFalse(self.remove.exists())
        self.assertFalse(self.remove.with_suffix(".aae").exists())
        self.assertFalse(
            Photo.objects.get(relative_path=self.remove.name).present
        )
        processed = reverse("processed")
        self.assertNotContains(self.client.get(processed), self.keep.name)
        restored = self.child(first, Kind.RESTORE)
        self.change(restored)
        self.assertTrue(self.run_worker())
        restored.refresh_from_db()
        self.assertEqual(restored.status, Status.COMPLETE, restored.detail)
        self.assertNotContains(self.client.get(processed), self.keep.name)
        self.assertEqual(self.remove.read_bytes(), original)
        self.assertTrue(self.remove.with_suffix(".aae").exists())
        second = self.isolate(review)
        self.change(second)
        self.assertTrue(self.run_worker())
        second.refresh_from_db()
        purge = self.child(second, Kind.PURGE)
        self.assertNotContains(self.client.get(processed), self.keep.name)
        self.change(purge, confirmation="wrong")
        self.assertFalse(self.run_worker())
        self.change(purge, confirmation=str(purge.pk))
        self.assertTrue(self.run_worker())
        purge.refresh_from_db()
        self.assertEqual(purge.status, Status.COMPLETE, purge.detail)
        retained = self.client.get(processed, {"q": "keep"})
        self.assertContains(retained, self.keep.name)
        self.assertContains(retained, reverse("operation_detail", args=[second.pk]))
        self.assertNotContains(self.client.get(processed, {"q": "remove"}), self.keep.name)
        second.kept_photos.clear()
        self.assertContains(self.client.get(processed), self.keep.name)
        self.assertContains(retained, reverse("operation_detail", args=[purge.pk]))
        self.assertFalse(
            any(p.is_file() for p in (self.root / "quarantine").rglob("*"))
        )
        self.assertEqual(self.keep.read_bytes(), original)
        status = self.client.get(
            reverse("operation_status", args=[purge.pk])
        ).json()
        self.assertEqual(status, {"status": "complete", "done": 2})

    def test_whole_group_isolation_requires_confirmation_and_can_be_restored(self):
        review = self.review()
        review_url = reverse("review_exact", args=[review.asset_digest])
        detail = {
            "revision": review.revision,
            "remove": list(Photo.objects.values_list("pk", flat=True)),
        }
        self.assertEqual(self.client.post(review_url, detail).status_code, 409)
        with self.settings(PHOTO_ALLOW_WHOLE_GROUP_ISOLATION=True):
            self.assertContains(self.client.get(review_url), "整组拟隔离")
            self.assertEqual(self.client.post(review_url, detail).status_code, 302)
            batch = OperationBatch.objects.get()
            self.assertEqual(batch.retained, [])
            self.assertEqual(batch.files.count(), 4)
            batch_url = reverse("operation_detail", args=[batch.pk])
            self.assertContains(self.client.get(batch_url), "保留 0 份")

            self.change(batch, confirmation="0")
            self.assertEqual(batch.status, Status.DRAFT)
            self.assertFalse(self.run_worker())
            self.change(batch, confirmation=str(batch.pk))
            self.assertTrue(self.run_worker())
            batch.refresh_from_db()
            self.assertEqual(batch.status, Status.COMPLETE, batch.detail)
            self.assertFalse(Photo.objects.filter(present=True).exists())
            self.assertEqual(list(self.library.iterdir()), [])
            self.assertNotContains(self.client.get(batch_url), "预览永久删除")
            self.client.post(reverse("operation_followup", args=[batch.pk, Kind.PURGE]))
            self.assertFalse(batch.followups.exists())

            restored = self.child(batch, Kind.RESTORE)
            self.change(restored)
            self.assertTrue(self.run_worker())
            restored.refresh_from_db()
            self.assertEqual(restored.status, Status.COMPLETE, restored.detail)
            self.assertEqual(Photo.objects.filter(present=True).count(), 2)
            self.assertEqual(len(list(self.library.iterdir())), 4)

    def test_interrupt_reconciles_operation_before_retry(self):
        batch = self.isolate(self.review())
        self.backend.interrupt_move = True
        self.change(batch)
        self.assertTrue(self.run_worker())
        batch.refresh_from_db()
        self.assertEqual(batch.status, Status.PARTIAL)
        self.assertTrue(batch.retryable)
        self.assertEqual(
            batch.files.filter(status=OperationFile.Status.INTENT).count(), 1
        )
        self.change(batch, "retry")
        self.assertTrue(self.run_worker())
        batch.refresh_from_db()
        self.assertEqual(batch.status, Status.COMPLETE, batch.detail)
        self.assertEqual(
            batch.files.filter(status=OperationFile.Status.DONE).count(), 2
        )
        self.assertFalse(self.run_worker())

    def test_changed_file_and_occupied_target_do_not_move_asset(self):
        batch = self.isolate(self.review())
        self.change(batch)
        target = (
            self.root
            / "quarantine"
            / str(batch.pk)
            / "test"
            / self.remove.with_suffix(".aae").name
        )
        target.parent.mkdir(parents=True)
        target.write_text("a different asset")
        self.assertTrue(self.run_worker())
        batch.refresh_from_db()
        self.assertEqual(batch.status, Status.CONFLICT)
        self.assertTrue(self.remove.exists())
        self.assertEqual(target.read_text(), "a different asset")
        fresh = self.isolate(batch.review)
        self.change(fresh)
        self.remove.write_bytes(b"updated photo")
        self.assertTrue(self.run_worker())
        fresh.refresh_from_db()
        self.assertEqual(fresh.status, Status.CONFLICT)
        self.assertEqual(self.remove.read_bytes(), b"updated photo")

    def test_unprivileged_user_cannot_approve(self):
        batch = self.isolate(self.review())
        self.client.force_login(
            get_user_model().objects.create_user(username="viewer")
        )
        self.assertEqual(
            self.client.post(
                reverse("operation_change", args=[batch.pk, "approve"])
            ).status_code,
            403,
        )
        self.assertFalse(self.run_worker())
        self.assertTrue(self.remove.exists())

    def test_purge_stops_when_the_retained_copy_changes(self):
        batch = self.isolate(self.review())
        self.change(batch)
        self.assertTrue(self.run_worker())
        batch.refresh_from_db()
        self.assertEqual(batch.status, Status.COMPLETE, batch.detail)
        purge = self.child(batch, Kind.PURGE)
        self.change(purge, confirmation=str(purge.pk))
        self.keep.write_bytes(b"replaced")
        self.assertTrue(self.run_worker())
        purge.refresh_from_db()
        self.assertEqual(purge.status, Status.CONFLICT)
        stored = (
            self.root
            / "quarantine"
            / str(batch.pk)
            / "test"
            / self.remove.name
        )
        self.assertTrue(stored.exists())

    def test_shared_operations_follow_the_selected_directories(self):
        roots = {"windows-shared": {
            "server": "fixture", "share": "PhotosOps", "library": "",
            "quarantine": "quarantine",
        }}
        with self.settings(
            PHOTO_OPERATIONS_FOLLOW_SELECTION=True, PHOTO_OPERATION_ROOTS=roots,
            PHOTO_FOLDER_EXCLUDED=["quarantine"],
        ):
            selection = ScanSelection.objects.create(pk=1, folders=["相册/备份"])
            mapping = operation_roots(["windows-shared"])
            member = ("windows-shared", "相册/备份/子目录/图.jpg")
            check_selected_paths(mapping, [member])
            for path in ("相册/备份2/图.jpg", "quarantine/图.jpg", "相册/备份/../图.jpg"):
                with self.subTest(path=path), self.assertRaises(OperationConflict):
                    check_selected_paths(mapping, [("windows-shared", path)])
            selection.folders = []
            selection.save(update_fields=["folders"])
            with self.assertRaises(OperationConflict):
                check_selected_paths(mapping, [member])

    def test_windows_traversal_and_stream_names_are_rejected(self):
        for path in (
            "../x",
            "dir/../file.jpg",
            "a\\b.jpg",
            "x.jpg:stream",
            "NUL.jpg",
            "dir. /x",
        ):
            with self.subTest(path=path), self.assertRaises(OperationConflict):
                path_parts(path)

    def test_finder_batch_with_two_copies_and_full_size_keeper(self):
        from io import BytesIO
        from urllib.parse import quote

        self.keep = self.library / "原图.jpg"
        Image.new("RGB", (2048, 64), "blue").save(self.keep)
        copies = ["副本 #1%.jpg", "副本 #2%.jpg"]
        for name in copies:
            copyfile(self.keep, self.library / name)
        ScanJob.objects.create()
        self.assertTrue(run_queued_scan())
        photos = list(Photo.objects.order_by("source", "relative_path"))
        keeper = Photo.objects.get(relative_path=self.keep.name)
        review = ExactReview.objects.create(
            asset_digest=keeper.asset_digest,
            revision=group_revision(photos),
            removed_ids=[photo.pk for photo in photos if photo != keeper],
            reviewer=self.user,
        )
        with self.settings(
            PHOTO_FINDER_LINKS=True,
            PHOTO_QUARANTINE_DIRS={"test": str(self.root / "quarantine")},
        ):
            batch = self.isolate(review)
            detail = reverse("operation_detail", args=[batch.pk])
            draft = self.client.get(detail)
            keep_url = reverse("live_batch_thumbnail", args=[batch.pk, "retained", 0])
            self.assertContains(draft, f'data-smb-thumb="{keep_url}"', count=2)
            item = batch.files.order_by("pk").first()
            target_url = reverse("live_batch_thumbnail", args=[batch.pk, "target", item.pk])
            self.assertContains(draft, f'data-smb-thumb="{target_url}"')
            with self.settings(PHOTO_FOLDER_ROOT=str(self.root)):
                fixed_mount_page = self.client.get(detail)
                self.assertContains(fixed_mount_page, f'href="{target_url}"')
                self.assertContains(fixed_mount_page, f'href="{keep_url}"')
                self.assertNotContains(fixed_mount_page, "smb://")
            self.assertEqual(self.client.get(target_url).status_code, 404)
            self.assertEqual(self.client.get(keep_url).status_code, 200)
            for name in copies:
                source = "smb://fixture/PhotosOps/library/" + name
                self.assertContains(draft, source)
                self.assertNotContains(draft, 'href="' + quote(source, safe=":/") + '"')
            with self.settings(PHOTO_EXECUTION_ENABLED=False):
                self.change(batch)
                self.assertEqual(batch.status, Status.DRAFT)
            self.change(batch)
            self.assertTrue(self.run_worker())
            page = self.client.get(detail)
            self.assertContains(page, reverse("preview", args=[keeper.pk, "thumb"]))
            moved = self.root / "quarantine" / str(batch.pk) / "test" / item.relative_path
            self.assertEqual(self.client.get(target_url).status_code, 200)
            Image.new("RGB", (40, 30), "red").save(moved)
            result = self.client.get(target_url)
            self.assertIn("no-store", result["Cache-Control"])
            with Image.open(BytesIO(result.content)) as live:
                self.assertEqual(live.size, (40, 30))
                self.assertGreater(live.getpixel((0, 0))[0], 240)
            moved.unlink()
            self.assertEqual(self.client.get(target_url).status_code, 404)
            full = reverse("preview", args=[keeper.pk, "full"])
            self.assertContains(page, full)
            response = self.client.get(full)
            with Image.open(BytesIO(b"".join(response.streaming_content))) as image:
                self.assertEqual(image.size, (2048, 64))
            Image.new("RGB", (32, 24), "green").save(self.keep)
            with Image.open(BytesIO(self.client.get(keep_url).content)) as live:
                self.assertEqual(live.size, (32, 24))
            for name in copies:
                label = f"smb://fixture/PhotosOps/quarantine/{batch.pk}/test/{name}"
                self.assertContains(page, label)
                self.assertContains(page, 'href="' + quote(label, safe=":/") + '"')
            self.assertEqual(OperationBatch.objects.count(), 1)
