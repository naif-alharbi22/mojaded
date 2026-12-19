import subprocess
import sys

import pytest


def _debug_with_env(**env):
    import os
    code = "import django.conf as c; from core import settings; print(settings.DEBUG)"
    e = {k: v for k, v in os.environ.items() if k != "DEBUG"}
    e.update(env)
    e.setdefault("ALLOW_SQLITE", "true")
    e.setdefault("SECRET_KEY", "test-only")
    e.setdefault("ALLOWED_HOSTS", "testserver")
    return subprocess.run([sys.executable, "-c", code], env=e, capture_output=True, text=True).stdout.strip()


@pytest.mark.parametrize("env,expected", [({}, "False"), ({"DEBUG": "true"}, "True"), ({"DEBUG": "false"}, "False")])
def test_debug_default_and_opt_in(env, expected):
    assert _debug_with_env(**env) == expected
