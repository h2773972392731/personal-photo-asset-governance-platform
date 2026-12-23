from django.conf import settings
from django.http import Http404

SOURCE = "operations-exercise"


def in_scope(photos, exercise=False):
    return (
        photos.filter(source=SOURCE)
        if exercise
        else photos.exclude(source=SOURCE)
    )


def require_exercise():
    if not settings.PHOTO_EXERCISE_ROOT:
        raise Http404
