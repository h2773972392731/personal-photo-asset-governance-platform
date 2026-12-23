from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from .capture_time import capture_values
from .models import ExactReview, OperationBatch, Photo, ScanJob, ScanSelection
from .operation_batches import current_group
from .scanner import normalize_metadata, read_metadata, run_queued_scan


class ReviewFlowTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.source = home / "photos"
        self.source.mkdir()
        configured = self.settings(
            PHOTO_SOURCES={"test": str(self.source)},
            PHOTO_DATA_DIR=home / "cache",
            PHOTO_EXIFTOOL="",
        )
        configured.enable()
        self.addCleanup(configured.disable)

        self.user = get_user_model().objects.create_user(username="reviewer")
        self.client.force_login(self.user)

    def image(self, name, format="JPEG", color="green"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        exif = Image.Exif()
        exif[36867] = "2026:11:30 16:13:39"
        Image.new("RGB", (48, 32), color).save(path, format=format, exif=exif)
        return path

    def scan(self, mode=ScanJob.Mode.INCREMENTAL):
        self.assertRedirects(
            self.client.post(reverse("start_scan"), {"mode": mode}),
            reverse("dashboard"),
        )
        self.assertTrue(run_queued_scan())
        job = ScanJob.objects.latest("pk")
        self.assertEqual(job.status, ScanJob.Status.COMPLETE, job.detail)
        return job

    def duplicates(self):
        original = self.image("原照片/IMG_0001.jpg")
        renamed = self.source / "假期副本.jpg"
        copyfile(original, renamed)
        self.scan()
        return original, renamed

    def review_path(self):
        return reverse(
            "review_exact",
            args=[
                Photo.objects.get(relative_path="假期副本.jpg").asset_digest
            ],
        )

    def test_scan_preview_and_save_without_modifying_files(self):
        self.image("独立.heic", "HEIF", "blue")
        original, renamed = self.duplicates()
        before = {path: path.read_bytes() for path in (original, renamed)}
        self.assertEqual(Photo.objects.count(), 3)
        self.assertContains(self.client.get(reverse("duplicates")), "2 份")
        self.assertContains(
            self.client.get(reverse("inventory")), "2026-11-30 16:13:39"
        )

        heic = Photo.objects.get(relative_path="独立.heic")
        preview = self.client.get(reverse("preview", args=[heic.pk, "thumb"]))
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview["Content-Type"], "image/jpeg")
        self.assertTrue(
            b"".join(preview.streaming_content).startswith(b"\xff\xd8")
        )

        url = self.review_path()
        page = self.client.get(url)
        renamed_id = Photo.objects.get(relative_path="假期副本.jpg").pk
        self.assertContains(page, "假期副本.jpg")
        self.assertRedirects(
            self.client.post(
                url,
                {
                    "revision": page.context["revision"],
                    "remove": [renamed_id],
                },
            ),
            url,
        )
        self.assertEqual(ExactReview.objects.get().removed_ids, [renamed_id])
        self.assertContains(self.client.get(url), "已保存")
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_changed_group_requires_new_review_and_cannot_remove_every_photo(
        self,
    ):
        original, _ = self.duplicates()
        url = self.review_path()
        revision = self.client.get(url).context["revision"]
        ids = list(Photo.objects.values_list("pk", flat=True))
        self.assertEqual(
            self.client.post(
                url, {"revision": revision, "remove": ids}
            ).status_code,
            409,
        )
        self.assertFalse(ExactReview.objects.exists())
        self.assertEqual(
            self.client.post(
                url, {"revision": revision, "remove": ids[:1]}
            ).status_code,
            302,
        )

        copyfile(original, self.source / "第三份.jpg")
        self.scan()
        self.assertContains(self.client.get(url), "组内文件有变化")
        self.assertEqual(
            self.client.post(
                url, {"revision": revision, "remove": ids[:1]}
            ).status_code,
            409,
        )
        self.assertEqual(ExactReview.objects.count(), 1)

    def test_readonly_account_can_preview_its_review_without_creating_batch(
        self,
    ):
        with self.settings(PHOTO_OPERATION_ROOTS={}):
            self.duplicates()
            url = self.review_path()
            review = self.client.get(url)
            copy = Photo.objects.get(relative_path="假期副本.jpg")
            self.client.post(
                url,
                {"revision": review.context["revision"], "remove": [copy.pk]},
            )
            saved = ExactReview.objects.get()
            preview_url = reverse("isolation_preview", args=[saved.pk])

            self.assertContains(self.client.get(url), preview_url)
            self.assertContains(
                self.client.get(reverse("operation_batches")), preview_url
            )
            preview = self.client.get(preview_url)
            self.assertContains(preview, "拟隔离文件")
            self.assertContains(preview, "假期副本.jpg")
            self.assertContains(preview, "IMG_0001.jpg")
            self.assertNotContains(preview, "确认隔离")
            self.assertEqual(
                self.client.post(
                    reverse("new_isolation", args=[saved.pk])
                ).status_code,
                403,
            )
            self.assertFalse(OperationBatch.objects.exists())

            self.client.force_login(
                get_user_model().objects.create_user(username="other")
            )
            self.assertNotContains(
                self.client.get(reverse("operation_batches")), preview_url
            )
            self.assertEqual(self.client.get(preview_url).status_code, 404)

    def test_missing_source_does_not_clear_existing_inventory(self):
        self.duplicates()
        with self.settings(
            PHOTO_SOURCES={"test": str(self.source / "unmounted")}
        ):
            job = self.scan()
        self.assertEqual(Photo.objects.filter(present=True).count(), 2)
        self.assertTrue(job.issues.exists())

    def test_asset_companions_are_considered_and_ambiguous_pair_is_excluded(
        self,
    ):
        original = self.image("asset.jpg")
        copyfile(original, self.source / "wrong.jpg")
        copyfile(original, self.source / "renamed.jpg")
        (self.source / "asset.aae").write_bytes(b"edit one")
        (self.source / "renamed.aae").write_bytes(b"edit one")
        (self.source / "wrong.mov").write_bytes(b"unidentified")
        self.scan()
        primary = Photo.objects.get(relative_path="asset.jpg")
        self.assertEqual(primary.companions[0]["type"], "aae")
        self.assertEqual(
            primary.asset_digest,
            Photo.objects.get(relative_path="renamed.jpg").asset_digest,
        )
        unmatched = Photo.objects.get(relative_path="wrong.jpg")
        self.assertIn("同名 MOV", unmatched.issue)
        self.assertFalse(unmatched.asset_digest)

    def test_live_photo_content_id_pairs_differently_named_movie(self):
        original = self.image("still.jpg")
        movie = self.source / "paired.mov"
        movie.write_bytes(b"associated video")

        def metadata_with_pair(paths):
            metadata = read_metadata(paths)
            metadata[original]["content_id"] = "shared-identifier"
            metadata[movie] = {"content_id": "shared-identifier"}
            return metadata

        with patch(
            "catalog.scanner.read_metadata", side_effect=metadata_with_pair
        ):
            self.scan()
        photo = Photo.objects.get()
        self.assertEqual(photo.companions[0]["path"], "paired.mov")
        self.assertTrue(photo.asset_digest)

    def test_dashboard_scan_control_and_anonymous_access(self):
        self.client.post(reverse("start_scan"))
        job = ScanJob.objects.get()
        self.assertEqual(
            self.client.get(reverse("scan_status", args=[job.pk])).json()[
                "status"
            ],
            "queued",
        )
        self.client.post(reverse("change_scan", args=[job.pk, "pause"]))
        job.refresh_from_db()
        self.assertEqual(job.status, ScanJob.Status.PAUSED)
        self.assertFalse(run_queued_scan())
        self.client.post(reverse("change_scan", args=[job.pk, "resume"]))
        self.assertTrue(run_queued_scan())
        self.assertContains(self.client.get(reverse("dashboard")), "已完成")
        self.client.logout()
        self.assertRedirects(
            self.client.get(reverse("duplicates")), "/login/?next=/duplicates/"
        )

    def test_selected_scan_folders_preserve_existing_source_and_skip_quarantine(self):
        self.image("original.jpg")
        shared = self.source.parent
        outside = shared / "new"
        outside.mkdir()
        copyfile(self.source / "original.jpg", outside / "copy.jpg")
        quarantine = outside / "quarantine"
        quarantine.mkdir()
        copyfile(outside / "copy.jpg", quarantine / "skip.jpg")
        with self.settings(
            PHOTO_FOLDER_ROOT=str(shared),
            PHOTO_FOLDER_LEGACY="photos",
            PHOTO_FOLDER_EXCLUDED=["new/quarantine"],
            PHOTO_SOURCES={"windows-test": str(self.source)},
        ):
            picker = reverse("scan_folders")
            self.assertContains(self.client.get(picker), "new")
            self.assertContains(self.client.post(picker, {"folder": ["new"]}), "已选目录")
            self.assertContains(
                self.client.post(picker + "?directory=new", {"folder": ["new/quarantine"]}),
                "请选择当前目录或它的子目录",
            )
            self.client.post(reverse("start_scan"))
            self.client.post(picker, {"remove": "new"})
            job = ScanJob.objects.latest("pk")
            self.assertEqual(set(job.folders), {"photos", "new"})
            self.assertTrue(run_queued_scan())
            self.assertEqual(
                set(Photo.objects.values_list("source", "relative_path")),
                {("windows-test", "original.jpg"), ("windows-shared", "new/copy.jpg")},
            )

    def test_duplicate_review_is_limited_to_the_selected_source(self):
        self.duplicates()
        original = Photo.objects.get(relative_path="假期副本.jpg")
        shared = []
        for name in ("one.jpg", "two.jpg"):
            shared.append(Photo.objects.create(
                source="windows-shared", relative_path=name,
                asset_digest=original.asset_digest, last_seen=original.last_seen,
            ))
        with self.settings(PHOTO_FOLDER_ROOT=str(self.source)):
            query = {"source": "windows-shared"}
            default = self.client.get(reverse("duplicates"))
            self.assertEqual(default.context["source"], "windows-shared")
            all_sources = self.client.get(reverse("duplicates"), {"source": ""})
            self.assertEqual(all_sources.context["source"], "")
            self.assertContains(all_sources, "4 份")
            listing = self.client.get(reverse("duplicates"), query)
            self.assertContains(listing, "?source=windows-shared")
            self.assertContains(listing, "2 份")
            self.assertNotContains(listing, "假期副本.jpg")
            url = self.review_path() + "?source=windows-shared"
            detail = self.client.get(url)
            self.assertEqual(list(detail.context["photos"]), shared)
            revision = detail.context["revision"]
            self.assertEqual(self.client.post(url, {
                "revision": revision, "remove": [original.pk],
            }).status_code, 409)
            self.assertRedirects(self.client.post(url, {
                "revision": revision, "remove": [shared[1].pk],
            }), url)
            saved = ExactReview.objects.get()
            self.assertEqual(saved.source_scope, "windows-shared")
            self.assertEqual(current_group(saved), shared)
            shared[1].present = False
            shared[1].save(update_fields=["present"])
            empty = self.client.get(reverse("duplicates"), query)
            self.assertContains(empty, "目前没有发现完全重复的照片")
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_capture_times_filters_selected_folders_and_preserves_pagination(self):
        job = ScanJob.objects.create(status=ScanJob.Status.COMPLETE)
        ScanSelection.objects.create(pk=1, folders=["photos", "backup", "backup/sub", "empty"])
        photographs = [
            ("windows-test", "original.jpg", "2019:11:08 13:51:33+08:00"),
            ("windows-test", "invalid.jpg", "2019:02:30 13:51:33"),
            ("windows-shared", "elsewhere/hidden.jpg", ""),
        ] + [
            ("windows-shared", f"backup/sub/sample{i:02}.jpg", "")
            for i in range(51)
        ]
        for source, path, raw in photographs:
            metadata = {"capture_time": raw}
            if path == "original.jpg":
                metadata.update(width=4032, height=3024)
            status, local, _ = capture_values(metadata)
            Photo.objects.create(
                source=source, relative_path=path, last_seen=job, size=2048,
                metadata=metadata, capture_status=status, capture_local=local,
            )
        with self.settings(
            PHOTO_FOLDER_ROOT=str(self.source.parent),
            PHOTO_FOLDER_LEGACY="photos",
            PHOTO_SOURCES={"windows-test": str(self.source)},
        ):
            url = reverse("capture_times")
            page = self.client.get(url)
            self.assertEqual(
                [count for _, _, count in page.context["cards"]], [53, 1, 51, 1]
            )
            self.assertNotContains(page, "hidden.jpg")
            dated = self.client.get(url, {"folder": "photos"})
            self.assertContains(dated, "2019-11-08 13:51:33")
            self.assertContains(dated, "时区偏移 +08:00")
            self.assertContains(dated, "4032 × 3024 px")
            self.assertContains(dated, "照片尺寸")
            self.assertContains(dated, "文件大小")
            self.assertContains(dated, "2.0\xa0KB")
            self.assertContains(dated, "2019:02:30 13:51:33")
            filters = {"folder": "backup", "q": "sample", "status": "missing"}
            first = self.client.get(url, filters)
            self.assertEqual(len(first.context["page"].object_list), 50)
            self.assertContains(first, "folder=backup&amp;q=sample&amp;status=missing&amp;page=2")
            second = self.client.get(url, {**filters, "page": 2})
            self.assertContains(second, "sample50.jpg")
            self.assertContains(second, "未读取到")
            self.assertContains(
                self.client.get(url, {"folder": "empty"}), "该目录暂无已索引照片"
            )

    def test_capture_time_accepts_consistent_chinese_period_suffix(self):
        for raw, expected in [
            ("2018:05:31 15:28:37下午", ("available", "2018-05-31 15:28:37", "")),
            ("2019:03:10 00:54:29 上午", ("available", "2019-03-10 00:54:29", "")),
            ("2019-03-10 12:00:00下午+08:00", ("available", "2019-03-10 12:00:00", "+08:00")),
            ("2018:05:31 15:28:37上午", ("invalid", "", "")),
            ("2018:05:31 24:28:37下午", ("invalid", "", "")),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(capture_values({"capture_time": raw}), expected)

    def test_exiftool_capture_time_from_alternate_metadata_group(self):
        value = "2026:11:30 16:13:39"
        for group in ("ExifIFD", "IFD0", "XMP-exif"):
            with self.subTest(group=group):
                meta = normalize_metadata({f"{group}:DateTimeOriginal": value})
                self.assertEqual(meta["capture_time"], value)

    def test_performance_modes_rehash_existing_files_and_record_their_bytes(
        self,
    ):
        original, renamed = self.duplicates()
        sidecar = original.with_suffix(".aae")
        copy = renamed.with_suffix(".aae")
        sidecar.write_bytes(b"identical edits")
        copyfile(sidecar, copy)
        ids = set(Photo.objects.values_list("pk", flat=True))
        expected_bytes = sum(
            path.stat().st_size for path in (original, renamed, sidecar, copy)
        )

        measured = self.scan(ScanJob.Mode.FULL)
        self.assertEqual(measured.photos_seen, 2)
        self.assertEqual(measured.hashed_files, 4)
        self.assertEqual(measured.hashed_bytes, expected_bytes)
        self.assertIsNotNone(measured.duration_ms)
        self.assertEqual(set(Photo.objects.values_list("pk", flat=True)), ids)

        incremental = self.scan()
        self.assertEqual(incremental.photos_seen, 2)
        self.assertEqual(incremental.hashed_files, 0)
        self.assertEqual(incremental.hashed_bytes, 0)
        dashboard = self.client.get(reverse("dashboard"))
        self.assertContains(dashboard, "扫描测速记录")
        self.assertContains(dashboard, "4 个文件")
        self.assertContains(dashboard, "0 个文件")
