"""Explicit opt-in PostgreSQL test settings, never point at production.

Run with DJANGO_SETTINGS_MODULE=config.settings.postgres_validation and a dedicated
TEST_POSTGRES_URL. Django creates/drops a test database named test_<database>.
"""
from .development import *
import dj_database_url
from django.core.exceptions import ImproperlyConfigured

test_url = config('TEST_POSTGRES_URL', default='')
if not test_url.startswith(('postgresql://', 'postgres://')):
    raise ImproperlyConfigured('Configure TEST_POSTGRES_URL para uma instância PostgreSQL isolada.')
test_db = dj_database_url.parse(test_url)
if not test_db['NAME'].startswith('destinos_test_'):
    raise ImproperlyConfigured('Use uma base isolada com nome destinos_test_*. Nunca use a base de produção.')
DATABASES = {'default': test_db}
