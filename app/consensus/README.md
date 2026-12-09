# Локальная цепочка и консенсус fts-v2

Модуль разработчика № 1. Точки интеграции — `contracts.py` и
`service.ConsensusService`. Здесь нет HTTP, PostgreSQL, worker или пользовательских
маршрутов. Существующие `app/core/*` и старые методы добавления блоков не изменены
и не используются для регистрации в новой сети.

## Компоненты

- `contracts.py`: типы Python, строгий camelCase JSON, статусы, коды ошибок,
  `ConsensusServiceProtocol` для компонентов разработчиков № 2 и № 3.
- `validation.py`: строгий формат данных и проверки через существующие `Record`,
  `Block`, BLAKE2b-256 и канонический JSON.
- `storage_validation.py`: проверка всей сохранённой цепочки, её индексов,
  предложений, голосов и блокировок.
- `crypto.py`: Ed25519 через `cryptography`, подпись голосов и проверка сертификатов.
- `service.py`: фиксированный лидер A, приём записей, propose/vote/commit,
  оркестрация проверок и восстановление состояния.
- `app/chain_store/sqlite.py`, `migrations.py`: SQLite, транзакции и миграции.

Сеть фиксирована: `networkId="fts-v2"`, `protocolVersion=2`, `leaderId="A"`,
участники A/B/C. Высота — индекс последнего **подтверждённого** блока.
Кворум — A+B, A+C или A+B+C. B+C не образуют кворум.

## Создание сервиса

```python
from pathlib import Path
from app.consensus.service import ConsensusService, NodeConfig

# Собственный ключ — 32 байта raw Ed25519 либо Ed25519PrivateKey.
# Публичные ключи — 32 байта raw либо Ed25519PublicKey, только из конфигурации.
service = ConsensusService(
    NodeConfig(node_id="A", sqlite_path=Path("/data/A/chain.sqlite")),
    private_key=own_private_key,
    trusted_public_keys={"A": public_a, "B": public_b, "C": public_c},
)
try:
    status = service.get_status()
finally:
    service.close()
```

Сервис также является context manager. У каждого узла отдельный путь и ключ.
Все три публичных ключа обязательны, должны различаться; собственный закрытый
ключ должен соответствовать `nodeId`. Закрытый ключ не сериализуется и не хранится
в SQLite. Формат PEM при необходимости загружает вызывающий компонент стандартными
средствами `cryptography`; сервис принимает уже загруженный объект/raw bytes.

При первом открытии пустой базы одна транзакция создаёт схему, метаданные и genesis
через `Blockchain.create_genesis()`. `chain.json` не читается. Существующая база
никогда не заменяется пустой. При логическом повреждении сервис открывается для
диагностики, `chainValid=false`, операции консенсуса запрещены. Нечитаемый файл,
неизвестная версия схемы или ошибка открытия вызывают `ConsensusError`.

## Публичные методы

Обозначение `dict` ниже соответствует `dict[str, Any]`. Сигнатуры также доступны
как `ConsensusServiceProtocol` в `contracts.py`.

