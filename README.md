# File Transfer Service

Сервис для загрузки файлов, выдачи доступа другим пользователям и последующей регистрации хешей в блокчейне. Сейчас работает пользовательская основа: регистрация/вход, JWT, файлы, права, отправка, входящие, уведомления и очередь регистрации. Блокчейн и подтверждение целостности ещё не подключены. Все новые документы имеют `PENDING`; интерфейс не выдаёт их за подтверждённые. Передача владельцем уже сохранённого файла доступна в `PENDING`, но криптографическое подтверждение появится после интеграции сети.

## Запуск

Нужны Docker Desktop и Docker Compose. Создайте `.env.fts` из `.env.example`, задайте `POSTGRES_PASSWORD` (для URL подключения используйте буквы и цифры) и случайный `JWT_SECRET` длиной не менее 32 байт. Существующий локальный `.env` проекта не используется.

```powershell
Copy-Item .env.example .env.fts
# заполнить .env.fts
docker compose --env-file .env.fts up -d --build
docker compose --env-file .env.fts ps
```

UI: <http://localhost:3000>. API нод: `http://localhost:8001`, `:8002`, `:8003`. На этом этапе все три экземпляра обслуживают один бизнес API и общие PostgreSQL/файлы. Их отдельные volumes зарезервированы под будущие локальные цепочки; сетевой consensus ещё отсутствует. Открывать HTTP с паролями и JWT в публичную сеть нельзя.

Для администратора задайте `ADMIN_EMAIL` и `ADMIN_PASSWORD` в `.env.fts` (пароль от 12 символов), затем однократно выполните:

```powershell
docker compose --env-file .env.fts exec node-a python -m scripts.seed_admin
```

Административные API и страницы ещё не реализованы. Обычный пользователь может зарегистрироваться в UI.

## Локальная проверка

```powershell
python -m pip install -e .
python -m unittest discover -s tests -t .
cd frontend
npm install
npm run build
```

Для локального запуска backend отдельно нужны `DATABASE_URL`, `JWT_SECRET`, миграция `alembic upgrade head`, после чего `uvicorn app.api.main:create_app --factory --reload`. `FILE_STORAGE_PATH` по умолчанию `storage/files`; реальные файлы и секреты исключены из Git.

Общий контракт для трёх разработчиков — [TEAM_CONTRACT.md](TEAM_CONTRACT.md), распределение задач — [NEXT_WORK.md](NEXT_WORK.md).
