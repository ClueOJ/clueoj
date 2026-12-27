"""Resolve operator-owned contest export routes. No I/O at import or in the scoring path."""
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


class ExportConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ExportRoute:
    destination: str
    url: str
    token_env: str


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ExportConfigError('Duplicate export configuration key.')
        result[key] = value
    return result


def _check_fields(obj, *fields):
    if not isinstance(obj, dict) or set(obj) != set(fields):
        raise ExportConfigError('Expected exactly these fields: %s.' % ', '.join(fields))
    if 'enabled' in fields and not isinstance(obj['enabled'], bool):
        raise ExportConfigError('enabled must be a JSON boolean.')


def _destination(name, config):
    _check_fields(config, 'url', 'token_env')
    url, variable = config['url'], config['token_env']
    if not re.fullmatch('[a-z0-9_-]{1,64}', name):
        raise ExportConfigError('Invalid destination name.')
    if not isinstance(variable, str) or not re.fullmatch('CONTEST_EXPORT_[A-Z0-9_]+_TOKEN', variable):
        raise ExportConfigError('Expected a dedicated CONTEST_EXPORT_*_TOKEN variable.')
    try:
        if not isinstance(url, str) or any(c in url for c in ('@', '?', '#', '\\')) or not url.isprintable():
            raise ValueError
        URLValidator(schemes=['https'])(url)
        parsed = urlsplit(url)
        if not parsed.hostname or parsed.port == 0 or parsed.netloc.endswith(':'):
            raise ValueError
    except (ValidationError, ValueError):
        raise ExportConfigError('Expected an HTTPS endpoint without credentials, query or fragment.') from None
    return ExportRoute(name, url, variable)


def load_catalog(path=None):
    """Operator-owned endpoints only. The file cannot switch on an export."""
    if path is None:
        path = os.environ.get('CONTEST_EXPORT_CONFIG')
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique_keys)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ExportConfigError('Cannot read contest export JSON.') from None
    _check_fields(data, 'version', 'destinations')
    if type(data['version']) is not int or data['version'] != 1:
        raise ExportConfigError('Unsupported contest export configuration version.')
    if not isinstance(data['destinations'], dict):
        raise ExportConfigError('destinations must be an object.')
    catalog = {name: _destination(name, cfg) for name, cfg in data['destinations'].items()}
    if len({route.url for route in catalog.values()}) != len(catalog):
        raise ExportConfigError('Duplicate endpoint.')
    return catalog


def selection():
    from judge.models import SiteContentSettings

    row = SiteContentSettings.objects.filter(pk=1, export_enabled=True, export_contest__isnull=False) \
        .values_list('export_contest_id', 'export_contest__key', 'export_destinations').first()
    if row and row[2]:
        return row
    return None


def token_for(route):
    token = os.environ.get(route.token_env, '').strip()
    if not token or not token.isascii() or not token.isprintable():
        raise ExportConfigError('Missing or invalid export token for %s.' % route.destination)
    return token