| Точная сигнатура | Результат, ошибки, повтор |
|---|---|
| `submit_record(record: Record \| dict) -> RegistrationResult` | Проверяет и сохраняет исходную запись. Возвращает её текущий durable статус и ссылку на proposal/блок, если есть. Повтор того же payload возвращает текущее состояние; новый `Record` не создаётся. Ошибки формата/хеша, `RECORD_CONFLICT`, `CHAIN_INVALID`, `STORAGE_ERROR`. |
| `get_status() -> NodeStatus` | Реальные `nodeId`, `networkId`, `protocolVersion`, `leaderId`, `height`, `genesisHash`, `tipHash`, `chainValid`, `validation`, `currentProposal`, `pendingRecords`, `votes`. Каждый вызов заново проверяет хранилище; ничего не подтверждает. При повреждении незавершённые данные не выдаются, диагностика остаётся. |
| `get_committed_block(index: int) -> CommittedBlock \| None` | Только committed блок и сертификат. Отсутствующий индекс — `None`; неверный индекс — `BAD_FORMAT`; повреждение — `CHAIN_INVALID`. Повтор возвращает сохранённые данные. Genesis: `{"block": {...}, "certificate": null}`. |
| `propose_pending() -> Proposal \| None` | Только A. Сохраняет proposal, голос A и vote lock до возврата. Без записей — `None`; на занятой следующей высоте возвращает прежний proposal, даже если поступили новые записи. `NOT_LEADER`, ошибки данных, цепочки или хранения. |
| `accept_proposal(proposal: Proposal \| dict) -> Vote` | Проверяет подпись A, сеть, блок, записи и продолжение локальной цепочки. Сохраняет proposal, голос A, свой голос и lock до возврата. Повтор возвращает тот же сохранённый голос, в том числе после commit, если узел голосовал. Конфликт высоты/proposal отклоняется. |
| `accept_vote(vote: Vote \| dict, *, commit: bool = True) -> VoteResult` | Дополнение контракта для лидера: проверяет и сохраняет голос, исключает повторы, собирает сертификат. `WAITING` — нет кворума; `QUORUM_READY` — кворум сохранён голосами, commit ещё не выполнен (`commit=False`); `COMMITTED` — блок и сертификат записаны. Повтор не добавляет голос повторно. `NOT_LEADER`, `UNKNOWN_NODE`, `INVALID_SIGNATURE`, `PROPOSAL_CONFLICT`, `VOTE_CONFLICT`, ошибки цепочки/хранилища. |
| `accept_commit(block: Block \| dict, certificate: Certificate \| dict) -> CommitResult` | Проверяет все подписи и данные, атомарно сохраняет блок, сертификат и статусы. `COMMITTED` либо `ALREADY_COMMITTED`. Повтор валидного commit возвращает исходный сохранённый сертификат. `BLOCK_CONFLICT`, `PROPOSAL_CONFLICT`, `INDEX_MISMATCH`, `PREV_HASH_MISMATCH`, `RECORD_CONFLICT`, ошибки сертификата/подписи/формата/цепочки/хранилища. |
| `validate_chain() -> ValidationResult` | `is_valid` и типизированные `issues` с `code`, `message`, `blockIndex`. Повтор выполняет проверку заново. После обнаружения повреждения экземпляр остаётся заблокирован до закрытия и повторного открытия исправленной базы. Ошибка доступа к SQLite — `STORAGE_ERROR`. |
| `find_committed_record(document_id: str, record_hash: str) -> RecordProof` | Ищет точную пару UUID документа/хеш транзакции. `VALID`, `NOT_FOUND`, `NOT_CONFIRMED`, `CHAIN_INVALID` различимы. `VALID` содержит Record, blockIndex, blockHash, Block, Certificate и ValidationResult. Неподтверждённая запись не получает блок/сертификат. Неверные параметры — `BAD_FORMAT`. Повтор читает текущее состояние. |

Любой успешный ответ операции записи возвращается **после** SQLite commit.
`accept_vote(commit=True)` сохраняет новый голос и commit одной транзакцией;
при ошибке голос также откатывается, отправитель повторяет его. Уже сохранённые
до этого голоса и proposal остаются. При `commit=False` новый голос сохраняется
самостоятельно, поэтому кворум можно восстановить после перезапуска.

`get_status().pending_records` содержит все незавершённые регистрации. Количество
вычисляется как `len(status.pending_records)`, число текущих голосов —
`len(status.votes)`. Исторические голоса доступны в сертификатах блоков.
В сетевом `GET /internal/status` список pendingRecords ограничен первыми 100
элементами и доступным размером сообщения; это выборка, а не полный счётчик.
Локальный Python-контракт не меняется.

## Ограничения новых блоков и проверка конфликтов

Лидер формирует новый proposal максимум из `MAX_RECORDS_PER_BLOCK = 100`
ожидающих записей, в порядке поступления (SQLite rowid). Остальные остаются
PENDING. Перед подписанием и сохранением проверяется канонический UTF-8 размер
proposal (не более 64 КиБ), блока с максимальным сертификатом A+B+C и ответа
commit (не более 256 КиБ). При необходимости пакет уменьшается. Сетевой лимит
`PEER_MAX_BODY_BYTES` на каждой ноде должен быть не менее 262144 байт;
стандартное значение остаётся 4194304 байт.

Сохранённый proposal возвращается неизменным, даже если он создан до введения
лимита. Для старого слишком большого proposal необходимо согласованно увеличить
сетевой лимит на всех узлах и завершить его обычным консенсусом. Нельзя удалять
подписанный proposal или vote lock, чтобы повторно предложить блок той же высоты.
Исторические блоки не пересчитываются и не признаются повреждёнными по новому
ограничению размера.

