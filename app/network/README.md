# Сеть fts-v2 и фоновые workers

Модуль разработчика № 2 использует настоящие `ConsensusServiceProtocol` и
`ConsensusService` из локальной реализации разработчика № 1. Кворум, подписи
голосов, проверка цепочки и commit остаются внутри consensus. Сетевой код никогда
не читает и не пишет blockchain SQLite напрямую. API, модели PostgreSQL,
миграции, frontend и ядро не менялись.

## Архитектура

- `settings.py`: фиксированные A/B/C, параметры, ключи и проверка конфигурации.
- `peer_auth.py`: отдельные Ed25519 подписи HTTP-запросов и ответов.
- `transport_state.py`: отдельная `transport.sqlite` с replay cache и флагом
  остановки сети при конфликте. Это не blockchain SQLite.
- `routes.py`: `install_internal_routes(app, services)`, защищённый FastAPI API.
- `peer_client.py`: HTTPX, подписи, проверка ответов, bounded retries/backoff.
- `coordinator.py`: доставка Record, propose/vote/commit и pull.
- `app/workers/outbox.py`: PostgreSQL claim, lease и доставка вне транзакции.
- `app/workers/reconciliation.py`: восстановление статусов из локального proof.
- `lifecycle.py`: один runtime на каталог, управляемые фоновые задачи.
- `app.py`: готовая композиция пользовательского приложения с сетью.
- `keys.py`: генерация отдельных рабочих ключей без перезаписи существующих.

Сеть: `fts-v2`, protocol 2, лидер A. Peers фиксированы конфигурацией. Динамические
адреса, полученные из входящих сообщений, не используются. Локальный SQLite path
и private key у каждой ноды свои, PostgreSQL и файловое хранилище общие.

Старые `client.py`, `node.py`, `contracts.py`, `make_server` в `server.py` оставлены
только для регрессионных тестов. Новая композиция их не импортирует. CLI
`python -m app.network.server` отключён. В новой FastAPI-композиции `/api/v1/*`
отсутствуют, прямого добавления блока нет. Пользовательские `/api/*` сохраняются.

## Внутренние маршруты

Все запросы требуют подписи ноды, включая GET. User JWT не является credential.
JSON DTO передаются через `to_dict()` / `from_dict()` из consensus contracts.
Успешный ответ — HTTP 200, ошибка — `{code,message}`. Query string не поддерживается.
Record и Proposal передаются целиком, без внешнего envelope и без новых полей
внутри Record/Block/Vote/Certificate.

| Метод и путь | Тело / ответ |
|---|---|
| `GET /internal/status` | Пустое тело / фактический `NodeStatus.to_dict()`: идентичность, сеть, committed height, genesis/tip, chainValid, validation, proposal, pendingRecords, votes. |
| `GET /internal/blocks/{index}` | Пустое тело / `CommittedBlock.to_dict()` = `{block,certificate}`. Для genesis certificate=null, для отсутствующего блока BLOCK_NOT_FOUND. Proposal не выдаётся как блок. |
| `POST /internal/records` | Стабильный `Record.to_dict()` / `RegistrationResult.to_dict()`. Принимает только A, от B/C. Получение PENDING означает доставку, а не подтверждение. |
| `POST /internal/consensus/propose` | `Proposal.to_dict()` / `Vote.to_dict()`. Только подписанный HTTP sender A может отправлять B/C. Сервис проверяет и сохраняет голос до ответа. |
| `POST /internal/consensus/commit` | `{block,certificate}` / `CommitResult.to_dict()`. Любая известная нода может ретранслировать сертификат; сервис независимо проверяет его и атомарно применяет commit. |

Повтор той же операции использует новую транспортную подпись/nonce и прежний
payload. Идемпотентность обеспечивает consensus. Повтор идентичного подписанного
HTTP-запроса с тем же nonce отклоняется как replay.

## Подпись HTTP

