# Контракт четырёх тактов Sputnik

## 0. Независимые режимы — изменение от 2 декабря 2026 года

Пользователь отменил общность состояния каталога и ИИ-помощника. Этот раздел заменяет прежние требования синхронизации, общего CAS и общего лимита метаданных между режимами, включая раздел 10 ниже. Внутри помощника формы, чат, план, выдача и подготовка продолжают использовать единое предметное состояние.

| Граница | Каталог | ИИ-помощник |
| --- | --- | --- |
| Persisted состояние | `sessions.catalog_workspace`, `catalog_context` | `sessions.workspace.guided`, `context`, `messages` |
| CAS | `catalog_revision` | `workspace_revision`, дополнительно chat `revision` |
| Поколение сброса | `catalog_reset_generation` | `guided_reset_generation` |
| Чтение | `GET /api/workspace` | `GET /api/guided` |
| Сброс | `POST /api/workspace/reset` с `{revision,mode:"catalog"}` | `POST /api/guided/reset` с `{revision}` |
| Метаданные | 24 выполнения × 200 записей, 64 выбранных файла | 24 выполнения × 200 записей, 64 выбранных файла |

Обновления, поиск, выбор, удаление и сброс одного режима не меняют persisted-состояние, revision, диалог или локальные черновики другого. Каталожное выполнение не становится `legacy-files` в помощнике при последующих чтениях. Автоматического обратного переноса также нет. Из каталога убрана команда объяснения выдачи через помощника; старый совместимый вызов помощника не читает каталожный кэш как своё evidence.

Сессионные AI-квоты, consent, авторизация, TTL и инфраструктура подготовки общие. Новые пределы метаданных на режим допускают суммарно до 48 выполнений и 128 файлов в сессии; это явное изменение прежнего общего предела 24/64. Общие ограничения двух активных подготовок, сетевого/временного/дискового бюджета не увеличиваются.

`storage.migrate_mode_states(db)` выполняется при инициализации под блокировкой. `catalog_workspace IS NULL` означает ещё не разделённую старую сессию. Из неё однократно сохраняются каталог и прежнее эффективное представление помощника; оригинальные исторические записи остаются в архиве. Обе ревизии увеличиваются относительно прежней общей revision, чтобы поздние обращения старых вкладок не получили право записать старый снимок. Новая сессия сразу имеет `catalog_workspace={}` и не проходит этот импорт. Повторный запуск миграции ничего не копирует.

Каждый reset возвращает новое собственное `reset_generation`. UI удаляет dirty drafts и transient-представления только этого режима, прекращает его polling/геопоиск и отбрасывает поздние ответы по клиентскому поколению. Серверный CAS/поколение не разрешают позднему provider/model completion восстановить сброшенную задачу. Фактический расход уже начатого модельного вызова учитывается даже если его ответ отброшен.

Неоднозначный вызов старой вкладки `POST /api/workspace/reset` без `mode:"catalog"` получает 409 `mode_scope_required` без мутации, даже если числовая revision случайно совпала. `POST /api/assistant/reset` остаётся очисткой только диалога помощника; общий полный сброс двух режимов в UI не предлагается. Подготовленные временные файлы старой задачи живут до прежнего TTL; reset снимает связь с текущим пакетом, не подменяет операцию удаления архива.

Ниже — исторический контракт первой реализации. Где он описывает перенос каталога в помощника или общий CAS/лимит между режимами, применяется раздел 0 выше.

Версия 1, 1 декабря 2026 года. Нормативный интерфейс заданий 01–06 и приёмки 07. Проверенная основа — рабочее дерево baseline `2026-12-01.1` поверх `fe0e4e0`, а не checkout этого коммита. Документ задаёт согласованные интерфейсы интегрированного кода; их описание не означает завершённую техническую приёмку. Изменения интерфейсов согласуются с координатором и отражаются здесь до изменения потребителей.

## 1. Сохранённая основа и границы

Сохраняются существующие `search_query.normalize_search`, `search_params`, `clean_geometry`, `circle`, `overlap`, `app.search`, `item_for`, `scene_detail`, `sign_asset`, `scene_file_sizes`, `storage` и публичный каталог. `normalize_search(...)["id"]` остаётся fingerprint фактических условий, а не идентификатором выполнения. Проверки активного продукта и обязательный фильтр SO₂ действуют и при повторном разрешении файла исполнителем.

Активны ровно 11 продуктов MPC из baseline. SRTM и NASA не входят в новые операции и рекомендации. Старые сведения о них сохраняются. Новые поставщики, архив исходников, индексы, мозаики, регуляризация, численные пересчёты и произвольный код не добавляются. Единственное новое преобразование — пространственная выборка.

Формы и чат вызывают одну Python-операцию `guided.command`, а не собственные HTTP-запросы к серверу. Получение оригинала через прежний каталог сохраняется. Паспорт JSON и физический ZIP имеют разные названия и URL.

## 2. Хранение и ревизии

Агент 01 добавляет `workspace.guided` в существующий JSONB `sessions.workspace`. Старые ключи `runs`, `materials`, `decision` не удаляются. Предметная ревизия всего workspace — существующий `sessions.workspace_revision`. Любая запись guided или старого каталожного workspace использует один CAS по этому столбцу. `sessions.revision` остаётся ревизией чата/старого контекста и механизмом резервирования LLM; это не предметная revision.

Чтение возвращает `state.revision=workspace_revision`. Каждая изменяющая предметная команда содержит целое `revision`; сравнение выполняется атомарно непосредственно перед записью. Несовпадение — HTTP 409, без изменений, включая выбор и запуск. UI обновляет state и показывает конфликт; не повторяет устаревшую редакцию автоматически. CAS необходим и для старых `/api/workspace/context` и `/api/assistant/context`; их вызывающие клиенты передают `revision` предметного workspace. Блокировка `busy_until` сама по себе не заменяет CAS и не запрещает независимое редактирование формы во время ответа модели.

История сообщений хранится отдельно. Очистка сообщений не очищает guided. Модель читает `base_revision`, проверяет её перед каждой мутацией. Поздний ответ может сохраниться в истории с `stale: true`, но не применяется.

Показанные изменения контекста применяются командой `context.proposal.apply` с `args:{id}` и текущей предметной `revision`; содержание берётся сервером из истории. `state.context_proposals` возвращает `{id,status,refreshable}`, где `status` — `pending|applied|stale`. Применение участка или интервала сохраняет доступность независимых предложений из того же ответа. Маркеры применения и допустимые переходы ревизии записываются атомарно вместе с предметным изменением. Любая посторонняя запись прекращает этот переход; повторное применение, конфликтующие изменения и старые клиентские ревизии отклоняются.

Для старого заблокированного предложения добавления участка/интервала без id допустима отдельная команда `context.proposal.refresh` с `{id}` и текущей ревизией. Сервер заново проверяет данные и отсутствие одноимённой записи, не добавляя объект. Интерфейс затем требует отдельного нажатия «Применить это изменение». Изменения существующих записей автоматически не восстанавливаются. Сброс задачи очищает предложения и маркеры; предложение планировщика `proposal.apply` сохраняет прежний контракт.

