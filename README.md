# 📝 Telegram-бот «Список дел» с напоминаниями

Бот для ведения списка задач с напоминаниями. Работает в режиме **webhook** (aiogram 3.4.1 + aiohttp),
хранит данные в SQLite (aiosqlite) и готов к деплою на **Railway** «из коробки».
Весь код — в одном файле `main.py`.

## Возможности

- `/start` — приветствие и inline-меню: «➕ Добавить», «📋 Список», «❓ Помощь», «🌍 Часовой пояс»
- `/add <текст>` — добавить задачу; **сразу после добавления бот спрашивает время напоминания**
  (кнопки «⏰ Выбрать время», «Без напоминания», быстрые `30s`, `5m`, `10m`, `1h`, `2h`, `1d`, или напиши своё — `в 15:30`, `через час`)
- `/list` — нумерованный список задач с эмодзи статуса (⬜ активно / ✅ выполнено), напоминанием и кнопками быстрых действий
- `/done <номер>` — отметить задачу выполненной (есть `/undone <номер>` — вернуть в работу)
- `/del <номер>` — удалить задачу (с подтверждением кнопками)
- `/remind <номер> <время>` — установить напоминание:
  - `30s`, `5m`, `10m`, `1h`, `2h`, `1d`, `1h30m`
  - `через 5 минут`, `через час`, `через неделю`
  - `в 15:30` — сегодня/завтра в это время **по часовому поясу твоего города**; можно указать город явно: `в 15:30 СПб`, `в 15:30 Мск`
- `/tz` — выбрать часовой пояс (город): Москва, Санкт-Петербург, Калининград, Самара, Екатеринбург, Новосибирск, Красноярск, Иркутск, Владивосток (можно текстом: «Питер», «СПб», «ЕКБ», «НСК»…) или кнопкой
- `/cancel` — отменить текущее действие
- `/help` — справка
- Фоновая проверка напоминаний каждые 10 секунд; время в БД хранится в UTC (ISO), на экране — в поясе пользователя (`15:30 · СПб`)
- Все сообщения — `parse_mode="HTML"`, пользовательский ввод экранируется

## Структура проекта

```
.
├── main.py            # весь код бота: хэндлеры, БД, HTTP-сервер, воркер напоминаний
├── requirements.txt   # зависимости (закреплённые версии)
├── .python-version    # 3.11 (используется Nixpacks/Railpack при деплое)
├── README.md
├── .env.example       # пример переменных окружения для локального запуска
└── .gitignore
```

## Переменные окружения

| Переменная              | Обязательна | Описание                                                          |
|-------------------------|:-----------:|-------------------------------------------------------------------|
| `BOT_TOKEN`             | да          | Токен бота от @BotFather                                          |
| `WEBHOOK_SECRET`        | рекомендуется | Случайная строка; проверяется в заголовке `X-Telegram-Bot-Api-Secret-Token` |
| `RAILWAY_PUBLIC_DOMAIN` | на Railway автоматически | Домен сервиса (без `https://`). Если не задан — `setWebhook` не вызывается, в лог пишется предупреждение |
| `DATABASE_PATH`         | нет         | Путь к файлу SQLite (по умолчанию `./bot.db`)                     |
| `PORT`                  | нет         | Порт HTTP-сервера (по умолчанию `8080`, Railway подставляет сам)  |

HTTP-эндпоинты:

- `POST /telegram/webhook` — приём update от Telegram (проверяет secret token, отвечает `200 OK`)
- `GET /healthz` — healthcheck Railway: `200 {"status":"ok"}`

---

## Шаг 1. Получить `BOT_TOKEN` у @BotFather

