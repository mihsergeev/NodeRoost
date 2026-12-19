FROM nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8
# Та же база и те же пакеты, что у frontend: лендинг тоже смотрит в интернет.
# Нижняя граница, а не точная версия: Alpine держит в репозитории только
# последнюю сборку пакета, и точная версия ломала сборку после каждого его обновления.
RUN apk add --no-cache 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' 'zlib>=1.4-r0' \
    'libxml2>=2.13.9-r5' 'libexpat>=2.11.0-r0' \
    'busybox>=1.37.0-r32' 'busybox-binsh>=1.37.0-r32' 'ssl_client>=1.37.0-r32'

# Свой конфиг вместо стандартного: тот отдавал версию nginx и ни одного
# заголовка безопасности. Конфиг прямо здесь, а не файлом: .dockerignore пускает
# в контекст сборки только Dockerfile. CSP под фактическое содержимое site/:
# свои стили и lb.js, без inline-скриптов и стилей в разметке (lb.js меняет
# element.style через CSSOM - CSP это не запрещает), картинки свои, внешних
# шрифтов нет.
# Redirect относительный: снаружи HTTPS у Caddy, а nginx за ним видит http:80.
COPY <<"EOF" /etc/nginx/conf.d/default.conf
server {
    listen 80;
    server_name _;
    root /usr/share/nginx/html;
    index index.html;

    server_tokens off;
    absolute_redirect off;

    add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'" always;
    add_header X-Frame-Options "DENY" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
}
EOF