Пакет — неизменяемый снимок выбора. Его фоновый прогресс хранится отдельно в PostgreSQL, имеет `job_revision` и не увеличивает workspace_revision на каждый блок чтения. Ссылка `package_id` устанавливается предметной командой через CAS. Изменение выбора помечает связь с пакетом устаревшей, но не удаляет ранее готовый результат до его TTL. GET состояния может подмешивать актуальный прогресс по package_id.

## 3. Схема состояния

Все даты — ISO `YYYY-MM-DD`; моменты — UTC ISO 8601. Id — серверные непредсказуемые строки до 60 символов `[A-Za-z0-9_-]`; импортированные стабильные id допускаются после валидации. Имена не уникальны и не служат ключами. В JSON нет подписанных SAS-URL, токенов или локальных путей.

```json
{
  "schema_version": 1,
  "revision": 0,
  "goal": "Сравнить растительный покров",
  "step": "context",
  "areas": [],
  "intervals": [],
  "plans": [],
  "runs": [],
  "selections": [],
  "proposals": [],
  "products": [],
  "package_id": null,
  "package_stale": false,
  "package": null,
  "limits": {"areas": 8, "intervals": 24, "plans": 24, "runs": 24, "items_per_run": 200, "files": 64},
  "expires": "2026-12-02T00:00:00+00:00"
}
```

`step`: `context|plan|results|delivery`. Смена такта не означает запуск поиска. `limits.intervals=24` — новый явный предел независимых именованных интервалов; остальные прежние лимиты сохраняются. 64 — лимит конкретных файлов в составе выбранных сцен и старых материалов вместе, а не 64 сцены. Групповая атомарная выборка проверяет бюджет до записи. Лимит выполняемых/сохранённых runs — 24: при заполнении новый run отклоняется с объяснением, история выбранного не вытесняется. Пользователь может явно удалить неиспользуемое выполнение.

`state.products` — серверная проекция активных продуктов для формы конкретного плана: массив `{id,name,provider,collection,profiles,capabilities,date_query,observation_interval,available_years}`. `profiles=planning.profiles_for(id)`, capabilities — результат одноимённой функции; date_query/observation_interval и доступные годы берутся из общих знаний. Для неприменимых полей используются null/пустой массив. Клиент не хранит отдельный перечень продуктов, профилей или временных правил. Исторический отключённый продукт не добавляется в этот список кандидатов.

### Участок

```json
{"id":"a1","name":"Участок А","bbox":[132.79,43.69,132.80,43.70],
 "geometry":{"type":"Polygon","coordinates":[[[132.79,43.69],[132.80,43.69],[132.80,43.70],[132.79,43.70],[132.79,43.69]]]},
 "crs":"EPSG:4326","coordinate_source":{"kind":"user","label":"Введены координаты"}}
```

Сервер принимает bbox или Polygon, вычисляет согласованные bbox/geometry. Если переданы оба, они должны описывать одну область; сервер не доверяет несовместимому bbox. Переиспользуется текущая поддержка прямоугольника, геодезического круга и Polygon с одним кольцом до 150 вершин. Нет отверстий и MultiPolygon. CRS ввода/обмена только EPSG:4326; порядок lon, lat. Пересечение антимеридиана обрабатывается существующими правилами; профиль подготовки может честно отклонить геометрию, которую его обрезчик ещё не поддерживает. Источник: `user|gazetteer|geocoder|legacy`; object_ref должен разрешаться в сессии, координаты модели без происхождения не принимаются автоматически. Панорамирование карты — локальное действие, не `area.upsert`.

### Именованный интервал

```json
{"id":"t1","name":"Первый сезон","start":"2021-06-01","end":"2021-08-31"}
```

Нет ролей «до/после». Интервалы независимы от участков; необходимые связи существуют только в строках плана. Исключения видны пользователю как отдельные строки, а не скрытые фильтры.

### Строка плана

```json
{"id":"p1","name":"Участок А · Первый сезон · Sentinel-2","area_id":"a1","interval_id":"t1",
 "product":"sentinel-2","provider":"mpc","collection":"sentinel-2-l2a",
 "profile_id":"vegetation","profile_version":"1","role":"Сравнение растительного покрова",
 "reason":"Красный и ближний ИК, маска классов сцены",
 "limitations":["Облака и тени над участком ещё не проверены"],"unknowns":[],"sources":[],
 "date_query":"required","observation_interval":null,"release_year":null,
 "enabled":true,"stale":false,"query_fingerprint":null}
```

`profile_id/profile_version` — ключ исполняемого профиля агента 02, не asset key. Provider/collection, date_query и historical interval берутся сервером из KNOWLEDGE. `unknowns` — массив объектов `{code,question,blocking}`. Заблокированная строка не запускается. Неизвестный метод не заменяется RGB. Обоснование и sources — данные знаний; рекомендации модели отмечаются `origin:"model"`, правила — `origin:"rules"`, ручной план — `origin:"user"`.

Для `date_query:none` `interval_id=null`, `start/end` фактического запроса пусты. Историческая опора хранится отдельно. Copernicus/ALOS/3DEP/JRC не клонируются для каждого оптического периода. WorldCover требует явного доступного года 2020/2021 (`release_year`) и допускает `interval_id=null`: нормализованные даты охватывают выбранный год, а именованный интервал наблюдений не обязателен. Однозначно названный в задаче 2020 либо 2021 даёт предложение годовой карты по участку без оптического интервала. Отсутствующий, неоднозначный или недоступный год даёт блокирующее уточнение `release_year_required`, а не `interval_required`; произвольный месяц не выдаётся за наблюдение карты. MODIS использует запрошенный интервал для поиска; фактическое `start_date/end_date` сцены описывает восьмисуточный композит. JRC — историческая сводка 1984–2020, ALOS — DSM по наблюдениям 2006–2011, не съёмка в день STAC. Для 3DEP планировщик проверяет регион США и объясняет неизвестную исходную эпоху.

### Фактический запрос и выполнение

Query — результат `normalize_search(search_params(...))`: прежние `product,provider,collection,bbox,geometry,start,end,filters,id,outside_archive`. `id` одновременно query_fingerprint. Имена участка/интервала/плана и профиль каналов не меняют id запроса наблюдений. Не менять алгоритм fingerprint ради нового UI.

Run имеет отдельный `id`, `plan_id`, `plan_name` (снимок имени), `query`, `profile_id`, `profile_version`, `area` и `interval` (снимки), `started_at`, `checked_at`, `status`, `items`, `next`, `pages`, `limited`, `error`, `knowledge_version`. `status`: `running|ready|empty|partial|error`. Каждое выполнение сохраняет неизменяемые условия и происхождение; продолжение страницы дополняет только его items/pages. Повтор создаёт новый run id даже при том же query.id. Ошибка следующей страницы сохраняет уже полученные items и `next`; нулевая геометрическая выдача с `next` не обозначается исчерпанной. Дедупликация items внутри run по item.id, максимум 200.

### Выбор сцены

Selection: `id,run_id,plan_id,plan_name,item_id,product,query,area,interval,profile_id,profile_version,role,files,selected_at,knowledge_version`. Query/area/interval/profile/files — сохранённые снимки. В items/selection сохраняются `date,start_date,end_date` и временная семантика. `files` — серверный результат `planning.expand_scene`, а не присланные браузером href. Ключ повторного выбора — `(run_id,item_id,profile_id,profile_version)`; повтор идемпотентен. Один и тот же оригинал в разных runs имеет разные ссылки происхождения, но один physical source key при упаковке. Отсутствие обязательного ресурса отвергает весь выбор с `missing_assets`, без частичного «полного» набора. Дополнительные отсутствующие ресурсы показываются как warnings, если профиль явно объявляет их optional.

