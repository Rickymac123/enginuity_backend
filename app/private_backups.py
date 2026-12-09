"""Daily private object snapshots; source objects are never changed or deleted."""
import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from botocore.exceptions import ClientError
from sqlalchemy import text
from app.storage.r2 import r2_client, private_bucket_name


def _digest(body):
    digest = hashlib.sha256()
    try:
        for chunk in iter(lambda: body.read(1024 * 1024), b""):
            digest.update(chunk)
    finally:
        body.close()
    return digest.hexdigest()


def snapshot(client, source, destination, now=None):
    if not destination or destination == source:
        raise ValueError("A separate private backup bucket is required")
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    marker = f"daily/{day}.json"
    try:
        client.head_object(Bucket=destination, Key=marker)
        return {"status": "already_verified", "day": day}
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) not in ("404", "NoSuchKey", "NotFound"):
            raise
    prefix = f"snapshots/{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex}/"
    manifest = []
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=source):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            original = client.get_object(Bucket=source, Key=key, IfMatch=obj["ETag"])
            checksum = _digest(original["Body"])
            target = prefix + "objects/" + key
            client.copy_object(Bucket=destination, Key=target,
                               CopySource={"Bucket": source, "Key": key},
                               CopySourceIfMatch=obj["ETag"])
            copied = client.get_object(Bucket=destination, Key=target)
            if _digest(copied["Body"]) != checksum:
                raise RuntimeError("Backup checksum verification failed")
            manifest.append({"key": key, "backup_key": target, "sha256": checksum,
                             "bytes": obj["Size"], "content_type": original.get("ContentType")})
    payload = json.dumps({"created_at": now.isoformat(), "source": source,
                          "objects": manifest}).encode()
    client.put_object(Bucket=destination, Key=prefix + "manifest.json", Body=payload,
                      ContentType="application/json")
    client.put_object(Bucket=destination, Key=marker, Body=payload,
                      ContentType="application/json")
    return {"status": "verified", "day": day, "objects": len(manifest),
            "bytes": sum(item["bytes"] for item in manifest)}


def run_daily_backup(session):
    destination = os.getenv("R2_BACKUP_BUCKET")
    if not destination:
        return {"status": "disabled"}
    if destination == os.getenv("R2_BUCKET_NAME"):
        raise ValueError("Public upload bucket cannot hold private backups")
    connection = session.connection()
    acquired = connection.execute(text("SELECT pg_try_advisory_lock(794621039)")).scalar()
    if not acquired:
        return {"status": "busy"}
    try:
        return snapshot(r2_client(), private_bucket_name(), destination)
    finally:
        connection.execute(text("SELECT pg_advisory_unlock(794621039)"))
