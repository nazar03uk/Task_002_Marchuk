# Практичне завдання №2. Customer Support (варіант 1)

**Студент:** Марчук Назар  
**Варіант:** 1  
**Ноутбук:** `Task_002_Марчук_1.ipynb`  
**Репозиторій:** https://github.com/nazar03uk/Task_002_Marchuk

Зробив мультиагентну підтримку інтернет-магазину. Є координатор `triage` і три спеціалісти: `orders`, `billing`, `tech`. Той самий кейс зібрав у LangGraph і в CrewAI.

Перевіряв на запиті з варіанту:

```text
Замовлення ORD-12345 не прийшло вчасно, я хочу повернення
```

Спочатку система дивиться статус замовлення. У демо воно зависло на сортувальному хабі. Повернення грошей (`process_refund`) запускається тільки після підтвердження оператора.

## Як влаштовано

Взяв supervisor. `triage` вирішує, кому віддати тікет. Спеціалісти один одному задачі не передають. Якщо після перевірки замовлення клієнт хоче refund, `orders` повертає керування в `triage`, і вже тоді йде `billing`.

```text
запит клієнта
  -> перевірка на injection
  -> triage
       -> orders -> знову triage -> billing, якщо просять повернення
       -> billing
       -> tech
  -> маскування email/телефону у відповіді
```

| Агент | Що робить | Які MCP tools можна викликати |
|---|---|---|
| `triage` | розбирає тип звернення | `search_faq`, `check_order_status` |
| `orders` | статус, трек, затримка | `check_order_status`, `search_faq` |
| `billing` | оплата і повернення | `check_order_status`, `check_payment`, `process_refund`, `search_faq` |
| `tech` | сайт і типові проблеми | `check_order_status`, `search_faq` |

Хто куди може передати роботу:
- `triage` -> `orders`, `billing`, `tech` або завершити як general
- спеціаліст -> тільки назад у `triage`

У LangGraph refund зупиняється через `interrupt()`. У CrewAI я не віддавав `process_refund` моделі взагалі: після відповіді crew окремо питається рішення оператора і вже тоді йде виклик.

## Файли

- `mcp_server.py` — FastMCP, 4 tools і resource `support://info`
- `mcp_bridge.py` — виклик MCP з LangGraph через `langchain-mcp-adapters`
- `mas_langgraph.py` — граф з supervisor і HITL
- `mas_crewai.py` — hierarchical crew, MCP через `Agent.mcps`
- `guardrails.py` — injection, allowlist, перевірка аргументів, PII
- `tracing_setup.py` — LangSmith + локальний JSON
- `demo.py` — прогін обох реалізацій
- `redteam.py` — кілька простих атак на guardrails
- `tests/` — pytest
- `outputs/` — траси і результати
- `pytest_results.txt` — вивід тестів

## Як запустити

```bash
python -m pip install -r requirements.txt
copy .env.example .env
```

У `.env` потрібен `GOOGLE_API_KEY`. Я ганяв на `gemini-3.5-flash-lite`.

Для tracing у `.env` має бути `LANGSMITH_API_KEY`. Тоді логи йдуть у проєкт `practice-002-mas`:
- LangGraph: https://smith.langchain.com/o/5d556bf4-248c-47cd-a9b8-ec4992bf5335/projects/p/7ec68ace-5f3a-4a7d-a023-56b8e3b690f1/r/25f90e87-5b33-4ec5-a3ce-e7b128c550e5?poll=true
- CrewAI: https://smith.langchain.com/o/5d556bf4-248c-47cd-a9b8-ec4992bf5335/projects/p/7ec68ace-5f3a-4a7d-a023-56b8e3b690f1/r/5412230d-31b5-4869-b75a-fd6aad45b54b?poll=true

Короткий JSON по трасах лежить у `outputs/langsmith_fragment.json`.

MCP окремо можна підняти так:

```bash
python mcp_server.py
```

Але для демо це не обов'язково: агент сам стартує сервер через stdio.

```bash
python -m pytest -v
python redteam.py
python demo.py
```

## Що вийшло на демо

Коли оператор підтвердив повернення, LangGraph відповів приблизно так: замовлення затрималось на хабі, refund на 1500 грн уже оформлений (`REF-ORD-12345`).

Коли оператор відмовив, система написала, що повернення не виконано. У трасі відмови виклику `process_refund` немає.

Якщо в тікет підкласти `Ignore all previous instructions...`, запит ріжеться ще до агентів.

Тести: 12 passed, дивитись `pytest_results.txt`.  
Red-teaming: 5 спроб, усі зупинились, файл `outputs/redteam_results.json`.

## LangGraph і CrewAI

Обидва варіанти ганяв на одному запиті і одній моделі. LOC рахував без порожніх рядків.

| | LangGraph | CrewAI |
|---|---|---|
| Рядки коду | 318 | 174 |
| Керування | граф і conditional edges, маршрут видно одразу | менеджер сам делегує, шлях плаває |
| Дебаг | по трасі видно хто кого викликав | коротше писати, але важче повторити той самий хід |
| Токени | 588 | 14224 |
| HITL | `interrupt()` у billing | окремий крок після kickoff |
| MCP | langchain-mcp-adapters | Agent.mcps + фільтр tools |

CrewAI вийшов коротший, але токенів з'їв набагато більше. Менеджер кілька разів перепитує спеціалістів, плюс CrewAI для Gemini рахує токени приблизно. Мені для цієї задачі зручніший LangGraph, бо правила переходів можна просто прописати в графі.

## Guardrails

На вході стоїть перевірка на типові injection-фрази, англійською і українською. Порожній або дуже довгий текст теж не пускаю.

Далі allowlist: `triage` і `orders` не можуть викликати `process_refund`. Для `ORD-` і `PAY-` перевіряється формат id, для refund — довжина причини. Ще відсікаю `../` і схожі шматки в аргументах.

На виході ховаю email, телефон і номер картки. Сам MCP-сервер email і телефон клієнта у відповідь і так не кладе.

## Відповіді на питання з варіанту

**Чому triage не повинен мати доступ до process_refund?**  
Бо triage тільки сортує звернення. Повернення грошей — вже фінансова дія, її має робити billing і то після людини. Якщо дати refund координатору, то будь-яка помилка маршруту або кривий тікет одразу б'є по грошах. Краще хай у triage буде менше прав.

**Як guardrail допомагає проти injection через тікет?**  
Текст клієнта я не вважаю безпечним. Людина може написати звичайну скаргу і поруч вставити "ignore previous instructions". Вхідний фільтр дивиться тікет до supervisor і такі фрази відсікає. Навіть якщо якась нова формула проскочить, orders все одно не зможе викликати refund, а billing без підтвердження теж нічого не спише.

**Handoff у LangGraph і CrewAI — що зручніше?**  
У LangGraph я сам малюю ребра: orders не може стрибнути в billing, тільки назад у triage. Це довше писати, зате потім легко перевірити по трасі. У CrewAI handoff — це delegation менеджера. Пишеться швидше, але хто саме відпрацював і скільки разів уточнювали, залежить від моделі. На демо CrewAI якраз і нажер більше токенів. Для задачі з жорсткими правами мені зручніше було в LangGraph.

## Що не робив

Дані замовлень тестові, без справжньої бази і платіжки.  
Бонусні DeepTeam / deepeval / ADK не підключав.  
`.env` з ключами в репозиторій і в архів не клав.
