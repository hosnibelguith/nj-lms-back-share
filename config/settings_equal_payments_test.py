"""Isolated NovaLoans tests with no production databases or external services."""
import os

os.environ['DJANGO_DEBUG'] = 'True'
os.environ['DEV_OTP_CODE'] = ''
os.environ.pop('DATABASE_URL', None)
os.environ.pop('TENANT_DATABASES', None)
os.environ.pop('TENANT_DATABASE_DOMAINS', None)
os.environ['TENANT_DEFAULT_DATABASE_ALIAS'] = 'default'
from config.settings import *  # noqa: F403

DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
TENANT_DATABASE_ALIASES = {'default'}
TENANT_DEFAULT_DATABASE_ALIAS = 'default'
TENANT_DATABASE_DOMAIN_MAP = {}
TENANT_DEBUG_HEADER_ENABLED = False
ALLOWED_HOSTS = ['testserver', 'localhost', '127.0.0.1']
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
EMAIL_BACKEND = 'django.core.mail.backends.locmem.EmailBackend'
CELERY_BROKER_URL = 'memory://'
CELERY_RESULT_BACKEND = 'cache+memory://'
CELERY_TASK_ALWAYS_EAGER = False
STORAGES = {'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}}
SECURE_SSL_REDIRECT = False
# Static assets are unrelated to API tests; some existing test classes override
# STORAGES with only the default backend.
MIDDLEWARE = [item for item in MIDDLEWARE if item != 'whitenoise.middleware.WhiteNoiseMiddleware']
