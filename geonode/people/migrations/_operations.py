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

    def __init__(self, operation, forward_check, backward_check, model_name=None):
        """
        ``forward_check`` and ``backward_check`` are ``(table, column, present)``
        tuples.  The wrapped operation's database side is executed when the
        column is present (``present=True``) or missing (``present=False``).

        ``model_name`` is used to honor database routers before introspecting
        the table.  It is inferred from the wrapped operation when it is a
        field operation; pass it explicitly for ``RunPython``.
        """
        self.operation = operation
        self.forward_check = forward_check
        self.backward_check = backward_check
        self.model_name = model_name or getattr(operation, "model_name", None)

    def deconstruct(self):
        kwargs = {}
        if self.model_name is not None:
            kwargs["model_name"] = self.model_name
        return (
            self.__class__.__name__,
            [self.operation, self.forward_check, self.backward_check],
            kwargs,
        )

    def state_forwards(self, app_label, state):
        self.operation.state_forwards(app_label, state)

    def _is_allowed(self, schema_editor, app_label, state):
        """
        Return whether the wrapped operation may touch this database.

        Without this check, introspecting the table would run on databases
        where the router forbids the app (e.g. ``people`` on the ``datastore``
        connection), where the table does not exist at all.
        """
        if self.model_name is None:
            return True
        model = state.apps.get_model(app_label, self.model_name)
        return self.operation.allow_migrate_model(schema_editor.connection.alias, model)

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
        if not self._is_allowed(schema_editor, app_label, to_state):
            return
        if self._should_run(schema_editor, self.forward_check):
            self.operation.database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if not self._is_allowed(schema_editor, app_label, from_state):
            return
        if self._should_run(schema_editor, self.backward_check):
            self.operation.database_backwards(app_label, schema_editor, from_state, to_state)

    def describe(self):
        return f"Conditionally {self.operation.describe()}"
