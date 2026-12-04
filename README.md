# Отклики

Локальное приложение для поиска вакансий в Telegram и подготовки откликов с резюме.

![Рабочая очередь приложения](docs/images/workspace.png)

## Требования

- Для запуска без Docker: Python 3.12 с `pip` и `venv`, Git для клонирования репозитория.
- Для работы: аккаунт Telegram с [API ID и API hash](https://my.telegram.org/apps), резюме в PDF или DOCX и доступ к DeepSeek либо совместимому с OpenAI Chat Completions API с поддержкой JSON-ответов.
- Для запуска в контейнере вместо Python нужен Docker с Compose v2.24 или новее.

## Запуск без Docker

В Windows откройте PowerShell:

```powershell
git clone https://github.com/xtalia/resume-outbox.git
cd resume-outbox
powershell -ExecutionPolicy Bypass -File .\run-local.ps1
```

Скрипт создаст `.venv` и установит зависимости из `requirements.txt`. В Linux/macOS из каталога проекта можно запустить `sh run-local.sh` при установленном Python 3.12.

## Запуск в Docker

Из каталога проекта выполните:

```sh
docker compose up --build -d
```

Откройте [localhost:8080](http://localhost:8080/), подключите Telegram и настройте модель в разделе «Аккаунт». Локальный запуск останавливается через Ctrl+C, контейнер — командой `docker compose stop`.

Ключи, сессия Telegram и резюме хранятся без шифрования: ограничьте доступ к локальной папке `data/` или тому Docker и не публикуйте их.

[Подробное руководство](docs/guide.md) — настройка API, переменные окружения, хранение данных, использование приложения и устранение неполадок.