`verify_committed_block(block, certificate) -> CommittedBlock` проверяет формат,
хеши и сертификат с доверенными ключами без записи в SQLite. Для genesis
проверяется точное совпадение с локальным genesis и отсутствие сертификата.
Этот метод позволяет транспорту проверить доказательство удалённого блока до
объявления конфликта общего префикса. Он не доказывает непрерывность всей цепочки:
для добавления блока остаётся обязательным `accept_commit` с проверкой prevHash.

Ошибки `ConsensusError` имеют дополнительный локальный флаг `verified_conflict`.
Он выставляется при конфликте криптографически проверенного proposal/commit с
сохранённым предложением, голосом или подтверждённым блоком. Сам код ошибки
не означает наличие такого доказательства. Флаг не меняет формат JSON ошибок.
Сетевой слой сериализует локальные операции изменения цепочки и остановку сети
общей блокировкой. После durable halt новые сетевые изменения не выполняются.

## Форматы и аутентификация proposal

`Record` и `Block` имеют ровно поля `to_dict()` существующего ядра. UUID
канонические, хеши — lowercase hex длиной 64, время — неотрицательный UTC Unix ms
в пределах SQLite int64. `bool` вместо `int` запрещён. Один `recordId` или
`recordHash` не может обозначать разные payload. Несколько разных записей одного
`documentId` допускаются: повторная регистрация запрещена для самой записи,
а не для всех версий документа.

```text
Proposal = {
  networkId, protocolVersion, leaderId, proposalId, height,
  block: Block,
  leaderVote: Vote
}
Vote = {
  networkId, protocolVersion, proposalId, height, blockHash,
  nodeId, decision: "APPROVE", signature
}
Certificate = {
  proposalId, networkId, protocolVersion, height, blockHash,
  votes: [Vote, ...]
}
```

`proposalId` — канонический UUID, создаваемый один раз. `leaderVote` — обычный
голос A: подпись над каноническим JSON всех полей голоса, кроме `signature`.
Она подтверждает происхождение proposal и связывает сеть, версию, идентификатор,
высоту и хеш блока. Хеш блока связывает точное содержимое через алгоритмы ядра.
Изменение `leaderId` также отклоняется. Это выбранное дополнение к неуточнённому
формату proposal; транспортную подпись HTTP реализует участник № 2 отдельно.

Подпись — 128 lowercase hex символов. Сертификат хранится отдельно от блока.
Доверенные ключи берутся исключительно из конфигурации. Поле `publicKey` во
входящем голосе будет отклонено как лишнее. Повторяющиеся голосующие в сертификате
отклоняются, а повтор доставки отдельного голоса идемпотентен.

Все DTO из `contracts.py`: `dto.to_dict()` → JSON и `Type.from_dict(json_dict)`
→ Python. Результаты используют camelCase, enum — строки, tuple — JSON array,
`None` — `null`. Декодер отвергает отсутствующие/лишние поля и неверные типы.
Окончательные семантические и криптографические проверки выполняет сервис.
Входные объекты копируются через сериализацию; изменение возвращённого `Block`
не меняет сохранённое состояние.

## Пример трёх узлов и регистрация

```python
from contextlib import ExitStack
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from app.consensus.service import ConsensusService, NodeConfig
from app.core.hashing import Blake2bHashService
from app.core.record import Record

# Пример отдельной локальной сессии. В deployment ключи сохраняются безопасно
# и загружаются из конфигурации, не генерируются при каждом рестарте.
private = {node: Ed25519PrivateKey.generate() for node in "ABC"}
public = {node: key.public_key() for node, key in private.items()}
with ExitStack() as stack:
    nodes = {node: stack.enter_context(ConsensusService(
        NodeConfig(node, Path("data") / node / "chain.sqlite"), private[node], public
    )) for node in "ABC"}

    hashing = Blake2bHashService()
    record = Record.create(
        "11111111-1111-4111-8111-111111111111",
        hashing.hash_bytes(b"example document"), hashing,
    )
    # В outbox сохраняется этот Record целиком. При retry использовать его же.
    registration = nodes["A"].submit_record(record)
    assert registration.status == "PENDING"
    proposal = nodes["A"].propose_pending()
    vote_b = nodes["B"].accept_proposal(proposal.to_dict())
    result = nodes["A"].accept_vote(vote_b.to_dict())
    assert result.status == "COMMITTED"
    nodes["B"].accept_commit(result.committed.block, result.certificate)

    # C не голосовала и догоняет подтверждённую цепочку последовательно.
    for index in range(nodes["C"].get_status().height + 1,
                       nodes["A"].get_status().height + 1):
        committed = nodes["A"].get_committed_block(index)
        nodes["C"].accept_commit(committed.block, committed.certificate)

    proof = nodes["C"].find_committed_record(record.document_id, record.record_hash)
    assert proof.status == "VALID"
    assert proof.record.file_hash == hashing.hash_bytes(b"example document")
```

