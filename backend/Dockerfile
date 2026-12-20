# база пинуется по дайджесту: плавающий тег переносит сборку на другой образ
# незаметно для нас — и то, что проверено, перестаёт быть тем, что выкачено
# Alpine (musl): в базе Debian оставались High без исправления у дистрибутива в
# glibc, libstdc++, sqlite и libacl, которые не убрать из образа. Все колеса
# из lock-файла есть под musllinux, Python тот же.
FROM python:3.15.3-alpine3.25@sha256:13776e2caf0d34b5e76aedb7cec8682d4912b694e2cfda15ec7391124c1d211b

# Исправления базы из репозитория Alpine: upgrade подтягивает все вышедшие (сборка
# выпуска идет без кеша слоев), нижние границы - те, что закрывают известные High.
# Нижняя граница, а не точная версия: Alpine держит только последнюю сборку пакета.
RUN apk upgrade --no-cache \
    && apk add --no-cache 'busybox>=1.38.0-r13' 'busybox-binsh>=1.38.0-r13' \
       'ssl_client>=1.38.0-r13' 'sqlite-libs>=3.54.1-r1'

WORKDIR /srv

COPY pyproject.toml requirements.lock ./
# Зависимости — строго из lock-файла и только с совпавшими хешами: без него дерево
# зависимостей резолвилось на прод-хосте в момент сборки, то есть выкатывалось
# что-то, чего никто не проверял (и что мог подменить кто угодно на пути к PyPI).
# --only-binary: только готовые колеса (сборочных инструментов в образе нет, а
# сборка из исходников на месте - это код, которого никто не проверял).
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock
COPY app ./app
# Пакет не собираем: сборка wheel тянула бы с PyPI сборщик (hatchling) последней
# версии и без хешей, то есть ровно то, от чего защищает lock-файл выше. Код
# импортируется прямо из /srv - и приложением, и alembic, и `python -m app.*`.
ENV PYTHONPATH=/srv

COPY alembic.ini ./
COPY alembic ./alembic

# Не root: любая дыра в приложении иначе сразу даёт нулевой uid со всеми
# возможностями по умолчанию и правом писать в каталог, который потом читает
# помощник на хосте. Каталог данных монтируется снаружи, поэтому его владельца
# выставляем здесь же - на уже существующих установках файлы могли быть от root.
# uid и gid 10001 - как раньше: ops/data-owner.sh дает бэкенду запись в data/
# через группу 10001.
RUN addgroup -S -g 10001 noderoost \
    && adduser -S -D -u 10001 -G noderoost -h /home/noderoost -s /sbin/nologin noderoost
# Байткод складываем на этапе сборки, пока есть root: иначе первый импорт от
# 10001 упирается в недоступный для записи /srv, __pycache__ не создается, и
# каждый старт заново компилирует весь пакет.
# Импорт приложения и модулей на C-расширениях - проверка, что колеса под musl
# встали: ошибка здесь лучше, чем падение контейнера после выкатки.
RUN python -m compileall -q /srv/app \
    && python -c "import sqlite3, ssl, zoneinfo, asyncpg, bcrypt, cryptography, greenlet, uvloop, httptools, app.main"
USER 10001

EXPOSE 8000
# Проверка записи в /data до миграций: без нее панель поднимается как обычно, а
# непонятные отказы приходят потом по одному - бэкап, DNS, зеркало пакетов.
# Access log пишет nginx, где пути с токенами маскируются.
CMD ["sh", "-c", "if [ ! -w /data ]; then echo \"FATAL: /data is not writable for uid $(id -u). Run 'sudo ops/data-owner.sh' on the host.\" >&2; exit 1; fi; alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log"]
