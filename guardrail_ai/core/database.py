"""Explicit DB_* configuration shared by production Python database callers."""
import os

import psycopg


def database_settings(values=None):
    values = os.environ if values is None else values
    names = ('DB_HOST', 'DB_PORT', 'DB_NAME', 'DB_USER', 'DB_PASSWORD')
    missing = [name for name in names if values.get(name) is None
               or (name != 'DB_PASSWORD' and not str(values[name]).strip())]
    if missing:
        raise RuntimeError('Explicit database configuration required: ' + ', '.join(missing))
    try:
        port = int(values['DB_PORT'])
        if not 1 <= port <= 65535:
            raise ValueError()
    except (TypeError, ValueError):
        raise RuntimeError('DB_PORT must be an integer between 1 and 65535.') from None
    return dict(host=values['DB_HOST'], port=port, dbname=values['DB_NAME'],
                user=values['DB_USER'], password=values['DB_PASSWORD'], connect_timeout=10)


def connect_database(values=None):
    settings = database_settings(values)
    try:
        return psycopg.connect(**settings)
    except psycopg.Error:
        # Driver errors may contain credential-bearing connection parameters.
        raise RuntimeError('Database connection failed; check server configuration and availability.') from None
