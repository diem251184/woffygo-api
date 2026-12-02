"""CL145: independent periodic jobs for private QA."""
import os
import subprocess
import sys


def health_main():
    # Disabled unless explicitly enabled in the job process.
    if os.environ.get(
        "WOFFY_HEALTH_REMINDERS_TEST_ENABLED"
    ) != "1":
        print("HEALTH_REMINDERS: DISABLED", flush=True)
        return 0

    if not os.environ.get(
        "WOFFY_HEALTH_REMINDERS_TEST_OWNER_IDS", ""
    ).strip():
        print("HEALTH_REMINDERS: NO_TEST_SCOPE", flush=True)
        return 0

    try:
        import app.models

        from app.core.database import engine, SessionLocal

        from app.services.pet_health_reminders import (
            test_owner_scope,
            run_test_reminders,
        )

        if not test_owner_scope():
            print(
                "HEALTH_REMINDERS: NO_VALID_TEST_SCOPE",
                flush=True,
            )
            return 0

        # Restrict this TEST runner to the existing QA database.
        allowed_hosts = {
            "ep-shy-queen-auqq8t73.c-10.us-east-1.aws.neon.tech",
            "ep-shy-queen-auqq8t73-pooler.c-10.us-east-1.aws.neon.tech",
        }

        if (
            engine.url.get_backend_name() != "postgresql"
            or engine.url.database != "neondb"
            or engine.url.host not in allowed_hosts
        ):
            print(
                "HEALTH_REMINDERS: DATABASE_NOT_AUTHORIZED",
                flush=True,
            )
            return 1

        with SessionLocal() as db:
            result = run_test_reminders(db)

        # Only aggregate counters; no personal data or tokens.
        for key in (
            "enabled",
            "claimed",
            "attempted_events",
            "skipped",
        ):
            value = result[key]

            if type(value) not in (bool, int):
                raise ValueError("Invalid counter")

            print(
                f"HEALTH_REMINDERS {key}: {value}",
                flush=True,
            )

        return 0

    except Exception as exc:
        print(
            "HEALTH_REMINDERS ERROR: " + type(exc).__name__,
            flush=True,
        )
        return 1


def run_job(label, arguments):
    try:
        completed = subprocess.run(
            [sys.executable, *arguments],
            check=False,
        )

        code = completed.returncode

    except Exception as exc:
        print(
            label + " ERROR: " + type(exc).__name__,
            flush=True,
        )
        return 1

    print(f"{label} EXIT: {code}", flush=True)

    return code if 0 <= code <= 255 else 1


def main():
    args = sys.argv[1:]

    if args == ["--health-only"]:
        return health_main()

    if args:
        print("INVALID_ARGUMENTS", flush=True)
        return 2

    # Preserve the exact existing payment recovery entrypoint.
    financial = run_job(
        "PAYMENT_RECOVERY",
        ["-m", "app.services.payment_recovery"],
    )

    # Separate process and independent error handling.
    health = run_job(
        "HEALTH_REMINDERS",
        [
            "-m",
            "app.services.periodic_jobs",
            "--health-only",
        ],
    )

    return financial if financial != 0 else health


if __name__ == "__main__":
    sys.exit(main())
