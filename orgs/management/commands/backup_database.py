
import os
import gzip
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Back up the PostgreSQL database to Cloudflare R2."

    def handle(self, *args, **options):
        db = settings.DATABASES["default"]

        if db["ENGINE"] != "django.db.backends.postgresql":
            raise CommandError("This command requires PostgreSQL.")

        self.validate_environment()

        timestamp = datetime.now(timezone.utc).strftime(
            "%Y%m%d_%H%M%S_%f"
        )

        filename = f"database_{timestamp}.sql.gz"
        backup_env = os.environ.get("R2_BACKUP_ENV", "").lower()

        if backup_env not in ("dev", "prod"):
            raise CommandError(
                "R2_BACKUP_ENV must be set to either 'dev' or 'prod'."
            )

        object_key = f"database-backups/{backup_env}/{filename}"

        self.stdout.write("Starting database backup...")

        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                dump_path = Path(temp_dir) / "database.sql"
                compressed_path = Path(temp_dir) / filename

                # 1. Create PostgreSQL dump
                self.create_dump(db, dump_path)

                if not dump_path.exists() or dump_path.stat().st_size == 0:
                    raise CommandError("Database dump is empty.")

                self.stdout.write(
                    f"Database dump created ({dump_path.stat().st_size:,} bytes)."
                )

                # 2. Compress dump
                self.compress_dump(dump_path, compressed_path)

                compressed_size = compressed_path.stat().st_size

                if compressed_size == 0:
                    raise CommandError("Compressed backup is empty.")

                # 3. Verify gzip integrity
                self.verify_compressed_file(compressed_path)

                self.stdout.write(
                    f"Compression complete ({compressed_size:,} bytes)."
                )

                # 4. Upload to R2
                s3 = self.create_r2_client()
                bucket = os.environ["R2_BUCKET_NAME"]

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

                # 5. Verify uploaded object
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

        except CommandError:
            raise

        except (BotoCoreError, ClientError) as exc:
            raise CommandError(
                f"R2 operation failed: {exc}"
            ) from exc

        except subprocess.TimeoutExpired:
            raise CommandError(
                "Database backup timed out."
            )

        self.stdout.write(
            self.style.SUCCESS(
                "BACKUP SUCCESSFUL\n"
                f"File: {object_key}\n"
                f"Size: {remote_size:,} bytes"
            )
        )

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

        command = [
            "pg_dump",
            "--no-password",
            "--format=plain",
            "--no-owner",
            "--no-acl",
            "--dbname",
            db["NAME"],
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
