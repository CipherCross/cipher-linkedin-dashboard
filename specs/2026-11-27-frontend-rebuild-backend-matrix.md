# Бэкенд платформы: полная матрица для пересборки фронтенда

Дата среза: 2026-11-27, `main` @ `a1e708a`. Документ собран чтением кода (API, схема
Neon до шага 031, sync-agent 1.31.0, текущий SPA). Ничего не запускалось на живой базе:
пометка **[не проверено]** значит, что вывод сделан из кода, а не из рантайма.

Цель: разработчик, который впервые видит платформу, должен по этому документу понять,
откуда берутся данные, как устроен бэкенд, какие у него контракты и что из этого
обязан уметь новый фронтенд. Источник истины — код; если документ с ним расходится,
прав код.

---

## Содержание

1. [Платформа в одном экране](#1-платформа-в-одном-экране)
2. [Откуда берутся данные](#2-откуда-берутся-данные)
3. [Доступ: акторы, роли, RLS](#3-доступ-акторы-роли-rls)
4. [Карта API: 12 функций](#4-карта-api-12-функций)
5. [Операции чтения `/api/activity-daily`](#5-операции-чтения-apiactivity-daily)
6. [Bootstrap и снапшоты маршрутов](#6-bootstrap-и-снапшоты-маршрутов)
7. [Операции записи](#7-операции-записи)
8. [AI-слой](#8-ai-слой)
9. [Крон и фоновые процессы](#9-крон-и-фоновые-процессы)
10. [База данных](#10-база-данных)
11. [Метрики и семантика воронки](#11-метрики-и-семантика-воронки)
12. [Sync-agent](#12-sync-agent)
13. [Внешние интеграции и переменные окружения](#13-внешние-интеграции-и-переменные-окружения)
14. [Текущий фронтенд: экран → данные](#14-текущий-фронтенд-экран--данные)
15. [Контракты, которые обязан соблюдать клиент](#15-контракты-которые-обязан-соблюдать-клиент)
16. [Известные проблемы, расхождения, мёртвый код](#16-известные-проблемы-расхождения-мёртвый-код)
17. [Выводы для пересборки](#17-выводы-для-пересборки)
18. [Локальный запуск и проверки](#18-локальный-запуск-и-проверки)

---

## 1. Платформа в одном экране

Дашборд команды для LinkedIn-аутрича через **Linked Helper 2 (LH2)**. Каждый ноутбук с
LH2 — это один **instance** — один реальный LinkedIn-аккаунт.

```
                 ┌──────────────────────── Vercel (frontend/) ────────────────────────┐
LH2 SQLite ──►   │  /api/import?op=agent.ingest ─┐                                    │
(каждый ноутбук) │                               ▼                                    │
sync-agent       │                      Neon Postgres + RLS  ◄── 12 serverless /api   │ ◄── React SPA
каждые 30 мин    │                               ▲            ──► Anthropic (AI)      │     (HashRouter)
                 │  Airtable (3 базы) ──mirror───┘            ──► Slack (webhooks)    │
                 │  R2: фото лидов, релизы агента             ──► Resend (почта)      │
                 └────────────────────────────────────────────────────────────────────┘
```

Три деплоя:

| Часть | Где | Что |
|---|---|---|
| sync-agent | `sync-agent/agent.py` (≈6200 строк, Python) | Читает LH2 SQLite, шлёт батч в шлюз, сам обновляется по подписанным релизам |
| Схема БД | `postgres/tenant-baseline/v1/000–031` + `ledger.manifest.json` | Append-only леджер; из него строится каждая база (продакшн и каждый тенант) |
| Веб | `frontend/` | React 18 + Vite SPA **и** Vercel-функции в `frontend/api/` |

Плюс `ops/` — CLI/MCP владельца для операций с тенантами и Cloudflare Worker (§13.6).

**Тенант** — физически изолированное рабочее пространство клиента: свой Neon-проект,
свой Vercel-проект и хост `<slug>.ciphercross.dev`, свой отправитель Resend, свой
`APP_TENANT_ID`. Пример: `uitop` → `uitop.ciphercross.dev`. Код один для всех тенантов.

**Лимит, который определяет форму API:** Vercel Hobby разрешает 12 функций, и все 12
заняты. Поэтому новых файлов в `frontend/api/` не будет: каждая функция мультиплексирует
операции по `?op=`, `mode` или полю `action` в теле. Это главная причина, почему API
выглядит «странно» (все чтения живут в `/api/activity-daily`, секвенции — в `/api/playbook`).

---

## 2. Откуда берутся данные

### 2.1 Пять источников

| Источник | Как попадает | Что даёт | Частота |
|---|---|---|---|
| **LH2 на ноутбуках** | sync-agent → `POST /api/import?op=agent.ingest` | Инстансы, кампании, шаги, лиды с вехами, сообщения, события, профили ответивших, локации, статус кампаний | каждые 30 мин на ноутбук |
| **Airtable** (3 базы) | Зеркало `airtableSync.ts` (крон 06:00, кнопка, после CSV-импорта); живые вызовы для CSV-импорта и коуча | Компании и контакты → связь лид↔компания, страны | раз в сутки + по требованию |
| **Команда в UI** | Запросы записи из SPA | CRM-стадии, назначения, заметки, ручная разметка ответов, follow-up, ручной импорт переписки, секвенции, ICP/гипотезы/поиски, playbook, обучение коуча | по действию |
| **AI (Anthropic)** | Крон и запросы из UI | Пол лида, атрибуция шаблонов, брифинги, советы коуча, чат | крон + по требованию |
| **Сам Postgres** | Триггеры и функции | `country_code`, оценка возраста, защита вех, счётчики ревизий, аудит | при каждой записи |

### 2.2 Матрица «сущность → источник → таблица»

| Сущность | Кто пишет | Таблица | Примечание |
|---|---|---|---|
| Аккаунт LinkedIn | агент | `instances` | `config` редактирует админ на Health |
| Кампания | агент | `campaigns` | id = `"<instance_id>:<lh_campaign_id>"`; `briefing_context` пишет админ |
| Шаги и шаблоны кампании | агент | `campaign_steps` | только вариант шаблона 0 |
| Лид (кампания × человек) | агент | `leads` | вехи, профиль, локация; CRM-поля пишет UI |
| Сообщение | агент (`source='sync'`), UI-импорт (`source='manual'`) | `messages` | метки тональности — проекция ручной разметки |
| Событие воронки | агент (`derive_events`) | `events` | только для графиков дневной активности |
| Запуск синка | агент | `sync_runs` | статус ok/error/partial/running |
| Профиль ответившего | агент | `lead_profiles` | about, позиции, навыки; для коуча |
| Собеседник без лида | агент | `conversation_contacts` | имя и заголовок |
| Схема LH2 (только имена) | агент | `lh2_schema_reports` | диагностика маппинга |
| Компания/контакт Airtable | зеркало | `airtable_companies`, `airtable_contacts` | плюс `fields` jsonb со всеми полями |
| Связь лид → компания | `refresh_lead_company_links()` или вручную | `lead_company_links` | ручные связи никогда не перезаписываются |
| Страна лида | триггер из `leads.location` | `leads.country_code` | алиасы в `country_aliases` |
| Пол | крон, Haiku | `leads.gender*` | админ может поставить вручную |
| Возрастной диапазон | триггер из лет учёбы и первой работы | `leads.birth_year_*` | без модели |
| CRM-стадия, назначение | UI | `leads` + `pipeline_events` | авто-переход `pipeline_auto_advance` |
| Ручная разметка ответа | UI | `reply_reviews` (+ reasons/events/mutations) | дублируется в `messages.sentiment/intent_level` |
| Follow-up и действие по треду | UI | `conversation_follow_up_state`, `follow_up_events` | оптимистичные ревизии |
| Атрибуция шаблона | функция, крон и notify | `message_step_attribution` | какой шаг породил исходящее |
| Секвенции | UI | `sequence_*` | публикация в LH2 через агента |
| Советы коуча | `/api/coach` | `conversation_coaching` | кеш с маркером |
| Промпт коуча | UI обучения | `coach_prompt_*`, `coach_training_*` | версии и публикация |
| Брифинги | крон | `briefing_jobs`, `briefings` | в UI не показываются, только Slack |
| Стратегия | UI (админ) | `icps`, `icp_*`, `hypotheses`, `hypothesis_campaigns`, `saved_searches`, `playbook` | |
| Команда | `/api/identity` | `users`, `team_members`, `user_identities`, схема `identity` | только через definer-функции |
| Ключи ноутбуков | `/api/identity` (админ) | `agent_credential` | хранится хеш |

### 2.3 Что LH2 знает и чего не знает

- LH2 **перестаёт видеть тред**, когда SDR ведёт его руками. Поэтому есть ручной импорт
  переписки (вставка текста → парсер → `conversation_import`).
- Время сообщений из старого пути (`MESSAGES_SQL`) — это **время запуска действия LH2**,
  а не отправки. Из chat-store (основной путь, если таблицы чатов найдены) время реальное.
- `connected_at` и `first_message_at` считаются **на человека**, а не на кампанию: человек
  в двух кампаниях получит одинаковые значения в обеих.
- `leads.company` — **текущая** компания из LinkedIn, а не та, для которой пишем. Компания
  «для которой пишем» приходит из Airtable через `lead_company_links`.
- У LH2 нет API; маппинг таблиц задаётся в `config.yaml` на каждом ноутбуке (§12).

---

## 3. Доступ: акторы, роли, RLS

### 3.1 Кто вызывает API

| Актор | Как аутентифицируется | Кем является в БД |
|---|---|---|
| **Участник** (браузер) | HttpOnly-кука сессии Better Auth (`/api/identity`) → `identity_resolve_actor` → активная строка `team_members` | `app_runtime`, `app.actor_id = users.id` |
| **Админ** | То же + `team_members.role='admin'` | То же; проверка в TypeScript и местами в БД |
| **Ноутбук** | `Authorization: Bearer lha.<uuid>.<secret>` → `agent_credential_resolve` | `app_machine`, `app.actor_id = agent_credential.id` |
| **Крон** | `Bearer CRON_SECRET` (Vercel шлёт сам) | `app_system`, actor = nil-uuid |
| **MCP-клиент** | `Bearer MCP_SECRET` | `app_system` |
| **Старый агент** | `Bearer NOTIFY_SECRET` (только notify) | `app_system` |

Ошибки авторизации одинаковые везде: 401 `Authentication required`,
403 `Your account is not an active team member`, 403 `Admin access required`.
Секреты машин сравниваются в постоянное время; если переменная не задана — 500 (fail closed).

### 3.2 Поток для браузера

1. Кука → `identity.getSession` (база `IDENTITY_STORE_DATABASE_URL`, схема `identity`).
2. `identity_resolve_actor('better-auth', subject)` → `(actor_id, role)`. Неизвестный,
   неактивный и непривязанный пользователь неразличимы (всегда 403).
3. Каждая транзакция: `BEGIN` (`READ ONLY` для чтений) → `statement_timeout=8000`,
   `timezone=UTC`, `app.actor_id=<uuid>` → запрос. RLS читает `app.actor_id`.
4. При первом подключении стор проверяет, что роль не superuser, не BYPASSRLS и `row_security=on`.

### 3.3 Подключения к Neon

| Переменная | Роль | Кто пользуется |
|---|---|---|
| `NEON_DATABASE_URL` (+ `_UNPOOLED`) | `app_runtime` | все запросы участников |
| `NEON_AI_DATABASE_URL` | `app_system` | AI-чтения, крон, notify, брифинги |
| `NEON_MACHINE_DATABASE_URL` | `app_machine` | все `agent.*`; без неё — 503 |
| `IDENTITY_STORE_DATABASE_URL` | `identity_store` | Better Auth |

### 3.4 Роли БД

| Роль | Назначение |
|---|---|
| `app_owner` | Владелец всех объектов; миграции идут под ним |
| `app_migration` | Логин для применения леджера |
| `app_runtime` | Участник из браузера. SELECT почти везде, DML на бизнес-таблицах под политикой «активный участник» |
| `app_readonly` | Групповая роль только для чтения |
| `app_machine` | Агент. SELECT/INSERT/UPDATE только своего инстанса, **без DELETE** |
| `app_system` | Крон и AI. Исполняет `ai_execute_sql`, пишет брифинги, сообщения, лиды, Airtable-таблицы |
| `app_ai_runner` | Песочница, владеет только `ai_execute_sql`; видит урезанные колонки |
| `identity_store` | Better Auth; к `public` доступа нет |

### 3.5 Где на самом деле проверяется «только админ»

**Важно для нового фронтенда:** почти все админские правила живут в TypeScript, а не в RLS.
Политики бизнес-таблиц пускают любого активного участника. БД сама проверяет `is_app_admin()`
только в: функциях управления командой, выдаче/отзыве ключей ноутбуков, публикации секвенций
и связях кампания↔секвенция, активации ручной разметки ответов.

Админские действия (сервер проверяет): CSV-импорт целиком, импорт/правка/удаление переписки,
playbook, ICP, гипотезы, поиски, `briefing_context`, пол вручную, конфиг инстанса,
публикация секвенций, приглашение/роль/активность участников, ключи ноутбуков,
ручной брифинг, review-digest, «Our company», демография вручную.

Любой участник: CRM-стадии, назначения, заметки, follow-up, разметка ответов
(включая `/api/reclassify`), секвенции (кроме публикации), обучение и публикация промпта
коуча, синхронизация Airtable и ручная привязка компании, чат.

---

## 4. Карта API: 12 функций

| Файл | Дискриминатор | Назначение | Кто |
|---|---|---|---|
| `activity-daily.ts` | `GET ?op=` | **Всё чтение для SPA** (≈50 операций) | участник |
| `pipeline.ts` | `POST {action}` | CRM, заметки, follow-up, разметка ответов, конфиг инстанса | участник / админ |
| `import.ts` | `?op=` или `POST {action}` | Машинный API агента, зеркало Airtable, CSV-импорт, импорт переписки | ноутбук / участник / админ |
| `playbook.ts` | `POST {action}` | Playbook, поиски, ICP, гипотезы, контекст кампании, **секвенции и публикация** | админ / участник |
| `identity.ts` | `?op=` | Вход, сброс пароля, команда, ключи ноутбуков | публично / участник / админ |
| `coach.ts` | `POST {mode}` | Коуч, дайджест, контекст лида, «Our company», **обучение промпта** | участник / админ |
| `classify.ts` | `?mode=` | Крон: пол, атрибуция, зеркало Airtable; совместимость `reclassify` | крон / админ / участник |
| `briefing.ts` | `?kind=daily|weekly` | Брифинги в Slack | крон / админ |
| `chat.ts` | — | Стриминговый AI-копилот | участник |
| `mcp.ts` | MCP JSON-RPC | Те же 13 инструментов для внешних клиентов (Claude Code) | `MCP_SECRET` |
| `notify-replies.ts` | GET/POST | Алерты о новых ответах в Slack | ноутбук / крон |
| `review-digest.ts` | — | Отправка недельного обзора (посчитанного в браузере) в Slack | админ |

Переписывание в `vercel.json`: `/api/reclassify` → `/api/classify?mode=reclassify`;
всё, что не `/api/*`, → `index.html`.

### 4.1 Формат ответов и ошибок

- Ошибка всегда JSON `{error: string}`, иногда с `code`. Известные коды:
  `REPLY_REVIEW_NOT_FOUND`, `REPLY_REVIEW_UNAVAILABLE`, `LEDGER_STEP_PENDING`,
  `MISSING_ORIGIN`, `INVALID_ORIGIN`, `TARGET_NOT_COMPATIBLE`, `TARGET_SNAPSHOT_INVALID`,
  `VERSION_SNAPSHOT_MISSING`, `IDEMPOTENCY_CONFLICT`, `STALE_REVISION`, `NOT_MIGRATED`, `CONSUMED`.
- Дополнительные поля: `current` (409-конфликт, актуальное состояние), `state` (follow-up 409),
  `issues` (валидация публикации), `redirect` (410), `warning` (частичный успех при 200).
- Недоступность хранилища: 503 для `DATASTORE_CONNECT_FAILED|CONNECTION_LOST|QUOTA_EXCEEDED`,
  500 для `DATASTORE_CREDENTIAL_REJECTED|NEON_CONFIGURATION_MISSING|IDENTITY_CONFIGURATION_MISSING`;
  код в конце текста `(CODE)`.
- Ограничения целостности: unique → 409; foreign key → 400 (библиотека) или 404 (секвенции).
- Неверный курсор → 400 `Cursor is invalid or belongs to another scope`.
- `activity-daily` добавляет заголовки `x-request-id`, `x-db-calls`, `x-result-rows`,
  `x-response-bytes`, `Server-Timing` — удобно для телеметрии нового клиента.
- `cache-control: no-store` стоит не везде (нет в `pipeline`, `playbook`, `review-digest`).

---

## 5. Операции чтения `/api/activity-daily`

Все — `GET /api/activity-daily?op=<имя>&…`, только участник, `BEGIN READ ONLY` под `app_runtime`.
Ответ: `{items, nextCursor, hasMore}`; «терпимые» операции при отсутствии таблицы отдают
`unavailable:true` с пустым списком. Общие параметры: `limit` 1–1000, `cursor`,
`from`/`to` (UTC-дни включительно). Операции-«агрегаты» возвращают одну строку:
полезная нагрузка — `items[0]`. Неизвестный `op` → 400.

Клиентские хелперы: `frontend/src/lib/dashboardReads.ts` (`readPage`, `readAll`).

### 5.1 Используются текущим SPA

| op | Параметры | Возвращает | Таблицы | Где в UI |
|---|---|---|---|---|
| `config.readPath` | — | `{readPath, photoPath}` | — (**без авторизации**) | Avatar |
| `leads.photoUrls` | `lead_ids` ≤100 | `{photos[{leadId,url,expiresAt}], ttlSeconds:300}` | `leads` + подпись R2 | Avatar |
| `dashboard.bootstrap` | — | `{instances, campaigns (метрики обнулены), teamMembers}` | `instances`, `campaigns`, `team_roster()` | старт приложения |
| `dashboard.routeSnapshot` | `route`, `route_id`, `compare_ids` | см. §6 | разные | детальные страницы |
| `overview.systemTotals` | `from`, `to` | `{totals:{leads,invited,connected,messaged,replied}}` | `leads` | Overview |
| `overview.performance` | `from`, `to` | `{current, previous, cohort, previousCohort, lifetime, accounts, activity}` | `leads` | Overview |
| `overview.accountCampaigns` | `from`, `to` | `{accounts[], campaigns[]}` | `leads`, `campaigns` | Overview |
| `overview.leadUploads` | `from`, `to` | `{days[{instance_id,day,leads}]}` по `added_at` | `leads` | Overview (трекер загрузок) |
| `campaign.preview` | `campaign_id` | кампания, лиды с последним ответом, шаги | `campaigns`, `leads`, `messages`, `campaign_steps` | Overview, диалог |
| `sequences.hub` | — | `{items, newestReplies}` | секвенции, публикации, лиды, сообщения | Sequences |
| `leads.searchPage` | `today` (обяз.), `instance_id`, `camp`, `stage`, `risk`, `pipe`, `who`, `gender`, `agebucket`, `follow`, `replied_since`, `sentiment`, `intent`, `q`, `sort`, `dir`, `page_size` ≤1000, `page`, `country`, `company_base`, `company_record_id` | `{items[{lead, reply, highestIntent, followUp, company_link}], total, allTotal, replyCounts}` | `leads`, `messages`, follow-up, компании | Leads, CompanyDetail |
| `companies.searchPage` | `scope`, `instance_id`, `q`, `country`, `industry`, `size`, `approve`, `base`, `reply`, `sort`, `dir`, `page_size` ≤200, `page` | `{items, total, allTotal, facets}` | Airtable-зеркало, связи, лиды | Companies |
| `companies.detail` | `base`, `record_id` | компания со всеми полями и воронкой | то же | CompanyDetail |
| `companies.unlinked` | `instance_id`, `q`, `reach`, `page_size`, `page` | лиды без компании | `leads`, `lead_company_links` | Companies |
| `companies.leadLink` | `instance_id`, `profile_url` | `{location, country_code, country_name, company_link}` | то же | ящик переписки |
| `countries.funnel` | `axis` lead/company, `instance_id`, `camp`, `invited_from`, `invited_to` | `{axis, rows, unresolved, totals, unlinked_people}` | то же | Companies, фильтры Leads |
| `messages.thread` | `instance_id`, `profile_url` | сообщения треда | `messages` | ящик (резервный путь) |
| `leads.notes` | `lead_id` | заметки | `lead_notes` | ящик |
| `conversations.followUpState` | `instance_id` + `profile_url` | состояние follow-up | `conversation_follow_up_state` | ящик |
| `conversations.followUpHistory` | `instance_id`, `profile_url` | события follow-up | `follow_up_events` | FollowUpPanel |
| `replies.capabilities` | — | доступность ручной разметки + участники, инстансы, кампании | `reply_review_settings`, roster | Replies, ящик |
| `replies.inbox` | `scope` new/historical/all, `view`, `instance_id`, `campaign_id`, `owner_id`, `sentiment`, `reason_id`, `action`, `q`, `unacknowledged`, `unowned`, `overdue`, `my`, `from`, `to`, `metric_scope`, `cursor`, `limit` ≤100 | `{items, next_cursor, scope}` | разметка, сообщения, лиды, контакты | Replies |
| `replies.facets` | как inbox | счётчики по аккаунтам, кампаниям, владельцам, действиям, тональности, причинам | то же | Replies |
| `replies.thread` | `instance_id`, `profile_url`, `focus_message_id`, `direction` around/older/newer, `cursor`, `limit` | сообщения + курсоры + workflow + `inbound_revision` | то же | Replies, ящик |
| `replies.analytics` | `from`, `to` (обяз.), `instance_id`, `campaign_id`, `owner_id`, `metric_base` | покрытие, тональность, причины, недельный тренд, workflow, сравнение | то же | Sentiment Analysis |
| `replies.reviewHistory` | тред + `message_id`, `cursor`, `limit` | аудит разметки | `reply_review_events` | Replies |
| `coach.playbook` | — | `{content, updated_at}` | `playbook` | Playbook |
| `coaching.digests` | — | дайджесты коуча по аккаунтам | `coaching_digest` | Leads |

Все `replies.*`, кроме `capabilities`, требуют активный ручной режим
(`mode='manual'`, активация завершена), иначе 503 `REPLY_REVIEW_UNAVAILABLE`.

### 5.2 Разрешены, но SPA их не вызывает

`overview.summary`, `activity.dailySeries`, `instances.overview`, `campaigns.performance`,
`campaigns.sequenceSteps`, `sync.recentRuns`, `annotations.timeline`, `leads.directory`,
`messages.inboundHistory`, `messages.outboundRecent`, `identity.teamRoster`,
`pipeline.eventLog`, `conversations.latestMessage`, `conversations.replyIntent`,
`searches.saved`, `icp.profiles`, `icp.personas`, `icp.industries`, `hypotheses.list`,
`hypotheses.campaigns`. Остатки старой модели «загрузить весь тенант в браузер»
(`fetchNeonDashboard`, только в тестах). Для нового фронтенда это готовые плоские
списочные чтения — можно использовать или удалить.

Вызов без `op` (с `instance_id`, `from`, `to`) — старый путь `daily_activity`,
его использует только диагностическая страница `#/neon-activity`.

---

## 6. Bootstrap и снапшоты маршрутов

Текущая модель данных SPA (`src/lib/DataContext.tsx`):

1. **Bootstrap** — один раз на вкладку: `dashboard.bootstrap` → инстансы, кампании (без
   метрик, только для навигации и ⌘K), участники. **Больше никогда не обновляется.**
2. **Снапшот маршрута** — `dashboard.routeSnapshot?route=…`, один SQL-запрос → один jsonb.
   Каждая загрузка **заменяет всё состояние**: слайсы, которых нет в снапшоте, становятся `[]`.
3. **Обновление** — каждые 5 минут, пока вкладка видима, и при возврате на вкладку.
4. Страницы без снапшота читают свои данные сами (Overview, Leads, Companies, Replies,
   Sentiment, Sequences, Team, Playbook, Coach training, CSV import, Chat).

| route | Содержимое |
|---|---|
| `account` (`route_id`) | `campaigns` инстанса; облегчённые `leads` (вехи + стадия); входящие `messages` (тело только у последнего ответа в треде и у сообщений с intent); `pipelineEvents`; `conversationReplyIntents` |
| `campaign` (`route_id`, `compare_ids` ≤8) | `campaigns`; полные `leads`; входящие `messages` (так же урезаны); `pipelineEvents`; `conversationReplyIntents`; `followUpStates`; `latestConversationMessages`; `annotations`; `steps`; `campaignSequenceContext` |
| `pipeline` | лиды с ответом или стадией; follow-up; последние сообщения |
| `follow-ups` | открытые follow-up, их лиды и последние сообщения |
| `review` | все кампании; облегчённые лиды за всё время; входящие за 16 недель; события пайплайна за 16 недель; intents; шаги. **`profile_url` заменён на `md5(profile_url)`** — не джойнить с другими данными |
| `health` | инстансы с `config`; последние 200 `sync_runs` |
| `searches` | `savedSearches` |
| `icp` | ICP, персоны, индустрии, гипотезы |
| `hypotheses` | кампании, гипотезы, связи, ICP, поиски, облегчённые лиды, синтетические intent-сообщения |
| `replies`, `sentiment-analysis` | константа `{repliesAvailable:true}`, мёртвый код |

SQL снапшотов: `frontend/api/_lib/data/operations/routeSnapshots.ts`.

---

## 7. Операции записи

### 7.1 `POST /api/pipeline` — CRM и работа с тредами

| action | Кто | Тело | Результат | Пишет |
|---|---|---|---|---|
| `set_stage` | участник | `lead_id`, `stage` (slug или null), `substatus?`, `lost_reason?` (только для `lost`, ≤500) | `{ok, changed, pipeline_stage, …}` | `leads`, `pipeline_events` |
| `assign` | участник | `lead_id`, `member_id` (или null) | `{ok, assigned_to}` | `leads.assigned_to`, `pipeline_events` |
| `add_note` / `delete_note` | участник | `lead_id`, `body` ≤4000 / `note_id` | `{ok, note}` / `{ok, deleted}` | `lead_notes` |
| `set_gender` | **админ** | `lead_id`, `gender` male/female/unknown/null | демография лида | `leads`, `lead_gender_reviews` |
| `set_instance_config` | **админ** | `instance_id`, `config` (≤64 КБ; ключи `ingest_token`, `instance_id`, `supabase_*`, `ignore_remote_config` вырезаются) | `{ok, instance_id}` | `instances.config` |
| `schedule_follow_up`, `reschedule_follow_up`, `reassign_follow_up`, `complete_follow_up`, `skip_follow_up`, `cancel_follow_up` | участник | `instance_id`, `profile_url`, `expected_revision`, `mutation_id` (uuid), `owner_id?`, `next_follow_up_date?` (YYYY-MM-DD), `reason?` (обязателен для skip) | результат функции; 409 `{error, state}` | `apply_follow_up_action()` |
| `save_reply_review` | участник | `mutation_id`, `instance_id`, `profile_url`, `message_id`, `expected_review_revision`, `review{sentiment, intent_state, intent_level, reason_ids[], comment}`, `workflow?{expected_revision, observed_inbound_revision, action, owner_id, next_follow_up_date, do_not_contact, supporting_message_id?, change_reason}` | `{review, workflow, inbound_revision, needs_action_confirmation, mutation_id}`; 409 `{current}` | `reply_reviews`, причины, проекция в `messages`, workflow, аудит, мутации |
| `set_reply_workflow` | участник | `mutation_id`, тред, `workflow{…}` | то же, `review:null` | `conversation_follow_up_state`, мутации |
| `activate_manual_reply_review` | **админ** | `mutation_id`, `batch_size?` | прогресс; вызывать до `complete:true` | `activate_manual_reply_review()` (разовая миграция) |
| `add_member`, `set_member_active`, `invite_member`, `update_member` | — | — | **410**, перенесено в `/api/identity` | — |

### 7.2 `/api/import` — машины, Airtable, импорт

Сначала разбирается `?op=` (до чтения тела), потом, если `op` пуст, — POST с `action` и проверка админа.

**Машинный API агента** (Bearer `lha.…`, база `app_machine`):

| op | Метод | Назначение |
|---|---|---|
| `agent.ingest` | POST ≤2 МБ | Приём батча; одна транзакция; идемпотентность по ключу (§12.4) |
| `agent.config` | GET | Удалённый конфиг инстанса |
| `agent.release` | GET | Манифест текущего релиза + ссылка на скачивание (120 с) |
| `agent.refreshCandidates` | GET | Треды, которые трекер должен обновить в LH2 |
| `agent.photoUpload` | POST ≤5 МБ | Загрузка фото в R2. **Агент его не вызывает** |
| `agent.publishCompatibility`, `publishCanaryClaim`, `publishCanaryResult`, `publishClaim`, `publishHeartbeat`, `publishState`, `publishBranch`, `publishFinish` | POST | Публикация секвенций в LH2 (очередь, лиза 120 с, канарейка) |

**Зеркало Airtable** (любой участник):

| op | Тело | Результат |
|---|---|---|
| `airtable.sync` | `{full?}` | `{done, bases[], links}`; бюджет 40 с, **повторять, пока `done:false`** (UI — до 10 раундов) |
| `company.link` | `instance_id`, `profile_url`, `base_key`+`record_id` или `record_id:null` | `{ok, link}`; удалять можно только ручные связи |

**CSV-импорт и переписка** (**админ**, тело ≤4 МБ, у всех CSV-действий есть `base`):

| action | Назначение |
|---|---|
| `company_metadata`, `company_preview`, `company_commit` | Компании из Apollo CSV → таблица DB в Airtable (не Companies). Дедуп по домену |
| `contact_metadata`, `contact_preview` (`forceCompanies?`), `company_search`, `contact_commit` | Контакты → Contacts, привязка к подтверждённой компании. ≤500 строк |
| `import_stats` | Статистика команды по `Added by` × день, ≤92 дня, кеш 5 мин, только чтение |
| `conversation_import` | Ручной импорт переписки: `instance_id`, `campaign_id?`, `profile_url`, `messages[≤500]{direction, body ≤5000, sent_at, force?}` → `{inserted, skipped, milestones}`. Дедуп по нормализованному тексту + направлению. Заполняет пустые вехи |
| `edit_message`, `delete_message` | Только для `source='manual'`. Удаление пересчитывает вехи |

После `company_commit`/`contact_commit` запускается зеркальная синхронизация этой базы (до 15 с).

### 7.3 `POST /api/playbook` — стратегия и секвенции

Действия с секвенциями разбираются **до** проверки админа; всё остальное — только админ.

| action | Кто | Назначение |
|---|---|---|
| *(без action)* | админ | Сохранить playbook `{content ≤100 КБ}` |
| `save_search`, `delete_search`, `assign_search` | админ | Сохранённые поиски LinkedIn / Sales Navigator |
| `save_icp`, `delete_icp`, `save_icp_persona`, `delete_icp_persona`, `save_icp_industry`, `delete_icp_industry` | админ | ICP |
| `save_hypothesis`, `delete_hypothesis`, `set_hypothesis_campaigns` | админ | Гипотезы; кампания принадлежит максимум одной гипотезе |
| `save_campaign_context` | админ | `briefing_context` кампании (≤4000), контекст для брифингов |
| `list_sequences`, `get_sequence`, `create_sequence`, `save_sequence` (`expected_revision`), `archive_sequence` | участник | Конструктор секвенций; документ ≤250 КБ, 1–30 шагов |
| `create_sequence_comment`, `reply_sequence_comment`, `set_sequence_comment_resolved` | участник | Комментарии к шагам |
| `list_sequence_publish_targets`, `list_sequence_publish_jobs`, `create_sequence_publish_job` (`idempotency_key`) | админ | Публикация в LH2. Цепочку действий LH2 компилирует общий модуль `src/lib/sequencePublish.ts` |

### 7.4 `/api/identity` — вход и команда

Все POST проходят проверку `Origin == IDENTITY_BASE_URL` (иначе 403 `MISSING_ORIGIN`/`INVALID_ORIGIN`).
Чтения — GET, записи — POST, иначе 405.

| op | Метод | Кто | Назначение |
|---|---|---|---|
| `session.signIn` | POST | публично | Better Auth email+пароль, ставит куку |
| `session.signOut` | POST | публично | Снимает куку |
| `password.requestReset` | POST | публично | Письмо через Resend; ссылка `#/reset-password?token=…`; неизвестный email тоже 200 |
| `password.completeReset` | POST | публично | `{token, newPassword}` |
| `password.change` | POST | вошедший | Смена пароля |
| `session.current` | GET | участник | `{subject, provider, actor:{actorId, role}}` |
| `team.roster` | GET | участник | `{members[], hasMore}` (≤200) |
| `admin.invite` | POST | админ | `email`, `name`, `role` → аккаунт + письмо-приглашение |
| `admin.setActive` | POST | админ | Деактивация отзывает сессии; последнего админа отключить нельзя |
| `admin.setRole` | POST | админ | Последнего админа понизить нельзя |
| `admin.agentCredentials` | GET | админ | Список ключей ноутбуков |
| `admin.agentCredentialIssue` | POST | админ | Выдаёт `lha.…` — **токен показывается один раз** |
| `admin.agentCredentialRevoke` | POST | админ | Отзыв |
| `maintenance.pruneSessions` | POST | админ | Очистка просроченных сессий |

Сессии живут 7 дней. Регистрации нет (только приглашения). Удаления участника нет — только
деактивация. Списка/отзыва своих сессий нет. **UI для ключей ноутбуков в SPA сейчас нет** —
выдача идёт вручную через API.

### 7.5 `POST /api/coach`

| mode | Кто | Назначение |
|---|---|---|
| *(без mode)* | участник | Совет по одному треду: `{instance_id, profile_url, campaign_id?, force?}` → `{next_action, issues[], ideas[{angle,message,why}], summary, cached, scope, prompt_version}` |
| `digest` | участник | Сводка паттернов по аккаунту. **Сейчас сломан** (§16) |
| `context` | участник | Что коуч знает о лиде: профиль, компания, сайт, «Our company» |
| `ourCompany.get` / `ourCompany.save` (админ) / `ourCompany.fetch` | участник/админ | Описание нашей компании для коуча |
| `training.state`, `version`, `search`, `case`, `addCase`, `setCut`, `archiveCase`, `run` (`critic?`), `feedback`, `improve`, `instruct`, `saveManual`, `revert`, `publish` | участник | Цикл обучения промпта коуча (§8.4) |

### 7.6 Прочее

| Запрос | Кто | Назначение |
|---|---|---|
| `POST /api/chat` | участник | Стрим AI SDK v5 (`useChat` + `DefaultChatTransport`), с reasoning |
| `POST /api/classify?mode=demographics` | админ | Ручной прогон определения пола |
| `POST /api/reclassify` | участник | Старая обёртка над `save_reply_review` |
| `POST /api/briefing?kind=…` | админ | `{full?, send_slack?}` — перезапуск брифинга |
| `POST /api/review-digest` | админ | Отправить недельный обзор (считается в браузере) в Slack |

---

## 8. AI-слой

### 8.1 Модели

| Функция | Модель | Где |
|---|---|---|
| Чат-копилот | `claude-opus-5-5`, adaptive thinking, до 40 шагов | `chat.ts` |
| Коуч (живой и обучение) | `claude-sonnet-5-5`, effort low | `_lib/coachCore.ts` |
| Дайджест коуча | `claude-opus-5-5` | `coach.ts` |
| Редактор промпта | `claude-opus-5-5`, effort high | `_lib/coachEditor.ts` |
| Критик (эксперимент) | `claude-opus-5-5` | `_lib/coachCritic.ts` |
| Брифинги | `claude-opus-5-5` (3 стадии) | `briefing.ts` |
| Пол | `claude-haiku-5-5` | `classify.ts` |

Все AI-чтения идут через `ai_execute_sql` под `app_system`: один SELECT/WITH, ≤1000 строк,
10 с; инструменты дополнительно режут до 200 строк / 24k символов. **RLS пользователя
на AI-чтения не действует.** Единственное знание модели о схеме — `SCHEMA_DOC` в
`_lib/core.ts`; при изменении таблиц его надо обновлять.

### 8.2 Инструменты (чат, брифинги, MCP — один набор из 13)

| Инструмент | Что делает |
|---|---|
| `run_sql` | Произвольный SELECT через guard |
| `get_schema` | `SCHEMA_DOC` |
| `weekly_funnel` | Когорты по неделям приглашений (16 недель) |
| `campaign_overview` | `campaign_metrics` + аккаунт + последний синк |
| `pipeline_overview` | `pipeline_metrics` + число неразобранных ответов |
| `hypothesis_overview` | Воронка по гипотезам (дедуп по человеку) |
| `get_sequence` | Документ секвенции, деплои, шаги LH2, результативность по шагам |
| `get_thread` | Тред: 120 последних сообщений, разметка, follow-up |
| `campaign_conversations` | Треды кампании, по 8 последних сообщений |
| `search_messages` | Поиск подстроки по сообщениям |
| `list_leads` | Лиды с вехами и стадиями |
| `list_replies` | Лента ответов с ручной разметкой |
| `save_search` | **Единственная запись**: создать/обновить сохранённый поиск (в чате — только админ) |

### 8.3 Коуч

- Порядок промпта: обучаемый промпт → фиксированный `COACH_HARNESS` → playbook → ICP → контекст лида.
- Критикует только **написанные руками** сообщения. Шаблоны секвенции и «повторы» (начало
  совпадает в ≥5 тредах) — только контекст; замечания без цитаты ручного сообщения сервер отбрасывает.
- Кеш в `conversation_coaching`, маркер
  `v4|p<опубликованная версия>|<последний sent_at>|<длина>|<хеш тела>|d<дней>|c<хеш контекста>`.
  Публикация промпта инвалидирует все советы; новый день и смена контекста — тоже.
  **Изменение playbook или ICP кеш не сбрасывает.**
- Контекст лида: `lead_profiles` (из LH2), компания из Airtable Web 2 Mob (кеш 7 дней в
  `lead_company_context`), сайт компании (кеш 30 дней в `company_site_snapshots`, SSRF-защита),
  `playbook.our_company`.
- Лимиты: последние 30 сообщений по 800 символов; ≤15 идей, ≤4 замечания; время в Europe/Madrid.

### 8.4 Обучение коуча (`/api/coach mode:'training.*'`)

Кейсы (≤25 живых тредов, с точкой обрезки) → прогон рабочей версии (опционально с критиком:
до 3 черновиков, 180 с) → 👍/👎/комментарии к ответу, идее или замечанию → `improve`
(Opus пишет новую версию с changelog) или `instruct`/`saveManual`/`revert` → `publish`.
Оптимистичная блокировка по `expected_revision` (409 `STALE_REVISION`). `training.state`
показывает «утечки» — фразы из 6 слов, скопированные из обучающих данных.

### 8.5 Разметка ответов — только ручная

Тональность (`positive`, `neutral`, `negative`, `objection`, `referral`, `auto`) и intent
(`p1` вежливый позитив, `p2` интерес к проблеме, `p3` покупательское намерение) ставит
команда. AI-классификация отключена и заблокирована триггером в БД. P3 — устойчивая веха
треда и знаменатель конверсии в звонок. Intent не двигает CRM-стадии сам.

---

## 9. Крон и фоновые процессы

| Когда (UTC) | Что | Подробно |
|---|---|---|
| каждые 30 мин, на каждом ноутбуке | `agent.py sync` | Синк → ingest → `notify_url` пинг |
| после каждого синка | `POST /api/notify-replies` | Забирает до 20 новых входящих (`notified_at IS NULL`) атомарным UPDATE → Slack; старше 14 дней помечаются без отправки; при ошибке Slack — откат и 502. Плюс инкрементальная атрибуция шаблонов |
| 06:00 ежедневно | `GET /api/classify` | (1) пол: ≤100 лидов, группами по 25 в Haiku, только имя + заголовок; (2) полная атрибуция шаблонов по всем инстансам; (3) зеркало Airtable, 120 с, затем `refresh_lead_company_links()` |
| 06:30 ежедневно | `GET /api/notify-replies` | Подбор пингов, потерянных при сбоях |
| 07:00 пн | `GET /api/briefing?kind=weekly` | Обзор прошлой недели, на украинском, в Slack |
| 07:30 пн–пт | `GET /api/briefing?kind=daily` | Короткая заметка; в понедельник учитывает недельный |

**Брифинг** — машина состояний `pending → investigating → investigated → verifying → verified
→ structuring → done|error` в `briefing_jobs`. Investigate: 2 параллельных черновика (риск/рост)
для недели или 1 для дня; на входе 8 seed-запросов, детерминированные аномалии
(`_lib/anomalies.ts`), прошлый брифинг и командный контекст. Verify сверяет факты, Structure
выдаёт JSON по схеме → `briefings` → Slack. Цикл ограничен 280 с; незавершённое **никто
не доделывает** — только ручной POST админа (Health → «перезапустить брифинг»).

---

## 10. База данных

65 таблиц и 8 представлений в `public`, 4 таблицы Better Auth в `identity`, 2 таблицы
леджера в `app_ledger`. RLS включён на всех таблицах `public`. Все представления
`security_invoker`.

### 10.1 Таблицы по доменам

**Воронка (из LH2)**

| Таблица | Ключ | Главное |
|---|---|---|
| `instances` | `id` | `label`, `last_sync_at`, `agent_version`, `account_*`, `config` jsonb |
| `campaigns` | `id` = `inst:lh_id` | `name`, `status` (наследие), `runtime_status` (draft/running/queued/sleeping/stopped/completed), `is_archived`, `briefing_context` |
| `campaign_steps` | (`campaign_id`, `step_index`) | `step_type`, `template_body`, `sent_count`, `replied_count`, `current_count` |
| `leads` | `id`; уник. (`campaign_id`, `profile_url`) | Вехи `added_at`, `invited_at`, `connected_at`, `first_message_at`, `replied_at`, `last_action_at`; профиль; CRM `pipeline_stage`, `pipeline_substatus`, `lost_reason`, `assigned_to`; демография; `location`, `country_code`; `photo_path` |
| `events` | уник. (inst, camp, profile, type) | `invite_sent`, `invite_accepted`, `message_sent`, `reply_received`, `conversation_refresh` |
| `sync_runs` | `id` | `status`, `rows_upserted`, `error` |
| `lead_notes` | `id` | заметки |
| `lead_gender_reviews` | `id` | аудит ручного пола |
| `annotations` | `id` | датированные заметки команды для брифингов |
| `lead_profiles` | (inst, profile) | профиль ответивших для коуча |
| `lh2_schema_reports` | `instance_id` | имена таблиц LH2 |
| `conversation_contacts` | (inst, profile) | собеседник без лида |

**Сообщения**

| Таблица | Главное |
|---|---|
| `messages` | `direction` in/out, `body`, `sent_at`, `source` sync/manual, `campaign_id` (может быть NULL), `external_id`, `platform`, `message_type`, `notified_at`, `first_seen_at`; проекция разметки `sentiment`, `intent_level`. Уник.: (inst, profile, direction, sent_at, content_hash) и (inst, external_id) |
| `message_step_attribution` | какой шаг кампании породил исходящее; метод lead_campaign/message_campaign/instance_template/none |
| `conversation_coaching` | кеш советов коуча |
| `coaching_digest` | дайджест коуча по аккаунту |

**CRM и follow-up**

| Таблица | Главное |
|---|---|
| `pipeline_events` | история стадий и назначений; `actor='auto'` — авто-переход |
| `conversation_follow_up_state` | на тред: `next_follow_up_date`, `owner_id`, `revision`, `action` (needs_reply/follow_up/awaiting_reply/resolved/closed_soft/closed_hard), `do_not_contact`, `acknowledged_inbound_revision` |
| `follow_up_events` | аудит старых follow-up действий |

**Ручная разметка ответов**

| Таблица | Главное |
|---|---|
| `reply_review_settings` | одна строка: режим prepared/manual, прогресс активации |
| `reply_reviews` | на входящее: `sentiment`, `intent_state` (unreviewed/none/level/not_applicable), `intent_level`, `comment`, `revision`, `reviewed_by` |
| `reply_review_reasons` | причины: no_need, timing, budget, existing_solution, offer_fit, wrong_person, trust_information, do_not_contact, other |
| `reply_review_events` | append-only аудит |
| `reply_review_mutations` | append-only журнал идемпотентности |
| `conversation_reply_review_state` | счётчик входящих на тред (`inbound_revision`) |
| `legacy_reply_classifications` | снимок старых AI-меток |

**Секвенции**: `sequence_documents`, `sequence_versions`, `sequence_comment_threads`,
`sequence_comment_messages`, `sequence_publish_targets`, `sequence_publish_jobs`,
`sequence_publish_branches`, `campaign_sequence_links`, `sequence_publish_contracts`,
`sequence_publish_contract_bindings`, `sequence_publish_canaries`,
`sequence_publish_compatibility_alerts`.

**Коуч**: `coach_prompt_versions`, `coach_prompt_state`, `coach_training_cases`,
`coach_training_runs`, `coach_training_feedback`, `lead_company_context`, `company_site_snapshots`.

**Компании и страны**: `countries` (248), `country_aliases` (643), `airtable_companies`,
`airtable_contacts`, `lead_company_links` (метод contact_slug/manual), `airtable_sync_state`.

**Стратегия**: `icps`, `icp_industries`, `icp_personas`, `hypotheses`, `hypothesis_campaigns`,
`saved_searches`, `playbook` (одна строка: `content`, `our_company`, `our_website`).

**Брифинги**: `briefing_jobs`, `briefings`.

**Агент**: `agent_credential` (хеш), `agent_ingest_batch` (идемпотентность).

**Команда**: `users`, `user_identities`, `team_members` (`role` member/admin, `active`);
`identity.user|session|account|verification` (Better Auth). `team_members` и `users`
по RLS видны только свои — весь список через `team_roster()`.

### 10.2 Представления

| View | Что |
|---|---|
| `campaign_metrics` | Воронка кампании за всё время: leads, invites_sent, accepted, replies, `acceptance_rate` = connected/invited, `reply_rate` = replied/connected, статус |
| `daily_activity` | `events` по UTC-дням |
| `campaign_reply_sentiment`, `campaign_reply_intent` | Разметка по кампаниям |
| `conversation_latest_message` | Последнее сообщение треда |
| `conversation_reply_intent` | Высший intent, первые P1/P2/P3, активность после P3 |
| `pipeline_metrics` | Лиды по стадиям, сколько в стадии, `stale_14d` |
| `step_attribution_performance` | Результативность шагов: отправлено, ответы, «зрелые» (>14 дней), positive, P3 |

### 10.3 Важные функции и триггеры

| Объект | Что делает |
|---|---|
| `ai_execute_sql` | Песочница для AI: один SELECT, deny-list, 1000 строк, 10 с. **Не ослаблять** |
| `leads_keep_milestones` | Веха не может вернуться в NULL при повторном синке |
| `refresh_lead_country_code`, `geo_country_code` | Страна из свободного текста локации |
| `refresh_lead_age_estimate` | Диапазон года рождения из лет учёбы и первой работы |
| `reset_lead_gender_on_input_change` | Сброс пола при смене имени/заголовка (кроме ручного) |
| `pipeline_auto_advance` | Ответ без негатива → `replied`; 14 дней тишины после нашего сообщения → `following_up` |
| `apply_follow_up_action` | Все действия follow-up и workflow; ревизии, идемпотентность, DNC |
| `activate_manual_reply_review` | Разовый переход на ручную разметку |
| триггеры на `messages` | Защита `first_seen_at` и идентичности, запрет AI-меток, счётчик входящих, сброс разметки при правке текста |
| `refresh_message_step_attribution` | Сопоставление исходящих с шаблонами |
| `refresh_lead_company_links` | Связь лид → компания по LinkedIn-slug; ручные связи не трогает |
| `delete_manual_message` | Удаляет ручное сообщение и пересчитывает вехи |
| `identity_*`, `team_roster`, `agent_credential_*` | Команда и ключи (definer, с проверкой админа) |

### 10.4 Словари

- **Стадии CRM (10):** `first_contact`, `replied`, `following_up`, `negotiations_call`,
  `call_booked`, `call_done`, `proposal_in_progress`, `proposal_presented`, `client`, `lost`
  (+ NULL). В UI есть колонка Intake = «ответил, стадии нет».
- **Подстатусы (6):** `proposal`, `later`, `not_a_fit`, `waiting_decision`, `contract`, `needs_changes`.
- Устаревшие стадии `interested`, `neutral`, `negative` мигрированы; могут встречаться в старых `pipeline_events`.

---

## 11. Метрики и семантика воронки

### 11.1 Модель

Воронка — это **не стадии, а временные метки вех** на строке лида:
`added_at → invited_at → connected_at → first_message_at → replied_at`. NULL = не было.
Клиентская «стадия» (`stageOf`): replied > accepted > invited > queued.

### 11.2 Где считается одна и та же воронка

Менять семантику нужно **во всех местах одновременно**:

| Место | Что |
|---|---|
| `postgres/…/001_portable_business_baseline.sql` | Представления `campaign_metrics`, `daily_activity` |
| `frontend/api/_lib/data/operations/dashboard.ts` | Серверный SQL Overview и аккаунтов |
| `frontend/src/lib/leads.ts` | Клиентский пересчёт: `rangeTotals`, `rangedCampaigns`, `replyIntentMetrics`, `stageOf`, `riskOf` |
| `sync-agent/agent.py` `derive_events` | События для графиков активности |

Для пересборки это главный долг: сейчас Overview, Leads, Companies, Sentiment и Replies получают
серверные агрегаты, а Account, Campaign, Review и Hypotheses считают в браузере из снапшотов.

### 11.3 Правила, которые нельзя ломать

- **Ответы отстают от приглашений на дни и недели.** Нельзя сравнивать приглашения этой недели
  с ответами этой недели. Считать когорты по неделе приглашения, сравнивать доли, помечать
  свежие когорты как «созревающие» (порог зрелости — 14 дней; так в `WEEKLY_FUNNEL_SQL`,
  `SCHEMA_DOC`, обзоре и аналитике стран).
- Доли с ограниченным числителем: `accepted` считается среди приглашённых, `replied` — среди
  принятых (так и во view, и в `rangeTotals`).
- **Даты воронки — UTC** (`weekStart` = UTC-понедельник). **Follow-up и время ответов — Europe/Madrid.**
- Ключ треда — `instance_id|profile_url` (`leadKey`). Всегда с инстансом: один человек может
  быть в работе у двух аккаунтов.
- Дедуп по человеку для гипотез — по самой ранней вехе.
- Входящие загружаются полностью (разметка и P3 рядом с итогами за всё время), исходящие — окном 90 дней.
- P3-воронка: первая P3 → `call_booked` после P3 = бронирование; «зрелый» P3 — старше 14 дней;
  «пропал» — наше сообщение после P3 и 30+ дней тишины без бронирования.
- Риски (`riskOf`): `pending_2w` — приглашён 14+ дней и не принят; `no_reply_2w` — принят 14+ дней и нет ответа.
- Лимит добавления: 200 лидов в неделю на аккаунт (`WEEKLY_ADD_LIMIT`).

---

## 12. Sync-agent

### 12.1 Команды

| Команда | Что |
|---|---|
| `inspect` | Найти БД LH2 и вывести таблицы/колонки |
| `sync --dry-run` | Извлечь и показать счётчики, ничего не отправлять. **Сверять с цифрами LH2 перед первым реальным синком** |
| `sync` | Реальный синк |
| `ingest-csv FILE --campaign N --kind queue|successes|replies` | Загрузка CSV-экспорта LH2 |
| `status-probe` | Доказательства статуса кампаний |
| `publish-probe`, `publish-once`, `publish-verify` | Публикация секвенций через CDP в UI LH2 |

### 12.2 Конфиг

- **Только локально:** `instance_id`, `ingest_token` (`lha.…`), `release_public_key`, `ignore_remote_config`.
- **Удалённо (Health → конфиг инстанса, админ; удалённое побеждает):** `instance_label`,
  `account_*`, `auto_update`, `sync_steps`, `sync_messages`, `sync_photos`, `lh2_db_path`,
  `mapping`, `local_timezone`, `notify_url`, `exclude_campaigns`, `ingest_url`, `lh2_status`, `tracker_*`.
- Известная дыра: `ingest_url` и `notify_url` можно поменять удалённо, и токен уйдёт на чужой хост.

### 12.3 Порядок извлечения

Удалённый конфиг → самообновление → трекер → открыть `lh.db` только на чтение →
кампании (+ runtime-статус, если профиль версии LH2 совпал) → лиды (запрос из `mapping.leads`,
дедуп slug из `person_external_ids` — иначе завышение в ~1.6×) → сообщения (chat-store, либо
старый `MESSAGES_SQL`) → шаги → `first_message_at` → исключения кампаний → `added_at` →
годы учёбы/работы → локация → контакты → `lh2_schema` → `lead_profiles` → владелец →
`derive_events` → дедуп. Сбой отдельной секции даёт пустой результат и статус `partial`.

### 12.4 Отправка

- Батч: `instance_id`, `agent_version`, `instance`, `campaigns`, `campaign_steps`, `leads`,
  `messages`, `events`, `contacts`, `lead_profiles`, `sync_run`, `lh2_schema?`, `idempotency_key`.
- Лимиты: ≤5000 строк на коллекцию, ≤20000 всего, ≤2 МБ. Чанки по ≤2000 строк, каждый
  несёт полный список кампаний. Пустое извлечение всё равно шлёт один чанк (heartbeat).
- Ключ: `sync.<UTC YYYYMMDD>.<sha256 содержимого[:32]>` — повтор даёт тот же ключ (replay),
  другое содержимое — другой ключ.
- Шлюз пишет всё одной транзакцией в порядке: batch-lookup → instances → campaigns → steps →
  leads → messages (усыновление старых строк без `external_id`, затем вставки) → events →
  contacts → lead_profiles → lh2_schema → sync_runs → отметка ключа → batch.
- Ответ: `{ok, replayed, batch_id, row_counts, rows_written}`; 409 при конфликте ключа.

### 12.5 Самообновление и установка

- `GET ?op=agent.release` → проверка подписи Ed25519, размера и SHA-256 → атомарная замена → перезапуск.
  Любая ошибка не ломает синк.
- Публикация релиза: `sync-agent/deploy.sh` (тесты → `publish_release.py` → R2 `lh2-agent-releases`,
  `agent/current.json` последним).
- macOS: LaunchAgent `dev.ciphercross.lh2-sync`, каждые 1800 с. Windows: задача на аккаунт,
  каждые 30 мин со сдвигом. Linux установщик не поддерживает.
- Установка в два шага: сухой прогон без отправки → подтверждение `ОДОБРЕНО <id>` → живой синк,
  расписание, `auto_update: true`.

---

## 13. Внешние интеграции и переменные окружения

### 13.1 Сводка

| Система | Направление | Код | Зачем |
|---|---|---|---|
| Linked Helper 2 | LH2 → агент → шлюз; обратно только публикация/трекер через CDP | `sync-agent/agent.py`, `_lib/agent/*` | Все кампании, лиды, сообщения |
| Airtable | Чтение (зеркало, статистика, коуч), запись (CSV в DB и Contacts) | `_lib/airtable*.ts`, `companyImport.ts`, `contactImport.ts`, `importStats.ts` | Компании, контакты, импорт |
| Slack | Только исходящие вебхуки | `_lib/slack.ts` | Брифинги, алерты ответов, недельный обзор, алерты публикации |
| Cloudflare R2 | Чтение и подпись; запись релизов только оператором | `_lib/storage/*` | Фото лидов (подпись на 5 мин), релизы агента |
| Anthropic | Исходящие | `chat`, `coach*`, `briefing`, `classify` | AI |
| Resend | Исходящая почта | `_lib/identity/resetMail.ts` | Приглашения и сброс пароля |

### 13.2 Airtable

Три базы с одинаковой структурой (`src/lib/airtableBases.ts`): `web2mob`, `fintech_arabic`,
`healthcare_services`. Таблицы: DB, Companies, Contacts. CSV пишет только в DB и Contacts;
в Companies строки попадают через автоматизации Airtable после одобрения. Зеркало
копирует Companies и Contacts в Neon инкрементально по `LAST_MODIFIED_TIME()`; удаления в
Airtable не отражаются. Коуч берёт компанию живым запросом **только из Web 2 Mob**.

### 13.3 Фото лидов

Приватный бакет, ключи `t/<tenant>/…`, подпись на 5 минут через `leads.photoUrls`. Без
конфигурации или с `NEON_PHOTOS_DEFAULT=disabled` — 503, клиент рисует инициалы. **Новые
фото не приходят:** агент не вызывает `agent.photoUpload`; есть только перенесённые при миграции.

### 13.4 Переменные окружения (сервер, Vercel)

| Переменная | Зачем |
|---|---|
| `NEON_DATABASE_URL`, `_UNPOOLED` | Участники (`app_runtime`) |
| `NEON_AI_DATABASE_URL` | AI, крон, notify (`app_system`) |
| `NEON_MACHINE_DATABASE_URL` | Агент (`app_machine`); без неё машинный API отвечает 503 |
| `IDENTITY_STORE_DATABASE_URL`, `IDENTITY_SESSION_SECRET`, `IDENTITY_BASE_URL` | Better Auth, подпись куки, Origin и ссылки |
| `RESEND_API_KEY`, `RESEND_FROM_IDENTITY` | Почта (опционально) |
| `APP_TENANT_ID` | Тенант деплоя; должен совпадать с `OBJECT_STORAGE_TENANT_ID` |
| `OBJECT_STORAGE_ENDPOINT`, `_BUCKET`, `_REGION`, `_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY`, `_TENANT_ID`, `NEON_PHOTOS_DEFAULT` | Фото |
| `AGENT_RELEASE_ENDPOINT`, `_BUCKET`, `_REGION`, `_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY` | Канал релизов (только чтение) |
| `ANTHROPIC_API_KEY` | Весь AI |
| `CRON_SECRET`, `NOTIFY_SECRET`, `MCP_SECRET` | Машинные вызовы |
| `AIRTABLE_TOKEN`, `AIRTABLE_BASE_ID`, `AIRTABLE_FINTECH_ARABIC_BASE_ID`, `AIRTABLE_HEALTHCARE_SERVICES_BASE_ID` | Airtable; без ID базы отключается только она |
| `SLACK_WEBHOOK_URL`, `SLACK_REPLIES_WEBHOOK_URL`, `DASHBOARD_URL` | Slack и ссылки в алертах |

Браузеру переменные не нужны (`VITE_AUTH_PATH=identity` требует контракт тенанта, но код его не читает).
Полный список — `frontend/.env.example`.

### 13.5 MCP для разработчика

`.mcp.json` в корне подключает Claude Code к `/api/mcp` с токеном из
`LINKEDIN_DASHBOARD_MCP_SECRET`. Это самый быстрый способ посмотреть живые данные
(`run_sql`, `campaign_overview`, `list_replies` и т. д.) без UI.

### 13.6 `ops/` — операции с тенантами

CLI `lh2-ops` и MCP владельца (STDIO) создают и обслуживают тенантов по контракту
`docs/platform-ops/operations-contract-v1.md`: `preflight → plan → одобрение владельца →
apply/resume → verify`. Реестр — SQLite в macOS-профиле, секреты — Keychain. Физическое
удаление и down-миграции только вручную. Фронтенда это не касается, кроме одного: новый UI
не должен обходить этот путь для операций с тенантами.

---

## 14. Текущий фронтенд: экран → данные

Это перечень возможностей, которые новый фронтенд должен сохранить (или сознательно убрать).

| Маршрут | Экран | Чтения | Записи |
|---|---|---|---|
| `#/` | Overview | `overview.systemTotals`, `.performance`, `.accountCampaigns`, `.leadUploads`, `campaign.preview` | — |
| `#/account/:id` | Аккаунт | снапшот `account` | — |
| `#/campaign/:id` (`?tab=leads|performance|sequence`, `?cmp=`) | Кампания | снапшот `campaign` | `save_campaign_context` |
| `#/leads` | Лиды | `leads.searchPage`, `countries.funnel`, `coaching.digests` | `set_stage`, `classify?mode=demographics`, `coach digest`, CSV-выгрузка в браузере |
| `#/pipeline` | Канбан CRM | снапшот `pipeline` | `set_stage`, `assign` |
| `#/follow-ups` | Очередь follow-up | снапшот `follow-ups` | через ящик |
| `#/replies` | Разметка ответов | `replies.*` | `save_reply_review`, `set_reply_workflow`, `conversation_import` |
| `#/sentiment-analysis` | Аналитика разметки | `replies.analytics` | — |
| `#/review` | Когортный обзор | снапшот `review` | `review-digest` |
| `#/companies`, `#/companies/:base/:recordId` | Компании и страны | `companies.*`, `countries.funnel`, `leads.searchPage` | `airtable.sync`, `company.link` |
| `#/sequences`, `#/sequences/:id` | Секвенции | `sequences.hub`, `list_sequences`, `get_sequence`, публикации | все действия секвенций |
| `#/chat` | AI-копилот | `/api/chat` | — |
| `#/playbook` | Playbook + Our company | `coach.playbook`, `ourCompany.get` | сохранение, `ourCompany.save/fetch` |
| `#/coach-training` | Обучение коуча | `training.*` | `training.*` |
| `#/searches` | Сохранённые поиски | снапшот `searches` | `save_search`, `delete_search` |
| `#/team` | Команда | `team.roster` | `admin.invite`, `admin.setRole`, `admin.setActive` |
| `#/csv-import` | CSV-импорт (админ) | — | все CSV-действия, `import_stats` |
| `#/health` | Здоровье синков | снапшот `health`, `list_sequence_publish_targets` | `set_instance_config`, ручной брифинг |
| `#/icp`, `#/hypotheses` | Наследие, вне навигации | снапшоты `icp`, `hypotheses` | ICP и гипотезы |
| `#/neon-activity` | Диагностика | старый путь без `op` | — |

**Общий ящик переписки** (`ConversationDrawer`) открывается почти отовсюду и сам грузит
`replies.capabilities`, тред (`replies.thread` или `messages.thread`), `companies.leadLink`,
follow-up, заметки, контекст коуча; пишет стадию, назначение, пол, заметки, follow-up,
разметку, импорт/правку/удаление ручных сообщений, вызывает коуча.

Глобально: меню разделов, ⌘K (инстансы и кампании из bootstrap), значок «синхронизировано N назад»
(худший `last_sync_at`), баннер ошибки с повтором.

---

## 15. Контракты, которые обязан соблюдать клиент

| Где | Поля | Поведение при конфликте |
|---|---|---|
| Follow-up | `expected_revision`, `mutation_id` (uuid) | 409 `{error, state}` → взять `state`, перерисовать |
| Разметка ответа | `mutation_id`, `expected_review_revision`; в workflow `expected_revision` + `observed_inbound_revision` | 409 `{current}`; повтор того же `mutation_id` идемпотентен; `needs_action_confirmation` — спросить пользователя |
| Секвенции | `expected_revision` | 409 `{sequence:current}` |
| Публикация секвенции | `idempotency_key` | повтор → 200 `replay:true` |
| Промпт коуча | `expected_revision` | 409 `STALE_REVISION` |
| Активация разметки | `mutation_id` | вызывать до `complete:true` |
| Airtable-синк | — | повторять, пока `done:false` |
| Брифинг (ручной) | `full`, `send_slack` | без `full` двигает одну стадию |
| Чтения | `cursor` | курсор привязан к области запроса |
| Фото | — | URL живёт 5 мин; 503 → инициалы |
| Ключ ноутбука | — | токен виден один раз |

Плюс: все POST в `/api/identity` требуют правильный `Origin`; сессия — только кука
(заголовок `Authorization` из браузера игнорируется).

---

## 16. Известные проблемы, расхождения, мёртвый код

Проверено по коду; в рантайме не воспроизводилось.

**Баги**

1. **Дайджест коуча падает при сохранении.** `coach.digestUpsert`
   (`frontend/api/_lib/data/operations/aiWrites.ts:449`) обновляет `prompt_version_id`, а в
   таблице `coaching_digest` такой колонки нет (`001_portable_business_baseline.sql:113`).
   Перед ошибкой успевает пройти до 25 вызовов Sonnet. Кнопка на `#/leads`.
2. **`publish-probe` агента шлёт `agent.publishProbe`**, а сервер знает только
   `agent.publishCompatibility` (`sync-agent/agent.py:791` против `machineOps.ts:42`) → 400,
   ошибка проглатывается.
3. **`maintenance.pruneSessions` через `CRON_SECRET` недостижим:** обработчик сначала требует сессию.

**Безопасность и права**

4. Админские правила для playbook, ICP, поисков, конфига инстанса, пола и контекста кампании —
   только в TypeScript; RLS разрешает любому активному участнику.
5. Любой держатель `MCP_SECRET` может писать `saved_searches` под `app_system`, автор не пишется.
6. `ingest_url`/`notify_url` меняются удалённо — токен ноутбука может уйти на чужой хост.
7. Активные участники могут читать `agent_credential.secret_hash`.

**Устаревшие данные и процессы**

8. Новые фото лидов не синхронизируются.
9. Незавершённый брифинг никто не доделывает.
10. Коуч берёт компанию только из Web 2 Mob; дайджест не передаёт `campaign_id` → без ICP.
11. Изменение playbook/ICP не сбрасывает кеш советов коуча.

**Нагрузка и UX в текущем SPA**

12. Ящик грузит тред дважды (`messages.thread`, затем `replies.thread`) и при каждом открытии заново запрашивает capabilities.
13. AuthContext раз в минуту перечитывает `team.roster`.
14. Снапшоты не кешируются между маршрутами; уход со страницы стирает её данные.
15. Bootstrap не обновляется во вкладке; метрики в нём нули.
16. На `/replies` `data.leads` всегда пуст (снапшота нет) — карточка лида собирается из полей inbox.
17. CSV-выгрузка лидов листает `leads.searchPage` по 1000 строк.
18. Пользователь в `pipeline`, `import` и `playbook` резолвится дважды за запрос.

**Документация расходится с кодом**

19. Комментарий в `frontend/api/_lib/data/neonConfig.ts:37` говорит, что `NEON_MACHINE_DATABASE_URL`
    «нигде не задан», хотя это единственный транспорт агента. Скорее всего, комментарий устарел **[не проверено]**.
20. `docs/tenant-onboarding/uitop-notebook-setup-ru.md` закрепляет релиз 1.15.1, а установщик — 1.31.0.
21. `specs/2026-09-14-auto-conversation-sync.md` называет трекер не реализованным; в агенте он есть,
    выключен по умолчанию.

**Мёртвый код**

22. Чтения из §5.2, снапшоты `replies` и `sentiment-analysis`, `fetchNeonDashboard`,
    `fetchNeonOverviewSummary`, `DashboardData.activity`, `lib/overviewAnalytics.ts`,
    `lib/sequenceHub.ts`, `lib/conversationPaging.ts`, `lib/utils.ts`, ветка `/api/classify`
    без режима (возвращает «disabled»), действия управления командой в `/api/pipeline` (410).

---

## 17. Выводы для пересборки

Это наблюдения, а не план; решения за владельцем.

1. **Бэкенд можно не трогать для первой версии нового UI.** Все возможности уже доступны через
   `/api/activity-daily` (чтения) и пять POST-функций. Лимит в 12 функций — жёсткое ограничение:
   новые серверные операции добавляются как `op`/`action` в существующие файлы.
2. **Определиться с одним источником метрик.** Сейчас воронка считается в четырёх местах, а
   половина экранов пересчитывает её в браузере. Варианты: перевести Account, Campaign и Review
   на серверные агрегаты по образцу `overview.*`, или оставить `leads.ts` как единственный клиентский движок.
3. **Заменить модель «снапшот заменяет всё»** на кеш запросов по ключу (например, TanStack Query):
   данные переживают навигацию, ящик и списки делят кеш, bootstrap обновляется.
4. **Пересечения экранов.** Один и тот же набор «лиды + ответы» показывают Leads, Replies,
   Pipeline, Follow-ups, вкладка кампании, CompanyDetail, превью Overview. Аналитика разнесена
   по Overview, Review, Sentiment, Account/Campaign и Countries с разными выборами дат.
   Это главный кандидат на упрощение навигации.
5. **Невидимые сейчас данные, которые можно показать:** брифинги (`briefings` — только Slack),
   ключи ноутбуков и их `last_used_at`, `sync_runs` с ошибками и `partial`, `lh2_schema_reports`,
   результативность шагов (`step_attribution_performance`), статус зеркала Airtable
   (`airtable_sync_state`), алерты совместимости публикации.
6. **Сохранить контракты §15** — без них сломаются конкурентные правки разметки и follow-up.
7. **Не забыть ограничения UI-стандарта** (`docs/ui-standard.md`, `npm run ui:inventory`): одна
   светлая тема, только ПК, только английский, примитивы из `src/ui/`. Если новый фронтенд меняет
   эти правила, стандарт и проверку нужно обновить вместе с ним.

---

## 18. Локальный запуск и проверки

Из `frontend/`:

```bash
npm run dev            # только SPA, без /api
vercel dev             # SPA + /api, нужны серверные переменные
npm run build          # проверка типов SPA + сборка
npm run typecheck:api  # проверка типов frontend/api
npm test               # vitest без БД и сети
npm run test:neon      # тесты на живой Neon
npm run ui:inventory   # проверка UI-стандарта
```

Схема: `node postgres/tests/portable_migration_ledger_static_assertions.mjs`.
Агент: `python3 agent.py inspect`, `python3 agent.py sync --dry-run`, транспортные тесты
`sync-agent/.venv/bin/python3 sync-agent/tests/test_ingest_transport.py`.

### Где читать код дальше

| Тема | Файлы |
|---|---|
| Все чтения | `frontend/api/activity-daily.ts`, `_lib/data/operations/{index,dashboard,routeSnapshots,leads,companies,replyReviews}.ts` |
| Записи | `frontend/api/{pipeline,import,playbook}.ts`, `_lib/{neonWrites,neonLibraryWrites,neonReplyReviewWrites}.ts` |
| Авторизация | `_lib/auth.ts`, `_lib/identity/{session,application,origin}.ts`, `_lib/data/neon.ts` |
| Агент и шлюз | `sync-agent/agent.py`, `_lib/agent/{ingest,machineAuth,machineOps}.ts`, `_lib/data/operations/agentIngest.ts` |
| AI | `_lib/{core,tools,aiContext,coachCore,coachTraining,coachContext}.ts`, `briefing.ts` |
| Схема | `postgres/tenant-baseline/v1/*.sql`, `ledger.manifest.json` |
| Клиент | `frontend/src/lib/{DataContext.tsx,AuthContext.tsx,dashboardReads.ts,leads.ts,navigation.ts}`, `frontend/src/App.tsx` |
