# Деплой интеграционного API (Smart Speaker + Tone Assessment)

## Текущее состояние

- **Локально:** API на Mac (`./start_api.sh`), приложение подключается по `http://192.168.x.x:8000` в одной Wi‑Fi сети
- **Release-сборка:** `toneAssessmentBaseURL == nil` — API не вызывается, Smart Speaker и разбор по тонам недоступны

## Что нужно для TestFlight / App Store

1. **Бэкенд API** — публичный HTTPS URL, доступный с любого устройства
2. **iOS app** — использовать этот URL в Release-сборках вместо `nil`

---

## Компоненты API

| Эндпоинт | Зависимости | Сложность деплоя |
|----------|-------------|------------------|
| `POST /smart_speaker` | FastAPI, steps.json, SQLite, опционально OpenAI | Легко |
| `POST /assess` | + librosa, scipy, ffmpeg, PyThaiNLP | Тяжелее |

**Рекомендация:** сначала поднять **только Smart Speaker** — он легкий и даёт основной UX. Разбор по тонам (assess) можно добавить позже.

---

## Варианты деплоя

### 1. Railway / Render / Fly.io (быстрый старт)

**Railway** (рекомендуется для старта):
- Подключить репозиторий
- Указать папку `scripts/thai_tone_assessment`
- Добавить переменные: `TAIKA_STEPS_JSON` (или bundled), `OPENAI_API_KEY` (опционально)
- Автодеплой из `main`

**Render:**
- Web Service, Python, Build: `pip install -r requirements.txt`
- Start: `uvicorn api:app --host 0.0.0.0 --port $PORT`
- Нужен `render.yaml` или настройки в UI

**Fly.io:**
- `fly launch` в папке API
- Требуется `Dockerfile` (см. ниже)

### 2. VPS (Hetzner, DigitalOcean, etc.)

Полный контроль, стабильно, ~5–10 €/мес:

```bash
# На сервере
git clone <repo>
cd taika/scripts/thai_tone_assessment
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# systemd или pm2 для автозапуска
uvicorn api:app --host 0.0.0.0 --port 8000
# Nginx + Let's Encrypt для HTTPS
```

### 3. Разделить Smart Speaker и Tone Assessment

- **Smart Speaker** — отдельный легкий сервис (FastAPI + steps.json + SQLite)
- **Tone Assessment** — отдельный тяжелый сервис (librosa, ffmpeg) или отключить в проде до готовности

---

## Минимальные шаги для TestFlight (Smart Speaker)

### Шаг 1: Деплой API

**Вариант A — Railway:**