Заголовки: `X-FTS-Meta` — канонический JSON, `X-FTS-Signature` — 128 lowercase hex
символов Ed25519 над UTF-8 байтами этого канонического JSON. Используется
существующий `app.core.canonical.to_canonical_json`.

```json
{
  "method": "POST",
  "path": "/internal/records",
  "bodyHash": "64 lowercase hex BLAKE2b-256 символа",
  "networkId": "fts-v2",
  "protocolVersion": 2,
  "nodeId": "B",
  "timestamp": 1700000000000,
  "nonce": "канонический UUID"
}
```

`bodyHash` считается по **фактическим байтам тела**, а не повторно сериализованному
JSON. Пустое GET-тело тоже хешируется. Клиент создаёт JSON-тело канонически; сервер
сверяет именно полученные байты. Метод uppercase, путь без query, timestamp — UTC
Unix ms. Clock skew проверяется в обе стороны. Ключ выбирается только по фиксированной
конфигурации nodeId, не из сообщения. Собственная identity не принимается как peer.

Nonce сохраняется до исполнения маршрута в отдельной transport SQLite до конца
окна timestamp+skew; cache переживает restart. Просроченные nonce удаляются,
но просроченная подпись всё равно не проходит проверку времени. Легитимный retry
создаёт новый nonce; стабильный Record/proposal/commit остаётся тем же.

Подпись ответа использует те же заголовки и канонический JSON:

```text
{networkId, protocolVersion, nodeId, timestamp, bodyHash, requestNonce, statusCode}
```

Она связывает тело, HTTP-код, ожидаемую identity и nonce конкретного запроса.
Таким образом, неподписанный ответ «запись принята» не может погасить outbox.
Ошибки также подписываются при наличии корректно оформленного request nonce.
Полностью неподписанные/неразбираемые запросы получают обычную 401 без подписи.
HTTP-подпись и голос consensus имеют разные payload и назначения.

HTTPX использует явный timeout, отключённые redirects и proxy environment,
ограничение размера запроса/ответа, фиксированный список назначений и проверку
подписи каждого ответа. Retry только для transport errors и подписанных
408/429/500/502/503/504; ошибки auth, сети и конфликты не считаются временными.
Повторов не больше PEER_RETRIES; backoff `min(base * 2**attempt, 5)` секунд.

## Конфигурация и ключи

| Переменная | Назначение / default |
|---|---|
| NODE_ID | A, B или C, обязательно |
| NETWORK_ID / PROTOCOL_VERSION / LEADER_ID | fts-v2 / 2 / A |
| PEERS | Обязательный JSON map всех трёх nodeId → уникальный HTTP(S) base URL, включая локальную ноду |
| CHAIN_SQLITE_PATH | Обязательный путь собственной blockchain SQLite; каталог также защищён process lock |
| NODE_PRIVATE_KEY_PATH | Обязательный файл собственных 32 raw bytes Ed25519 |
| TRUSTED_PUBLIC_KEYS | Обязательный JSON map A/B/C → пути к 32-byte raw public key files |
| PEER_HTTP_TIMEOUT | Timeout одной HTTP-операции, 5 s |
| PEER_RETRIES / PEER_RETRY_BACKOFF | 2 дополнительных попытки / 0.2 s |
| PEER_CLOCK_SKEW_MS | Допустимое временное отклонение, 30000 ms |
| PEER_MAX_BODY_BYTES | 4194304 bytes |
| SYNC_INTERVAL | Pull каждые 3 s |
| CONSENSUS_INTERVAL | Orchestration A каждые 1 s |
| OUTBOX_INTERVAL | Обработка outbox каждые 1 s |
| RECONCILIATION_INTERVAL | Проверка до 100 регистраций за проход каждые 5 s; keyset cursor обходит всю очередь |
| OUTBOX_LEASE_SECONDS | 60 s |
| FTS_KEYS_DIR | Для Compose: ./secrets/nodes |

