from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from judge.utils.notifications import resolve_notification_recipients, send_notification


class Command(BaseCommand):
    help = 'Send an in-app notification to the specified usernames.'

    def add_arguments(self, parser):
        parser.add_argument('--to', action='append', required=True, metavar='USERNAME',
                            help='Repeat for multiple users.')
        parser.add_argument('--title', required=True)
        parser.add_argument('--body', default='')
        parser.add_argument('--url', default='', help='Optional path on this site, such as /problems/.')

    def handle(self, *args, **options):
        recipient_ids, missing = resolve_notification_recipients(set(options['to']))
        if missing:
            raise CommandError('No profile for: ' + ', '.join(sorted(missing)))

        try:
            count = send_notification(recipient_ids, title=options['title'],
                                      body=options['body'], url=options['url'])
        except ValidationError as exc:
            raise CommandError(' '.join(exc.messages)) from exc
        self.stdout.write(self.style.SUCCESS(f'Notifications sent: {count}'))