Каждый метод показан в примере, в таблице выше описаны состояния и ошибки.
Для явного разделения получения кворума и commit:

```python
ready = leader.accept_vote(follower_vote, commit=False)
# ready.status == QUORUM_READY ещё не подтверждает регистрацию.
committed = leader.accept_commit(proposal.block, ready.certificate)
```

Получатель proof должен сравнить хеш проверяемых байтов с `proof.record.file_hash`.
`VALID` здесь означает наличие проверенного committed proof. Сам сервис не
получает файл и не реализует пользовательский endpoint verify. Участник № 3
возвращает `INVALID` при несовпадении байтов; состояние enum предусмотрено контрактом.

## SQLite и восстановление

| Таблица | Содержимое и ограничения |
|---|---|
| `metadata` | Сеть, протокол, nodeId, leaderId, genesisHash, фиксированные публичные ключи. При открытии сравниваются с конфигурацией. |
| `blocks` | PRIMARY KEY height, UNIQUE block_hash, исходный канонический payload. |
| `certificates` | PRIMARY KEY height, FK blocks, сертификат отдельным JSON. У genesis сертификата нет. |
| `registrations` | PRIMARY KEY record_hash, UNIQUE record_id, индекс документа, исходный payload, статус, proposal_id и FK block_height. Только CONFIRMED имеет block_height. |
| `proposals` | UNIQUE height и proposal_id, полный payload и ACTIVE/COMMITTED. |
| `votes` | PRIMARY KEY (height,node_id), FK proposals, подписанный payload. |
| `vote_locks` | PRIMARY KEY height, предложение/хеш/локальная identity; запрещает второй голос на высоте. |

SQLite: WAL, `synchronous=FULL`, foreign keys, timeout 30 секунд. Операция сервиса
целиком идёт в `BEGIN IMMEDIATE`: проверка, чтение и изменение используют один
снимок; разные соединения/процессы сериализуются SQLite. Потоки одного экземпляра
дополнительно защищены `RLock`. Чтение proof также сериализовано с записью.
После тайм-аута блокировки возвращается `STORAGE_ERROR`; это повод повторить запрос,
а не переводить регистрацию в FAILED.

`PRAGMA user_version=1`. Новые миграции добавляются в `MIGRATIONS` по порядку с
повышением `SCHEMA_VERSION`; DDL и версия изменяются одной транзакцией. Ненулевая
неподдерживаемая версия отклоняется. Непустая неверсионированная база не принимается
за новую. Удалённый genesis в существующей базе не восстанавливается автоматически.

Commit включает вставку блока, сертификата, индексов записей, CONFIRMED и завершение
proposal в одной транзакции. Сервис не предоставляет update/delete подтверждённых
блоков или сертификатов. Повтор commit с дополнительным валидным набором голосов
того же proposal возвращает первоначально сохранённый сертификат без перезаписи.
Другой block/proposal на той же высоте — конфликт.

При старте и перед публичными операциями проверяются genesis, сеть и ключи,
последовательность индексов, prevHash, хеши блоков/записей, уникальность записей,
все сертификаты/подписи/кворумы, индексы регистраций, proposals, голоса и locks,
SQLite integrity и foreign keys. Повреждение блокирует доказательства и новые
операции. База не очищается и не исправляется автоматически. Логическая ошибка
возвращается в `ValidationResult`; физическая ошибка SQLite может препятствовать
открытию сервиса и возвращается как `ConsensusError(STORAGE_ERROR)`.