Числовые интервалы должны быть конечными и положительными; retries 0..8, clock
skew 1..300000 ms. Проверяются все peers, URL без credentials/query/path, полный
набор разных публичных ключей и соответствие собственного ключа nodeId.
Секретные значения исключены из repr конфигурации и логов.

Подготовка **новых** ключей:

```powershell
python -m app.network.keys --directory secrets/nodes
```

Создаёт A/B/C.key и A/B/C.pub. Не перезаписывает существующие файлы. Каталог secrets
исключён из Git. Закрытые файлы имеют mode 0600 там, где ОС его поддерживает;
на Windows ограничьте ACL каталога средствами ОС. При рестарте ключи повторно
загружаются, не генерируются заново. Отдельные воспроизводимые ключи из tests
никогда не используются в production-композиции.

## Запуск через Docker Compose

```powershell
# Создать .env.fts из .env.example, заполнить POSTGRES_PASSWORD и JWT_SECRET.
python -m app.network.keys --directory secrets/nodes
docker compose --env-file .env.fts config --quiet
docker compose --env-file .env.fts up -d --build
docker compose --env-file .env.fts ps
```

Одноразовый сервис `migrate` запускает существующие Alembic migrations; ноды ждут
PostgreSQL и завершения migrate, но B/C не ждут доступности A. Все ноды запускают
`uvicorn app.network.app:create_app --factory` одним процессом. Compose DNS peers:
node-a:8000, node-b:8000, node-c:8000. Volumes node_a_data/node_b_data/node_c_data
раздельны. У каждой ноды смонтирован только её private key и все public keys.
Общие файлы остаются в закрытом files_data. PostgreSQL наружу не опубликована.
API для локального тестирования: 127.0.0.1:8001/8002/8003; frontend: 127.0.0.1:3000.
Internal routes на этих API требуют peer authentication.

Для проверки отказов можно остановить и запустить конкретную ноду через
`docker compose --env-file .env.fts stop node-c` и `start node-c`. Не используйте
`down -v` для рабочего проекта. Смена ключей существующей цепочки без согласованного
механизма rotation отвергается консенсусом.

Standalone задаёт все перечисленные env явно, например:

```powershell
$env:NODE_ID='B'
$env:NETWORK_ID='fts-v2'
$env:PROTOCOL_VERSION='2'
$env:LEADER_ID='A'
$env:PEERS='{"A":"http://127.0.0.1:8001","B":"http://127.0.0.1:8002","C":"http://127.0.0.1:8003"}'
$env:CHAIN_SQLITE_PATH='data/B/chain.sqlite'
$env:NODE_PRIVATE_KEY_PATH='secrets/nodes/B.key'
$env:TRUSTED_PUBLIC_KEYS='{"A":"secrets/nodes/A.pub","B":"secrets/nodes/B.pub","C":"secrets/nodes/C.pub"}'
# Также DATABASE_URL (PostgreSQL с connect_timeout=5), JWT_SECRET и настройки API.
uvicorn app.network.app:create_app --factory --port 8002
```

## Доставка, консенсус и sync

OutboxWorker извлекает исходный Record и вызывает `Coordinator.deliver(record)`.
На A это локальный `submit_record`; на B/C — подписанный POST лидеру. Успех
означает DELIVERED, а не CONFIRMED. HTTP-ответ может потеряться после сохранения:
lease будет повторён с прежним payload, consensus вернёт существующую запись.

Только A вызывает `propose_pending()`. Полученный durable proposal отправляется
B/C параллельно. Каждый голос передаётся `accept_vote`; количество голосов сеть
не подсчитывает. После возвращённого COMMITTED рассылается сохранённая пара
`{block,certificate}`. Некорректный голос одного follower не мешает принять голос
другого. При отказе одного follower commit с другим возможен. Без A orchestration
на B/C не запускается. После restart повторно используется прежний proposal.
Сохранённый кворум возобновляется через повтор собственного голоса A.

