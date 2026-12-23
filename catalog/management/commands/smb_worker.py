import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from catalog.operation_batches import run_queued_operation


class Command(BaseCommand):
    help = "执行已审批的 Windows 照片批次"

    def handle(self, *args, **options):
        if not settings.PHOTO_OPERATION_ROOTS:
            raise CommandError("请为执行容器配置照片操作共享")
        while True:
            close_old_connections()
            if not run_queued_operation():
                time.sleep(2)