Удаление/правка участка, интервала или плана не удаляет runs/selections и не подменяет их снимки. Старый выбор имеет признак `historical` в представлении. Отключённый продукт из истории можно прочесть/экспортировать; новый поиск, повторное разрешение/подготовка отклоняются.

## 4. Python и HTTP

Агент 01 создаёт `guided.py`:

```python
def read(session): ...                    # state dict; migration projection allowed
def command(session, body, services): ... # response dict; raises search_query.ApiError
```

`services` — dict серверных callable: `search(params)` = app.search; `detail(params)` = обёртка item_for/scene_detail; `item(params)` = app.item_for (возвращает item,source); `sizes(item)` = app.scene_file_sizes. Планировщик и пакетный модуль импортируются лениво в адаптерах/command, не через импорт app из module scope. Дополнительные сервисы передаются явными ключами, без нового собственного HTTP-клиента.

Новые маршруты:

| Метод/путь | Назначение |
| --- | --- |
| GET `/api/guided` | Создать/прочесть ту же cookie-сессию и вернуть `{state,events:[]}` |
| POST `/api/guided/command` | Общий конверт команды ниже |
| GET `/api/guided/package?id=...` | Проверенный по сессии статус job без мутации revision |
| GET `/api/guided/package/download?id=...` | Поток настоящего ZIP, 409 до готовности, 410 после истечения |

Старые каталожные `/api/workspace*`, `/api/search`, `/api/item`, `/api/download`, `/api/file-sizes`, `/api/assistant*`, OAuth и телеметрия сохраняются. Preview/TileJSON остаются проверенными внешними URL из scene_detail; собственные маршруты с такими именами baseline не предоставляет. Новые маршруты используют существующие Origin/JSON/session проверки и ошибки. HttpOnly cookie с прежними сроками; чужой id даёт 404, без раскрытия его существования. Ответы не содержат локальный путь и SAS. Долгое получение/обрезка не выполняются в Gunicorn.

```json
{"command":"area.upsert","revision":4,"args":{"area":{"name":"Участок А","bbox":[132,43,133,44]}},"source":"ui"}
```

Успех: `{state,events,result}`; для read-only команд `state` актуален, revision не меняется. UI использует `state`, не сливает произвольные поля result в store. `source` = `ui|assistant|legacy`, назначается сервером для assistant, не является авторизацией. Ошибка: `{error:"читаемый текст",code:"revision_conflict",details:{...}}`; прежнее поле error остаётся строкой. Коды: `invalid_arguments` 400, `missing_assets` 422, `unsupported_operation` 422, `not_found` 404, `revision_conflict`/`stale_proposal` 409, `limit_exceeded` 429, `source_error` 502, `not_configured` 503, `expired` 410. В revision conflict возвращается текущая revision; refresh отдельным GET. 01 может расширить ApiError необязательными code/details с сохранением старого конструктора.

### Команды и args

| command | args | Эффект/result |
| --- | --- | --- |
| `state.read` | `{}` | read-only, state |
| `context.update` | `{goal}` | Только цель, не полная замена |
| `area.upsert` | `{area:{id?,name,bbox? ,geometry?,coordinate_source?}}` | Добавить/обновить один участок, result.id |
| `area.remove` | `{id}` | Удалить участок нового плана, исторические снимки оставить |
| `interval.upsert` | `{interval:{id?,name,start,end}}` | Один интервал |
| `interval.remove` | `{id}` | Новый план: связанные строки stale/blocked, история сохраняется |
| `step.set` | `{step}` | Сохранить такт |
| `plan.propose` | `{intent?:planning.INTENTS id,area_ids?:[],interval_ids?:[],products?:[]}` | Сохранить предложение планировщика; result.proposal; свободная цель уже в state.goal |
| `proposal.apply` | `{id}` | Применить показанное предложение, только при совпадении base_revision |
| `plan.upsert` | `{plan:{id?,name,area_id,interval_id?,product,profile_id,profile_version?,release_year?,role?}}` либо `{plan:{id,name}}` | Полная строка либо переименование существующей; name-only сохраняет остальные поля |
| `plan.remove` | `{id}` | Удалить только строку нового плана |
| `search.run` | `{plan_ids:[...]}` | Новые runs, result.run_ids; по одному запросу/странице на строку |
| `search.more` | `{run_id}` | Сервер использует сохранённый next; token от клиента не нужен |
| `search.retry` | `{run_id}` | Новый run с прежними снимками, result.run_ids |
| `run.remove` | `{id}` | Только невыбранное выполнение, явное освобождение лимита |
| `scene.detail` | `{run_id,item_id}` | read-only, result.detail через существующий источник |
| `scene.focus` | `{run_id,item_id}` | presentation event, без изменения предметной revision |
| `area.show` | `{id}` | presentation event для модальной карты |
| `scene.select` | `{run_id,item_id,role?}` | Атомарно расширить серверный профиль, сохранить selection |
| `scene.remove` | `{id}` | Удалить selection по его id |
| `package.estimate` | `{mode:"crop" или "original"}` | Проверить состав/возможности, result.estimate; хранить последний снимок оценки |
| `package.prepare` | `{mode:"crop" или "original"}` | Зафиксировать immutable manifest, поставить job, result.package_id |
| `package.retry` | `{id}` | Повтор только неудачных частей, готовые не теряются |
| `package.status` | `{id?}` | read-only; текущий или указанный принадлежащий сессии job |

`plan.propose` увеличивает revision, потому что сохраняет предложение, но не меняет принятый план. Proposal содержит `id,base_revision,created_at,origin,summary,changes,plans,unknowns`; base_revision равна revision после записи предложения. Следующая предметная мутация делает его устаревшим. `changes` содержит видимые участки/даты/продукты и последствия. `proposal.apply` применяет именно эти данные после повторной серверной проверки. Пользовательская конкретная команда `plan.upsert` не требует proposal/apply. Модельный source сам по себе не даёт разрешения: 06 различает прямо запрошенное действие и своё предложение.

Частичный `plan.upsert` с ровно `{id,name}` использует общий `guided.clean_plan`: копирует существующую запись и меняет только имя, сохраняя порядок, stale/origin/unknowns, связи, профиль, основания и временную семантику. Переименование не переоценивает научные условия и не легализует устаревший план. Неполные `{id}` или `{name}` не являются таким переименованием.

Поиск: максимум 2 одновременных обращения поставщику на группу, максимум 6 plan_ids в одной команде; остальные запускаются следующей явной группой. Вводится запись running до I/O с CAS; завершение обновляет только зарезервированные run id под транзакционной блокировкой актуального workspace, не перезаписывает новый context/selection и не возвращает клиенту старый снимок. Ошибки отдельных поисков — run.error, а не уничтожение всей группы. Поиск остаётся ограниченным HTTP-вызовом метаданных существующего app.search, не подготовкой растров.

## 5. Интерфейс планировщика 02

`planning.py` экспортирует:

