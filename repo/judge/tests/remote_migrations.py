from django.db import connection
from django.db.migrations.loader import MigrationLoader


def replay_remote_migration(name):
    # Exercise only the independent field/table being tested. Rolling the entire
    # schema back to 0258/0259 would cross the irreversible 0274 data migration.
    loader = MigrationLoader(connection)
    migration = loader.get_migration('judge', name)
    before = loader.project_state([('judge', name)], at_end=False)
    with connection.schema_editor() as editor:
        migration.unapply(before, editor)
    with connection.schema_editor() as editor:
        migration.apply(before, editor)
