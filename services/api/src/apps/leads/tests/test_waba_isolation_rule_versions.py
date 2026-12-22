"""PROD-14 PR 4.1: la migración histórica 0022 no cambia si cambia la regla vigente.

0022 importa la versión fija `waba_isolation_rule_v1`; la detección usa
`waba_isolation_sql` (regla vigente). Rápidas (SimpleTestCase, sin base).
"""
import hashlib
import importlib
import inspect

from django.test import SimpleTestCase

# SHA-256 del SQL que 0022 renderiza (LOCK, VALIDATE, FUNCTIONS, TRIGGERS y
# reversión). Calculado sobre 324322b (antes de PR 4.1) y sobre este árbol:
# idéntico. Si esta prueba falla, alguien editó la regla v1 o la migración
# histórica: revertir y crear `waba_isolation_rule_v2` + migración nueva.
MIGRATION_0022_SQL_SHA256 = '953a47a8afea5e25e6f5ec9b0dca7a8b30efb106390b211db4d46d57931ba03c'


def _migration_0022():
    return importlib.import_module('apps.leads.migrations.0022_waba_isolation_triggers')


class Migration0022FrozenRuleTests(SimpleTestCase):
    def test_rendered_sql_is_pinned(self):
        m = _migration_0022()
        blob = '\n--\n'.join([m.LOCK, m.VALIDATE, m.FUNCTIONS, m.TRIGGERS, m.DROP_TRIGGERS, m.DROP_FUNCTIONS])
        self.assertEqual(hashlib.sha256(blob.encode()).hexdigest(), MIGRATION_0022_SQL_SHA256)

    def test_migration_imports_the_frozen_version_not_the_current_rule(self):
        source = inspect.getsource(_migration_0022())
        self.assertIn('from apps.leads.waba_isolation_rule_v1 import', source)
        self.assertNotIn('from apps.leads.waba_isolation_sql import', source)

    def test_changing_the_current_rule_does_not_change_0022(self):
        """Simula una regla vigente distinta: 0022 sigue renderizando v1."""
        import apps.leads.waba_isolation_sql as current

        original = current.VIOLATIONS_QUERY
        try:
            current.VIOLATIONS_QUERY = 'SELECT 1 WHERE false'
            m = importlib.reload(_migration_0022())
            self.assertIn('leads_agentchannel a', m.VALIDATE)
            self.assertNotIn('SELECT 1 WHERE false', m.VALIDATE)
        finally:
            current.VIOLATIONS_QUERY = original
            importlib.reload(_migration_0022())


class DetectionMatchesInstalledRuleTests(SimpleTestCase):
    def test_current_rule_is_the_one_installed_by_the_latest_isolation_migration(self):
        """La detección usa la misma regla que los triggers de la última migración
        de aislamiento (hoy v1 / 0022). Al crear v2 hay que actualizar ambos."""
        import apps.leads.waba_isolation_rule_v1 as v1
        import apps.leads.waba_isolation_sql as current

        self.assertEqual(current.RULE_VERSION, 1)
        self.assertEqual(current.RULE_INSTALLED_BY, ('leads', '0022_waba_isolation_triggers'))
        self.assertEqual(current.VIOLATIONS_QUERY, v1.VIOLATIONS_QUERY)
        self.assertEqual(current.channel_is_es('x', 'y'), v1.channel_is_es('x', 'y'))
        self.assertIn(v1.VIOLATIONS_QUERY, _migration_0022().VALIDATE)
