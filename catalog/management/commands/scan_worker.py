import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from catalog.scanner import run_queued_scan


class Command(BaseCommand):
    help = "运行照片扫描进程。每套部署只运行一个进程。"

    def add_arguments(self, parser):
        parser.add_argument(
            "--once", action="store_true", help="只处理一个等待中的扫描"
        )

    def handle(self, *args, **options):
        if options["once"]:
            run_queued_scan()
            return

        while True:
            close_old_connections()
            if not run_queued_scan():
                time.sleep(2)
