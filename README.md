# Autonomous Browser Agent

Автономный AI-агент, который управляет реальным браузером и решает многошаговые задачи, поставленные текстом. Стек: **Python + Playwright + OpenAI Chat Completions (tool calling)**.

> Можно использовать любой OpenAI-совместимый endpoint: укажите `OPENAI_BASE_URL` — это позволяет бесплатно гонять, например, GLM-4.6 через `https://api.z.ai/api/coding/paas/v4` с тем же кодом.

Никаких заготовок сценариев, преднаписанных селекторов или подсказок про конкретные сайты — агент сам разбирается со страницей в режиме реального времени.

## Быстрый старт

```bash
# 1. Виртуальное окружение (уже есть .venv/)
source .venv/bin/activate

# 2. Зависимости
pip install -r requirements.txt
playwright install chromium       # либо `playwright install chrome` для обычного Chrome

# 3. API-ключ
cp .env.example .env
# открыть .env и вписать OPENAI_API_KEY=sk-...
# (опционально OPENAI_MODEL, OPENAI_BASE_URL)

# 4. (Опционально) Залогиниться на нужных сайтах в персистентном профиле
python manual_login.py            # либо `python manual_login.py https://mail.yandex.ru`

# 5. Запуск
python run.py
```

Появится окно браузера и REPL в терминале. Пишите задачу — агент работает на ваших глазах.

```
task › открой ya.ru и найди три самые свежие новости про OpenAI
```

Чтобы выйти из REPL — `q` или `Ctrl+D`.

## Примеры задач, на которых протестировано

```
task › прочитай последние 10 писем в моей яндекс-почте и удали спам
task › найди на hh.ru три подходящие AI-инженер-вакансии и подготовь отклик
task › открой википедию и расскажи мне 5 интересных фактов про осьминогов
```

Перед каждой задачей агент будет вызывать `snapshot`, чтобы понять состояние страницы. Если нужны данные, которых нет в задаче (например, выбор между двумя похожими вакансиями), агент задаст вопрос через `ask_user`.

## Архитектура

```
┌─────────────┐  task         ┌──────────────────┐  tool_use      ┌────────────────┐
│   CLI/REPL  │ ────────────► │   Agent (ReAct)  │ ─────────────► │ ToolDispatcher │
│  (rich UI)  │  ◄──events──  │  Anthropic API   │  ◄──result───  │  + Browser     │
└─────────────┘               └──────────────────┘                └────────────────┘
                                       ▲                                  │
                                       │                                  ▼
                                       │                        ┌──────────────────┐
                                       │   page_snapshot.js     │  Playwright      │
                                       └────────────────────────│  + persistent    │
                                          numbered DOM nodes    │  profile         │
                                                                └──────────────────┘
