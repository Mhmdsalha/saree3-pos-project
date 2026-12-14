"""
تهيئة قاعدة جديدة: الجداول (عبر Alembic) + حساب المدير + أقسام افتراضية.

    python seed.py                       # يولّد كلمة سر عشوائية للمدير ويعرضها مرة واحدة
    ADMIN_PASSWORD='...' python seed.py  # أو حدّدها بنفسك (8 أحرف على الأقل)
"""
import os
import secrets
import sys

from auth import get_password_hash
from database import SYNC_DATABASE_URL, SyncSessionLocal
from models import Category, User
from schemas import MIN_PASSWORD_LENGTH
from services.db_migrations import upgrade_database

CATEGORIES = [
    ("مواد غذائية", "🥫", "#F59E0B"),
    ("ألبان وأجبان", "🥛", "#3B82F6"),
    ("لحوم ومجمدات", "🥩", "#EF4444"),
    ("مشروبات", "🥤", "#10B981"),
    ("خضار وفواكه", "🍎", "#84CC16"),
    ("مخبوزات", "🍞", "#F97316"),
    ("منظفات", "🧴", "#8B5CF6"),
    ("عناية شخصية", "💊", "#EC4899"),
    ("متفرقات", "📦", "#6B7280"),
]


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    upgrade_database(SYNC_DATABASE_URL)

    with SyncSessionLocal() as db:
        if db.query(User).filter(User.username == "admin").first():
            print("حساب admin موجود مسبقاً ولم يتغير")
        else:
            chosen = os.getenv("ADMIN_PASSWORD", "")
            password = chosen or secrets.token_urlsafe(12)
            if len(password) < MIN_PASSWORD_LENGTH:
                sys.exit(f"ADMIN_PASSWORD قصيرة: {MIN_PASSWORD_LENGTH} أحرف على الأقل")
            db.add(User(
                name="المدير العام", username="admin", hashed_password=get_password_hash(password),
                role="admin", cashier_number=0,
            ))
            if chosen:
                print("✅ تم إنشاء المدير admin بكلمة السر المحددة في ADMIN_PASSWORD")
            else:
                print(f"✅ تم إنشاء المدير admin، كلمة السر: {password}\n   احفظها الآن، لن تُعرض مرة أخرى.")

        for name, icon, color in CATEGORIES:
            if not db.query(Category).filter(Category.name == name).first():
                db.add(Category(name=name, icon=icon, color=color))
        db.commit()
    print("✅ الأقسام الافتراضية جاهزة")


if __name__ == "__main__":
    main()