```python
def recommend(context, *, intent=None, area_ids=None, interval_ids=None, products=None): ...
def get_profile(product, profile_id, version=None): ...
def profiles_for(product): ...
def expand_scene(product, profile_id, detail, *, version=None): ...
def capabilities(product): ...
```

context имеет `goal,areas,intervals,plans`; recommend не пишет БД и не вызывает LLM/HTTP. Возвращает `{origin:"rules",summary,plans,unknowns,limitations}`. `plans` соответствуют схеме выше без серверных id. Это кандидат на применение, не автоматический запуск. При неоднозначной цели — blocking unknowns и объяснимые варианты, без произвольного массового произведения.

get_profile возвращает `{id,version,product,role,reason,required,optional,limitations,sources}`. Элемент required/optional: `{semantic,asset_keys,band_indices,resolution,units,mask,conditions}`. asset_keys — допустимые варианты по сенсору, а не требование наличия каждого варианта. `band_indices` — 1-based индексы внутри ASTER asset, информационное описание требуемых каналов. Физический subset сохраняет все полосы этого исходного asset: извлечение/пересборка полос не добавляется скрытым преобразованием.

`profiles_for(product)` возвращает массив актуальных профилей того же формата, что get_profile, для выбора объяснимой строки плана без ручного подбора каналов. Проверка неизвестного/отключённого product общая с get_profile.

expand_scene получает серверный scene_detail с files/metadata и возвращает `{complete,files,missing,warnings,profile}`. File: `{asset,title,media,semantic,band_indices,size,size_basis,checked_at}`. size_basis `stac|head|unknown`; None допустим. Отсутствие обязательного SO₂/QA/геолокационного ресурса или канала — complete false. Профиль NetCDF может иметь один физический data asset с несколькими переменными/группами. Существующий detail не отдаёт href; исполнитель разрешает оригинальные asset keys заново через item_for.

capabilities возвращает `{search,preview,original,crop,crop_handler,limitations}`. search/original — bool; preview — `scene_dependent|none`; crop — `supported|not_implemented|unsupported`; crop_handler `cog|s5p_netcdf|null`. crop supported разрешается реестром численно принятых профилей; одно наличие COG у поставщика не включает его автоматически. Новые источники не подключаются. UI читает эти поля и не предполагает одинаковые возможности всех 11 продуктов.

Источником runtime capabilities служит `preparation_handlers.accepted_profiles()`: COG включён для всех десяти растровых продуктов — `sentinel-2`, `landsat`, `aster`, `copernicus-dem`, `sentinel-1`, `alos-dem`, `usgs-3dep`, `esa-worldcover`, `jrc-gsw`, `modis-lst`; отдельный `s5p_netcdf` включён для `sentinel-5p-so2`. Числовая приёмка профилей разрешает обработчик с ограничениями входа, а не любую сцену/кодировку продукта. COG требует неповёрнутую north-up сетку с CRS, однородный dtype полос и одинаковые маски полос, Polygon без отверстий и без перехода антимеридиана. NetCDF требует однозначную стандартную геолокацию `time/scanline/ground_pixel`; необычные типы/кодировки могут быть отклонены. Ограничения проверяются до объявления готового файла; оригинальный путь сохраняется. Реестр не заменяет независимую приёмку всего сервиса.

## 6. Пакет, исполнитель и обработчики 05/05b

`package_service.py` экспортирует `estimate(session,state,args,services)`, `prepare(session,state,args,services)`, `status(session,args)`, `retry(session,args,services)`; результаты JSON-совместимы. `prepare` только валидирует и сохраняет задание, не скачивает. 01 оборачивает их в command/CAS и HTTP. `prepare` и `retry` используют переданную открытую транзакцию `services["db"]`: вставка/изменение задания и запись workspace/CAS коммитятся либо откатываются вместе; модуль пакета не делает самостоятельный commit. Агент 05 согласует необходимый SQL с владельцем storage; DDL добавляет 01. Один процесс `python preparation_worker.py` читает ту же PostgreSQL и общий временный том. Redis/Celery не нужны.

Таблица `preparation_jobs` (DDL владельца 01): `id text primary key,session_id text not null,created timestamptz,expires timestamptz,status text,job_revision integer,manifest jsonb,result jsonb,lease_until timestamptz,error text`. Состав manifest неизменяем. Захват через транзакцию и `FOR UPDATE SKIP LOCKED`; lease, heartbeat, bounded retry после падения. Проверка принадлежности и TTL на каждом чтении/скачивании. Временный каталог определяется сервером по job id; пользователь не задаёт путь. Очистка удаляет только каталог внутри configured temporary root после проверки абсолютного пути.

Job status: `queued|running|ready|partial|error|expired`; часть: `queued|running|ready|empty|error|unsupported`. Успех всех требуемых частей → ready, часть с ошибкой/неподдержкой → partial при наличии готового; иначе error. Пустое пересечение → empty с явным сообщением, не успешный непустой растр. ZIP partial содержит готовые файлы и отчёт проблем; в UI называется частичным. Истечение не создаёт новый job автоматически.

Версии форматов фиксирует `preparation_handlers.handler_version(handler)`: `cog="2"`, `s5p_netcdf="1"`, `original="1"`. Версия записывается в immutable manifest каждого ресурса и участвует в ключе crop. COG предыдущей версии либо без требуемой версии считается `obsolete_recipe`: `public_job` возвращает публичный status error, error_code obsolete_recipe и не выдаёт download_url даже для исторически ready/partial job; download и retry отклоняются с HTTP 409/code obsolete_recipe. Необходимо явное создание нового пакета. Исторические row/manifest/result и файлы сохраняются до TTL, GET не переписывает их ради публичного предупреждения. Worker также не переиспользует устаревшие части. Original1/NetCDF1 не объявляются устаревшими из-за смены COG-рецепта.

Manifest: `schema_version,knowledge_version,created_at,selection_revision,mode,selections,resources,limits,expires`. Resource имеет `key,product,provider,collection,item_id,asset,profile_id,profile_version,operation,geometry,crs,provenance`. operation `original|crop`; geometry — сохранённая область соответствующего выбора. Source key = hash(provider,collection,item_id,asset). Для operation=original prepared key = hash(source key,"original"): geometry и профиль не входят, один оригинал для разных участков скачивается и упаковывается один раз. Для operation=crop prepared key = hash(source key,"crop",canonical geometry,handler version): разные области одного asset имеют отдельные prepared keys. Совпадающие prepared keys имеют один файл с несколькими provenance, сохраняя поиски/имена/runs/selection ids и области каждого выбора. Подписанный URL не часть identity и не попадает в паспорт.

Режим crop по умолчанию для поддержанных профилей. Для неподдержанного ресурса estimate возвращает `unsupported` и доступный original, но не заменяет запрос crop оригиналом молча. Пользователь может явно переключить весь пакет в original или исключить несовместимый выбор. Оригиналы — настоящие скачанные файлы в ZIP, а не список ссылок.

Estimate: `{mode,groups,resources,known_source_bytes,unknown_source_count,estimated_output_bytes,estimate_basis,checked_at,warnings,can_prepare}`. Для каждого ресурса сохраняются source_bytes и basis (`stac|head|unknown`), output estimate (`grid_uncompressed|unknown`), размеры сетки/тип/каналы, если известны. Grid estimate не выдаётся за сжатый ZIP. Geometry coverage не равно доле облаков и не доказывает объём transfer. `can_prepare=false` при обязательной неподдержке или превышении лимита. HEAD и метаданные ограничены тайм-аутами; полного чтения для оценки нет.