1. Открой Telegram и найди официального бота **[@BotFather](https://t.me/BotFather)** (синяя галочка).
2. Отправь команду `/newbot`.
3. Введи **имя** бота (отображается в чате), например `Мой список дел`.
4. Введи **username**, он должен заканчиваться на `bot`, например `my_todo_reminder_bot`.
5. BotFather пришлёт сообщение с токеном вида `123456789:AAH...` — это и есть `BOT_TOKEN`.
   Никому его не показывай: по нему можно управлять ботом.

Позже токен можно посмотреть снова: `/mybots` → выбрать бота → `API Token`.

## Шаг 2. Загрузить проект в GitHub

Проект уже содержит `main.py`, `requirements.txt`, `README.md` и `.gitignore`
(файл `bot.db` и `.env` в репозиторий не попадают — это важно, чтобы не слить токен и базу).

```bash
cd "путь/к/папке/проекта"
git init
git add .
git commit -m "Telegram todo bot with reminders (Railway webhook)"
git branch -M main
git remote add origin https://github.com/<ТВОЙ_ЛОГИН>/<ИМЯ_РЕПОЗИТОРИЯ>.git
git push -u origin main
```

Репозиторий можно сделать приватным — Railway умеет деплоить и приватные репозитории.

## Шаг 3. Задеплоить на Railway

1. Зайди на [railway.com](https://railway.com) и войди через GitHub.
2. Нажми **New Project** → **Deploy from GitHub repo** → выбери свой репозиторий.
   (Если репозитория нет в списке — нажми `Configure GitHub App` и дай Railway доступ.)
3. Railway определит Python-проект (Nixpacks/Railpack) и установит `requirements.txt`.
   Версия Python берётся из файла `.python-version` в корне (`3.11`), поэтому сборка стабильна.
   Если на вкладке **Settings → Deploy → Custom Start Command** команда не определилась автоматически —
   пропиши её вручную: `python main.py`. (Railway определяет команду сам через Nixpacks,
   см. [Build and Start Commands](https://docs.railway.com/reference/build-and-start-commands).)
4. Открой сервис → вкладка **Variables** → **Raw Editor** (или `New Variable`) и добавь:

   | Variable         | Value                                  |
   |------------------|----------------------------------------|
   | `BOT_TOKEN`      | токен от @BotFather                    |
   | `WEBHOOK_SECRET` | любая случайная строка, например `openssl rand -hex 24` |

   `PORT` и `RAILWAY_PUBLIC_DOMAIN` Railway подставляет сам — добавлять их не нужно
   ([Variables Reference](https://docs.railway.com/variables/reference)).
5. Перейди на вкладку **Settings** → **Networking → Public Networking** → **Generate Domain**.
   Railway выдаст домен вида `mybot-production-xxxx.up.railway.app` и добавит
   переменную `RAILWAY_PUBLIC_DOMAIN` (подставляется Railway автоматически, формат `example.up.railway.app`).
   После этого сервис перезапустится и при старте вызовет `setWebhook`.
   Подробнее: [Public Networking](https://docs.railway.com/networking/public-networking).
6. Проверь, что сервис жив: открой в браузере
   `https://<твой-домен>.up.railway.app/healthz` — должно вернуться `{"status":"ok"}`.
7. Открой бота в Telegram и отправь `/start` — должно прийти приветствие с кнопками
   «➕ Добавить», «📋 Список», «❓ Помощь».

Полезно: вкладка **Deployments → View Logs** показывает логи в реальном времени.
При успешном старте там будут строки `✅ Webhook установлен: https://.../telegram/webhook`,
`🌐 HTTP-сервер слушает 0.0.0.0:...` и `⏰ Фоновая проверка напоминаний запущена`.

## Шаг 4. Подключить Railway Volume для SQLite

Без Volume файл `bot.db` живёт в контейнере и пропадает при каждом передеплое/рестарте.
Чтобы задачи сохранялись, подключи постоянный диск:

1. Открой сервис → **Settings** → **Volumes** → **Add Volume** (или `+ Volume` в меню сервиса).
   Можно также через Command Palette (`Ctrl/Cmd+K`) → *Create volume* → выбрать сервис.
2. Укажи **Mount path**: `/app/data` — путь становится абсолютной директорией внутри контейнера
   ([Using Volumes](https://docs.railway.com/volumes)).
3. Сохрани. Railway перезапустит сервис с примонтированным диском.
4. Во вкладке **Variables** добавь переменную:

   | Variable        | Value              |
   |-----------------|--------------------|
   | `DATABASE_PATH` | `/app/data/bot.db` |

5. Передеплой сервис (Railway сделает это сам после изменения переменных).
   В логах появится `SQLite готова: /app/data/bot.db`.
   Каталог создаётся автоматически, если его ещё нет.

Проверка: добавь задачу, сделай `Redeploy` сервиса — задача должна остаться в `/list`.

## Шаг 5. Как обновлять

1. Внеси изменения в код локально.
2. Закоммить и запушь:

   ```bash
   git add .
   git commit -m "Что изменилось"
   git push
   ```

3. Railway автоматически соберёт и задеплоит новую версию (по умолчанию у сервиса из GitHub
   включён Auto Deploy на push в подключённую ветку; если выключал — включи в Settings → Source).
   Следи за сборкой во вкладке **Deployments**.
4. При старте бот заново вызовет `setWebhook` — отдельно ничего настраивать не нужно.

---

## Локальный запуск (по желанию)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env      # и заполни BOT_TOKEN (WEBHOOK_SECRET можно оставить пустым)
python main.py
```

Без `RAILWAY_PUBLIC_DOMAIN` бот поднимет HTTP-сервер (`http://localhost:8080/healthz`),
но не будет вызывать `setWebhook` — в логе появится предупреждение. Для полноценной
локальной проверки удобно использовать туннель (например, `cloudflared tunnel --url http://localhost:8080`)
и задать `RAILWAY_PUBLIC_DOMAIN` = выданный туннелем домен.

## Возможные проблемы

| Симптом | Причина и решение |
|---------|-------------------|
| В логах `⚠️ Переменная RAILWAY_PUBLIC_DOMAIN не задана` | Не нажата кнопка **Generate Domain** в Settings → Networking. Нажми и перезапусти сервис |
| Бот молчит, `/healthz` отвечает | Проверь логи: `❌ Telegram отклонил запрос: проверь BOT_TOKEN` — неверный токен в Variables |
| `Webhook: неверный secret token` в логах | `WEBHOOK_SECRET` изменили после установки webhook. Перезапусти сервис — бот переустановит webhook с новым секретом |
| Задачи пропали после передеплоя | Не подключён Volume или не задан `DATABASE_PATH=/app/data/bot.db` (см. Шаг 4) |
| Railway пишет «No start command» | В Settings → Deploy → Custom Start Command укажи `python main.py`; убедись, что `main.py` и `requirements.txt` лежат в корне репозитория |
