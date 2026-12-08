# Единый контракт для трёх разработчиков

Статус: проект общей договорённости на 2026-12-08. Этот документ фиксирует точки стыковки. Он не означает, что блокчейн, сеть или админские экраны уже реализованы.

## 1. Неизменные правила

- `app/core/*` не править. Использовать `Record`, `Block`, канонический JSON и BLAKE2b-256 как существующий формат. Новую валидацию, SQLite и consensus писать рядом, в новых модулях. Старые `Blockchain.add_block`, `append_external_block` и `BlockchainService.register_document` не вызывать из нового API: они обходят сертификат кворума. Старые unit-тесты оставить для регрессии.
- PostgreSQL и общий закрытый файловый volume хранят пользователей, документы, права, outbox и файлы. У A/B/C отдельные SQLite и ключи. Никаких имён файлов, email, паролей и содержимого в блоках.
- На текущем этапе владелец может передать `ACTIVE` файл, пока его регистрация `PENDING`. Получатель видит статус ожидания и может скачать файл, но не получает утверждение о целостности по блокчейну. Это уточнение текущего запроса имеет приоритет над сценарием из полного ТЗ, где передача только после `CONFIRMED`.
- `CONFIRMED` разрешён только после durable commit блока с проверенным сертификатом. Хеш из PostgreSQL или голосов без commit для этого недостаточно.

## 2. Форматы данных

- `Record`: ровно `recordId`, `documentId`, `fileHash`, `timestamp`, `recordHash` из `Record.to_dict()`. `recordId` и `documentId` — канонические UUID; `timestamp` — UTC Unix ms; хеши — lowercase hex 64. `recordHash` равен ID транзакции. Повторная доставка использует тот же payload из `registration_outbox`, новый `Record` при retry не создавать.
- `Block`: ровно `index`, `timestamp`, `prevHash`, `records`, `hash` из `Block.to_dict()`. Голоса внутрь блока не добавлять. Genesis создаётся существующим `Blockchain.create_genesis()` и одинаков у всех нод.
- Новая сеть: `networkId="fts-v2"`, `protocolVersion=2`, `leaderId="A"`, peers `A/B/C`. `height` — индекс последнего **подтверждённого** блока, genesis имеет `height=0`. Несовпадение ID сети, версии, genesis или блока на одинаковой высоте — ошибка, не автоматический выбор ветки. Старые `chain.json` в новую сеть автоматически не импортировать.
- Сертификат вне блока: `{proposalId,networkId,protocolVersion,height,blockHash,votes}`. Голос: `{networkId,protocolVersion,proposalId,height,blockHash,nodeId,decision,signature}`; `decision="APPROVE"`, `signature` — lowercase hex Ed25519 над каноническим JSON остальных полей голоса. Проверять минимум два разных известных `nodeId`, включая A, и соответствие блоку. Публичные ключи брать только из конфигурации.
- HTTP-ошибка: `{code,message,details?}` без секретов. Пользовательское API остаётся `/api/*`, техническое `/internal/*`. JSON DTO пользователя и документа остаются camelCase как в `frontend/src/types/index.ts` и текущем `app/api/main.py`.

## 3. Состояния и переходы

| Сущность | Состояния | Правило |
|---|---|---|
| Документ | `ACTIVE`, `DELETED` | Удалённый файл недоступен; blockchain proof не удаляется. |
| Регистрация | `PENDING`, `PROPOSED`, `CONFIRMING`, `CONFIRMED`, `FAILED` | Сетевой timeout оставляет запись ожидающей; `FAILED` только для неисправимой ошибки. `PROPOSED` — durable proposal, `CONFIRMING` — ожидание кворума/commit. |
| Outbox | `PENDING`, `LEASED`, `DELIVERED`, `CANCELLED` | `DELIVERED` значит запись принята лидером, а не подтверждена. `CANCELLED` не отправлять. Lease должен переживать смерть worker через срок действия. |
| Проверка | `VALID`, `INVALID`, `NOT_FOUND`, `NOT_CONFIRMED`, `CHAIN_INVALID` | `VALID` только при валидной локальной цепочке, committed block и сертификате. |

