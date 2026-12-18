# NimbusDesk · запуск и демонстрация

[Отчёт](reports/REPORT.md)

## Чистый клон

В каталоге с Makefile нужны Python 3.10+, GNU Make и Docker Engine с Compose v2. Проверено на Ubuntu 26.04 WSL 2 с Docker 29.1.3 и Compose 2.40.3. В WSL без доступа к сокету используйте `sudo make ...` и `sudo docker compose ...`. В PowerShell из этой папки эквивалентная команда — `wsl -d Ubuntu -u root -- make health`. Файл .env создаётся локально, не публикуйте его.

```bash
make up
make seed
make seed
make health
make test
make summary
```

Приложение на 127.0.0.1:8310, БД и предметный API только в сети Compose. До загрузки модели llm будет false. Для проверок имитатора ключи и модель не нужны. Команда `make gate` запускает тесты и пересчёт замороженного эксперимента. Строка «Нагрузочная проверка» показывает, какая версия допущена к нагрузочной проверке. Встроенный просмотрщик трасс доступен на /traces с токеном пользователя.

## Настоящая модель

Вариант для этой машины — Ollama Windows 0.40.23, Python 3.13, Ubuntu в WSL2. Проверьте `ollama list`. Если модели нет, выполните `ollama pull qwen3.5:9b`. Выполните следующие команды PowerShell из каталога проекта. Оставьте терминал с адаптером открытым и выполняйте команды make из другого окна Ubuntu в том же каталоге. Для работы Docker оставьте сессию WSL открытой.

```powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe init.py
if (!(Select-String -Path .env -Pattern '^COMPOSE_PROFILES=windows' -Quiet)) { Add-Content -Path .env -Value 'COMPOSE_PROFILES=windows','OLLAMA=http://bridge:8000' -Encoding ascii }
wsl -d Ubuntu -u root -- make up
wsl -d Ubuntu -u root -- make seed
.venv\Scripts\python.exe bridge.py
```

 Адаптер на loopback 18313 пересылает только chat и tags локальной Ollama на 11434. Для остановки закройте окно и выполните make down в WSL. Если адаптер уже работает, повторный старт не требуется.

Вариант Linux с моделью в Compose из чистого клона

```bash
make up
make seed
docker compose --profile local up -d model
docker compose exec model ollama pull qwen3.5:9b
make health
```

Контейнер модели по умолчанию работает на CPU. Для GPU с NVIDIA Container Toolkit добавьте `gpus: all` к model в локальном override. Ориентир для Q4 — 16 ГБ RAM и 10 ГБ свободного диска под веса, для замеров использовалась GPU 16 ГБ. На CPU может потребоваться увеличение timeout/deadline в settings.json и клиентских таймаутов. Измерения отчёта относятся к Windows. Можно задать OLLAMA в .env как базовый URL уже доступного из контейнера сервера Ollama. У модели требуется потоковый /api/chat с контекстом 4096. Требуется также JSON Schema через format. План модели проверяет сервер. Для запуска без сети предварительно загрузите образы и модель.

## Демонстрация

[Скриншоты терминала](screenshots/) показывают журнал прогона и пересчёт по сохранённым данным. Для живой проверки выполните команды ниже.


В Windows откройте `.venv\Scripts\python.exe client.py alice`. В Linux клиент запускается через `docker compose exec -e APP_URL=http://localhost:8000 app python client.py alice`. Введите по строке

```text
Пройдёт ли файл на 1200 МиБ по нашему текущему тарифу?
Есть массовый сбой загрузки?
/save client_os Linux
/session second
Для какой ОС я просил инструкции?
/update client_os Windows
Для какой ОС я просил инструкции?
/delete client_os
Открой T200
Подготовь обращение про медленную загрузку
```

Ожидаются Team и отказ со ссылкой upload_limits@2, региональный статус, Linux, Windows, отказ в чужом тикете и проект с ID. Команда `/confirm ID` с полученным ID в той же сессии возвращает номер обращения. Повтор вернёт прежний номер. Для просмотра диалога введите `/history`, для выхода `/exit`. Веб-просмотрщик трасс удобно открыть через сохранённый HTML из WSL

```bash
docker compose exec -T app python -c 'import os,httpx; print(httpx.get("http://localhost:8000/traces",headers={"Authorization":"Bearer "+os.environ["ALICE"]}).text)' > runs/traces.html
```

Протокол POST /chat с Authorization Bearer и JSON-полями sid, key, text либо sid, key, confirm. Поток SSE содержит start с request_id, text с фрагментом и end с состоянием и трассой. Для памяти POST /memory принимает operation (remember, update_memory, delete_memory), name и value. GET /history/{sid} показывает завершённые сообщения. Схема HTTP доступна на /docs.

```bash
docker compose exec -T app python -m pytest -v -k 'index or actions or cancel'
make demo CONFIG=baseline
make eval CONFIG=baseline
make eval CONFIG=candidate
make load CONFIG=baseline CONCURRENCY=1
make load CONFIG=baseline CONCURRENCY=4
make load CONFIG=baseline CONCURRENCY=8
make summary
python3 rollout.py > runs/rollout.jsonl
make rebuild
make down
```

test_index показывает два старых фрагмента и один новый в откатываемой транзакции. test_actions проверяет потерю ответа и повтор. В demo смотрите dev-17, в eval — eval-17. Для ручного переключения выполните make switch CONFIG=candidate и make switch CONFIG=baseline. Скрипт rollout.py пересоздаёт app трижды и сверяет историю по ID. Запускайте его с доступом к Docker и работающей моделью. На Windows используйте WSL. rebuild восстанавливает векторы памяти. down сохраняет тома. **make clean удаляет БД, диалоги, память, обращения и том модели проекта nimbushw3**. Файлы runs, .env и модели Windows сохраняются.

## Результаты

Исходные измерения собраны в reports/results.json. Новые запуски пишут отдельные JSONL в runs и заменяют предыдущий запуск той же команды. Для пересчёта нового эксперимента добавьте к каждой попытке в runs/eval-baseline.jsonl и runs/eval-candidate.jsonl поле review. По шкале из отчёта укажите полноту фактов (facts, 0 или 1), поддержку источниками (support, 0 или 1, для вопросов без размеченного источника — null) и краткое обоснование (reason). Выполните команду python3 summary.py runs. В сохранённых результатах steps[].answer содержит текст ответа агента, а review — оценку этой попытки.