### Единый обработчик

В `preparation_handlers.py` 05 фиксирует реестр `HANDLERS={"cog":...,"s5p_netcdf":...}` и экспортирует protocol:

```python
def prepare_resource(resource, destination, limits):
    # -> {status, path, bytes, sha256, metadata, warnings}
    ...
```

`resource` — только серверная запись manifest, дополненная worker ключом `href` после разрешения разрешённого asset через app.item_for/sign_asset; href не сохраняется в результатах/логах. destination — Path внутри job root. `limits` — `{max_source_bytes,max_output_bytes,max_pixels,max_memory_bytes,deadline}`; deadline — monotonic seconds процесса. status `ready|empty`; исключения `PreparationError(code,message,retryable=False)` для I/O/лимитов/неподдержки. metadata содержит source identity, operation, handler/version, geometry/mask rule, входную и выходную сетки/измерения, сохранённые dtype/nodata/scale/offset/units/атрибуты; реальные paths остаются внутренними. 05b реализует `prepare_resource` в `netcdf_subset.py`, 05 подключает его к реестру. Хэндлер не пишет БД, не меняет selections и не создаёт ZIP.

Начальные публичные настройки (владелец 05): `PREPARATION_DIR=/tmp/sputnik-packages`, `PREPARATION_TTL_HOURS=24`, `PREPARATION_MAX_SOURCE_BYTES=2147483648` переданных байт на ресурс, `PREPARATION_MAX_JOB_BYTES=5368709120` временного диска на job, `PREPARATION_MAX_TOTAL_BYTES=10737418240` на весь временный root, `PREPARATION_MAX_PIXELS=100000000` на растровый ресурс, `PREPARATION_MAX_MEMORY_MB=512`, `PREPARATION_TIMEOUT_SECONDS=1200`, `PREPARATION_MAX_JOBS=2` активных на сессию. TTL результата ограничен также сроком сессии; продление сессии не вводится. Worker обрабатывает один ресурс за раз и ограничивает GDAL cache/блоки; контейнер worker имеет `mem_limit: 768m`, лимит обработчика — 512 MiB. Фактический рост диска/байт проверяется во время чтения, не только по Content-Length. COG может иметь полный размер больше 2 GiB: лимит касается фактического HTTP transfer, включая повторные чтения. Для original и NetCDF выполняется ограниченная потоковая загрузка полного файла на диск, поэтому его полный размер также должен укладываться в лимит ресурса. 05 может уменьшить лимиты по результатам измерений, но должен отразить решение здесь и в example.env/README. Локальный .env не изменяется.

### COG

COG handler2 выполняет оконное чтение Rasterio/GDAL по исходной сетке. Принадлежность определяется центром каждого исходного пикселя: центр переводится обратно в EPSG:4326 и проверяется на пересечение с исходным WGS84 Polygon, включая границу. Прямые WGS84-рёбра не заменяются хордами между спроецированными вершинами. Для ограниченного поиска исходное географическое bbox проецируется с densify_pts=2048 и защитой в два исходных пикселя; этот candidate envelope не служит научной маской. Блочный проход только по координатам обрезает окно до минимального прямоугольника включённых центров. Небезопасные/неопределённые границы проекции отклоняются с доступным оригиналом.

Нет resample/reproject выходной сетки, арифметики, RGB, inferno, stretch или применения scale. Все полосы asset, dtype, CRS, исходный шаг и grid offset, nodata, единая исходная маска, scale/offset, units, descriptions, tags и colormap сохраняются. Итоговая маска — source_mask AND принадлежность центра исходному Polygon; вне области пиксель invalid, а не валидный ноль. Различающиеся маски полос отклоняются как unsupported_mask с возможностью получить оригинал. Каналы с разными сетками остаются отдельными файлами. Интерпретация из STAC/профиля записывается отдельно от embedded TIFF metadata и не применяется к raw values. Численное равенство валидных значений обязательно; служебное изменение compression не является изменением чисел. Metadata содержит handler_version=2, mask_rule, envelope_method, source_grid/output_grid и исходное окно. Если включённых либо валидных центров нет, результат empty без успешного непустого растра.

Сетевой COG открывается через `preparation_range.RangeSource` и Rasterio opener, без предварительной полной загрузки. HEAD устанавливает полный размер и доступный ETag; каждый Range обязан вернуть 206 и точный Content-Range, согласованный с запрошенными offset/end/размером. Игнорирующий Range поставщик отклоняется до чтения полного тела. Учитываются фактически полученные байты, включая повтор после вытеснения блока; ограничены cache, размер одного чтения и deadline. При наличии ETag используется If-Match. Передача, grid output и полный размер исходника — отдельные значения в metadata. Для original/NetCDF используется bounded full stream, а не этот random-access протокол.

### Sentinel-5P NetCDF

Отдельный handler, без GeoTIFF-конверсии. Найти latitude/longitude по time/scanline/ground_pixel; вычислить valid center-in-polygon (bbox является Polygon) с поддержкой longitude wrap. NaN/FillValue геолокации не считаются попаданием. Найти охватывающие диапазоны индексов, сохранить time и согласованно сократить все переменные с пространственными измерениями во всех группах. Внутри окна создать явную переменную пространственной маски с описанием правила, замаскировать измерения вне AOI в копии, сохранив исходные значения в валидных центрах и FillValue/packing. Геолокация сохраняет реальные координаты; QA копируется без пороговой фильтрации, с той же пространственной маской. Переменные без пространственных измерений копируются без изменений. Группы, размерности, атрибуты, units, scale/add_offset, FillValue, время и геолокация сохраняются; auto scale/mask при копировании упакованных данных отключены. Невозможность lossless masking переменной без FillValue решается отдельной пространственной маской и явно описывается в metadata, не неявным приведением типа. Результат содержит обозначение добавленной маски и правила её применения. Пустая область → empty. Не требуется новое preview; UI оставляет footprint/метаданные.

### ZIP и паспорт

`sputnik-<job_id>.zip`: `manifest.json` и `data/<prepared_key>.<tif|nc|original suffix>`, плюс сопутствующие .msk/.aux.xml, если без них теряется маска/метаданные. Без path traversal и конфликтов имён. Manifest содержит фактические query snapshots, temporal semantics, исходный STAC identity/source URL без SAS, profiles/versions, правила subset, размеры/sha256 результатов, ошибки и provenance. Результат `download_url` выдаётся только для реально существующего архива; фактические bytes/checksum после закрытия ZIP. Срок и время готовности видны. JSON каталожного экспорта не называется подготовленным ZIP.

## 7. Клиентский store и модули

Vanilla JS и существующий MapLibre. Агент 03 владеет `guided-store.js`, `guided-ui.js`, shell/index/app.css и совместимостью каталога. Глобальный API после загрузки:

```javascript
window.Sputnik = {
  store: {
    ready,                      // Promise initial GET /api/guided
    getState(),                 // read-only snapshot, не DOM каталога
    refresh(),                  // Promise актуального state
    command(name, args = {}, options = {}), // options.revision фиксирует revision формы
    acceptResponse(response),   // применить тот же конверт из chat без потери events
    subscribe(listener)         // listener(state,event), returns unsubscribe
  },
  register(name, component),     // name: scenes|package|assistant
  showArea(id), focusScene(runId, itemId)
};
```

