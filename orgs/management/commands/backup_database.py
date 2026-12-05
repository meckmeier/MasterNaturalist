
import os
import gzip
import subprocess
import tempfile
import json
import uuid

from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

class Command(BaseCommand):
    help = "Back up the PostgreSQL database to Cloudflare R2."


    def handle(self, *args, **options):
        db = settings.DATABASES["default"]

        if db["ENGINE"] != "django.db.backends.postgresql":
            raise CommandError("This command requires PostgreSQL.")

        self.validate_environment()

        backup_env = os.environ.get("R2_BACKUP_ENV", "").lower()

        if backup_env not in ("dev", "prod"):
            raise CommandError(
                "R2_BACKUP_ENV must be set to either 'dev' or 'prod'."
            )

        # Prevent overlapping backups using a PostgreSQL advisory lock.
        self.acquire_backup_lock()

        try:
            self.run_backup(db, backup_env)
        finally:
            self.release_backup_lock()


    def run_backup(self, db, backup_env):
        timestamp = datetime.now(timezone.utc).strftime(
            "%Y%m%d_%H%M%S_%f"
        )

        filename = f"database_{timestamp}.sql.gz"
        prefix = f"database-backups/{backup_env}/"
        object_key = f"{prefix}{filename}"
        status_key = f"{prefix}backup-status.json"

        s3 = self.create_r2_client()
        bucket = os.environ["R2_BUCKET_NAME"]

        # Load existing status history.
        status = self.load_status(s3, bucket, status_key)

        attempt = {
            "id": uuid.uuid4().hex,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "status": "running",
            "backup_key": None,
            "size_bytes": None,
            "completed_at": None,
            "error": None,
        }

        status["environment"] = backup_env
        status["last_attempt"] = attempt
        status["history"].insert(0, attempt)
        status["history"] = status["history"][:50]

        self.save_status(s3, bucket, status_key, status)

        self.stdout.write("Starting database backup...")

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                dump_path = Path(temp_dir) / "database.sql"
                compressed_path = Path(temp_dir) / filename

                # 1. Create database dump
                self.create_dump(db, dump_path)

                if not dump_path.exists() or dump_path.stat().st_size == 0:
                    raise CommandError("Database dump is empty.")

                # 2. Compress
                self.compress_dump(dump_path, compressed_path)

                compressed_size = compressed_path.stat().st_size

                if compressed_size == 0:
                    raise CommandError("Compressed backup is empty.")

                # 3. Verify compressed file
                self.verify_compressed_file(compressed_path)

                # 4. Upload
                self.stdout.write("Uploading backup to R2...")

                s3.upload_file(
                    str(compressed_path),
                    bucket,
                    object_key,
                    ExtraArgs={
                        "ContentType": "application/gzip",
                        "Metadata": {
                            "backup-timestamp": timestamp,
                        },
                    },
                )

                # 5. Verify upload
                result = s3.head_object(
                    Bucket=bucket,
                    Key=object_key,
                )

                remote_size = result["ContentLength"]

                if remote_size != compressed_size:
                    raise CommandError(
                        "Upload verification failed: file sizes do not match."
                    )

                if result.get("Metadata", {}).get(
                    "backup-timestamp"
                ) != timestamp:
                    raise CommandError(
                        "Upload verification failed: metadata does not match."
                    )

            # 6. Apply retention separately.
            retention_warning = None


            try:
                retention_warnings = self.apply_retention(
                    s3, bucket, prefix
                )

                if retention_warnings:
                    retention_warning = "; ".join(retention_warnings)

            except Exception as exc:
                retention_warning = (
                    f"Retention failed: {type(exc).__name__}"
                )

            # 7. Record successful backup.
            completed_at = datetime.now(timezone.utc).isoformat()

            attempt.update({
                "status": "success",
                "completed_at": completed_at,
                "backup_key": object_key,
                "size_bytes": remote_size,
                "retention_warning": retention_warning,
            })

            status["last_success"] = {
                "completed_at": completed_at,
                "backup_key": object_key,
                "size_bytes": remote_size,
            }

            self.save_status(s3, bucket, status_key, status)

            self.stdout.write(
                self.style.SUCCESS(
                    "BACKUP SUCCESSFUL\n"
                    f"File: {object_key}\n"
                    f"Size: {remote_size:,} bytes"
                )
            )

        except Exception as exc:
            completed_at = datetime.now(timezone.utc).isoformat()

            error_message = str(exc)[:1000] or type(exc).__name__

            attempt.update({
                "status": "failed",
                "completed_at": completed_at,
                "error": error_message,
            })

            try:
                self.save_status(s3, bucket, status_key, status)
            except Exception as status_exc:
                self.stderr.write(
                    self.style.ERROR(
                        f"Could not save failure status to R2: "
                        f"{type(status_exc).__name__}"
                    )
                )

            if isinstance(exc, CommandError):
                raise

            if isinstance(exc, subprocess.TimeoutExpired):
                raise CommandError("Database backup timed out.") from exc

            raise CommandError(
                f"Backup failed: {type(exc).__name__}: {error_message}"
            ) from exc


    def validate_environment(self):
        required = [
            "R2_ACCOUNT_ID",
            "R2_ACCESS_KEY_ID",
            "R2_SECRET_ACCESS_KEY",
            "R2_BUCKET_NAME",
        ]

        missing = [
            name for name in required
            if not os.environ.get(name)
        ]

        if missing:
            raise CommandError(
                f"Missing environment variables: {', '.join(missing)}"
            )

    def create_r2_client(self):
        endpoint = os.environ.get(
            "R2_ENDPOINT_URL",
            f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        )

        return boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
            config=Config(
                retries={
                    "max_attempts": 3,
                    "mode": "standard",
                },
                connect_timeout=15,
                read_timeout=60,
            ),
        )

    def create_dump(self, db, dump_path):
        env = os.environ.copy()

        # Use Django's configured database connection.
        # Password is passed through the environment, not command arguments.
        pg_variables = [
            "PGHOST",
            "PGPORT",
            "PGUSER",
            "PGPASSWORD",
            "PGSSLMODE",
            "PGSSLROOTCERT",
            "PGSSLCERT",
            "PGSSLKEY",
            "PGSSLCRL",
            "PGAPPNAME",
            "PGOPTIONS",
            "PGCONNECT_TIMEOUT",
        ]

        for variable in pg_variables:
            env.pop(variable, None)

        if db.get("HOST"):
            env["PGHOST"] = db["HOST"]

        if db.get("PORT"):
            env["PGPORT"] = str(db["PORT"])

        if db.get("USER"):
            env["PGUSER"] = db["USER"]

        if db.get("PASSWORD"):
            env["PGPASSWORD"] = db["PASSWORD"]

        # Pass common libpq connection options, including SSL.
        option_map = {
            "sslmode": "PGSSLMODE",
            "sslrootcert": "PGSSLROOTCERT",
            "sslcert": "PGSSLCERT",
            "sslkey": "PGSSLKEY",
            "sslcrl": "PGSSLCRL",
            "application_name": "PGAPPNAME",
            "options": "PGOPTIONS",
            "connect_timeout": "PGCONNECT_TIMEOUT",
        }

        for option, variable in option_map.items():
            value = db.get("OPTIONS", {}).get(option)
            if value is not None:
                env[variable] = str(value)

        db_name = db["NAME"]
        

        command = [
            "pg_dump",
            "--no-password",
            "--format=plain",
            "--no-owner",
            "--no-acl",
            "--dbname",
            db_name,
            "--file",
            str(dump_path),
        ]

        self.stdout.write("Creating PostgreSQL dump...")

        try:
            subprocess.run(
                command,
                env=env,
                check=True,
                capture_output=True,
                text=True,
                timeout=3600,
            )

        except FileNotFoundError as exc:
            raise CommandError(
                "pg_dump was not found. PostgreSQL client tools are required."
            ) from exc

        except subprocess.CalledProcessError as exc:
            error_message = (exc.stderr or "").strip()

            # Limit error output and avoid printing connection credentials.
            error_message = error_message[-3000:]

            raise CommandError(
                f"pg_dump failed: {error_message or 'Unknown error'}"
            ) from exc

    def compress_dump(self, dump_path, compressed_path):
        self.stdout.write("Compressing database dump...")

        with dump_path.open("rb") as source:
            with gzip.open(compressed_path, "wb") as destination:
                while chunk := source.read(1024 * 1024):
                    destination.write(chunk)


    def apply_retention(self, s3, bucket, prefix):
        """
        Keep:
        - 30 most recent backups
        - 1 backup from each of the 12 most recent weeks
        - 1 backup from each of the 12 most recent months

        Only operates within the specified environment prefix.

        Returns a list of warning messages, if any.
        """

        self.stdout.write("Applying backup retention policy...")

        warnings = []
        paginator = s3.get_paginator("list_objects_v2")
        backups = []

        for page in paginator.paginate(
            Bucket=bucket,
            Prefix=prefix,
        ):
            for obj in page.get("Contents", []):
                if obj["Key"].endswith(".sql.gz"):
                    backups.append(obj)

        if not backups:
            self.stdout.write("No backups found for retention.")
            return warnings

        # Newest first
        backups.sort(
            key=lambda obj: obj["LastModified"],
            reverse=True,
        )

        keep_keys = set()

        # Keep the 30 most recent backups
        for obj in backups[:30]:
            keep_keys.add(obj["Key"])

        # Keep one backup from each of the 12 most recent weeks
        weeks_kept = set()

        for obj in backups:
            date = obj["LastModified"].date()
            iso_year, iso_week, _ = date.isocalendar()
            week_key = (iso_year, iso_week)

            if week_key not in weeks_kept:
                if len(weeks_kept) < 12:
                    weeks_kept.add(week_key)
                    keep_keys.add(obj["Key"])

        # Keep one backup from each of the 12 most recent months
        months_kept = set()

        for obj in backups:
            date = obj["LastModified"].date()
            month_key = (date.year, date.month)

            if month_key not in months_kept:
                if len(months_kept) < 12:
                    months_kept.add(month_key)
                    keep_keys.add(obj["Key"])

        # Identify backups that can be deleted
        delete_keys = [
            obj["Key"]
            for obj in backups
            if obj["Key"] not in keep_keys
        ]

        if not delete_keys:
            self.stdout.write(
                f"Retention complete. Keeping {len(keep_keys)} backups."
            )
            return warnings

        # Delete in batches of up to 1000 objects
        deleted_count = 0

        for start in range(0, len(delete_keys), 1000):
            batch = delete_keys[start:start + 1000]

            try:
                response = s3.delete_objects(
                    Bucket=bucket,
                    Delete={
                        "Objects": [
                            {"Key": key} for key in batch
                        ],
                        "Quiet": True,
                    },
                )

                errors = response.get("Errors", [])

                if errors:
                    for error in errors:
                        warning = (
                            f"Could not delete {error.get('Key', 'unknown key')}: "
                            f"{error.get('Message', 'Unknown error')}"
                        )
                        warnings.append(warning)

                    self.stderr.write(
                        self.style.WARNING(
                            f"{len(errors)} backup(s) could not be deleted."
                        )
                    )

                deleted_count += len(batch) - len(errors)

            except Exception as exc:
                warning = (
                    f"Retention deletion batch failed: {type(exc).__name__}"
                )
                warnings.append(warning)

                self.stderr.write(
                    self.style.WARNING(warning)
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Retention complete. "
                f"Kept {len(keep_keys)} backups; "
                f"deleted {deleted_count}."
            )
        )

        return warnings


    def load_status(self, s3, bucket, status_key):
        try:
            response = s3.get_object(
                Bucket=bucket,
                Key=status_key,
            )

            status = json.loads(
                response["Body"].read().decode("utf-8")
            )

            if not isinstance(status.get("history"), list):
                raise CommandError("Invalid backup status history.")

            return status

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")

            if error_code in ("NoSuchKey", "404", "NotFound"):
                return {
                    "environment": None,
                    "last_attempt": None,
                    "last_success": None,
                    "history": [],
                }

            raise


    def save_status(self, s3, bucket, status_key, status):
        status["updated_at"] = datetime.now(
            timezone.utc
        ).isoformat()

        body = json.dumps(
            status,
            indent=2,
        ).encode("utf-8")

        s3.put_object(
            Bucket=bucket,
            Key=status_key,
            Body=body,
            ContentType="application/json",
        )


    def acquire_backup_lock(self):
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(%s, %s)",
                    [81427, 1],
                )
                acquired = cursor.fetchone()[0]

        except Exception as exc:
            raise CommandError(
                f"Could not acquire backup lock: {exc}"
            ) from exc

        if not acquired:
            raise CommandError(
                "Another database backup is already running."
            )


    def release_backup_lock(self):
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_unlock(%s, %s)",
                    [81427, 1],
                )

        except Exception as exc:
            self.stderr.write(
                self.style.WARNING(
                    f"Could not release backup lock: {exc}"
                )
            )

    def verify_compressed_file(self, compressed_path):
        self.stdout.write("Verifying compressed backup...")

        try:
            with gzip.open(compressed_path, "rb") as backup:
                while backup.read(1024 * 1024):
                    pass

        except (OSError, EOFError) as exc:
            raise CommandError(
                "Compressed backup failed its integrity check."
            ) from exc