При удалении `PENDING` отменять outbox, при `CONFIRMING` отклонять удаление, при `CONFIRMED` удалять файл/права, сохраняя блок. Передача одному получателю повторно не создаёт второе право или уведомление.

## 4. Границы интерфейсов

**Участник 1** реализует `app/consensus/*` и `app/chain_store/*`. Наружу отдаёт сервис с методами `submit_record(record)`, `get_status()`, `get_committed_block(index)`, `propose_pending()`, `accept_proposal(proposal)`, `accept_commit(block, certificate)`, `validate_chain()` и `find_committed_record(document_id, record_hash)`. Возвращаемые типы/ошибки оформляет в одном `app/consensus/contracts.py` до реализации транспортного слоя. Весь commit блока и сертификата — одна транзакция SQLite. Ни HTTP, ни PostgreSQL внутри сервиса.

**Участник 2** владеет `app/network/*`, `app/workers/*`, `compose.yaml`, конфигурацией нод и техническими routes. Он вызывает сервис участника 1, но не пишет напрямую в его SQLite. Peer-запросы подписывает ключом ноды и проверяет по фиксированным публичным ключам: подпись связывает `method`, `path`, хеш тела, `networkId`, версию, `nodeId` и время. Обычный JWT не подходит для `/internal/*`. Внутренние routes: `GET /internal/status`, `GET /internal/blocks/{index}`, `POST /internal/records`, `POST /internal/consensus/propose`, `POST /internal/consensus/commit`. Между БД и HTTP нет общей транзакции: worker берёт lease в PostgreSQL, отпускает транзакцию, отправляет запись и позднее проводит reconciliation по подтверждённой цепочке. Для подключения routes предоставляет функцию `install_internal_routes(app, services)`; сам `app/api/main.py` не редактирует.

**Участник 3** владеет `app/api/*`, `migrations/*`, `frontend/*` и пользовательскими/админскими тестами. В `create_app()` подключает `install_internal_routes(...)` одним интеграционным изменением после готовности интерфейса участника 2. Для verify и admin читает proof/status через сервисные методы, не из SQLite напрямую. Admin-only API проверяет текущую роль в PostgreSQL, не роль из JWT. Во frontend отображает только реальные ответы API и включает admin navigation лишь для admin.

Сначала участник 1 отдаёт `contracts.py` и фикстуры `Record`/`Block`/certificate. Участники 2 и 3 строят на них транспорты и UI; менять контракт после этого только совместным PR с обновлением тестов.

## 5. Сетевой и аварийный сценарий

1. A единственный формирует proposal. Лидер сохраняет proposal и свой vote до сетевого запроса; follower сохраняет vote lock до ответа. Один узел — один голос на одну высоту. A плюс B или C подтверждают; B плюс C без A не подтверждают.
2. Повтор `record`, `propose`, `vote` или `commit` возвращает прежний результат. После рестарта продолжать тот же proposal и block hash. Commit и certificate сохранять до ответа и рассылки.
3. Pull на старте и периодически догоняет блоки по одному. Перед применением проверяет общий префикс, каждый блок и сертификат. При конфликте одинаковой высоты останавливается с диагностикой. Уведомление о commit ускоряет sync, но потеря уведомления исправляется pull.
4. Если SQLite commit прошёл, а PostgreSQL не обновился, reconciliation находит подтверждённую запись и переводит документ в `CONFIRMED`. Если сети нет, файл и стабильная запись остаются в БД. Никакой `CONFIRMED` по одному факту доступности кворума.

## 6. Общая приёмка и слияние

- Итоговая интеграция остаётся в `develop`. Порядок: контракт и фикстуры → локальный consensus → peer API/worker → verify/admin/UI → общий Compose. Участники согласуют изменения в общих файлах до слияния.
- Каждый PR содержит tests своей зоны и проверяет, что `python -m unittest discover -s tests -t .` проходит. Финальный gate: frontend build, миграции, три независимые SQLite, загрузка/передача/скачивание/проверка через API, отказ постороннему, A+B при отключённой C, отсутствие commit без A, догоняющая C, повтор запросов, restart и восстановление PostgreSQL после SQLite commit.
- Админский UI показывает фактические ноды, блоки и голоса. Пока компонент не готов, он не подменяется demo state. Вывод «целостность подтверждена» допустим только после проверки committed proof.
