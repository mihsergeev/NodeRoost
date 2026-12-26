from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NODEROOST_", env_file=".env")

    app_name: str = "NodeRoost"
    # Версия панели. Двигается вместе с pyproject.toml, frontend/package.json
    # и NODEROOST_VERSION в .env.example (последний задаёт теги образов) —
    # иначе панель показывает не ту версию, что установлена.
    version: str = "0.44.0"
    debug: bool = False

    db_url: str = "sqlite+aiosqlite:///./data/panel.db"
    data_dir: str = "./data"

    # --- Интеграция с headscale (control-сервер Tailscale) ---
    # Панель ходит в управляющий REST-API headscale по ВНУТРЕННЕЙ docker-сети;
    # наружу этот API не торчит (публичен только узловой контур на hs-домене).
    headscale_url: str = "http://headscale:8080"
    headscale_api_key: str = ""
    headscale_timeout: int = 10
    # Какой API headscale звать: auto - /api/v1, пока сервер его отдаёт, и
    # API v0 (/api/headscale/v0), когда /api/v1 удалят (headscale 0.33);
    # v0 - сразу новый API (есть с headscale 0.30); v1 - только старый.
    headscale_api: str = "auto"
    # путь к config.yaml headscale (смонтирован в бэкенд через ./data) —
    # для read-only показа DNS/DERP (у headscale нет API для них)
    headscale_config_path: str = "/data/headscale/config/config.yaml"
    # Имена, раздаваемые внутри меша (headscale dns.extra_records_path).
    # Файл лежит в каталоге КОНФИГА, а не в lib, как можно было бы ждать: lib
    # смонтирован бэкенду только на чтение (там база нод и приватные ключи), а
    # в каталог конфига панель и так пишет config.yaml.
    headscale_extra_records_path: str = "/data/headscale/config/extra-records.json"
    # тот же файл глазами headscale — это значение уходит в config.yaml
    headscale_extra_records_path_in_hs: str = "/etc/headscale/extra-records.json"
    # За сколько дней до конца сертификата просить у ноды новый CSR
    cert_renew_days: int = 30
    # БД headscale — читаем ТОЛЬКО на чтение и только ради host_info (ОС/версия
    # клиента), которого нет в REST API. Это не публичный контракт headscale,
    # поэтому всё best-effort: недоступна/сменилась схема → блок просто не покажем.
    headscale_db_path: str = "/data/headscale/lib/db.sqlite"
    # Публичный адрес control-сервера (server_url в headscale) — для подсказок в UI
    # (команда `tailscale up --login-server=…`). Пусто = не показывать.
    headscale_server_url: str = ""
    # Прежние имена control-сервера через пробел: по ним еще работают агенты нод,
    # поставленные до смены имени.
    headscale_server_aliases: str = ""

    # Enroll (добавление нод): имя дефолтного пользователя-владельца новых нод,
    # пиновая версия официального клиента Tailscale в скриптах подключения,
    # срок жизни одноразового ключа подключения (минуты).
    default_user: str = "default"
    tailscale_version: str = "1.106.6"
    enroll_key_ttl_minutes: int = 60

    # Внешний IP панели — для информации/скриптов
    panel_ip: str = ""

    # Алерты (Telegram / вебхук): нода упала/вернулась, ключ скоро истекает
    alert_telegram_token: str = ""
    alert_telegram_chat: str = ""
    alert_webhook: str = ""
    # Сколько подряд пропущенных наблюдений считать нодой «упавшей» (антидребезг)
    node_down_misses: int = 2
    # Сколько минут сервер (или сама панель для хостового сторожа) должен лежать,
    # прежде чем уйдет алерт. Короткие провалы связи (ночные работы на сети)
    # так не будят. 0 = сразу, как раньше. Значение из панели важнее этого.
    alert_down_delay_minutes: int = 0

    # Опрос headscale (сек) и хранение снимков метрик (дни). Тот же цикл шлет
    # алерты, одобряет маршруты и чинит ACL, поэтому 0 его не выключает, а
    # означает минуту, как по умолчанию.
    metrics_interval: int = 60
    metrics_retention_days: int = 90
    # Сколько дней хранить журнал действий (0 = всегда, иначе не меньше 30).
    # Значение из панели важнее этого.
    audit_retention_days: int = 365
    # За сколько дней до истечения ключа ноды слать предупреждение (0 = выключить)
    key_expiry_warn_days: int = 7
    # Через сколько дней удалять отработавшие pre-auth-ключи enroll-флоу
    # (просроченные или использованные одноразовые). Каждое подключение ноды
    # создаёт такой ключ, и без подчистки их список растёт без предела.
    # 0 = не подчищать.
    preauth_retention_days: int = 7
    # Через сколько минут молчания агента на ноде считать, что он умер, и слать
    # алерт (0 = выключить). Агент опрашивает панель раз в минуту, так что запас
    # тут щедрый: один-два пропуска из-за сетевой икоты будить не должны.
    agent_silent_minutes: int = 10

    # Автобэкап (значения по умолчанию; редактируются в UI через settings_store)
    backup_interval_hours: int = 24
    backup_keep: int = 7

    # Публичный URL панели (для heartbeat/watchdog — какая именно панель молчит)
    panel_url: str = ""

    jwt_secret: str = "dev-insecure-change-me"
    jwt_ttl_minutes: int = 12 * 60

    # Сколько СВОИХ прокси стоит перед бэкендом: по ним отсчитывается адрес
    # клиента в X-Forwarded-For справа налево. Штатная цепочка - caddy (пишет
    # адрес клиента) и nginx фронта (пишет адрес caddy), то есть 2. Всё, что
    # левее, прислал сам клиент, и доверять этому нельзя. 0 = не смотреть
    # заголовок вовсе (панель открыта напрямую, без прокси).
    trusted_proxy_hops: int = 2

    # Начальная учётка админа (сидируется при первом старте; далее пароль
    # меняется в UI и из .env НЕ пересинхронизируется)
    admin_user: str = "admin"
    admin_password: str = "admin"

    # Аварийный сброс (break-glass): при NODEROOST_ADMIN_PASSWORD_RESET=1 старт
    # сбрасывает пароль админа на admin_password и отключает 2FA. Убрать флаг
    # из .env после входа. Нужно, если потерян пароль И 2FA.
    admin_password_reset: bool = False


@lru_cache
def get_settings() -> Settings:
    return Settings()