```

### Компоненты

| Файл | Что делает |
|---|---|
| `agent/agent.py` | ReAct loop: один шаг = вызов OpenAI + выполнение всех `tool_calls` |
| `agent/browser.py` | Обёртка над Playwright; persistent context, действия по числовому id |
| `agent/page_snapshot.js` | JS, инжектируемый в страницу: помечает все видимые интерактивные элементы атрибутом `data-agent-id` и возвращает структурированный снимок |
| `agent/tools.py` | JSON-схемы tools для OpenAI Chat Completions + диспетчер вызовов |
| `agent/prompts.py` | Системный промпт |
| `agent/config.py` | Загрузка `.env`, дефолты |
| `agent/cli.py` | Интерактивный REPL с rich-выводом мыслей/действий/результатов |

### Tools, которые есть у агента

`snapshot`, `navigate`, `click`, `type_text`, `press_key`, `scroll`, `go_back`, `go_forward`, `wait`, `list_tabs`, `switch_tab`, `ask_user`, `complete`.

Никаких операций уровня "найди вакансию" или "положи в корзину" — только примитивы. Логику собирает сам агент.

### Как идентифицируются элементы

Никаких заранее заданных CSS/XPath. На каждый `snapshot`:

1. JS обходит light DOM **и** shadow DOM.
2. Отбирает все *видимые* + *интерактивные* элементы (по тегу, ARIA-role, `tabindex`, `onclick`, `contenteditable`).
3. Каждому присваивает свежий числовой id и навешивает `data-agent-id="N"`.
4. Возвращает в модель список вида:

```
[42] button "Войти" (type=submit)
[43] textbox "Email" (placeholder="you@example.com")
[44] link "Забыли пароль?" (href=https://...)
```

Агент ссылается на элемент только по этому id. Контроллер находит его через `[data-agent-id='42']` — без знания внутренних селекторов сайта.

### Продвинутые паттерны

1. **ReAct.** На каждом шаге модель пишет короткие рассуждения в `content`, затем выбирает действие через `tool_calls`.
2. **Reflection on failure.** Ошибки tool возвращаются как `role=tool` сообщение с текстом `ERROR: ...`. Модель видит это и пробует другую стратегию (другой элемент, скролл, ожидание).
3. **Context window management.** Каждый `snapshot` объёмный (до 8 КБ). Поэтому старые снимки в истории заменяются плейсхолдером `[snapshot omitted — replaced for context window]`, оставляются только последние `snapshots_to_keep_full=3`. Свежий снимок агент всегда может пересоздать.
4. **Human-in-the-loop.** Tool `ask_user` останавливает loop и передаёт вопрос человеку; ответ возвращается агенту следующим user-сообщением.

### Управление состоянием браузера

* `launch_persistent_context(user_data_dir=...)` — куки и логины переживают перезапуски (та же папка `./user_data/`, что использует `manual_login.py`).
* Подписка на событие `page` — если сайт открыл новую вкладку (popup, target=\_blank), агент автоматически переключится на неё.
* Лёгкий stealth: убираем `navigator.webdriver`, ставим `--disable-blink-features=AutomationControlled`.
* По умолчанию запускается **настоящий Chrome** (channel=chrome), что важно для сайтов с антибот-проверками. Поменять на встроенный Chromium: `BROWSER_CHANNEL=chromium` в `.env`.

## Чего в реализации намеренно нет

* Никаких заготовок шагов под конкретные задачи (удаления спама, оформления заказа).
* Никаких хардкоженных селекторов и URL — модель сама находит элементы и пути.
* Никаких подсказок типа "страница вакансий /vacancies" или "кнопка с текстом 'Заказать'" в коде.

Это всё ответственность модели в момент исполнения.

## Ограничения и компромиссы

* **Speed vs. cost.** Каждый шаг = один вызов OpenAI. На задачу типа "ответить на 3 вакансии" уходит ~30–60 шагов. С `gpt-4o` это ~$0.20–0.50, c `gpt-4o-mini` ~$0.01–0.03 (но качество tool-calling заметно ниже). Бесплатно — GLM-4.6 через z.ai endpoint.
* **CAPTCHA и antibot.** Не пытается обходить — если упрётся, попросит пользователя помочь.
* **Iframes.** v1 в кросс-фреймах работает ограниченно: snapshot читает только основной фрейм + shadow DOM. Это покрывает 95% случаев, но не Stripe-checkout, например.
* **Streaming.** Сейчас вызовы синхронные (`messages.create`). Стриминг — TODO; на UX почти не влияет, тк сообщения умеренного размера.

## Структура файлов

```
ai_test/
├── agent/
│   ├── agent.py            # ReAct loop, history compression
│   ├── browser.py          # Playwright wrapper
│   ├── cli.py              # REPL
│   ├── config.py           # .env
│   ├── page_snapshot.js    # DOM tagging script
│   ├── prompts.py
│   └── tools.py            # JSON schemas + dispatcher
├── manual_login.py         # «открыть браузер, я залогинюсь руками»
├── run.py                  # точка входа
├── requirements.txt
├── .env.example
└── user_data/              # persistent browser profile
```

## Откуда брались архитектурные решения

* Идея *numbered DOM tagging* вместо accessibility tree / vision — взято из подходов вроде `browser-use` и из ранних эксплораций Anthropic Computer Use. На длинной траектории DOM с id оказывается дешевле по токенам, чем screenshots, и точнее, чем чистый accessibility tree.
* ReAct + reflection on tool errors — стандартный паттерн агентов; реализуется тут максимально просто через `is_error=true` в `tool_result`.
* Prompt caching и компрессия снимков — практические оптимизации, без них на 30+ шагах контекст переполнится.

## Лицензия

MIT (по необходимости).
# ai-brauser
# ai