После рестарта используются те же pending Record, proposalId, blockHash, голоса,
locks и сертификаты. Потерянный ответ устраняется повтором. Узел без своего голоса
может принять валидный commit. Отстающий узел принимает блоки по одному после
проверки общего префикса вызывающей стороной; более длинная конфликтующая ветка
автоматически не выбирается. Commit, конфликтующий с локальным lock, отклоняется.

## Статусы и ошибки

`PENDING` → `PROPOSED` (durable proposal лидера) → `CONFIRMING` (сбор голосов или
ожидание commit) → `CONFIRMED` (durable блок+сертификат). Follower переходит от
приёма proposal сразу к CONFIRMING. Sync может сразу создать CONFIRMED.
`FAILED` зарезервирован общим контрактом для неисправимой ошибки; сервис не
присваивает его из-за timeout или отказа отдельного входящего сообщения.
Некорректный вход отклоняется исключением и не создаёт регистрацию.

`ConsensusError` имеет `.code: ErrorCode`, `.message: str`, `.to_dict()` →
`{"code": "...", "message": "..."}`. HTTP-статус назначает транспорт.

| Коды | Значение |
|---|---|
| BAD_FORMAT, HASH_MISMATCH | Неверная структура/тип/UUID/hex либо хеш. |
| NETWORK_MISMATCH, CONFIGURATION_ERROR | Неподходящая сеть/версия или конфигурация ключей/ноды. |
| UNKNOWN_NODE, NOT_LEADER, INVALID_SIGNATURE | Неизвестная identity, неподходящая роль или неверная подпись. |
| RECORD_CONFLICT, BLOCK_CONFLICT, PROPOSAL_CONFLICT, VOTE_CONFLICT | Противоречие сохранённому состоянию; повторять с другим содержимым нельзя. |
| INDEX_MISMATCH, PREV_HASH_MISMATCH | Вход не продолжает локальную цепочку; сначала синхронизировать общий префикс. |
| INVALID_CERTIFICATE | Нет требуемого кворума, дубликаты или несовпадение с блоком/proposal. |
| CHAIN_INVALID | Локальное хранилище повреждено; требуется диагностика. |
| STORAGE_ERROR | Ошибка открытия/версии/транзакции SQLite, включая busy/disk failure. |

## Фикстуры и тесты

`tests/fixtures/consensus_v2.json` содержит стабильные Record/genesis/block/proposal,
голоса A/B/C, сертификаты A+B/A+C/A+B+C, registration/status/proof и
`{block, certificate}`, включая genesis с null. Ключи в fixture — только публичные.
`tests.consensus_fixtures.test_keys()` выводит отдельные воспроизводимые **тестовые**
ключи из явно публичных меток. Они никогда не подходят для deployment.
`python -m tests.consensus_fixtures` воспроизводит JSON через реальные модели,
подписи и сервис; тест проверяет равенство сохранённой fixture генератору.

```powershell
python -m pip install -e ".[test]"
python -m unittest tests.test_consensus
python -m unittest tests.test_chain_store
python -m unittest discover -s tests -t .
python -m pytest tests -q
```

В локальной `.venv` используйте `.\.venv\Scripts\python.exe` вместо `python`.
Тесты используют реальные независимые SQLite, конкурентные соединения, SQL fault
injection и отдельный процесс, аварийно завершающийся внутри commit после вставки
блока до сертификата. Транспорт не подменяет консенсус и не требуется тестам.

## Передача участникам № 2 и № 3 и ограничения

Участнику № 2 передаются `ConsensusServiceProtocol`, DTO и JSON-фикстуры:
отправка стабильного Record лидеру, доставка proposal/голоса, `accept_vote`,
рассылка commit после успешного ответа, pull по `{block, certificate}`.
Участнику № 3 передаются `NodeStatus`, `RegistrationResult`, `RecordProof`:
reconciliation подтверждения и проверка байтов по committed Record без доступа
к SQLite. Согласованные восемь сигнатур сохранены; `accept_vote` и `leaderVote`
в proposal — документированные дополнения.

Не реализованы выбор лидера, сетевой транспорт, outbox, API и UI: это другие зоны
ответственности. Без A новых подтверждений нет. Смена доверенных ключей требует
отдельного согласованного механизма и здесь не выполняется. Предложения, голоса
и locks сохраняются для аудита; очистки истории нет. Полная проверка перед каждой
операцией и единый SQLite writer подходят текущему этапу, но ограничивают
производительность на больших цепочках. Эти свойства не заменены mock-данными.