component: `{mount(root,api),unmount?(),onState?(state,event)}`; api = `{store,showArea,focusScene}`. register после shell вызывает mount единожды. Точки DOM: `guided-context`, `guided-plan`, `guided-results`, `guided-delivery`, `guided-assistant`, `guided-map-root`. 04 — `guided-scenes.js/css`, 05 — `guided-package.js/css`, 06 — `guided-assistant.js/css`. Они регистрируются в Sputnik, не обращаются к полям формы ручного каталога. Общие подключения передаются 03, static whitelist — 01; Docker COPY — 05. 03 проверяет порядок store → shell → отдельные компоненты и загрузку после DOM ready.

store сериализует свои команды, передаёт текущую revision и не выполняет скрытый refresh перед каждой записью, который мог бы легализовать устаревшую редакцию. На 409 refresh + видимое уведомление, promise rejected. Успешный ответ принимается только если state.revision >= текущей; запоздалая карточка принимается только при совпадении пары run_id/item_id и request generation. presentation events не подменяют данные. Между вкладками refresh при focus/visibility и периодический refresh во время running package, без LLM.

`command(name,args,{revision})` принимает revision, на которой были отображены редактируемая форма или модальная область. Без options.revision store фиксирует текущую revision в момент вызова, до ожидания очереди. Очередь и последующий refresh не заменяют эту сохранённую revision новой: устаревший draft получает 409 вместо молчаливого разрешения на запись.

`store.acceptResponse(response)` синхронно принимает серверный конверт `{state,events,result}` от чата тем же путём, что ответ command: проверяет монотонность revision, обновляет snapshot и доставляет events подписчикам, включая `scene_focused/area_shown`. Устаревший конверт не меняет state и не доставляет события представления. При равной revision presentation events доставляются, поскольку они не меняют предметную revision. Компонент 06 передаёт полученный конверт непосредственно сюда; один refresh не заменяет acceptResponse и не должен терять одноразовые команды представления.

Событие: `{type,revision,reason,source,payload}`. Каждый успешный command возвращает events и store отправляет их подписчикам, также `window.dispatchEvent(new CustomEvent("sputnik:guided-event",{detail:event}))` для диагностики/совместимости. Не журналировать полный payload в телеметрии.

| type | payload |
| --- | --- |
| `context_changed` | `{area_ids,interval_ids,goal_changed,semantic_changed}` |
| `plan_changed` | `{plan_ids,proposal_id?,stale_plan_ids}` |
| `search_started` | `{run_ids,plan_ids}` |
| `search_updated` | `{run_ids,statuses}` |
| `scene_focused` | `{run_id,item_id}` |
| `area_shown` | `{area_id}` |
| `selection_changed` | `{added_ids,removed_ids,file_count}` |
| `package_estimated` | `{mode,known_source_bytes,unknown_source_count,can_prepare}` |
| `package_updated` | `{package_id,status,job_revision,stale}` |
| `step_changed` | `{step}` |

reason — command name либо `worker_progress|restored|legacy_update`. Никакое событие само по себе не вызывает модель. Ассистент обновляет контекст и даёт краткий детерминированный статус; LLM только по отправленному сообщению/явному действию помощи. Смена view/focus не устаревает принятые условия. `scene_focused/area_shown` используют существующую revision, без мутации БД.

## 8. Устаревание

| Изменение | Последствие |
| --- | --- |
| Переименование участка/интервала/плана | Обновление подписи нового плана, query fingerprint неизменен; старые snapshots сохраняют прежнее имя |
| Goal/intent | Рекомендации и профили требуют пересмотра; принятые планы отмечаются stale; старые runs/selections сохраняются |
| Geometry | Связанные планы stale, старые runs/coverage остаются со старой geometry; пакет старого выбора не изменяется |
| Границы интервала/год WorldCover | Связанные планы stale; статические строки с interval_id null не получают оптических дат |
| Product/profile | Новая проверка профиля, прежний run не переписывается; asset keys не переносятся между продуктами |
| Selection/mode | Новая оценка и новый package snapshot; ранее готовый job доступен до TTL |
| Карта pan/zoom, focus, chat text | Не меняют query и научные данные |
| Изменение знаний/handler version | Новый план/подготовка используют новую версию; сохранённое происхождение содержит прежнюю |

`stale` не означает автоматическое удаление или перезапуск. Запуск stale плана требует явной актуализации `plan.upsert`/proposal.apply с видимыми новыми условиями. Одна лишь перемена имени не создаёт stale query. Готовый пакет старого выбора явно подписан прежней selection_revision.

## 9. Ассистент 06

Типизированные инструменты используют те же command names/args. Read, scene.focus, area.show выполняются сразу; мутации только по конкретной пользовательской команде либо proposal→видимое apply. Не вводить второе подтверждение на прямо запрошенное действие. `source:"assistant"` ставит сервер, а не модель. Tool args не включают href, SQL, shell, код, абсолютные пути, профили визуализации. Unknown ids отсекаются до внешнего запроса. Для геокодера используется integrations.geocode; найденные варианты и происхождение показываются перед выбором неоднозначного объекта.

При пустом `state.goal` помощник должен сначала сохранить явно сформулированную исследовательскую цель через `context_update` с точной цитатой поручения, затем выполнять поиск объекта и предлагать участок, интервал или продукты. Смысл цели сохраняется; служебный запрос координат сам по себе исследовательской целью не считается. Существующая цель не заменяется без поручения пользователя. Это правило порядка работы модели, а не автоматическое копирование каждого первого сообщения в задачу.

Native function tools из `assistant_tools.py`: `open_tools`, `read_state`, `read_run`, `product_profile`, `find_place` и конкретные operation aliases `context_update`, `area_upsert`, `interval_upsert`, `step_set`, `plan_propose`, `proposal_apply`, `plan_upsert`, `area_remove`, `interval_remove`, `plan_remove`, `search_run`, `search_more`, `search_retry`, `scene_detail`, `scene_focus`, `scene_select`, `scene_remove`, `area_show`, `package_estimate`, `package_prepare`, `package_retry`, `package_status`. Alias соответствует domain command с точкой и вызывает ту же guided.command. Точные JSON schemas задаёт `assistant_tools.SHAPES`: обязательные поля, enum и additionalProperties=false; вложенные area/interval/plan типизированы, search_run принимает 1–6 plan_ids, plan_propose.intent — необязательный enum planning.INTENTS, а не свободная формулировка цели. Общий `sputnik_command` остаётся проверяемым внутренним/совместимым dispatch и не рекламируется модели как инструмент с произвольным args.

`rename_record({kind,reference,new_name,authorization,user_quote})` виден во всех семьях без discovery; все пять полей обязательны, посторонние запрещены, kind — enum `area|interval|plan`. Сервер однозначно разрешает точное прежнее имя/id, использует общий reference guard и вызывает соответствующую domain `.upsert` с `{id,name}`. Другие поля не реконструируются моделью. Если новое имя предложено моделью и отсутствует в поручении, изменение остаётся видимым proposal; ошибочная ссылка не разрешает переименование другой записи. Это typed wrapper над общей операцией, без нового HTTP-маршрута или независимого состояния.

