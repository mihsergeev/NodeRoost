# база пинуется по дайджесту: плавающий тег переносит сборку на другой образ
# незаметно для нас — и то, что проверено, перестаёт быть тем, что выкачено
FROM python:3.15.3-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

# DSA-6613-1: require Debian's security fix for the runtime zlib package.
# OpenSSL 3.5.10-1~deb13u1 from Debian security: the base image ships 3.5.9,
# flagged by the image scan with fixed High findings.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade zlib1g \
       openssl libssl3t64 openssl-provider-legacy \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' zlib1g)" ge 1:1.3.dfsg+really1.3.1-1+deb13u1 \
    && for p in openssl libssl3t64 openssl-provider-legacy; do \
         dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$p")" ge 3.5.10-1~deb13u1 || exit 1; \
       done \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY pyproject.toml requirements.lock ./
# Зависимости — строго из lock-файла и только с совпавшими хешами: без него дерево
# зависимостей резолвилось на прод-хосте в момент сборки, то есть выкатывалось
# что-то, чего никто не проверял (и что мог подменить кто угодно на пути к PyPI).
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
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
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin noderoost
# Байткод складываем на этапе сборки, пока есть root: иначе первый импорт от
# 10001 упирается в недоступный для записи /srv, __pycache__ не создается, и
# каждый старт заново компилирует весь пакет.
RUN python -m compileall -q /srv/app
# Последний шаг от root: убираем из образа пакеты, которые приложению не нужны,
# но приносят уязвимости без исправления у Debian (perl-base - Critical в
# Module::Load, утилиты util-linux - High). Backend не запускает внешних
# программ: Python, его библиотеки и sh для CMD. Ни один оставшийся пакет от
# этих не зависит (иначе dpkg отказал бы без --force-depends), dpkg --audit -
# проверка, что база пакетов цела; список пакетов честный, сканер видит
# ровно то, что лежит в образе. libuuid1 остается: на нем модуль uuid.
RUN dpkg --purge --force-remove-essential --force-remove-protected \
        perl-base util-linux mount login bsdutils ncurses-bin \
        libmount1 libblkid1 libsmartcols1 liblastlog2-2 \
    && [ -z "$(dpkg --audit)" ] \
    && ! command -v perl \
    && python -c "import uuid, sqlite3, ssl, app.main"
USER 10001

EXPOSE 8000
# Проверка записи в /data до миграций: без нее панель поднимается как обычно, а
# непонятные отказы приходят потом по одному - бэкап, DNS, зеркало пакетов.
# Access log пишет nginx, где пути с токенами маскируются.
CMD ["sh", "-c", "if [ ! -w /data ]; then echo \"FATAL: /data is not writable for uid $(id -u). Run 'sudo ops/data-owner.sh' on the host.\" >&2; exit 1; fi; alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-access-log"]
