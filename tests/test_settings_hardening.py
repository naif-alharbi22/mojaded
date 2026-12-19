import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

BASE = Path(__file__).resolve().parent.parent


def load(env):
    full = {k: v for k, v in os.environ.items() if k not in ('SECRET_KEY', 'DEBUG', 'ALLOWED_HOSTS', 'DB_HOST')}
    full.update(env)
    full['DJANGO_SETTINGS_MODULE'] = 'core.settings'
    return subprocess.run(
        [sys.executable, '-c', 'import django.conf as c; s=c.settings; print(s.DEBUG, s.SESSION_COOKIE_SECURE if not s.DEBUG else "-", s.ALLOWED_HOSTS, s.CSRF_TRUSTED_ORIGINS)'],
        cwd=BASE, env=full, capture_output=True, text=True,
    )


class SettingsHardeningTests(SimpleTestCase):
    def test_missing_secret_key_fails(self):
        r = load({})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('SECRET_KEY', r.stderr)

    def test_debug_defaults_false_and_requires_hosts(self):
        r = load({'SECRET_KEY': 'x'})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('ALLOWED_HOSTS', r.stderr)

    def test_production_secure_settings(self):
        r = load({'SECRET_KEY': 'x', 'ALLOWED_HOSTS': 'a.example.com, b.example.com',
                  'CSRF_TRUSTED_ORIGINS': 'https://a.example.com'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "False True ['a.example.com', 'b.example.com'] ['https://a.example.com']")
