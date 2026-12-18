#!/bin/sh
# Prepare and start the application (P7, 7.5):
# apply PostgreSQL migrations, then serve the API.
set -e

if [ -z "$DATABASE_URL" ]; then
    echo "DATABASE_URL is not set; expected a PostgreSQL DSN." >&2
    exit 1
fi

echo "Applying PostgreSQL migrations..."
python -m repositories.migrations_pg "$DATABASE_URL"

echo "Starting API..."
exec uvicorn api.main:app --host 0.0.0.0 --port 8000
