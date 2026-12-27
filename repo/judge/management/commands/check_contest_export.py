import json

from django.core.management.base import BaseCommand, CommandError

from judge.utils.contest_export import ExportConfigError, load_catalog, selection, token_for


class Command(BaseCommand):
    help = 'Check the destination catalog and the single admin selection. Never contacts receivers.'

    def add_arguments(self, parser):
        parser.add_argument('contest')
        parser.add_argument('--config', help='Inspect an alternative catalog without modifying the active one.')

    def handle(self, *args, **options):
        key = options['contest']
        try:
            catalog = load_catalog(options['config'])
            selected = selection()
            targets = {}
            if selected and selected[1] == key:
                for name in selected[2]:
                    if name not in catalog:
                        raise CommandError('Selected destination missing from catalog.')
                    token_for(catalog[name])
                    targets[name] = catalog[name].url
        except ExportConfigError as exc:
            raise CommandError(str(exc)) from exc
        return json.dumps(dict(contest=key, enabled=bool(targets), dry_run=True, destinations=targets),
                          sort_keys=True)
