from django.db import migrations

from catalog.capture_time import capture_values


def normalize_capture_period(apps, schema_editor):
    photos = apps.get_model("catalog", "Photo").objects.using(
        schema_editor.connection.alias
    )
    fields = ["capture_status", "capture_local"]
    updated = []
    candidates = photos.filter(capture_status="invalid").only("pk", "metadata")
    for photo in candidates.iterator(chunk_size=500):
        status, local, _ = capture_values(photo.metadata)
        if status == "available":
            photo.capture_status = status
            photo.capture_local = local
            updated.append(photo)
        if len(updated) == 500:
            photos.bulk_update(updated, fields)
            updated.clear()
    if updated:
        photos.bulk_update(updated, fields)


class Migration(migrations.Migration):
    dependencies = [("catalog", "0007_capture_time_index")]
    operations = [
        migrations.RunPython(normalize_capture_period, migrations.RunPython.noop),
    ]
