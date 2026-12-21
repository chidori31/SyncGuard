"""Run one intake job and commit its database receipt."""

from app.db import SessionLocal
from app.intake import process_one
from app.models import utcnow


def main():
    with SessionLocal.begin() as db:
        result = process_one(db, utcnow())
    print(result or "No pending event")


if __name__ == "__main__":
    main()