Только в семье context доступен `propose_context_change({command,args,reference?,reason?,create_new?})`: command и args обязательны, command — enum `context.update|area.upsert|area.remove|interval.upsert|interval.remove`, args типизированы полями goal/AREA/INTERVAL/id и дополнительно проверяются по выбранной команде. Wrapper принудительно использует общую suggested-ветку со связыванием существующего id и валидацией, добавляет запись в self.proposals для сохранения в серверной истории ответа и последующего approval. Предметные условия и их revision не изменяются; проза сама по себе не регистрирует применимое предложение. Это не отдельное состояние или новый domain command.

В семье delivery при наличии selection доступен `estimate_and_prepare_package({mode,authorization,user_quote,continue_after?})`: первые три поля обязательны, mode — `crop|original`, authorization — только requested, quote — непустая точная цитата поручения обеих операций. Один native call последовательно вызывает те же package.estimate и package.prepare без дополнительного обращения к LLM между ними. Подготовка повторно читает сессию и проверяет обновлённую Tools.revision/CAS после оценки. Ошибка подготовки сохраняет выполненную оценку, но не объявляет постановку/готовность; конфликт между операциями запрещает создание job. Это последовательность двух общих операций, не единая новая business-транзакция. Отдельные estimate/prepare остаются доступны. Подготовка только ставится в очередь; скачивание/обрезка остаются в worker, queued не означает ready.

`open_tools({group})` выбирает `context|plan|results|delivery` только для текущей цепочки сообщения, без записи предметного состояния. Начальную family определяет `default_group(state)` по серверному прогрессу: selections или package_id → delivery; иначе runs → results; иначе proposals/plans либо заполненные goal+areas+intervals → plan; иначе context. Это независимо от видимого state.step и текста сообщения; выбор схем сам не меняет UIstep. Текущая семья явно передаётся модели в поле `tool_group`. Runtime enum open_tools исключает уже открытую группу; сервер сохраняет идемпотентность повторного открытия для совместимости. `tool_catalog(state,group)` показывает exact schemas одной семьи с существующими prerequisites и всегда доступным selector/read_state/step_set; area_show доступен при наличии участка. В context доступны геокодирование/участки/даты/цель, в plan — профили/план/поиск, в results — чтение/просмотр/отбор/страницы, в delivery — состав/оценка/подготовка/статус. Все поддержанные операции остаются обнаружимыми через selector; фразы пользователя не маршрутизируются обработчиком ключевых слов. Переключение семьи не сбрасывает подбор и не применяет план. Команды plan.propose, search.run/more/retry, scene.focus, package.estimate/prepare показывают соответствующий такт через общую step.set перед основной операцией; base_revision создаваемого предложения относится уже к этой навигации.

`read_run` по умолчанию читает 3 сохранённые сцены, явно допускает 1–12 и offset. Возвращаются существующие item ids, даты/интервалы, доступные показатели и asset keys; query содержит фактические краткие условия и bbox без многовершинной geometry. next_offset относится к локально сохранённой выдаче, provider_has_more — к следующей странице поставщика; одно не подменяет другое.

Запрошенная мутация требует `authorization:"requested"` и непустую точную цитату `user_quote` из текущего сообщения; координаты/даты дополнительно проверяются на происхождение. Предложенные моделью отдельные правки context/area/interval/plan возвращаются в `result.proposals` как `{id,command,args,reason,base_revision}` и сохраняются в `message.answer`. Они не меняют предметные условия; UI показывает значения и применяет ту же команду с сохранённой base_revision, затем передаёт конверт в store.acceptResponse. Это предложения в истории ответа, не второй предметный подбор. Предложения целого плана по-прежнему находятся в state.proposals и применяются через proposal.apply. Изменение revision делает оба вида предложений устаревшими.

Для одобрения уже показанного context-предложения из чата служит `apply_proposed_change({id,user_quote,continue_after?})`: id и user_quote обязательны, новые args не принимаются. Инструмент доступен в любой семье при наличии актуального pending proposal. Сервер ищет id только в собственных assistant `message.answer.proposals` с `guided=true`, проверяет PROPOSABLE command, `_safe_args`, `_validate_proposal`, принадлежность живой сессии и серверный статус применимости, затем вызывает общий guided.command с неизменёнными серверными args и текущим CAS. Независимые предложения участка/интервала из одного ответа используют тот же атомарный переход ревизии, что UI `context.proposal.apply`. Повторять одобренные даты/координаты в новой цитате не требуется: quote подтверждает применение показанного изменения. Чужой/неизвестный id отклоняется, stale/replay не проходят CAS. Плановые предложения сохраняют отдельный путь proposal_apply.

У apply_proposed_change и estimate_and_prepare_package optional `continue_after:boolean` по умолчанию false. После исполнения всей уже выданной native group, при отсутствии ошибок и после повторной проверки актуальности workspace revision сервер завершает loop фактическим подтверждением без нового call_model. Для apply подтверждается применение показанного изменения; для пакета используется фактический common status queued/running/ready/partial/error, а queued не называется готовым. Несколько успешных terminal действий объединяют подтверждения. `continue_after=true` разрешён только для явно порученных дальнейших шагов, требующих следующего модельного turn; такой флаг любого terminal инструмента группы сохраняет продолжение. Ошибка другой операции группы или конфликт ревизии запрещают success ack; новые условия сохраняются, конфликт отражается как stale. История, полномочия и CAS общих команд остаются прежними.

Поле model payload `pending_proposals` ограничено последними шестью предложениями текущей предметной revision. Оно содержит id/base_revision/command и краткие значения; геометрия показана как bbox, geometry_type и geometry_saved_on_server. Полный Polygon сохраняется в истории/UI и применяется оттуда по id, без реконструкции из сокращённой проекции. Эти pending-данные не заменяют предметные условия до применения.

Для изменения/удаления существующих area/interval/plan tool wrapper связывает выбранный id с буквальной пользовательской ссылкой на запись. Tool-only `reference` обозначает прежнее имя/id из сообщения; в паре прежнего и нового имени новое имя не авторизует изменение другой записи. Точный стабильный id либо однозначное текущее имя должны соответствовать выбранной записи. Отсутствующая/устаревшая или неоднозначная ссылка возвращает 422 с `ambiguous_reference` либо `reference_mismatch` и запросом уточнения, без изменения другой записи. Проверка относится к цели уже выбранной операции, не является keyword routing. reference не добавляется в domain args.

В area/interval/plan upsert пропущенный id до merge, предложения и записи привязывается к точному уникальному существующему имени либо явному reference. Неоднозначное имя или неизвестный explicit reference отклоняются с 422; существующая запись не превращается в новую из-за пропуска id моделью. Tool-only `create_new:boolean` допускает отдельную новую запись с совпадающим именем только по явному поручению; true несовместим с existing id/reference и не передаётся common backend как аргумент. Намерение создания сохраняется metadata create_new у предложения. При approval старого предложения, которое не зафиксировало существующий target id, проверка возвращает 409 `proposal_target_unbound`: сохранённые args не переписываются задним числом и дубликат не создаётся. Новое предложение должно заранее содержать привязанный id. Имена в общем domain по-прежнему не уникальны; это проверка намерения в tool wrapper.