Pull выполняется при старте и периодически со всех фиксированных peers.
Проверяются identity/network/version/genesis, chainValid, общий committed префикс
на меньшей высоте, tip и далее каждый блок через `accept_commit`. При одинаковом
height сравниваются также tipHash. При отставании блоки применяются последовательно;
SQLite не копируется. Потеря commit notification исправляется pull.

Конфликт genesis/префикса/tip, сети или локального proposal вызывает persistent
network halt. Workers и изменяющие internal routes останавливаются, GET остаётся
доступным для диагностики. Blockchain-service не предоставляет внешнего метода
блокировки после обнаруженного сетевого конфликта, поэтому latch относится к
сетевому runtime. Любой другой вызывающий consensus напрямую компонент должен
учитывать `services.state.halted`. Оператор после разрешения первопричины может
явно вызвать `services.state.clear_halt()`; HTTP-маршрута сброса нет. Этот вызов
не исправляет цепочку, не снимает vote locks и не выбирает ветку.

## PostgreSQL claim, lease и reconciliation

Используется существующий RegistrationOutbox: новые колонки и миграции не нужны.
Claim — транзакционный SELECT FOR UPDATE OF registration_outbox SKIP LOCKED.
Выбираются ACTIVE документы с доступным PENDING или просроченным LEASED.
Увеличивается attempt_count, задаются LEASED и lease_until по clock_timestamp БД.
Пара `(outbox.id, attempt_count)` — уникальный для попытки fencing token. Это
эквивалент владельца lease: другой claim всегда получает больший номер.

Claim и preflight закрывают PostgreSQL-сессию **до** сетевого вызова. После HTTP
CAS-update требует тот же id/token, state=LEASED и ещё действующий lease_until.
Устаревший/умерший worker не может завершить чужой lease. Просроченные leases
автоматически подбираются. Временная ошибка возвращает PENDING с capped backoff;
исходный payload никогда не изменяется. Потеря процесса после доставки до ack
также приводит к безопасной повторной доставке.

В каждом DB-проходе statement_timeout=5s, lock_timeout=2s. Finish и reconciliation
берут locks в одном порядке: outbox, затем blockchain_transaction.
SQLite не используется для имитации PostgreSQL lease.

DELIVERED сам по себе не обновляет CONFIRMED. Из durable receipt можно поднять
только PROPOSED/CONFIRMING. Reconciliation читает незавершённые
BlockchainTransaction, закрывает DB-сессию, вызывает локальный
`find_committed_record(document_id,record_hash)`, затем открывает короткую новую
транзакцию. Только VALID с проверкой цепочки, блоком и сертификатом устанавливает
CONFIRMED/block_index/block_hash/confirmed_at. confirmed_at — время наблюдения
durable proof в UTC, поскольку consensus не предоставляет отдельный commit time.
Повтор идемпотентен; существующий CONFIRMED никогда не понижается от отставания
локальной ноды. Сбой PostgreSQL после SQLite commit исправляется новым проходом.
Ни Record, ни блок при этом не создаются.

FAILED допускается для окончательного отклонения стабильного payload с
BAD_FORMAT/HASH_MISMATCH/RECORD_CONFLICT; такая транзакция исключается из claim.
Её outbox остаётся PENDING с кодом ошибки для диагностики, не выдаётся за DELIVERED.
Сетевые ошибки оставляют регистрацию ожидающей. Reconciliation всё ещё может
восстановить действительный proof, если он появился.

CANCELLED не захватывается. Перед отправкой повторно проверяются lease и ACTIVE
документ. Отмена между preflight и отправкой не может быть атомарной с HTTP:
лидер уже мог принять запись. Worker не заявляет об отзыве из consensus. Если
позднее найдён валидный proof удалённого документа, он сохраняется, а CANCELLED
outbox не переписывается. Для строгого «удаление гарантированно отзывает запись»
нужен дополнительный протокол отмены с разработчиками № 1 и № 3; сейчас его нет.

