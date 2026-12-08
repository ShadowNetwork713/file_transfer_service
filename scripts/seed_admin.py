import os

from sqlalchemy import select

from app.api.config import load_settings
from app.api.database import create_session_factory
from app.api.models import User
from app.api.security import hash_password


def main():
    email = os.getenv("ADMIN_EMAIL", "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD", "")
    if not email or len(password) < 12:
        raise RuntimeError("Задайте ADMIN_EMAIL и ADMIN_PASSWORD не короче 12 символов")
    factory = create_session_factory(load_settings())
    with factory() as session:
        if session.scalar(select(User).where(User.email == email)) is not None:
            raise RuntimeError("Пользователь с таким email уже существует")
        session.add(User(email=email, name="Администратор", password_hash=hash_password(password), role="admin"))
        session.commit()


if __name__ == "__main__":
    main()
