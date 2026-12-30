from django.core.management.base import BaseCommand

from app.worker.online import run_once, serve


class Command(BaseCommand):
    help = "独立消费学生讲解与变式任务"

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        if options["once"]:
            run_once()
        else:
            serve()