## Подключение участником № 3

Готовый entry point `app.network.app:create_app` уже объединяет исходную фабрику
продукта и сеть без изменения её файла. Можно использовать его в Compose как есть.
Если интеграция переносится непосредственно в `create_app()`, нужен один из вариантов,
а не одновременный запуск обоих:

```python
from contextlib import asynccontextmanager
from app.network.lifecycle import network_lifespan
from app.network.routes import install_internal_routes
from app.network.settings import load_network_settings

# После создания app и app.state.session_factory:
previous = app.router.lifespan_context
networking = network_lifespan(load_network_settings(), app.state.session_factory)

@asynccontextmanager
async def combined(application):
    async with previous(application):
        async with networking(application):
            yield

app.router.lifespan_context = combined
install_internal_routes(app, lambda: app.state.fts_services)
```

При уже созданных сервисах допускается
`install_internal_routes(app, NetworkServices(settings, consensus, auth, state))`.
Повтор установки routes/запуска workers запрещён. Runtime держит существующий
process lock каталога на весь lifespan, закрывает HTTPX, transport state и
consensus после завершения in-flight работы. Несколько uvicorn workers на одном
каталоге отвергаются; разные node volumes не конфликтуют.

Участник № 3 подключает verify/admin к `app.state.fts_services.consensus`, сравнивает
хеш байтов с committed Record и учитывает chain invalid/halt. Сами verify/admin/UI
в этой части не реализуются и не объявляются подключёнными.

## Ошибки и наблюдаемость

Основные транспортные коды: PEER_AUTH_FAILED, REQUEST_EXPIRED, REPLAY,
NETWORK_MISMATCH, NOT_LEADER, NETWORK_HALTED, BAD_JSON, BAD_REQUEST, BAD_INDEX,
BODY_TOO_LARGE, BLOCK_NOT_FOUND, PEER_UNAVAILABLE, PEER_BAD_RESPONSE,
GENESIS_MISMATCH, BLOCK_CONFLICT. Ошибки consensus передаются с его кодами;
BAD_FORMAT → 400, STORAGE_ERROR → 503, остальные semantic conflicts → 409.
Auth → 401, неподходящий отправитель proposal → 403.

Логи содержат nodeId/peer, operation, recordHash/proposalId/blockHash/height,
lease id/token и код ошибки. Успешный polling не логируется на каждый GET;
закрытые ключи, JWT, пароль, raw payload файла и конфигурационные секреты не пишутся.
`chainValid` в status относится к blockchain, `services.state.halted` — к остановке
сетевого runtime. Это разные диагностические состояния.

## Тесты

```powershell
python -m unittest tests.test_peer_auth_v2 tests.test_network_config_v2
python -m unittest tests.test_internal_api_v2.InternalApiTest
python -m unittest tests.test_internal_api_v2.PeerClientTest
python -m unittest tests.test_network_sync_v2
python -m unittest tests.test_network_consensus_v2
# Только отдельная тестовая PostgreSQL, право создавать схемы:
$env:FTS_TEST_DATABASE_URL='postgresql+psycopg://user:password@127.0.0.1:5432/fts_test'
python -m unittest tests.test_outbox_postgres_v2
python -m unittest discover -s tests -t .
python -m pytest tests -q
docker compose --env-file .env.fts config --quiet
```

PG-тесты создают уникальные `fts_test_<uuid>` schemas, удаляют только свои schemas
и никогда не заменяют PostgreSQL на SQLite. Без FTS_TEST_DATABASE_URL явно skipped.
Транспортные интеграционные тесты используют настоящий FastAPI через HTTPX ASGI
и три независимые настоящие ConsensusService/SQLite. Ошибки сети/потерянного ответа
вносятся тестовым HTTPX transport; runtime не содержит mock consensus.
Фактически выполненные проверки и ограничения среды — в IMPLEMENTATION_REPORT.md.
