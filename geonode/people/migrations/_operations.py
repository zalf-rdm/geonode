"""Migration helpers for databases created with the ZALF 4.4.3 branch.

The ZALF 4.4.3 branch recorded the ``department`` column and the
``organization`` foreign key under its own migration names
(``0032_profile_department_alter_profile_first_name`` and
``0033_profile_organization_to_foreign_key``).  The corresponding upstream
migrations (``0039...`` and ``0040...``) are therefore still marked as
unapplied after an upgrade, even though the database already contains their
changes.

``ConditionalOperation`` wraps a normal operation: the migration *state* is
always updated, but the database side is only executed when the inspected
column is in the expected state.  This makes the upstream migrations work on
both already migrated ZALF databases and fresh installations.
"""

from django.db.migrations.operations.base import Operation


class ConditionalOperation(Operation):
    """Run the wrapped operation's database side only if a column state matches."""

    reduces_to_sql = False
    reversible = True

    def __init__(self, operation, forward_check, backward_check):
        """
        ``forward_check`` and ``backward_check`` are ``(table, column, present)``
        tuples.  The wrapped operation's database side is executed when the
        column is present (``present=True``) or missing (``present=False``).
        """
        self.operation = operation
        self.forward_check = forward_check
        self.backward_check = backward_check

    def deconstruct(self):
        return (
            self.__class__.__name__,
            [self.operation, self.forward_check, self.backward_check],
            {},
        )

    def state_forwards(self, app_label, state):
        self.operation.state_forwards(app_label, state)

    @staticmethod
    def _column_present(schema_editor, table, column):
        with schema_editor.connection.cursor() as cursor:
            columns = {
                field.name
                for field in schema_editor.connection.introspection.get_table_description(cursor, table)
            }
        return column in columns

    def _should_run(self, schema_editor, check):
        table, column, present = check
        return self._column_present(schema_editor, table, column) == present

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if self._should_run(schema_editor, self.forward_check):
            self.operation.database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if self._should_run(schema_editor, self.backward_check):
            self.operation.database_backwards(app_label, schema_editor, from_state, to_state)

    def describe(self):
        return f"Conditionally {self.operation.describe()}"
