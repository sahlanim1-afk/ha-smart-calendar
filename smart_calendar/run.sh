#!/bin/sh
set -e
mkdir -p /data/scans
exec uvicorn app:app --host 0.0.0.0 --port 8130 --proxy-headers --forwarded-allow-ips="*"
