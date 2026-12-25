FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS build

WORKDIR /build
COPY package.json package-lock.json ./
# Нативный модуль rolldown (сборщик Vite) - опциональная зависимость под платформу.
# Если npm не смог ее скачать, он молча продолжает (npm/cli#4828), слой с битым
# node_modules попадает в кеш сборки, и дальше падает уже npm run build - на
# каждом повторе. Проверка здесь роняет сам слой, и повтор ставит заново.
RUN npm ci \
    && node --input-type=module -e 'await import("rolldown")'
COPY index.html tsconfig*.json vite.config.ts ./
COPY scripts/copy-flags.mjs ./scripts/
COPY public ./public
COPY src ./src
RUN npm run build

FROM nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8
# Нижняя граница, а не точная версия: Alpine держит в репозитории только
# последнюю сборку пакета, и точная версия ломала сборку после каждого его обновления.
# Модули nginx из базового образа и curl панели не нужны, а их библиотеки
# (libcurl, libxml2, графика) дают уязвимости, для которых исправлений ждать долго.
RUN apk del --no-cache curl nginx-module-acme nginx-module-geoip \
        nginx-module-image-filter nginx-module-njs nginx-module-xslt \
    && apk add --no-cache 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' 'zlib>=1.4-r0' \
    'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32' \
    && nginx -t

# nginx.conf - шаблон: при старте контейнера штатный entrypoint образа nginx
# подставляет в него NODEROOST_EDGE_SECRET (пропуск от caddy-docker-proxy, см.
# compose.caddy.yml) и пишет /etc/nginx/conf.d/default.conf. Фильтр - только
# переменные NODEROOST_*, переменные самого nginx ($host и прочие) не трогаются.
# Пустой секрет = проверки нет (свой Caddy в compose.tls.yml, свой прокси).
ENV NGINX_ENVSUBST_FILTER=^NODEROOST_ \
    NODEROOST_EDGE_SECRET=
RUN rm -f /etc/nginx/conf.d/default.conf
# Через порт 8081 (compose.caddy.yml) идут все долгие соединения нод: /ts2021 и
# /derp, каждое занимает два соединения nginx. С 1024 из базового образа ноды
# отваливались по кругу уже после ~250 на одно ядро.
RUN sed -i -e 's/worker_connections .*/worker_connections 16384;/' \
        -e '/^worker_processes/a worker_rlimit_nofile 65536;' /etc/nginx/nginx.conf \
    && grep -q 'worker_connections 16384;' /etc/nginx/nginx.conf \
    && grep -q '^worker_rlimit_nofile 65536;' /etc/nginx/nginx.conf
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY nginx-public.conf /etc/nginx/noderoost/public.conf
COPY --from=build /build/dist /usr/share/nginx/html
EXPOSE 80 8081