`area_upsert` дополнительно принимает tool-only `area.radius_km` от 0,1 до 500 км: wrapper разрешает object_ref в сессии и строит bbox/Polygon через search_query.circle из проверенной candidate.point. Явно заданный пользователем радиус разрешает такую геометрию; предложенный моделью размер остаётся видимым proposal. Поле radius_km удаляется перед guided.command, схема предметного участка не меняется. Проверенная точка или object_ref без размера не разрешают произвольный модельный bbox. Без радиуса автоматически допустимы только точная серверная candidate.bbox с соответствующим rectangle либо координаты, явно заданные пользователем; несовпадающие модельные границы требуют предложения, точка без границ требует уточнения area_extent_required. Переименование сохраняет существующие geometry и coordinate_source; один лишь новый текст имени не меняет происхождение координат.

LLM получает компактный state с revision и текущими ids, выбранными профилями; конкретную выдачу читает ограниченным инструментом, не весь архив 24×200. `assistant_projection(...,product_ids=...)` селективна, в пределах существующего бюджета, без тихого удаления обязательных ограничений. Рекомендации начинаются с plan.propose, который автоматически загружает полные правила предложенных профилей; product_profile нужен для другого объяснения или замены продукта. Применение, поиск, выбор сцены и подготовка уже известных планов проверяются сервером и не требуют повторного чтения профиля; уже открытая family не открывается заново. `loaded_profiles[product]` содержит knowledge, materials по id и краткие alternatives: общие limits/selection_checks передаются один раз в knowledge, дополнительные ограничения материала — в materials, проверенные sources — один раз в loaded_sources. Это дедупликация, а не усечение правил: уже прочитанные полные материалы сохраняются при смене profile/family и в следующих rounds. Максимум 6 вызовов инструментов на сообщение, включая selector, общий timeout не больше настроенного AI timeout; каждый сетевой вызов модели проходит прежнее reserve/finish, consent, quota и телеметрию. Исчерпание бюджета останавливает цепь, не сбрасывает подбор. Tool result не запускает самостоятельную новую цепь. Формы работают без LLM.

В рамках текущего сообщения native continuation сохраняет полную последовательность assistant/tool turns и provider fields `role`, `content`, `tool_calls`, `reasoning_content`, `refusal`. Reasoning хранится только в памяти этой цепи для корректного протокола поставщика, не отдаётся UI и не записывается в историю чата. Прежняя обычная история передаётся как dialogue data внутри текущего запроса, а не как незавершённые native assistant turns. В guided provider adapter для api.deepseek.com Python None, пустой AI_REASONING_EFFORT либо строка none после strip/casefold означают `thinking:{type:"disabled"}` и `max_tokens=min(AI_MAX_OUTPUT_TOKENS,2048)`, без несовместимого reasoning_effort:none; более низкое значение cfg сохраняется. Explicit reasoning (например high) и другие providers используют AI_MAX_OUTPUT_TOKENS без этого ограничения и сохраняют свои настройки; явный effort не отменяет сохранение reasoning_content в продолжениях. Reserve использует фактический request.max_tokens (`len(encoded)+1024+request.max_tokens`), сессионные и входные квоты не увеличиваются; достижение выходного предела остаётся объяснённой ошибкой. Полные loaded_profiles остаются в каждом следующем round без тихого усечения; превышение прежнего лимита AI_MAX_PROMPT_BYTES (по умолчанию 30000) останавливает цепь с объяснением. Эти детали протокола не добавляют модели новых полномочий.

Только model projection предыдущей прозы ограничена последним обменом с максимумом 400 символов user и 100 символов assistant. Полные тексты сохранённых сообщений в PostgreSQL/UI этой проекцией не обрезаются; существующая политика хранения истории сохраняется. Текущий request, authoritative state, pending args, текущая native chain и полные прочитанные правила продуктов не сокращаются этой настройкой.

`storage.reserve(session_id,ip,tokens,revision,*,continuation_of=None)` допускает серверное продолжение native tool loop без трёхсекундного интервала между его внутренними запросами. continuation относится только к последнему завершённому (`complete|error`) ai_request той же session/IP, однократно (unique continuation_of), в пределах общего AI_TIMEOUT_SECONDS от chain_started и глубины continuation не более 6. Проверки consent, chat revision, busy_until, сессионных/суточных/IP-квот и reserve/finish остаются для каждого обращения; обычное новое сообщение сохраняет cooldown. continuation_of не принимается из HTTP body; guided chat допускает только message/revision/view и создаёт continuation внутри сервера. Это не расширяет полномочия модели на предметные мутации и не отменяет workspace CAS.

## 10. Миграция без потери данных

При отсутствии workspace.guided read строит детерминированное представление старого context.searches и workspace.runs/materials. Первая запись сохраняет schema_version=1 атомарно; чтение не скрытая мутация. Участки группируются по object_id только если geometry совпадает; расходящиеся geometry получают отдельные ids и объяснение. Интервалы группируются по start/end, без ролей до/после; статические планы имеют null interval. Старые query id остаются fingerprint, каждому старому run присваивается стабильный `legacy_run_<hash>`. Выбранные files импортируются как selections с `profile_id:"legacy-files"` и фактически имеющимся составом, не объявляются полным новым профилем.

Браузер каталога продолжает прежние операции. 01 обеспечивает projection/synchronization: новое каталожное сохранение отражается при guided read, а общий CAS не позволяет потерять guided при save старого workspace. Старые materials остаются доступны экспорту. Дедупликация миграции по stable ids: refresh не создаёт копии. Отключённые продукты представлены `historical:true` и недоступными новыми операциями; исходные сведения сохраняются.

## 11. Примеры и проверяемые следствия

Один участок `a1`, интервалы `t1=Первый сезон`, `t2=Повторный сезон`: предложение vegetation содержит две строки `a1/t1/S2`, `a1/t2/S2`; явный apply, run обеих строк, выбор по одному item в каждом run. Пакет содержит два provenance и профили, маски включены автоматически.

Два участка `a1,a2` и два интервала: пользователь/предметная задача может потребовать только `a1/t1` и `a2/t2`. Предложение не добавляет `a1/t2` и `a2/t1` без основания. DEM добавляется отдельной строкой на нужный участок с interval_id null, не для каждого сезона. Разные AOI одного asset сохраняют разные prepared keys.

Повтор `p1` создаёт `r2` с тем же query.id, ранее выбранный item из `r1` остаётся связанным с `r1`. Правка t1 помечает p1 stale, но не переписывает query r1/r2. Удаление a1 не уничтожает старый выбор и готовый ZIP.

Один сценарий формами, второй через типизированные инструменты и третий с чередованием используют одинаковые command payloads. Revision conflict двух вкладок и поздний ответ модели возвращают контролируемую ошибку без мутации. Выбор нескольких assets атомарен при missing required и при превышении 64. Нулевое пересечение с next оставляет доступное продолжение. MODIS сохраняет DN/scale/QC, WorldCover — категории, Sentinel-5P — SO₂/QA/группы и пространственную маску. Сцена без preview остаётся выбираемой при полном профиле.

Приёмка 07 отдельно фиксирует fixtures, настоящий PostgreSQL, живого поставщика, настроенную модель, скачанный ZIP и численное сравнение каждого supported handler. Достоверность geo/grid/mask/metadata не заменяется HEAD, PNG, TileJSON или наличием README. Известные ограничения и непроверенные профили остаются явными capabilities.
