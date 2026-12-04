"""PROD-13D — Rotación de credenciales HMAC del agente y de la clave de cifrado.

Reutiliza `AgentCredential` (active → retiring → revoked) y el cifrado Fernet
de `apps.leads.crypto` (mismo cifrado para `WhatsAppAuthorization`). Todo con
secretos ficticios: nada sale del proceso.
"""
from __future__ import annotations

import io

from cryptography.fernet import Fernet
from django.core import checks
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings

from apps.leads.checks import check_agent_integration_config
from apps.leads.crypto import (
    AgentSecretEncryptionError, decrypt_agent_secret, encrypt_agent_secret, is_current_key_ciphertext,
    reencrypt_agent_secret,
)
from apps.leads.models import AgentCredential, WhatsAppAuthorization

from .factories import SECRET, TEST_KEY, make_business, make_credential, make_instance

OLD_KEY = TEST_KEY
NEW_KEY = Fernet.generate_key().decode()
TOKEN = 'EAAG-fake-13d-token-' + 'x' * 40


def run(*args) -> str:
    out = io.StringIO()
    call_command('provision_agent', *args, stdout=out)
    return out.getvalue()


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=OLD_KEY)
class EncryptionKeyWindowTests(SimpleTestCase):
    def test_previous_key_decrypts_during_the_window(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            old = encrypt_agent_secret(SECRET)
        self.assertEqual(decrypt_agent_secret(old), SECRET)
        self.assertFalse(is_current_key_ciphertext(old))

    def test_encryption_always_uses_the_current_key(self):
        ciphertext = encrypt_agent_secret(SECRET)
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            self.assertEqual(decrypt_agent_secret(ciphertext), SECRET)

    def test_reencrypt_moves_to_the_current_key(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            old = encrypt_agent_secret(SECRET)
        new = reencrypt_agent_secret(old)
        self.assertTrue(is_current_key_ciphertext(new))
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            self.assertEqual(decrypt_agent_secret(new), SECRET)

    def test_without_the_previous_key_old_ciphertext_fails_closed(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            old = encrypt_agent_secret(SECRET)
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            with self.assertRaises(AgentSecretEncryptionError) as ctx:
                decrypt_agent_secret(old)
        self.assertNotIn(SECRET, str(ctx.exception))

    @override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS='not-a-fernet-key')
    def test_invalid_previous_key_fails_closed(self):
        with self.assertRaises(AgentSecretEncryptionError) as ctx:
            decrypt_agent_secret(encrypt_agent_secret(SECRET))
        self.assertNotIn('not-a-fernet-key', str(ctx.exception))


@override_settings(AGENT_INTEGRATION_ENABLED=True, AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY)
class EncryptionKeyChecksTests(SimpleTestCase):
    def ids(self):
        return [e.id for e in check_agent_integration_config() if e.level >= checks.ERROR]

    def test_valid_previous_key_passes(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=f' {OLD_KEY} ,'):
            self.assertEqual(self.ids(), [])

    def test_invalid_previous_key_is_a_deploy_error(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS='nope'):
            self.assertEqual(self.ids(), ['leads.E007'])

    def test_previous_equal_to_current_is_a_deploy_error(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=NEW_KEY):
            self.assertEqual(self.ids(), ['leads.E008'])


@override_settings(AGENT_SECRET_ENCRYPTION_KEY=TEST_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS='')
class CredentialLifecycleTests(TestCase):
    def setUp(self):
        self.instance = make_instance('dental-agent-13d')
        self.k1 = make_credential(self.instance, key_id='k1')

    def test_retire_requires_a_replacement(self):
        with self.assertRaisesMessage(CommandError, 'única credencial activa'):
            run('--retire-credential', 'k1')
        self.k1.refresh_from_db()
        self.assertEqual(self.k1.status, AgentCredential.Status.ACTIVE)

    def test_simulated_hmac_rotation(self):
        # 1. Alta de la nueva; 2. el bot pasa a k2; 3. k1 en retiro (aceptada); 4. revocada
        make_credential(self.instance, key_id='k2', secret='k2-' + SECRET)
        output = run('--retire-credential', 'k1')
        self.assertIn('retiring', output)
        self.k1.refresh_from_db()
        self.assertEqual(self.k1.status, AgentCredential.Status.RETIRING)
        self.assertIsNone(self.k1.revoked_at)
        output = run('--revoke-credential', 'k1')
        self.k1.refresh_from_db()
        self.assertEqual(self.k1.status, AgentCredential.Status.REVOKED)
        self.assertIsNotNone(self.k1.revoked_at)
        self.assertNotIn('SIN credenciales', output)
        self.assertNotIn(SECRET, output)
        # Idempotente
        self.assertIn('ya estaba revocada', run('--revoke-credential', 'k1'))

    def test_emergency_revoke_of_the_only_credential_warns(self):
        output = run('--revoke-credential', 'k1')
        self.k1.refresh_from_db()
        self.assertEqual(self.k1.status, AgentCredential.Status.REVOKED)
        self.assertIn('SIN credenciales aceptadas', output)

    def test_unknown_key_id(self):
        with self.assertRaisesMessage(CommandError, 'No existe la credencial nope'):
            run('--revoke-credential', 'nope')

    def test_one_operation_per_run(self):
        with self.assertRaises(CommandError):
            run('--retire-credential', 'k1', '--reencrypt-secrets')


class ReencryptSecretsCommandTests(TestCase):
    def setUp(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY):
            self.instance = make_instance('dental-agent-13d-r')
            self.k1 = make_credential(self.instance, key_id='k1')
            self.authorization = WhatsAppAuthorization(owner_business=make_business('rot-13d'))
            self.authorization.set_token(TOKEN)
            self.authorization.save()

    def test_simulated_encryption_key_rotation(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=OLD_KEY):
            output = run('--reencrypt-secrets')
            self.assertIn('AgentCredential: 1 re-cifrados, 0 ya con la clave actual', output)
            self.assertIn('WhatsAppAuthorization: 1 re-cifrados, 0 ya con la clave actual', output)
            self.assertNotIn(SECRET, output)
            self.assertNotIn(TOKEN, output)
            # Idempotente
            self.assertIn('AgentCredential: 0 re-cifrados, 1 ya con la clave actual', run('--reencrypt-secrets'))
        # Sin la clave anterior todo sigue legible
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            self.k1.refresh_from_db()
            self.authorization.refresh_from_db()
            self.assertEqual(self.k1.get_secret(), SECRET)
            self.assertEqual(self.authorization.get_token(), TOKEN)

    def test_without_the_previous_key_nothing_changes(self):
        before = AgentCredential.objects.get(pk=self.k1.pk).encrypted_secret
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            with self.assertRaisesMessage(CommandError, 'Nada se modificó'):
                run('--reencrypt-secrets')
        self.assertEqual(AgentCredential.objects.get(pk=self.k1.pk).encrypted_secret, before)


class VerifySecretsCommandTests(TestCase):
    """PROD-13E: tras restaurar un backup, la clave recuperada descifra todo
    (solo lectura; sin valores en la salida)."""

    def setUp(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY):
            self.instance = make_instance('dental-agent-13e-v')
            self.k1 = make_credential(self.instance, key_id='k1')
            self.authorization = WhatsAppAuthorization(owner_business=make_business('ver-13e'))
            self.authorization.set_token(TOKEN)
            self.authorization.save()
        self.before = (
            list(AgentCredential.objects.values_list('encrypted_secret', flat=True)),
            list(WhatsAppAuthorization.objects.values_list('encrypted_access_token', flat=True)),
        )

    def assert_unchanged(self):
        self.assertEqual(self.before, (
            list(AgentCredential.objects.values_list('encrypted_secret', flat=True)),
            list(WhatsAppAuthorization.objects.values_list('encrypted_access_token', flat=True)),
        ))

    def test_recovered_key_decrypts_everything(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=OLD_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            output = run('--verify-secrets')
        self.assertIn('AgentCredential: 1 con la clave actual, 0 solo con la anterior, 0 NO descifrables', output)
        self.assertIn('WhatsAppAuthorization: 1 con la clave actual', output)
        self.assertIn('Nada se modificó', output)
        self.assertNotIn(SECRET, output)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(self.k1.encrypted_secret, output)
        self.assert_unchanged()

    def test_previous_key_window_is_reported(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=OLD_KEY):
            output = run('--verify-secrets')
        self.assertIn('AgentCredential: 0 con la clave actual, 1 solo con la anterior, 0 NO descifrables', output)
        self.assert_unchanged()

    def test_wrong_key_fails_without_modifying_or_leaking(self):
        with override_settings(AGENT_SECRET_ENCRYPTION_KEY=NEW_KEY, AGENT_SECRET_ENCRYPTION_KEY_PREVIOUS=''):
            out = io.StringIO()
            with self.assertRaisesMessage(CommandError, '2 secreto(s) no se descifran'):
                call_command('provision_agent', '--verify-secrets', stdout=out)
        self.assertIn('AgentCredential: 0 con la clave actual, 0 solo con la anterior, 1 NO descifrables',
                      out.getvalue())
        self.assertNotIn(SECRET, out.getvalue())
        self.assertNotIn(NEW_KEY, out.getvalue())
        self.assert_unchanged()

    def test_one_operation_per_run(self):
        with self.assertRaises(CommandError):
            run('--verify-secrets', '--reencrypt-secrets')
