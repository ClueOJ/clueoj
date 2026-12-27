import os

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from judge.contest_export.sender import Sender
from judge.utils.contest_export import ExportConfigError, load_catalog


class Command(BaseCommand):
    help = 'Deliver the contest selected in Site content and links. Run a single foreground process in site.'

    def handle(self, *args, **options):
        try:
            if not os.environ.get('CONTEST_EXPORT_CONFIG') or not load_catalog():
                raise CommandError('No contest export destinations configured.')
        except ExportConfigError as exc:
            raise CommandError(str(exc)) from exc
        with connection.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK('clueoj.contest_export', 0)")
            if cursor.fetchone()[0] != 1:
                raise CommandError('A contest exporter is already running.')
            # Read results and their batches in a single consistent source transaction.
            cursor.execute('SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        try:
            Sender().run()
        except KeyboardInterrupt:
            pass
        finally:
            connection.close()  # also releases the advisory lock