1. [railway.app](https://railway.app) → проект → сервис **taika**
2. **Settings → Source → Root Directory** — оставь **пустым** (корень репо).  
   Не `scripts/thai_tone_assessment`: Dockerfile копирует `steps.json` из корня репо.
3. **Settings → Build → Builder** — **Dockerfile** (не Railpack).
4. **Settings → Build → Dockerfile path** — `scripts/thai_tone_assessment/Dockerfile`  
   (или положись на `railway.json` в корне — там `"builder": "DOCKERFILE"`).
5. **Variables:**
   - `OPENAI_API_KEY` — ключ OpenAI (для новых фраз)
   - `TAIKA_SMART_MODEL` — `gpt-6-luna` по умолчанию (разбор / фонетика)
   - `TAIKA_TRANSLATE_MODEL` — `gpt-6-luna` по умолчанию (живой перевод)
   - `OPENAI_TTS_MODEL` — `tts-1` по умолчанию. Для тестового кандидата явно задай `gpt-realtime-2.1-mini`.
   - `GIFT_DEMO` — `1` чтобы выдавать demo-коды без StoreKit (только TF/local). На DEBUG iOS demo-redeem включает локальный Pro override.
   - `REVENUECAT_SECRET_API_KEY` — секретный ключ RC для grant при redeem подарка (обязателен для прод-активации)
   - `TAIKA_RC_ENTITLEMENT` — `pro` (по умолчанию)
   - `TAIKA_GIFT_CACHE_DB` — опциональный путь к SQLite с кодами (иначе рядом с API)

**Gift flow (вариант B):** покупатель платит package `taika_gift_lifetime` (или DEBUG demo) → `POST /gift/issue` → код → получатель `POST /gift/redeem` → RC promotional grant `pro`. SKU в ASC должен **не** давать entitlement покупателю.
6. **Deploy** → Redeploy (старый failed deploy 3 месяца назад не перезапустится сам — нужен новый деплой после push в GitHub).

Если видишь **«Error creating build plan with Railpack»** — Railway игнорирует Dockerfile. Проверь п.2–4 и что в репо есть актуальный `railway.json` с `"builder": "DOCKERFILE"`.

**Вариант B — Docker:**

Сборка из корня репо (`taika/`):

```bash
cd taika
docker build -f scripts/thai_tone_assessment/Dockerfile .
```

`Dockerfile` уже есть: копирует `steps.json` и API в образ.

### Шаг 2: iOS — URL для Release

Сейчас в Release `toneAssessmentBaseURL` и `smartSpeakerBaseURL` = `nil`.

**Варианты:**

1. **xcconfig** — отдельный конфиг для Release с `TAIKA_API_BASE_URL = https://xxx.railway.app`
2. **Info.plist** — ключ `TaikaAPIBaseURL`, читать в коде
3. **Прямо в коде** — для релиза подставлять прод URL

Пример изменения в `SpeakerManager.swift`:

```swift
// В Release: подставлять прод URL из Info.plist или константы
#if DEBUG
// ... текущая логика
#else
// Release: прод URL из Info.plist или xcconfig
static var toneAssessmentBaseURL: String? = {
    if let url = Bundle.main.object(forInfoDictionaryKey: "TaikaAPIBaseURL") as? String, !url.isEmpty {
        return url
    }
    return nil
}()
#endif
```

В `Info.plist` уже есть ключ `TaikaAPIBaseURL` — заполни его прод URL:

```xml
<key>TaikaAPIBaseURL</key>
<string>https://your-api.up.railway.app</string>
```

Без слэша в конце. В Release-сборке приложение читает этот URL автоматически.

### Шаг 3: Тест

1. API задеплоен, есть HTTPS URL
2. Добавить URL в Info.plist или в код
3. Собрать Release, загрузить в TestFlight
4. Установить на устройство — Smart Speaker должен работать без локальной сети

---

## Что усложняет «сразу стабильно»

1. **Сеть** — локальный IP работает только в одной Wi‑Fi. Нужен публичный HTTPS
2. **HTTPS** — App Store требует HTTPS для внешних запросов (ATS)
3. **Ресурсы** — `/assess` с librosa + ffmpeg может требовать 512MB–1GB RAM
4. **steps.json** — должен быть доступен на сервере (в репо, в образе или через env)

---

## Чеклист перед TestFlight

- [ ] API задеплоен (Railway / Render / VPS)
- [ ] URL HTTPS и доступен с любого устройства
- [ ] `steps.json` на месте
- [ ] Smart Speaker отвечает на `POST /smart_speaker` (проверить curl)
- [ ] `TaikaAPIBaseURL` в Info.plist или коде для Release
- [ ] Собрана Release-сборка, Smart Speaker работает на TestFlight-установке

---

## Диагностика Smart Speaker

Проверка с Mac (подставь свой URL из Railway):

```bash
# 1. Сервер жив?
curl -s https://taika-production.up.railway.app/health

# Проверить status=ok, steps_json=true, openai_configured=true и фактические model,
# translate_model, tts_model.
# Если {"message":"Application not found"} — проект на Railway удалён или спит; нужен передеплой.

# 2. Перевод короткой знакомой фразы
curl -s -X POST https://taika-production.up.railway.app/smart_speaker \
  -H "Content-Type: application/json" \
  -d '{"text_ru":"Привет","politeness":"female"}'

# 3. Произвольная фраза (нужен OPENAI_API_KEY в Railway Variables)
curl -s -X POST https://taika-production.up.railway.app/smart_speaker \
  -H "Content-Type: application/json" \
  -d '{"text_ru":"Привет как дела","politeness":"female"}'
```

**Переменные Railway (обязательно для новых фраз):**

| Variable | Значение |
|----------|----------|
| `OPENAI_API_KEY` | ключ OpenAI |
| `TAIKA_SMART_MODEL` | `gpt-6-luna` (опционально) |
| `TAIKA_TRANSLATE_MODEL` | `gpt-6-luna` (опционально) |
| `OPENAI_TTS_MODEL` | `gpt-realtime-2.1-mini` (опционально) |
| `TAIKA_STEPS_JSON` | `/app/steps.json` (уже в Dockerfile) |

После добавления переменных — **Redeploy** сервиса. Docker слушает `$PORT` (Railway подставляет автоматически).

### Проверка перед переключением моделей

OpenAI [отключает прежние модели](https://developers.openai.com/api/docs/deprecations):
`tts-1` 6 января 2027, `gpt-4o` и `gpt-4o-mini` 14 января 2027.
Если в Railway явно заданы старые `TAIKA_SMART_MODEL`, `TAIKA_TRANSLATE_MODEL` или
`OPENAI_TTS_MODEL`, новые значения по умолчанию их не перекрывают.

**Изолированный Railway.** Создай отдельный тестовый проект с двумя временными
сервисами из одной ветки миграции: `taika-qa-before` и `taika-qa-after`. Повтори
настройки сборки прода (корень репозитория и `railway.json`), но не копируй
продовые секреты, тома, БД или домен. На «до» выставь `TAIKA_TRANSLATE_MODEL=gpt-4o`,
`TAIKA_SMART_MODEL=gpt-4o-mini`, `OPENAI_TTS_MODEL=tts-1`. На «после» выставь
`TAIKA_TRANSLATE_MODEL=gpt-6-luna`, `TAIKA_SMART_MODEL=gpt-6-luna`,
`OPENAI_TTS_MODEL=gpt-realtime-2.1-mini`. Каждому экземпляру дай свои пустые `TAIKA_SMART_CACHE_DB` и
`TAIKA_TTS_CACHE_DIR`; не подключай RevenueCat и не включай `GIFT_DEMO`.
На оба сервиса задай одинаковый случайный `TAIKA_STAGING_TOKEN` через защищённые
Variables. Для проверки снаружи используй HTTPS: без токена только `GET /health`
должен работать, а `POST /tts` должен вернуть `401`. `/health` показывает
модели, но не подтверждает, что запросы к OpenAI проходят. Пригласи разработчика
только в тестовый проект или передай тестовые URL и токен через хранилище
секретов. До отключения старого синтеза сохрани базовые записи.

**Бюджет.** Создай отдельный тестовый проект в [OpenAI Platform](https://platform.openai.com/settings/organization/projects)
и ключ сервисного аккаунта только этого проекта. В Limits задай небольшой
лимит (например, $5) и включи **Enforce a hard limit**; уведомление о бюджете
само по себе не блокирует запросы. Проверь доступ к нужным моделям и
сохрани ключ в `OPENAI_API_KEY` в тестовых Variables и окружении запуска.
Держи тестовый ключ отдельно от продового; отзови после прогона и замеров,
когда тестовые сервисы перестанут его использовать.

Запускай из корня репозитория в Python-окружении API, с `ffprobe` и
`OPENAI_API_KEY` в окружении. Ключ в команде не указывай. Прогон обращается
к `gpt-transcribe` отдельно для каждой сгенерированной записи, без подсказки
с исходной фразой. Он проверяет фактический MP3, а не транскрипт синтезатора.

```bash
python scripts/thai_tone_assessment/voice_migration_qa.py \
  --before "$TAIKA_QA_BEFORE_URL" --after "$TAIKA_QA_AFTER_URL" \
  --out /tmp/taika-model-review --with-chirp --live
```

Локально можно указать `http://localhost:8001` и `http://localhost:8002`.
Для Railway задай `TAIKA_STAGING_TOKEN` также в окружении запуска. Для
`--with-chirp` включи Cloud Text-to-Speech в тестовом Google Cloud проекте,
задай его ID в `GOOGLE_TTS_PROJECT`, а краткоживущий OAuth-токен учётной
записи с доступом к Text-to-Speech — в `GOOGLE_TTS_ACCESS_TOKEN` (например,
через `gcloud auth print-access-token`, не выводя токен в чат или лог).
Третья колонка — тайский `th-TH-Chirp3-HD-Achernar`: тот же текст, MP3,
время запроса и та же независимая расшифровка. Без `--with-chirp` отчёт
сравнит два голоса; это не проверяет резерв.

- Открой `/tmp/taika-model-review/review.html` в браузере после прогона.
  Носителю передай всю папку одним архивом: HTML ссылается на лежащие рядом MP3.
  `listening.csv` — лист оценок с тайскими метками «нормально / слышно, но
  допустимо / странно / ошибка» для каждого голоса.
- В `review.html` — **24 пары** одного и того же тайского текста из уроков и
  канона, плюс **32 сравнения** перевода, чтения и разбора (в том числе 8
  новых фраз с именами, числами и отрицаниями). Оба MP3 должны быть холодными
  `X-TTS-Cache: miss`. Закрой ручную проверку каждой пары: смысл, частица,
  тоны, разборчивость и паузы. Не принимай старый голос или стрелки урока
  за безошибочный эталон. Сохрани результаты проверки и спорные номера фраз.
- **Критерии до прослушивания:** носитель не находит ни одной ошибки тона,
  пропуска или добавления в новом голосе; «странно» разбираем до решения.
  «Слышно, но допустимо» подходит для заметной паузы или интонации,
  если тоны, слова и смысл сохранены; тот же критерий для резерва.
  Ни в одном из 32 переводов смысл, частица и чтение не хуже прежнего,
  в особенности числа, имена и отрицания. Автоматическую расшифровку MP3
  сравниваем с тайским текстом; различия могут быть ошибками самого ASR
  (например, `ๆ` вместо повтора), поэтому их должен разрешить рецензент,
  а совпадение текста не подтверждает тон. Для голосовых пользователя на
  одном и том же наборе из Telegram доля неверных расшифровок, прошедших в
  диалог, не растёт, и ни одно ранее верно услышанное имя не подменяется.
- Проверь существующую сборку iOS на холодном кэше: она ждёт ответ `/tts`
  до 20 секунд. В тестовом Telegram пройди перевод, «Эталон ▶», повтор и
  новый диалог с тайским голосовым. Сверь тон эталона и подсказку ассессора,
  но решение о качестве звучания принимай по прослушиванию.
- **Пилот по клиентам.** Не меняй домен или настройки продового API,
  который использует выпущенная iOS 16. После прогона направь только
  Telegram `/tts` на защищённый кандидат через `TAIKA_TTS_BASE_URL` и
  `TAIKA_STAGING_TOKEN` в сервисе пилотного бота. Перевод, разбор и
  оценка остаются на `TAIKA_API_BASE_URL`. Удали обе переменные
  пилота, чтобы вернуть озвучку на общий URL. Для переключения iOS
  отдельно проверь MP3 и время холодного запроса существующей сборкой;
  запросы около 20 секунд — повод не переключать iOS даже при хорошем звуке.
  После одобрения явно задай `OPENAI_TTS_MODEL=gpt-realtime-2.1-mini` на
  общем API. Само объединение ветки не включает Realtime: по умолчанию
  остаётся `tts-1`, который после отключения надо будет заменить.
- **Кэши:** не удаляй проверенные переводы `v17` или старые MP3 перед
  выкатом. Серверный кэш для новой озвучки отделён по модели и голосу,
  поэтому старые MP3 не попадут в новый `/tts`. После одобрения прогрей
  новый серверный кэш теми же `text_th` и `voice`, что отправляют клиенты,
  для согласованных фраз ситуаций. Код не публикует и не прогревает
  ничего сам. Уже сохранённые на iPhone записи и старые голосовые
  сообщения Telegram останутся прежними — смена сервера не меняет их задним
  числом. В Realtime `nova` заменяется на `marin`, `onyx` — на `cedar`.
- **Расход:** для сопоставимого замера запусти `--phase speech` и
  `--phase translation` раздельно, с новыми `--out`. Замеряй каждый этап
  отдельным ключом/проектом или в изолированном окне без другого трафика.
  В `--phase speech` запросы `gpt-transcribe` — лабораторная проверка:
  не включай их в себестоимость обычной озвучки. Chirp измеряй отдельно
  по Google Cloud Billing: запрос напрямую к Google не меряет задержку
  будущего Taika API с этим провайдером.
  В OpenAI Usage снимай расход по модели, включая неудачные попытки.
  Отдельно замерь полный голосовой диалог (старт, 8 реплик, подсказка и
  повтор распознавания). Отмечай число доставленных ответов и cache miss.
  Деление общей суммы на все запросы, включая попадания в кэш, скроет
  цену новой фразы; деление только на успешные ответы без учёта неудачных
  попыток занизит фактический расход.

До отключения моделей можно временно вернуть старые значения через переменные
Railway. После отключения такой откат не восстановит генерацию.
Старый кэш после этой даты годится только для уже записанных фраз. Решение
по голосу стоит принять до конца декабря. Если Realtime не проходит проверку,
кандидат на независимый резерв — [Google Cloud Chirp 3 HD](https://docs.cloud.google.com/text-to-speech/docs/chirp3-hd)
с тайским `th-TH` (например, `th-TH-Chirp3-HD-Achernar`), синхронным MP3.
Проверить тем же корпусом, включая время ответа и стоимость; в проде резерв
не настроен. Если нужен переход, сохраняем формат `/tts` и отдельный кэш.
