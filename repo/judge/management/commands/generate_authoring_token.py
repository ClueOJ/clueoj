from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from judge.models.mcp import MCPAction, MCPToken
from judge.utils.mcp import issue_token


class Command(BaseCommand):
    help = 'Generate a scoped ClueOJ authoring API token for an active superuser.'

    def add_arguments(self, parser):
        parser.add_argument('username')
        parser.add_argument('--name', default='CLI token', help='Token name shown in the MCP admin.')
        parser.add_argument('--scope', choices=MCPAction.values, action='append',
                            help='Allowed action. Repeat to choose several. Defaults to all actions.')

    def handle(self, *args, **options):
        user = get_user_model().objects.filter(
            username=options['username'], is_active=True, is_superuser=True,
        ).first()
        if user is None:
            raise CommandError('An active superuser with that username is required.')
        name = options['name'].strip()
        if not name or len(name) > 100:
            raise CommandError('The token name must contain 1 to 100 characters.')
        return issue_token(MCPToken(owner=user, name=name, scopes=options['scope'] or list(MCPAction.values)))
