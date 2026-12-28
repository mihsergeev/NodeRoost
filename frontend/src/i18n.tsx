import {
  createContext,
  useCallback,
  useEffect,
  useContext,
  useState,
  type ReactNode,
} from 'react'
import { serverEn } from './serverErrors.ts'

export type Lang = 'ru' | 'en'

// Ключ = русская строка (дефолт). Значение = английский перевод.
// Отсутствующий ключ → возвращается русский (мягкий фолбэк).
const EN: Record<string, string> = {
  // --- шапка / навигация ---
  'Ноды': 'Nodes',
  'Выйти': 'Log out',
  'Выход…': 'Signing out…',
  'На главную': 'Home',
  'Тема': 'Theme',
  'Язык': 'Language',
  'Меню': 'Menu',
  'Сменить пароль': 'Change password',
  'Исходный код (BSD-3-Clause)': 'Source code (BSD-3-Clause)',

  // --- вход ---
  'Вход в панель': 'Sign in',
  'Войти': 'Log in',
  'Проверка…': 'Checking…',
  'Не удалось войти': 'Sign in failed',
  'Логин': 'Login',
  'Пароль': 'Password',
  'Неверный логин или пароль': 'Wrong login or password',
  'Сессия закончилась, войдите снова.': 'Your session has ended, please sign in again.',
  'Код из приложения (2FA)': 'Code from the app (2FA)',
  'Неверный код 2FA': 'Invalid 2FA code',

  // --- заглушки разделов ---
  'headscale доступен': 'headscale reachable',
  'headscale недоступен': 'headscale unreachable',
  'API-ключ headscale не задан': 'headscale API key not set',
  'загрузка…': 'loading…',

  // --- ноды ---
  'Обновить': 'Refresh',
  'Всего': 'Total',
  'Все': 'All',
  'Карточка ноды': 'Node details',
  'Выберите ноду': 'Select a node',
  'Откройте сервер или устройство в списке слева': 'Open a server or device from the list on the left',
  'Онлайн': 'Online',
  'Оффлайн': 'Offline',
  'Поиск: имя, IP, тег…': 'Search: name, IP, tag…',
  'Ничего не найдено': 'Nothing found',
  'Не удалось загрузить ноды': 'Failed to load nodes',
  'Изменить': 'Edit',
  'Отозвать ключ': 'Revoke key',
  'онлайн': 'online',
  'оффлайн': 'offline',
  'только что': 'just now',
  '{n} мин назад': '{n} min ago',
  '{n} ч назад': '{n} h ago',
  '{n} дн назад': '{n} d ago',
  'Теги': 'Tags',
  'Ключ истёк': 'Key expired',
  'без имени': 'unnamed',
  'Изменить ноду': 'Edit node',
  'Группа (например организация)': 'Group (e.g. organization)',
  'Подгруппа (например проект)': 'Subgroup (e.g. project)',
  'например: Acme': 'e.g. Acme',
  'например: billing': 'e.g. billing',
  'Админские': 'Admin',
  'Без группы': 'No group',
  'Перетащите в другую группу': 'Drag to another group',
  'без подгруппы': 'no subgroup',
  'Имя': 'Name',
  'Сохранить': 'Save',
  'Сохранение…': 'Saving…',
  'Отозвать ключ ноды «{name}»? Она отключится и не подключится обратно, пока её не переподключить заново.':
    'Revoke the key of node “{name}”? It will disconnect and stay out until you re-enroll it.',
  'Удалить ноду «{name}»? Она будет удалена из тайлнета.':
    'Delete node “{name}”? It will be removed from the tailnet.',
  'Удалить': 'Delete',

  // --- выданные приглашения ---
  'Отозвать': 'Revoke',
  'Отзываю…': 'Revoking…',
  'Отозвать приглашение «{name}»? Подключиться по нему будет нельзя, даже если скрипт уже скачали.':
    'Revoke the invitation “{name}”? Nobody will be able to join with it, even if the script has already been downloaded.',
  'Отозвать ссылку переподключения «{name}»? Прежней записи ноды уже нет: пока не выдать новую ссылку, она останется вне сети.':
    'Revoke the reconnection link of “{name}”? The previous node record is already gone: until a new link is issued, the node stays off the network.',
  'Приглашения, по которым еще не подключились: {count}': 'Invitations nobody has joined with yet: {count}',
  'переподключение': 'reconnection',
  'выдано в {time}': 'issued at {time}',
  'действует до {time}': 'valid until {time}',
  'скрипт уже скачан': 'script already downloaded',
  'Приглашение отозвано': 'Invitation revoked',

  // --- срок хранения журнала ---
  'Срок хранения журнала': 'Log retention',
  'Хранить записи': 'Keep records',
  '{days} дней': '{days} days',
  'всегда': 'forever',
  'Записи старше {days} дней будут удалены без возможности вернуть. Продолжить?':
    'Records older than {days} days will be deleted for good. Continue?',
  'Старые записи журнала будут удалены. Подтвердите паролем.':
    'Old log records will be deleted. Confirm with your password.',

  // --- добавление ноды (enroll) ---
  'Скрипт подключения готов': 'Enrollment script ready',
  'Пока создан только одноразовый ключ. Нода появится в списке, когда подключится. Ссылка действует час, а после первого запуска - 10 минут на повтор.':
    'So far only a one-time key was issued. The node will appear in the list once it connects. The link works for an hour, and for 10 minutes after the first run in case you need to repeat it.',
  'Окно можно закрыть: имя и раздел нода получит сама, когда подключится. Сервер, который уже был в сети, останется сервером: перевести его в устройства можно в карточке.':
    'You can close this window: the node gets its name and section by itself once it connects. A server that was already in the network stays a server: it can be moved to devices in its card.',
  'Сессия закончилась до сохранения. Правка восстановлена: проверьте ее и сохраните.':
    'The session ended before saving. Your changes are restored: check them and save.',
  'У одной из строк нет имени: впишите его или удалите строку.':
    'One of the rows has no name: enter it or delete the row.',
  'Изменения не сохранены и пропадут. Уйти со страницы?': 'Your changes are not saved and will be lost. Leave the page?',
  'нода №{id}': 'node {id}',
  'общее правило для «{who}»': 'shared rule for "{who}"',
  'Общие правила меняются в разделе «Доступы».': 'Shared rules are changed in "Access".',
  '{name} (админ)': '{name} (admin)',
  'Агент обновлен.': 'The agent has been updated.',
  'Не удалось загрузить список устройств.': 'Could not load the list of devices.',
  'Заказано, осталось обновить: {count}': 'Ordered, still to update: {count}',
  'не действует': 'not valid',
  'скоро кончится: выпустите корень заново': 'ends soon: issue a new root',
  'сеть раздает {name}': 'served by {name}',
  'headscale отдает одну сеть всем через одну ноду. Трафик этого направления тоже идет через нее.':
    'headscale gives a network to everyone through a single node. Traffic of this direction goes through it too.',
  'Перезагрузить': 'Reload',
  'Панель обновлена, а страница открыта с прежней версией':
    'The panel was updated, but this page still runs the previous version',
  'Это имя машины в сети: латинские буквы, цифры и дефис, без пробелов и точек. Человеческое название впишите потом в описание ноды.':
    'This is the machine name inside the network: latin letters, digits and hyphens, no spaces or dots. Put the human-readable title in the node description later.',
  'Назвать «{name}»': 'Name it "{name}"',
  'Имя ноды': 'Node name',
  'Операционная система': 'Operating system',
  'Создать': 'Create',
  'Создание…': 'Creating…',
  'Выполните скрипт на ноде под root. Ключ одноразовый.':
    'Run the script on the node as root. The key is single-use.',
  'Выполните скрипт на ноде в PowerShell от администратора. Ключ одноразовый.':
    'Run the script on the node in an administrator PowerShell. The key is single-use.',
  'Выполните скрипт на Mac в Терминале (нужен Homebrew). Ключ одноразовый.':
    'Run the script on the Mac in Terminal (Homebrew required). The key is single-use.',
  'На Android скрипта нет — выполните шаги в приложении Tailscale. Ключ одноразовый.':
    'There is no script on Android — follow the steps in the Tailscale app. The key is single-use.',
  'Ключ не попадёт в историю шелла — скрипт первой строкой отключает её запись. Ваша история при этом сохраняется. В zsh (macOS) опции нет: там надёжнее сохранить скрипт в файл и запустить.':
    'The key stays out of shell history — the script disables recording on its first line. Your own history is kept. zsh (macOS) has no such option: there it is safer to save the script to a file and run it.',
  'Скопировать скрипт': 'Copy script',
  'Показать сам скрипт (если хотите сначала прочитать)':
    'Show the script itself (if you would rather read it first)',
  'PowerShell должен быть запущен ОТ АДМИНИСТРАТОРА: команда ставит клиент Tailscale на машину. Если установка не пройдёт, скрипт назовёт код ошибки и путь к подробному логу.':
    'PowerShell has to be running AS ADMINISTRATOR: the command installs the Tailscale client on the machine. If the install fails, the script names the error code and the path to a verbose log.',
  'Скопировано ✓': 'Copied ✓',
  'Ждём подключения ноды — статус обновится сам…':
    'Waiting for the node to connect — this updates automatically…',
  'Нода подключена ✓': 'Node connected ✓',
  'Храните архив как приватный ключ: внутри секрет второго фактора, хеш пароля администратора, токены агентов и ключи control-сервера. Кто получил файл — получил и сеть.':
    "Keep the archive as you would a private key: it holds the second-factor secret, the admin's password hash, the agent tokens and the control server's own keys. Whoever gets the file gets the network.",
  'headscale не принимает ключ панели — выпустите новый и впишите в .env':
    "headscale rejects the panel's key — issue a new one and put it in .env",
  'Не удалось загрузить правила доступа': 'Could not load access rules',
  'Правила доступа изменились. Проверьте актуальные правила и повторите правку.':
    'Access rules changed. Review the current rules and make your edit again.',
  'Часть изменений уже сохранена. Проверьте значения перед повтором.':
    'Some changes were saved. Review the values before retrying.',
  'Повторить удаление ноды «{name}» (ID {id})?': 'Retry deleting “{name}” (ID {id})?',
  'Удаляем «{name}» (ID {id})…': 'Deleting “{name}” (ID {id})…',
  'Удаление «{name}» (ID {id}) не подтверждено.': 'Deletion of “{name}” (ID {id}) is unconfirmed.',
  'Повторить удаление': 'Retry deletion',
  'Этот ID теперь относится к другой ноде.': 'This ID now belongs to a different node.',
  'Нода из ссылки не найдена (ID {id}).': 'The linked node was not found (ID {id}).',
  'Вернуться к логину и паролю': 'Return to username and password',
  'Создайте бота через @BotFather, вставьте его токен и chat_id (свой ID узнаете у @userinfobot).':
    'Create a bot with @BotFather, paste its token and a chat_id (@userinfobot tells you yours).',
  'Выбор exit-ноды — на стороне клиента. Отдайте это пользователю.':
    'Picking an exit node happens in the client. Hand this to the person using it.',
  'Windows (PowerShell от администратора)':
    'Windows (PowerShell as administrator)',
  'То же самое мышкой: иконка Tailscale в трее → Exit nodes → «{name}»; выключить — «None».':
    'The same by mouse: the Tailscale tray icon → Exit nodes → “{name}”; to switch off, “None”.',
  'Android / iOS: в приложении Tailscale → меню → Exit Node → «{name}»; выключить — пункт «None».':
    'Android / iOS: in the Tailscale app → menu → Exit Node → “{name}”; to switch off, “None”.',
  'Все устройства':
    'All devices',
  'Порт':
    'Port',
  'Использовать только эти серверы': 'Use these servers only',
  'удалённая нода': 'deleted node',
  'Эта машина уже была в сети под именем': 'This machine was already on the network as',
  'её запись переиспользована и переименована. Прежние настройки доступа и маршруты сохранены.':
    'its record has been reused and renamed. Its access settings and routes are kept.',

  // --- маршруты / exit-node ---
  'Маршруты': 'Routes',
  'Маршруты · {name}': 'Routes · {name}',
  'Exit-node': 'Exit node',
  'ВСЁ или НИЧЕГО: клиент, выбравший эту ноду, гонит через неё весь свой трафик. «Только определённые сайты через VPN» так не делается — для этого маршрут ниже.':
    'ALL or NOTHING: a client that picks this node sends all of its traffic through it. “Only certain sites over the VPN” is not done this way — use the route below.',
  'активен': 'active',
  'маршруты ожидают': 'routes pending',
  'Одобрить маршруты': 'Approve routes',
  'Чтобы управлять маршрутами прямо отсюда, поставьте на ноду агента — он раз в минуту забирает настройки из панели и применяет их сам. Выполните на ноде под root один раз:':
    'To manage routes from here, install the agent on the node — once a minute it pulls the settings from the panel and applies them itself. Run once on the node as root:',
  'Статус обновится сам, как только агент отзовётся.':
    'The status updates by itself as soon as the agent reports in.',
  'Агент установлен — настройки применяются автоматически':
    'Agent installed — settings are applied automatically',
  'Через эту ноду ходить только на эти адреса (остальной трафик клиента — напрямую):':
    'Route only these addresses through this node (the rest of the client traffic goes direct):',
  'маршрутов нет': 'no routes',
  'Новый маршрут: адрес, подсеть или домен': 'New route: address, subnet or domain',
  '+ Маршрут': '+ Route',
  'Нода применит изменения в течение минуты, одобрение произойдёт само.':
    'The node applies changes within a minute; approval happens on its own.',
  'Снять агента с ноды': 'Remove the agent from the node',
  'Нода предлагает себя как выход в интернет. Чтобы разрешить, откройте «Изменить» и отметьте «Шлюз выхода в интернет».':
    'The node offers itself as an internet exit. To allow it, open “Edit” and tick “Internet exit gateway”.',
  'Нода предлагает себя как выход в интернет, но шлюзом бывает только сервер. Чтобы разрешить, откройте «Изменить», выберите тип «Сервер» и отметьте «Шлюз выхода в интернет».':
    'The node offers itself as an internet exit, but only a server can be a gateway. To allow it, open “Edit”, choose the “Server” type and tick “Internet exit gateway”.',
  'Если тип ноды не выбран вручную, с одобренным маршрутом она станет сервером: на нее начнут действовать правила для «всех серверов». Тип меняется в «Изменить».':
    'If the node type was not chosen by hand, an approved route makes the node a server: rules for “all servers” will start to apply to it. The type is changed in “Edit”.',
  'Нода анонсирует сама (не из панели) — одобрить:':
    'Advertised by the node itself (not from the panel) — approve:',
  'не удалось определить адрес': 'could not resolve an address',
  'Система': 'System',
  'Клиент Tailscale': 'Tailscale client',
  'Виден с адреса': 'Seen from',
  'прямое соединение': 'direct connection',
  'только через DERP': 'relayed via DERP only',
  'контейнер': 'container',
  'Добавлена': 'Added',
  'Была в сети': 'Last seen',
  'Срок ключа': 'Key expires',
  'не истекает': 'never expires',
  'Скопировать IP': 'Copy IP',
  'Скопировать «имя (IP)»': 'Copy “name (IP)”',
  'имя + IP': 'name + IP',

  // --- политика (ACL) ---
  'Отменить': 'Discard',
  'Любой': 'Any',
  'любой порт': 'any port',
  'Свой…': 'Custom…',
  // --- деталь ноды (read-only сводка доступа) ---
  'Открыть': 'Open',
  'Доступ': 'Access',
  'Описание': 'Description',
  'например: сервер мониторинга': 'e.g. monitoring server',
  // серверы / устройства
  'Серверы': 'Servers',
  'Устройства': 'Devices',
  '+ Добавить сервер': '+ Add server',
  '+ Добавить устройство': '+ Add device',
  'Серверов пока нет': 'No servers yet',
  'Устройств пока нет': 'No devices yet',
  'Добавьте сервер или пометьте существующую ноду типом «сервер».':
    'Add a server or mark an existing node as “server”.',
  'Добавьте устройство или пометьте ноду типом «устройство» в «Изменить ноду».':
    'Add a device or mark a node as “device” in Edit node.',
  'Тип': 'Type',
  'Сервер': 'Server',
  'Устройство': 'Device',
  'админ': 'admin',
  'Админ — полный доступ ко всем серверам': 'Admin — full access to all servers',
  'Админ-устройство: полный доступ ко всем серверам. Подключиться к нему нельзя.':
    'Admin device: full access to all servers. It cannot be connected to.',
  'никто — к устройствам подключаться нельзя, они не видят друг друга':
    'nobody — devices cannot be connected to, and they never see each other',
  'никто — админ недостижим': 'no one — the admin is unreachable',
  'IP для вайтлиста на серверах:': 'IP to whitelist on servers:',
  '— он стабилен, пока нода существует.': '— it stays stable while the node exists.',
  'все серверы': 'all servers',
  'Все серверы': 'All servers',
  'Роли (теги)': 'Roles (tags)',
  'ролей ещё нет — создайте ниже': 'no roles yet — create one below',
  'новая роль, напр. web': 'new role, e.g. web',
  '+ роль': '+ role',
  'Новая роль': 'New role',
  'Имя роли: латиница, цифры, точка, дефис и _, начинается с буквы':
    'Role name: Latin letters, digits, dot, hyphen and _, starting with a letter',
  'Роль = группа серверов. Доступ выдаётся на роль сразу для всех её серверов.':
    'A role is a group of servers. Grant access to a role for all its servers at once.',

  // --- журнал / диагностика ---
  'Журнал и диагностика': 'Log and diagnostics',
  'Сводка': 'Summary',
  'Журнал действий': 'Activity log',
  'Логи headscale': 'headscale logs',
  'Версия панели': 'Panel version',
  'control-сервер': 'control server',
  'доступен': 'up',
  'недоступен': 'down',
  'встроенный': 'embedded',
  '{total} · серверов {s} · устройств {d} · онлайн {o}':
    '{total} · servers {s} · devices {d} · online {o}',
  'Последний бэкап': 'Last backup',
  'Записей пока нет.': 'No entries yet.',
  'Время': 'Time',
  'Кто': 'Who',
  'Действие': 'Action',
  'Объект': 'Object',
  'Собираю…': 'Collecting…',
  'Собираю логи headscale (до ~5 c)…': 'Collecting headscale logs (up to ~5 s)…',
  // метки действий журнала
  'Вход': 'Login',
  'Вход заблокирован': 'Login blocked',
  'Неверный пароль': 'Wrong password',
  'Вход заблокирован после неудач': 'Login locked after failures',
  'Выход': 'Logout',
  'Аварийный сброс пароля': 'Emergency password reset',
  'Настройка 2FA': '2FA setup started',
  'Включена 2FA': '2FA enabled',
  'Выключена 2FA': '2FA disabled',
  'Устройство запомнено': 'Device remembered',
  'Устройство забыто': 'Device forgotten',
  'Все устройства забыты': 'All devices forgotten',
  'Срок доверия устройствам': 'Device trust period',
  'Изменены алерты': 'Alerts changed',
  'Проверка алертов': 'Alert test',
  'Перевыпущен корень CA': 'CA root reissued',
  'Корень CA на нодах': 'CA root on nodes',
  'Настройки агента': 'Agent settings',
  'Обновление агента': 'Agent update',
  'Обновление всех агентов': 'All agents update',
  'Новый токен агента': 'Agent token reissued',
  'Переподключение ноды': 'Node reconnect',
  'Клиенты шлюза выхода': 'Exit node clients',
  'Добавлено направление': 'Direction added',
  'Удалено направление': 'Direction deleted',
  'Обновлены направления': 'Directions refreshed',
  'Изменены имена в сети': 'Network names changed',
  'Изменена сеть': 'Network changed',
  'Зеркало пакетов Tailscale': 'Tailscale package mirror',
  'Версия Tailscale': 'Tailscale version',
  'Настройки бэкапа': 'Backup settings',
  'Смена пароля': 'Password change',
  'Добавлена нода': 'Node added',
  'Переименована нода': 'Node renamed',
  'Роли/теги ноды': 'Node roles/tags',
  'Изменена нода': 'Node updated',
  'Описание ноды': 'Node description',
  'Смена владельца': 'Owner changed',
  'Маршруты ноды': 'Node routes',
  'Машина принята': 'Machine accepted',
  'Имя «{want}» уже занято, нода подключена под именем «{name}». Переименовать ее можно в карточке.':
    'The name “{want}” is already taken, so the node joined as “{name}”. You can rename it in its card.',
  'Этого доступа уже нет: закончился срок или его сняли.':
    'This access no longer exists: its term ended or it was removed.',
  'Истёк ключ ноды': 'Node key expired',
  'Удалена нода': 'Node deleted',
  'Слишком широкие зоны DNS: {zones}. Они перехватывают у нод имена за пределами сети. Смените базовый домен, уберите такие имена из списка или удалите зону из dns.nameservers.split в config.yaml.':
    'DNS zones that are too wide: {zones}. They take over names outside the network on the nodes. Change the base domain, remove such names from the list, or delete the zone from dns.nameservers.split in config.yaml.',
  'Сняты ссылки на удаленную ноду': 'References to a deleted node removed',
  'Ссылки на исчезнувшие ноды оставлены': 'References to vanished nodes kept',
  'Сняты настройки пропавшей ноды': 'Settings of a missing node removed',
  'Показана команда агента': 'Agent command shown',
  'Снять настройки пропавших нод: {names}?\n\nБудут удалены правила доступа, описание, тип и флаг «админ», шлюз выхода и выход через него, направления, агент, имена внутри сети. Если нода вернется, она начнет без них.\n\nОтменить это нельзя.':
    'Remove the settings of the missing nodes: {names}?\n\nThis deletes access rules, description, type and the admin flag, exit gateway and exit through it, directions, agent, names inside the network. If a node comes back, it starts without them.\n\nThis cannot be undone.',
  'Пропавшие ноды, настройки которых панель хранит: {count}. Если это сбой headscale, верните его базу, и настройки снова заработают. Если ноды удалены, снимите настройки.':
    'Missing nodes whose settings the panel keeps: {count}. If headscale failed, restore its database and the settings will work again. If the nodes were deleted, remove the settings.',
  'Снять': 'Remove',
  'Снять все ({count})': 'Remove all ({count})',
  'Команда для агента': 'Agent command',
  'В команде бессрочный токен агента этой ноды. Подтвердите паролем.':
    "The command contains this node's agent token, which does not expire. Confirm with your password.",
  'Показать': 'Show',
  'Подтвердить': 'Confirm',
  'Показать команду установки': 'Show the install command',
  'Показать команду': 'Show the command',
  'Настройки DNS': 'DNS settings',
  'Изменение ноды': 'Node change',
  'Имя ноды в сети и отключение ее алертов меняются только с паролем.':
    "A node's network name and muting its alerts can be changed only with the password.",
  'Скрыть ноду': 'Hide the node',
  'О скрытой ноде не приходят алерты. Подтвердите паролем.':
    'A hidden node sends no alerts. Confirm with your password.',
  'Эти настройки решают, кто отвечает на DNS-запросы нод. Подтвердите паролем.':
    "These settings decide who answers the nodes' DNS queries. Confirm with your password.",
  'Имя меняет, куда ноды попадают по этому адресу. Подтвердите паролем.':
    'A name changes where this address leads the nodes. Confirm with your password.',
  'Ноды доверяют корневому сертификату панели. Подтвердите паролем.':
    "The nodes trust the panel's root certificate. Confirm with your password.",
  'Алерты предупреждают о входах и падениях. Чтобы изменить их, подтвердите паролем.':
    'Alerts warn about sign-ins and outages. To change them, confirm with your password.',
  'id ноды занят другой машиной': 'Node id taken by another machine',
  'Изменён доступ': 'Access changed',
  'Изменена политика': 'Policy changed',
  'Изменён DNS': 'DNS changed',
  'Создан API-ключ': 'API key created',
  'Истёк API-ключ': 'API key expired',
  'Создан пользователь': 'User created',
  'Переименован пользователь': 'User renamed',
  'Удалён пользователь': 'User deleted',
  'Истёк ключ подключения': 'Pre-auth key expired',
  'Бэкап': 'Backup',
  'Скачан бэкап': 'Backup downloaded',
  'Добавить сервер': 'Add server',
  'Добавить устройство': 'Add device',

  // --- доступ внутри ноды (редактируется) ---
  'Кто может подключаться сюда': 'Who can connect here',
  'Куда может ходить эта нода': 'Where this node can reach',
  'никто (всё запрещено)': 'no one (all denied)',
  'никуда (всё запрещено)': 'nowhere (all denied)',
  '+ Разрешить': '+ Allow',
  'Разрешить': 'Allow',
  'Убрать': 'Remove',
  'Разрешить доступ': 'Allow access',
  'Разрешить доступ к «{name}»': 'Allow access to “{name}”',
  'Куда может ходить «{name}»': 'Where “{name}” can reach',
  'Кому разрешить': 'Allow whom',
  'На какие сервера': 'To which servers',
  'все серверы (админ)': 'all servers (admin)',
  'Клиентам: как ходить в интернет через эту exit-ноду': 'For clients: how to route internet through this exit node',
  'Чтобы эта exit-нода появилась у клиента, отметьте её «Шлюзом выхода» на этом сервере и разрешите нужным устройствам (в «Изменить ноду» — здесь же или в карточке устройства). Без этого клиент увидит «No exit node available».':
    'For this exit node to appear on the client, mark it an “exit gateway” on this server and allow the devices you want (in “Edit node” — here or on the device card). Otherwise the client sees “No exit node available”.',
  'Linux / macOS (в терминале)': 'Linux / macOS (in a terminal)',
  'Скопировать команду установки': 'Copy install command',
  'Маршрутизация': 'Routing',
  'весь трафик': 'all traffic',
  'ходят на': 'go to',
  '1 · Кто ходит': '1 · Who goes',
  '2 · Куда ходят': '2 · Where to',
  '3 · Через какую ноду': '3 · Through which node',
  'выберите сервер…': 'pick a server…',
  'порт': 'port',
  'весь трафик (устарело)': 'all traffic (deprecated)',
  'Полный туннель через subnet-маршруты убран как небезопасный — удалите это направление. Весь трафик через узел делается exit-нодой (см. подсказку выше).':
    'The subnet-route full tunnel was removed as unsafe — delete this direction. Routing all traffic through a node is done with an exit node (see the note above).',
  'Весь трафик сервера через другой узел — это не направление, а exit-нода: пометьте узел «Шлюзом выхода», разрешите его источнику, затем на источнике выполните tailscale set --exit-node. Так трафик не течёт на другие ноды. Управляйте сервером в это время по его тайнет-адресу (100.x).':
    'Routing a server’s whole traffic through another node is not a direction but an exit node: mark the node an “exit gateway”, allow the source, then on the source run tailscale set --exit-node. That way traffic does not leak to other nodes. While active, manage the server over its tailnet address (100.x).',
  'Отметьте кто, куда и через какую ноду — здесь появится итог':
    'Tick who, where and through which node — the result appears here',
  'поиск ноды…': 'search a node…',
  'сервер': 'server',
  'устройство': 'device',
  'Не слать алерты по этой ноде': 'Do not alert about this node',
  'Наблюдение продолжается: статус и история в панели остаются, молчат только уведомления. Нода будет помечена в списке — заглушённый сервер, о котором забыли, опаснее шумного.':
    'Monitoring continues: status and history stay in the panel, only the notifications go quiet. The node is marked in the list — a muted server nobody remembers is worse than a noisy one.',
  'оффлайн {ago}': 'offline {ago}',
  'скрыта': 'hidden',
  'Нода скрыта: не в счётчиках и без алертов': 'The node is hidden: out of the counters and silent',
  'Скрыть: пока не нужна': 'Hide: not needed for now',
  'Windows пропадает из сети, когда в систему никто не вошёл. Чтобы сервер был на связи всегда, выполните на нём в PowerShell от администратора:':
    'Windows drops off the network while nobody is signed in. To keep the server reachable at all times, run this on it in PowerShell as administrator:',
  'Вернуть в список': 'Bring back to the list',
  // id ноды раньше принадлежал другой машине (AcceptMachine.tsx и окрестности)
  'Принять машины: {names}?\n\nЭти id раньше принадлежали другим машинам. Все, что панель хранила для прежних машин, будет снято: правила доступа, описание, тип и флаг «админ», шлюз выхода и выход через него, направления, агент, имена внутри сети. Маршруты, которые панель одобряла прежним машинам, будут отозваны.\n\nОтменить это нельзя. Новые машины начнут без доступов - выдайте их заново.':
    "Accept the machines: {names}?\n\nThese ids used to belong to other machines. Everything the panel kept for the previous machines will be removed: access rules, description, type and the admin flag, exit gateway and exit through it, directions, agent, names inside the network. Routes the panel approved for the previous machines will be revoked.\n\nThis cannot be undone. The new machines start without access - grant it again.",
  'Эта нода получила id {id}, который раньше принадлежал другой машине. Пока машину не приняли, настройки прежней на нее не действуют, а изменить ее нельзя.':
    "This node got id {id}, which used to belong to another machine. Until the machine is accepted, the previous machine's settings do not apply to it and it cannot be edited.",
  'Ноды получили id, которые раньше принадлежали другим машинам: {count}. Такое бывает, когда базу headscale подняли заново. Пока машины не приняты, настройки прежних на них не действуют, а изменить их нельзя.':
    "{count} nodes got ids that used to belong to other machines (for example, the headscale database was rebuilt). Until the machines are accepted, the previous machines' settings do not apply to them and they cannot be edited.",
  'Новая машина получила id {id}, который раньше принадлежал другой машине. Тип и агента для нее можно задать после принятия: настройки прежней машины будут сняты.':
    "The new machine got id {id}, which used to belong to another machine. You can set its type and agent after accepting it: the previous machine's settings will be removed.",
  'Принять машину': 'Accept machine',
  'Принять все ({count})': 'Accept all ({count})',
  'Принимаем…': 'Accepting…',
  'id занят': 'id reused',
  'id раньше принадлежал другой машине: примите машину в карточке ноды':
    'The id used to belong to another machine: accept the machine in the node card',
  'id занят другой машиной - примите ее в карточке ноды':
    'id taken by another machine - accept it in the node card',
  'Домен направления стал указывать на внутренний адрес: источники получат доступ в сеть ноды-выхода. Принять новый адрес?':
    "The direction's domain now points to an internal address: the sources will get access to the exit node's network. Accept the new address?",
  'Скрытые': 'Hidden',
  'Сохранённый токен показывается хвостом. Оставьте как есть - останется прежний, очистите - канал выключится.':
    'A saved token is shown by its tail only. Leave it as is to keep it, clear it to turn the channel off.',
  'Сохранённый адрес показывается хвостом. Оставьте как есть - останется прежний, очистите - вебхук выключится.':
    'A saved address is shown by its tail only. Leave it as is to keep it, clear it to turn the webhook off.',
  'Короткие сбои': 'Short outages',
  'Не дойдут до цели: {nodes}. Имя ведет на устройство, а доступ к устройствам правилами не выдается. Переведите цель в серверы.':
    'They will not reach the target: {nodes}. The name leads to a device, and access rules cannot grant access to devices. Make the target a server.',
  'Имена {names} ведут на устройства, а доступ к устройствам правилами не выдается. Переведите цель в серверы.':
    'The names {names} lead to devices, and access rules cannot grant access to devices. Make the target a server.',
  'Сообщать о падении сервера или панели': 'Report a server or the panel going down',
  'сразу': 'right away',
  'если лежит дольше {time}': 'if it is down for more than {time}',
  'мин': 'min',
  'Провалы связи короче этого времени (например, ночные работы на сети) пройдут без уведомлений. «Снова онлайн» придёт, только если перед ним было сообщение о падении. Статус в панели меняется сразу.':
    'Outages shorter than this (night network maintenance, for example) pass without notifications. "Back online" comes only after a "down" message. The status in the panel changes right away.',

  'Убрать направление {name}?': 'Remove the direction {name}?',
  'Все ноды в разделе «Скрытые» ниже': 'Every node is in the "Hidden" section below',
  'не в счётчиках и без алертов, пока не вернёте': 'out of the counters and silent until you bring them back',
  'Нода уедет в раздел «Скрытые» под списком: её не будет в счётчиках и по ней не придут алерты. Связь и доступы при этом работают как работали.':
    'The node moves to the "Hidden" section below the list: it leaves the counters and stops sending alerts. Connectivity and access keep working as before.',
  'без алертов': 'muted',
  'Алерты по этой ноде выключены': 'Alerts for this node are off',
  // --- шлюз выхода в интернет (via) ---
  'шлюз': 'gateway',
  'выход через {n}': 'exit via {n}',
  'Анонс exit и постоянный ip_forward включит агент ноды, в течение минуты. Без агента нода шлюзом не станет:':
    'The node agent turns on the exit advertisement and a persistent ip_forward within a minute. Without the agent the node will not become a gateway:',
  'показать команду установки': 'show the install command',
  'Шлюз выхода в интернет': 'Internet exit gateway',
  'Сервер становится exit-нодой. Отметьте устройства, которым разрешён выход в интернет через него — это та же связь, что и в карточке устройства, просто с этой стороны. Сам себе выход шлюз не открывает.':
    'The server becomes an exit node. Tick the devices allowed to reach the internet through it — the same link you can edit from the device card, just from this side. The gateway does not open an exit to itself.',
  'Разрешить выход через этот шлюз устройствам': 'Allow these devices to exit through this gateway',
  'Устройств пока нет.': 'No devices yet.',
  'Принудительно весь трафик через шлюз': 'Force all traffic through a gateway',
  '— не форсировать': '— do not force',
  'Весь ИСХОДЯЩИЙ трафик этой ноды пойдёт через шлюз (exit-node, на другие ноды не течёт). Нужен агент на этой ноде — он же сохраняет доступ к ноде по её ПУБЛИЧНОМУ IP: входящие соединения (SSH, сервисы) отвечают напрямую, мимо шлюза.':
    'All of this node’s OUTBOUND traffic will go through the gateway (an exit node, no leak to other nodes). Needs the agent on this node — which also keeps the node reachable on its PUBLIC IP: inbound connections (SSH, services) reply directly, bypassing the gateway.',
  'Нет агента? Показать команду установки': 'No agent? Show the install command',
  'туннель': 'tunnel',
  'Весь трафик этой ноды принудительно через шлюз': 'All of this node’s traffic forced through a gateway',
  'Выход в интернет': 'Internet exit',
  'Весь трафик этой ноды принудительно через шлюз (exit-node)':
    'All of this node’s traffic forced through a gateway (exit node)',
  'весь трафик через {gw} (принудительно)': 'all traffic via {gw} (forced)',
  'через шлюзы: {list}': 'via gateways: {list}',
  'Выход в интернет через': 'Internet exit via',
  'Нет шлюзов выхода. Отметьте «Шлюз выхода в интернет» на нужном сервере.':
    'No exit gateways. Tick “Internet exit gateway” on the server you want.',
  'Ничего не отмечено — выход через шлюз запрещён: в трее Tailscale устройству не видно ни одной exit-ноды, оно ходит в интернет только своим каналом.':
    'Nothing ticked — exit via a gateway is denied: the device sees no exit node in the Tailscale tray and reaches the internet only over its own link.',
  'В трее Tailscale устройству видны и доступны только отмеченные шлюзы. Какой из них включить — выбирает пользователь на клиенте.':
    'In the Tailscale tray the device sees and can use only the ticked gateways. Which one to turn on is up to the user on the client.',
  'Нода не выдаёт доступ сама себе — выдавать нечего. Выберите другой источник или другую цель.':
    'A node does not grant access to itself — there is nothing to grant. Pick a different source or target.',
  'Пары «нода сама на себя» пропущены — внутри себя доступ не выдаётся.':
    'Node-to-itself pairs are skipped — access within a node is not granted.',
  'Работает, только если какая-то нода раздаёт маршрут к этому адресу — тогда правило решает, кому этим маршрутом можно пользоваться. Свой выход ноды в интернет ACL не контролирует: туда она ходит напрямую в любом случае. Нужен маршрут — заведите направление в «Маршрутизации».':
    'This only does anything if some node advertises a route to that address — then the rule decides who may use it. A node’s own way out to the internet is not governed by the ACL: it goes there directly regardless. Need a route? Add a direction under Routing.',
  'Ни одна нода не раздаёт маршрут к этому адресу — правило ничего не изменит.':
    'No node advertises a route to this address — the rule will change nothing.',
  'Убрать доступ': 'Revoke access',
  // срок и заметка доступа
  'Срок и заметка': 'Term and note',
  'Срок доступа': 'Access term',
  'Без срока': 'No end date',
  '1 час': '1 hour',
  '1 день': '1 day',
  '3 дня': '3 days',
  '7 дней': '7 days',
  '30 дней': '30 days',
  'До даты…': 'Until a date…',
  'Заметка': 'Note',
  'кому и зачем': 'for whom and why',
  'Эта дата уже прошла': 'This date has already passed',
  'Когда срок выйдет, панель сама снимет доступ.': 'When the term ends, the panel revokes the access itself.',
  'За сутки придет алерт, если они настроены.': 'An alert comes a day before, if alerts are set up.',
  'Доступ на этот порт здесь уже выдан (пар: {n}) - срок у него станет новым.':
    'Access to this port is already granted here (pairs: {n}) - its term will be replaced.',
  'Выдан {date}': 'Granted {date}',
  'срок вышел': 'term ended',
  'еще {n} мин': '{n} min left',
  'еще {n} ч': '{n} h left',
  'еще {n} дн.': '{n} d left',
  'Срок доступа вышел': 'Access term ended',
  'Обрыв соединения без доступа': 'Connection without access cut',
  'Соединение без доступа не оборвалось': 'Connection without access was not cut',
  'Открытые соединения с программами на самом сервере агент оборвет примерно за минуту, с контейнерами - нет.':
    'The agent cuts open connections to programs on the server itself in about a minute, but not to containers.',
  'Новые подключения закроются везде, а уже открытые на этих серверах останутся: {names}. Чтобы они обрывались, поставьте или обновите там агента.':
    'New connections will be closed everywhere, but the ones already open to these servers will stay: {names}. Install or update the agent there to have them cut.',
  'и еще {n}': 'and {n} more',
  'Уже открытые соединения с адресами за нодой не обрываются.':
    'Connections already open to addresses behind a node are not cut.',
  // проверка доступа
  'Проверить доступ': 'Check access',
  'Откуда': 'From',
  'IP-адрес (например, за нодой)': 'IP address (for example, behind a node)',
  'IP-адрес': 'IP address',
  'Дойдет': 'Gets through',
  'Дойдет до порта {port}': 'Gets through to port {port}',
  'Дойдет. Открыто: {open}': 'Gets through. Open: {open}',
  'Не дойдет': 'Does not get through',
  'Идет мимо сети': 'Goes outside the network',
  'Через ноду «{name}»': 'Through node “{name}”',
  'Это адрес ноды «{name}».': 'This is the address of node “{name}”.',
  'Правила для этой пары:': 'Rules for this pair:',
  'админ-устройство': 'admin device',
  'направление': 'direction',
  'Нет правила: доступ к этой цели не выдан ни на один порт.':
    'No rule: access to this target is not granted on any port.',
  'Порт {port} закрыт. Открыто: {open}.': 'Port {port} is closed. Open: {open}.',
  '«{name}» - устройство, а к устройствам доступ не открывают. Сделайте его сервером, если к нему нужно ходить.':
    '“{name}” is a device, and devices cannot be opened for access. Make it a server if others need to reach it.',
  '«{name}» не в сети.': '“{name}” is offline.',
  '«{name}» получила id другой машины: выданное самой ноде на нее не действует. Примите машину в карточке ноды.':
    '“{name}” got the id of another machine: rules for the node itself do not apply to it. Accept the machine in the node card.',
  'Если в клиенте выбран выход через шлюз ({name}), соединение идет через него.':
    'If the client uses a gateway ({name}) for the internet, the connection goes through it.',
  'Адрес раздает «{name}», а это разрешенный источнику шлюз выхода: через него открыты все порты, даже без правила.':
    '“{name}” routes this address and is also an exit gateway the source may use: all ports are open through it, even without a rule.',
  'Весь интернет этой ноды идет через шлюз «{name}».': 'All internet traffic of this node goes through the gateway “{name}”.',
  'Интернет этой ноды идет через шлюз «{name}», а он сейчас не раздает выход: не в сети или выход не одобрен.':
    'The internet of this node goes through the gateway “{name}”, which gives no exit now: it is offline or the exit is not approved.',
  'Это адрес внутри сети, но ни у одной ноды его нет.':
    'This address belongs to the mesh, but no node has it.',
  'Этот адрес раздает «{name}», а она не в сети.': 'This address is served by “{name}”, which is offline.',
  '«{name}» предлагает маршрут к этому адресу, но он не одобрен. Одобрите его в карточке ноды.':
    '“{name}” offers a route to this address, but it is not approved. Approve it in the node card.',
  'Ни одна нода не раздает маршрут к этому адресу.': 'No node serves a route to this address.',
  'Это одна и та же нода, правило ей не нужно.': 'This is the same node, it needs no rule.',
  '«{name}» сама раздает эту сеть и ходит туда напрямую. Правила на это не действуют.':
    '“{name}” serves this network itself and reaches it directly. The rules do not apply to that.',
  'Адрес публичный, и ни одна нода его не раздает: соединение идет мимо сети, правила на него не действуют.':
    'The address is public and no node serves it: the connection goes outside the mesh and the rules do not apply to it.',
  'Источник должен принимать маршруты. На Linux это включают отдельно: tailscale set --accept-routes.':
    'The source must accept routes. On Linux this is turned on separately: tailscale set --accept-routes.',
  'В headscale сейчас другая политика. Панель сверяет ее раз в минуту, повторите проверку позже.':
    'headscale has a different policy right now. The panel reconciles it once a minute, check again later.',
  'Проверены правила, связь и маршруты. Если соединения нет, смотрите на самой машине: запущена ли программа на этом порту и пускает ли файрвол.':
    'Rules, connectivity and routes were checked. If there is still no connection, look at the machine itself: is the program running on this port and does the firewall let it in.',
  'Убрать доступ — крестиком на нужном чипе, срок и заметка — нажатием на него. Выдать сразу нескольким — кнопкой выше; точечно — внутри карточки ноды.':
    'Revoke with the cross on a chip; click the chip for the end date and the note. Grant to several at once with the button above; one by one from a node’s card.',
  'Кому разрешить и куда. Слева можно отметить несколько, справа — один вариант назначения.':
    'Who is allowed, and where. Tick as many as you like on the left; pick one kind of destination on the right.',
  'Отдельные серверы': 'Specific servers',
  'Внешний адрес': 'External address',
  'Админ и так ходит на все серверы. Выдавать ему имеет смысл только внешний адрес (выход в интернет — в «Изменить ноду»).':
    'An admin already reaches every server. The only thing worth granting here is an external address (internet exit is set in “Edit node”).',
  'Все отмеченные — админы, а они и так ходят на любой сервер: эта выдача ничего не изменит. Админу здесь выдают только внешний адрес.':
    'Everyone ticked is an admin, and admins already reach any server: this grant changes nothing. Here you only grant an admin an external address.',
  'Любой — все ноды': 'Anyone — all nodes',
  'Куда': 'Where',
  '1 · Кому': '1 · To whom',
  '2 · Куда': '2 · Where',
  '3 · По порту': '3 · On port',
  'Отметьте, кому и куда — здесь появится итог': 'Tick who and where — the result appears here',
  'любой': 'anyone',
  'интернет': 'the internet',
  'все устройства': 'all devices',
  'отметить все': 'select all',
  'снять все': 'clear',
  '{n} нода|{n} ноды|{n} нод': '{n} node|{n} nodes',
  '{names} + еще {n}': '{names} + {n} more',
  'еще {n}, уточните поиск': '{n} more, refine the search',
  'сайт (80 и 443)': 'website (80 and 443)',
  'только HTTPS (443)': 'HTTPS only (443)',
  'Чужие релеи': 'Third-party relays',
  'нет — только свой': 'none — ours only',
  'Тянуть чужую карту релеев': 'Fetch third-party relay map',
  'Ноды соединяются напрямую': 'Nodes connecting directly',
  '{n} из {total}': '{n} of {total}',
  'Релей нужен только там, где ноды не смогли соединиться напрямую (NAT). Пока все ходят напрямую, он почти не используется. Чужих релеев нет и автообновление выключено намеренно: иначе подтянулась бы публичная карта Tailscale и трафик пошёл бы через сторонние серверы. Меняется в config.yaml headscale — в панели не даём, это разовая настройка всей сети.':
    'A relay is only used where nodes could not connect directly (NAT). While everything is direct, it barely matters. Third-party relays are absent and auto-update is off on purpose: otherwise Tailscale’s public map would be pulled in and traffic would pass through outside servers. Changed in headscale’s config.yaml — not exposed here, it is a one-time setting for the whole network.',
  'вышла {v}': '{v} released',
  'Подставить эту версию в поле': 'Put this version into the field',
  'Чтобы управлять маршрутами этого сервера из панели, поставьте на него агента. Выполните на СЕРВЕРЕ под root, один раз — иначе панель сможет только показывать маршруты, но не применять их.':
    'To manage this server’s routes from the panel, install the agent on it. Run this ON THE SERVER as root, once — without it the panel can only show routes, not apply them.',
  'Показать команду установки агента': 'Show the agent install command',
  'На ноде «{name}» нет агента — без него она не применит маршрут. Выполните на НЕЙ САМОЙ под root, один раз:':
    'Node “{name}” has no agent — without it the route will not be applied. Run this ON THAT NODE as root, once:',
  'свой порт…': 'custom port…',
  'Свой порт': 'Custom port',
  'Не сохранено: пароль не подтвержден.': 'Not saved: the password was not confirmed.',
  'Через какую ноду': 'Through which node',
  'Введите имя ноды': 'Enter a node name',
  'Новый скрипт': 'New script',
  'Убрать «{name}» насовсем? Ее правила доступа, маршруты и заметка снимутся.':
    'Remove “{name}” for good? Its access rules, routes and note will be deleted.',
  'Прежняя запись ноды уже удалена, ее настройки и права ждут машину. Прошлый скрипт перестанет работать.':
    'The old node record is already deleted; its settings and permissions are waiting for the machine. The previous script will stop working.',
  'Окно можно закрыть. Пока нода не вернулась, новый скрипт можно получить над списком нод.':
    'You can close this window. Until the node is back, you can get a new script above the node list.',
  'переподключение: ссылка больше не действует, а нода не вернулась. Ее настройки панель хранит еще сутки.':
    'reconnect: the link no longer works and the node has not come back. The panel keeps its settings for one more day.',
  'Не удалять': 'Do not delete',
  'Убрать доступ {who} ({port})?': 'Remove access {who} ({port})?',
  'Убрать маршрут {cidr}? Ноды перестанут ходить на эти адреса через «{name}».':
    'Remove route {cidr}? Nodes will stop reaching these addresses through "{name}".',
  'Закрыть окно? Несохраненное пропадет.': 'Close the window? Unsaved changes will be lost.',
  'Срок ключа вышел, нода не подключилась. Получите новый скрипт.':
    'The key has expired and the node has not connected. Get a new script.',
  'Панель не прислала скрипт, а прежняя запись ноды могла быть уже удалена. Нажмите «Переподключить» еще раз.':
    'The panel did not return the script, and the old node record may already be deleted. Press “Reconnect” again.',
  '«Любой порт» — все порты; протокол правило не ограничивает, пройдут и TCP, и UDP.':
    '“Any port” means all ports; the rule does not restrict the protocol, so both TCP and UDP pass.',
  'фильтр по имени или адресу': 'filter by name or address',
  'Под фильтр ничего не подошло.': 'Nothing matches the filter.',
  'Проверить адреса': 'Re-check addresses',
  'Заставляет выбранное устройство ходить на конкретный адрес через конкретную ноду. Остальной трафик устройства идёт напрямую — это не exit-нода, через которую уходит всё.':
    'Makes the chosen device reach a specific address through a specific node. The rest of the device traffic goes direct — this is not an exit node that takes everything.',
  'домен, IP или подсеть': 'domain, IP or subnet',
  'через': 'via',
  'Направить': 'Route it',
  'Направлений пока нет.': 'No routing directions yet.',
  'Через': 'Via',
  'Статус': 'Status',
  'адрес не проверить': 'address unresolved',
  'нет агента': 'no agent',
  'работает': 'working',
  'применяется…': 'applying…',
  'Адрес домена панель перепроверяет сама и обновляет маршрут, если сайт переехал.':
    'The panel re-checks the domain itself and updates the route if the site moves.',
  'Важно: на устройстве-источнике должно быть включено принятие маршрутов, иначе направление молча не сработает (панель покажет «работает» — это про сторону ноды-выхода). Новые ноды NodeRoost включают его сами; уже подключённой достаточно один раз выполнить:':
    'Important: the source device must accept routes, otherwise the direction silently does nothing (the panel will still show “works” — that reflects the exit-node side). New NodeRoost nodes enable it themselves; on an already-connected one run once:',
  '🌐 интернет': '🌐 internet',
  '…или IP / подсеть / сайт': '…or IP / subnet / site',
  'IP/подсеть — прямой доступ к этим адресам в тайлнете (напр. subnet-маршрут, конкретный хост). Сайт резолвится в IP. Обычный выход в интернет так НЕ настраивается — для него в «Изменить ноду» есть «Выход в интернет через».':
    'IP/subnet — direct access to these addresses over the tailnet (e.g. a subnet route, a specific host). A site is resolved to an IP. Ordinary internet exit is not configured here — for that, use “Internet exit via” in “Edit node”.',
  'Не удалось разрешить адрес': 'Could not resolve the address',
  'Любой (кто угодно)': 'Any (anyone)',
  'По порту': 'On port',
  'порт {p} — обычно {name}': 'port {p} — usually {name}',
  'порт {p} — нестандартный': 'port {p} — non-standard',
  'неверный порт': 'invalid port',
  'поиск…': 'search…',
  'поиск сервера…': 'search server…',

  // --- раздел «Доступы» (обзор + массовая выдача) ---
  'Доступы': 'Access',
  'По кому': 'By principal',
  'По серверам': 'By server',
  'Доступов пока нет': 'No access granted yet',
  'направление через «{name}», раздел «Маршрутизация»': 'direction via “{name}”, see Routing',
  'Кроме этого списка, доступ к внешним адресам дают направления ({n}) - они в разделе «Маршрутизация».':
    'Besides this list, directions ({n}) also grant access to external addresses - see Routing.',
  'Между нодами всё запрещено. Нажмите «Выдать доступ», чтобы разрешить первую связь.':
    'Everything between nodes is denied. Click “Grant access” to allow the first connection.',
  'Всё запрещено. Нажмите «Выдать доступ», чтобы разрешить первую связь.':
    'Everything is denied. Click “Grant access” to allow the first connection.',
  '+ Выдать доступ': '+ Grant access',
  'Выдать доступ': 'Grant access',
  'Выдать': 'Grant',
  'Кому': 'To whom',
  'пользователь': 'user',
  'нода': 'node',
  'все': 'all',
  'всё': 'all',

  // --- настройки (API-ключи / DNS / DERP) ---
  'Настройки': 'Settings',
  'Название компании': 'Company name',
  'Показывается в заголовке вкладки после входа. Оставьте поле пустым, чтобы вернуть NodeRoost.':
    'Shown in the browser tab after sign-in. Leave blank to restore NodeRoost.',
  'Название компании должно быть одной строкой без управляющих символов':
    'Enter a company name on one line without control characters.',
  'Не удалось сохранить название компании': 'Could not save the company name',
  'API-ключи headscale': 'headscale API keys',
  'Создать ключ': 'Create key',
  'Ключи доступа к управляющему API headscale (их использует эта панель и сторонние клиенты).':
    'Keys for the headscale management API (used by this panel and third-party clients).',
  'Срок действия': 'Expiry',
  'дн': 'd',
  'лет': 'yrs',
  'Ключ создан — скопируйте сейчас, снова он не покажется:':
    'Key created — copy it now, it will not be shown again:',
  'Скопировать': 'Copy',
  'Ключей нет.': 'No keys.',
  'Префикс': 'Prefix',
  'Создан': 'Created',
  'Истекает': 'Expires',
  'Использован': 'Last used',
  'панель': 'panel',
  'Отозвать ключ {prefix}…? Приложения с ним потеряют доступ.':
    'Expire key {prefix}…? Apps using it will lose access.',
  'вкл': 'on',
  'выкл': 'off',
  'Базовый домен': 'Base domain',
  'DNS-серверы': 'DNS servers',
  'При включенном переопределении ноды с DNS из меша используют эти серверы для всех имен.':
    'When override is enabled, nodes that accept mesh DNS use these servers for all names.',
  'Свои DNS-серверы заберут у ВСЕХ нод весь DNS: сервер со своим резолвером (корпоративный, облачный, локальный) перестанет видеть внутренние имена, а там, где эти серверы из его сети недоступны, потеряет резолв целиком. Имена внутри сети работают и без этого поля. Всё равно задать?':
    'Your own DNS servers take over the whole DNS of EVERY node: a server with its own resolver - corporate, cloud or local - stops seeing internal names, and where those servers are unreachable from its network it loses name resolution entirely. Names inside the network work without this field. Set them anyway?',
  'DNS-серверы (через запятую)': 'DNS servers (comma-separated)',
  'Применить': 'Apply',
  'Применение…': 'Applying…',
  'Сохранено': 'Saved',
  'Применить изменения DNS? headscale перезапустится (~10–15 c), на это время регистрация нод приостановится. Смена базового домена меняет MagicDNS-имена всех нод.':
    'Apply DNS changes? headscale will restart (~10–15 s), pausing node registration meanwhile. Changing the base domain changes the MagicDNS names of all nodes.',
  'Применяется с перезапуском headscale (~10–15 c). Смена базового домена меняет MagicDNS-имена всех нод.':
    'Applied by restarting headscale (~10–15 s). Changing the base domain changes the MagicDNS names of all nodes.',
  'Имена внутри сети': 'Names inside the network',
  'имя': 'name',
  'на какой ноде': 'on which node',
  'адрес в сети': 'address on the network',
  'ведёт наружу': 'leads outside',
  'Резолверы и MagicDNS': 'Resolvers and MagicDNS',
  'Короткие имена самих нод (MagicDNS) и то, какими DNS-серверами ноды пользуются. Настраивается один раз при разворачивании сети.':
    'The short names of the nodes themselves (MagicDNS) and which DNS servers the nodes use. Set once, when the network is stood up.',
  'Имён пока нет. Обычный случай: панель или админка живёт на своём имени и закрыта снаружи — добавьте это имя и укажите ноду, на которой она стоит. Второй случай: имя для того, что стоит за нодой и куда клиента не поставить (NAS, IPMI, камера) — тогда вместо ноды укажите адрес вручную.':
    'No names yet. The usual case: a panel or an admin page lives on a name of its own and is closed from outside — add that name and point it at the node it runs on. The other case: a name for something that sits behind a node and takes no client of its own (a NAS, an IPMI board, a camera) — then give an address by hand instead of a node.',
  'пока не настроено': 'not set up yet',
  'записано, ждёт перезапуска headscale': 'written, waiting for headscale to restart',
  'настроено': 'configured',
  'Имя ведёт на адрес в сети — но только для машин сети. Публичный DNS панель не трогает: снаружи имя ведёт туда же, куда вело, и кто не в сети — заходит как раньше. Так к сервису, закрытому вайтлистом, ходят по внутреннему адресу.':
    'A name points at an address on the network — but only for machines on it. Public DNS is left alone: from outside the name leads where it always did, and whoever is not on the network gets in as before. That is how you reach a service closed behind an address allowlist by its internal address.',
  'Галочка слева переключает имя между «внутрь сети» и «как снаружи» для всех нод. Имя внутри сети получат и ноды без доступа к указанному серверу. У них адрес перестанет открываться. Первая настройка имен и изменения маршрутов DNS требуют перезапуска headscale.':
    'The checkbox switches a name between internal and external resolution for all nodes. Nodes without access to the target server also receive the internal name and lose access to that address. The first setup and DNS route changes require a headscale restart.',
  'Вести внутрь сети': 'Point inside the network',
  'Имя внутри сети': 'Name inside the network',
  'Куда ведет имя': 'Where the name points',
  'Адрес цели': 'Target address',
  'Сохранить имена? При первой настройке или изменении маршрутов DNS headscale перезапустится. На это время регистрация нод приостановится.':
    'Save these names? On first setup or when DNS routes change, headscale will restart. Node registration pauses during the restart.',
  'адрес вручную': 'address by hand',
  'На ноде агент от прошлого релиза — новых возможностей панели он не понимает. Обновление ставится только с подписью: нода проверит её ключом, вшитым при установке, и чужой скрипт не примет.':
    'The node runs an agent from an earlier release — it does not understand the panel’s newer abilities. An update installs only when signed: the node checks it against the key baked in at install time and refuses anything else.',
  'Обновить агента': 'Update the agent',
  'Агент': 'Agent',
  'не установлен': 'not installed',
  'ходит по токену, но настройки не применяет':
    'polls with the token but applies nothing',
  'работает, настройки применяются': 'running, settings are applied',
  'от прошлого релиза': 'from the previous release',
  'Поставить': 'Install',
  'Обновление заказано — нода поставит его в течение минуты.':
    'Update requested - the node will install it within a minute.',
  'Обновить агентов ({count})': 'Update agents ({count})',
  'Ноды с агентом прошлого релиза обновятся в течение минуты. Всего нод: {count}. Продолжить?':
    'Nodes running the previous agent release will update within a minute. Nodes: {count}. Continue?',
  'Перевыпустить': 'Re-issue',
  'Выпускаем…': 'Issuing…',
  'Токен агента выдан {date}': 'Agent token issued on {date}',
  'Токен агента выдан давно': 'Agent token issued a while ago',
  'Токен выдан заново. Поставьте агента на ноде командой ниже.':
    'A new token has been issued. Install the agent on the node with the command below.',
  'Старый токен перестанет работать сразу, и агента на ноде придётся поставить заново — команда появится здесь же. Продолжить?':
    'The old token stops working immediately, and the agent has to be installed on the node again — the command will appear right here. Continue?',
  'Отправляем…': 'Sending…',
  '…или командой на ноде': '…or by command on the node',
  'Заказано — нода проверит подпись и обновится в течение минуты':
    'Asked — the node will check the signature and update within a minute',
  'Центр сертификации (CA)': 'Certificate authority (CA)',
  'Скачать сертификат': 'Download the certificate',
  'Для iPhone, iPad и Mac': 'For iPhone, iPad and Mac',
  'Отпечаток для iPhone, iPad и Mac': 'Fingerprint for iPhone, iPad and Mac',
  'Подписывает сертификаты для имён внутри сети. Его сертификат должен стоять на устройствах — иначе браузер ругается на каждое имя.':
    'It signs the certificates for names inside the network. Its own certificate has to be installed on your devices, or the browser complains about every name.',
  'Действует до': 'Valid until',
  'Отпечаток SHA-256': 'SHA-256 fingerprint',
  'Настроить': 'Configure',
  'Подписывает': 'Signs',
  'Эти DNS-серверы отвечают за публичные поддомены под переопределенными именами. Если поле пустое, такие запросы получают NXDOMAIN. Опция «Использовать только эти серверы» также направляет к ним остальные DNS-запросы.':
    'These DNS servers resolve public subdomains below overridden names. With an empty list those queries receive NXDOMAIN. Use these servers only also sends other DNS queries to them.',
  'Примените настройки, чтобы обновить старые маршруты DNS.': 'Apply the settings to update legacy DNS routes.',
  'Ноды панель обслуживает сама. Машину, которую подключали руками, проще всего научить доверять одной командой — она снимет прежний сертификат панели и поставит текущий:':
    'Nodes are handled by the panel itself. A machine you joined by hand is easiest to teach with a single command — it removes the panel’s previous certificate and installs the current one:',
  'Linux и macOS': 'Linux and macOS',
  'Скрипт печатает отпечаток поставленного сертификата — сверьте с тем, что выше. Android и iOS скриптом не научить: скачайте сертификат кнопкой (для iPhone и iPad он отдельный), перенесите на устройство и включите полное доверие в настройках.':
    'The script prints the fingerprint of what it installed — compare it with the one above. Android and iOS cannot be scripted: download the certificate with the button (iPhone and iPad have their own), move it to the device and switch on full trust in settings.',
  'любые внутренние имена, кроме {n} публичного домена|любые внутренние имена, кроме {n} публичных доменов|любые внутренние имена, кроме {n} публичных доменов':
    'any internal name except {n} public domain|any internal name except {n} public domains',
  'только {zones} (CA старого образца)': 'only {zones} (CA of the older kind)',
  'что угодно (ограничений нет)': 'anything (no constraints)',
  'Не дойдут до цели (нет правила доступа): {nodes}. Выдайте им доступ в «Доступах» — иначе имя заменит им внешний адрес на недоступный.':
    'Will not reach the target (no access rule): {nodes}. Grant them access under Access — otherwise the name replaces its public address with one they cannot reach.',
  'Имена внутри сети, до цели которых эта нода не дойдет: {names}. Имя заменит ей внешний адрес на недоступный, и сервис пропадет. Разрешите доступ к цели.':
    'Internal names whose target this node cannot reach: {names}. The name replaces the public address with one it cannot reach, and the service disappears for it. Allow access to the target.',
  'Назначение': 'Purpose',
  'только TLS-серверы': 'TLS servers only',
  'любое: корень выпущен до 0.25.19, подпись кода и почты ему не запрещена':
    'any: the root predates 0.25.19 and is not barred from signing code or mail',
  'Список публичных доменов обновился после выпуска корня: {n} из них корень не запрещает. Панель их не подписывает, но чтобы закрыть их и на устройствах, выпустите корень заново.':
    'The list of public domains changed after this root was issued: it does not exclude {n} of them. The panel will not sign those, but to close them on devices as well, issue a new root.',
  'Похоже, {want} — имя в настоящем интернет-домене. CA такие не подписывает: иначе он мог бы подделать чужой сайт для ваших же машин. Возьмите внутреннее имя, например loki.lab.':
    '{want} looks like a name in a real internet domain. The root does not sign those: it could otherwise impersonate someone else’s site to your own machines. Use an internal name instead, say loki.lab.',
  'Этому CA разрешены только домены {have} — для {want} сертификат выдан не будет. Выпустите его заново: новый подписывает любые внутренние имена, и добавлять домены больше не придётся.':
    'This root is limited to {have}, so nothing will be issued for {want}. Issue a new root: the new kind signs any internal name, and domains never have to be added again.',
  'Домены придумываете вы: acme, lab, mesh — что угодно, чего нет в интернете. CA подписывает такие имена сам, поэтому новый проект работает сразу и перевыпускать ничего не нужно. Выпускать заново стоит ради другого срока или если корень выпущен до 0.25.19 (см. «Назначение»): прежний сертификат перестанет действовать, ноды подхватят новый за минуту, а на ноутбуках и телефонах его придётся поставить ещё раз.':
    'The domains are yours to invent: acme, lab, mesh — anything that does not exist on the internet. The root signs such names on its own, so a new project works immediately and nothing needs reissuing. Issuing a new root is worth it for a different lifetime or when the root predates 0.25.19 (see Purpose): the old one stops working, nodes pick the new one up within a minute, and on laptops and phones it has to be installed again.',
  'Свернуть': 'Collapse',
  'Срок, лет': 'Valid for, years',
  'Выпустить CA заново? Прежний сертификат перестанет действовать.':
    'Issue a new root? The old one stops working.',
  'Выпустить заново': 'Issue a new one',
  'сертификат': 'certificate',
  'Выпустить сертификат для этого имени': 'Issue a certificate for this name',
  'Сертификат подписывает панель своим корнем, а ключ генерится на самой ноде и никуда с неё не уезжает. Продление идёт само за месяц до конца; файлы лежат на ноде в /etc/noderoost/certs, и после смены агент запускает /lib65/noderoost-agent/cert-hook.sh, если вы его туда положили.':
    'The panel signs the certificate with its own root; the key is generated on the node and never leaves it. Renewal happens on its own a month before the end; the files land on the node in /etc/noderoost/certs, and after a change the agent runs /lib65/noderoost-agent/cert-hook.sh if you put one there.',
  'ставить сертификат на ноды автоматически': 'install the certificate on nodes automatically',
  'Сертификат возможен только для имени, ведущего на ноду':
    'A certificate is only possible for a name that points at a node',
  'сертификат до {date}': 'certificate until {date}',
  'сертификат не выдан: {err}': 'certificate not issued: {err}',
  'сертификат некому забрать: на ноде нет агента. Поставьте его из карточки ноды, «Маршруты».':
    'nobody to pick up the certificate: the node has no agent. Install it from the node card, “Routes”.',
  'сертификат заказан — нода заберёт его в течение минуты':
    'certificate ordered — the node will pick it up within a minute',
  'нода не найдена': 'node not found',
  'Добавить имя': 'Add a name',
  'Сеть меша (IP-диапазон)': 'Mesh network (IP range)',
  'получится: {n} адрес ({from} – {to})|получится: {n} адреса ({from} – {to})|получится: {n} адресов ({from} – {to})':
    'result: {n} address ({from} – {to})|result: {n} addresses ({from} – {to})',
  'Примеры:': 'Examples:',

  // --- переподключение ноды ---
  'Переподключить': 'Reconnect',
  'Переподключить «{name}»': 'Reconnect “{name}”',
  'Переподключить «{name}»? Связь с нодой через сеть оборвется сразу, еще до запуска скрипта, а новый IP она получит после него. Зайти на нее нужно по внешнему адресу или через консоль.':
    'Reconnect “{name}”? The node drops off the network right away, before the script is run, and gets a new IP after it. You will need to reach it by its external address or through a console.',
  'Нода будет удалена из headscale и получит новый IP из текущего диапазона при повторном подключении. Имя и владелец сохранятся. Связь с ней через сеть оборвется сразу, поэтому зайдите на нее по внешнему адресу или через консоль.':
    'The node is removed from headscale and gets a new IP from the current range on reconnect. Its name and owner are kept. It drops off the network right away, so log in to it by its external address or through a console.',
  'Готовлю…': 'Preparing…',
  'Переподключена ✓ — новый IP: {ip}': 'Reconnected ✓ — new IP: {ip}',
  'Ждём переподключения ноды — статус обновится сам…': 'Waiting for the node to reconnect — status updates automatically…',

  // --- версия клиента Tailscale ---
  'Версия клиента Tailscale': 'Tailscale client version',
  'Свою пиновую версию ставят все enroll-скрипты — чтобы обновление официального клиента не сломало подключение. Обновляйте вручную, проверив совместимость.':
    'All enroll scripts install your pinned version, so an official client update won’t break enrollment. Update it manually after checking compatibility.',
  'Текущая:': 'Current:',
  'Из официальной': 'From official',
  'Последняя официальная: {v}': 'Latest official: {v}',
  'Не удалось получить версию': 'Could not fetch the version',
  'Версия {v} доступна для скачивания ✓': 'Version {v} is downloadable ✓',
  'Версия недоступна': 'Version not available',
  'Версия недоступна — сначала проверьте': 'Version not available — check it first',
  'Сохранено. Новые ноды будут ставить {v}.': 'Saved. New nodes will install {v}.',
  '…': '…',
  'Локальный мирор бинарей': 'Local binary mirror',
  'Загрузить в мирор': 'Download to mirror',
  'Загрузка…': 'Downloading…',
  'Enroll-скрипты качают клиент с нашего сервера (hs-домен /pkgs), фолбэк — официальный pkgs.tailscale.com. Скачайте текущую версию в мирор, чтобы не зависеть от tailscale.com.':
    'Enroll scripts fetch the client from our server (hs domain /pkgs), falling back to the official pkgs.tailscale.com. Download the current version into the mirror to avoid depending on tailscale.com.',
  'Мирор обновлён: {n} файл|Мирор обновлён: {n} файла|Мирор обновлён: {n} файлов':
    'Mirror updated: {n} file|Mirror updated: {n} files',
  'Не скачались: {n}': 'Failed to download: {n}',
  'Не удалось получить статус мирора: {error}': 'Could not get the mirror status: {error}',
  'нет': 'missing',
  'IPv4-диапазон (внутри 100.64.0.0/10)': 'IPv4 range (within 100.64.0.0/10)',
  'Распределение адресов': 'Address allocation',
  'последовательно (.1, .2, .3…)': 'sequential (.1, .2, .3…)',
  'случайно': 'random',
  'Сменить диапазон меша? headscale перезапустится (~10–15 c). Существующие ноды сохранят старые IP — новый диапазон только для новых нод. Меняйте это на пустой/новой сети.':
    'Change the mesh range? headscale will restart (~10–15 s). Existing nodes keep their old IPs — the new range is for new nodes only. Best done on an empty/new network.',
  'IPv4 — только внутри 100.64.0.0/10 (Tailscale CGNAT). Существующие ноды сохранят старые IP; смена применяется с перезапуском headscale.':
    'IPv4 only within 100.64.0.0/10 (Tailscale CGNAT). Existing nodes keep old IPs; applied by restarting headscale.',
  'Встроенный DERP': 'Embedded DERP',

  // --- метрики + алерты ---
  'Алерты': 'Alerts',
  'пока мало данных для графика': 'not enough data for the chart yet',
  'Панель следит за нодами и шлёт уведомление, когда нода уходит в офлайн или возвращается, а также когда ключ ноды скоро истекает.':
    'The panel watches nodes and notifies you when a node goes offline or comes back, and when a node key is about to expire.',
  'Токен бота': 'Bot token',
  'Адрес Bot API': 'Bot API address',
  'Пусто = api.telegram.org. Укажите зеркало/прокси, если Telegram заблокирован в регионе (напр. https://api-tg.example.com).':
    'Empty = api.telegram.org. Set a mirror/proxy if Telegram is blocked in the region (e.g. https://api-tg.example.com).',
  'Вебхук': 'Webhook',
  'POST с JSON {"text": "…"} на URL (Slack, Mattermost, свой сервис).':
    'POST with JSON {"text": "…"} to a URL (Slack, Mattermost, your own service).',
  'Сохранено.': 'Saved.',
  'Сохранено, тестовый алерт отправлен — проверьте канал.':
    'Saved, test alert sent — check the channel.',
  'Настройки сохранены, но сообщение не отправлено: {err}':
    'The settings are saved, but the message was not sent: {err}',
  'Отправка…': 'Sending…',
  'Сохранить и проверить': 'Save and test',
  'Проверить': 'Test',

  // --- бэкапы ---
  'Бэкапы': 'Backups',
  'В бэкап входит снимок состояния headscale (база + config + ключи: ноды, пользователи, ключи, ACL) и настройки панели. Метрики/история — нет.':
    'A backup includes a snapshot of headscale state (DB + config + keys: nodes, users, keys, ACL) and panel settings. Metrics/history are not included.',
  'Создать бэкап сейчас': 'Back up now',
  'Бэкап создан ({size}).': 'Backup created ({size}).',
  'Бэкап создан, но self-тест: {p}': 'Backup created, but self-test: {p}',
  'Автобэкап': 'Auto backup',
  'Каждые': 'Every',
  'выключено': 'disabled',
  'ч': 'h',
  'Хранить копий': 'Keep copies',
  'Хранить копий: целое число от 1 до 365': 'Copies to keep: a whole number from 1 to 365',
  'Копии на сервере': 'Copies on the server',
  'Копий пока нет.': 'No copies yet.',
  'Файл': 'File',
  'Размер': 'Size',
  'Дата': 'Date',
  'Скачать': 'Download',
  'Восстановление — на сервере, из каталога панели: sudo ops/restore.sh data/backups/имя-архива.tar.gz':
    'Restore on the server, from the panel directory: sudo ops/restore.sh data/backups/archive-name.tar.gz',
  'например, 10.0.0.0/8 или service.example.com': 'e.g. 10.0.0.0/8 or service.example.com',

  // --- пользователи + pre-auth-ключи ---
  'создан': 'created',
  'Ещё': 'More',
  'Скопировать команду': 'Copy command',
  'использован': 'used',

  // --- 2FA ---
  'Не спрашивать код на этом устройстве {days} день|Не спрашивать код на этом устройстве {days} дня|Не спрашивать код на этом устройстве {days} дней':
    'Do not ask for a code on this device for {days} day|Do not ask for a code on this device for {days} days',
  'Запомненные устройства': 'Remembered devices',
  'Забыть все': 'Forget all',
  'Забыть': 'Forget',
  'это устройство': 'this device',
  'до {date}': 'until {date}',
  'Помнить устройство, дней (0 - спрашивать всегда)':
    'Remember a device for, days (0 - always ask)',
  'На запомненном устройстве код не спрашивают, пароль - всегда. С чужой машины вход по-прежнему требует код.':
    'A remembered device is not asked for the code; the password always is. Signing in from someone else\'s machine still needs the code.',
  'Код 2FA будут спрашивать на всех устройствах, включая это. Продолжить?':
    'The 2FA code will be asked on every device, including this one. Continue?',
  'Число дней - целое от 0 до 365': 'Days must be a whole number from 0 to 365',
  'С нулем код 2FA будут спрашивать всегда, а запомненные устройства, включая это, забудутся. Продолжить?':
    'With zero the 2FA code will always be asked, and remembered devices, including this one, will be forgotten. Continue?',
  'Пока ни одного - отметьте галку при следующем входе.':
    'None yet - tick the box next time you sign in.',
  'Двухфакторная аутентификация': 'Two-factor authentication',
  'Неверный код': 'Invalid code',
  'Неверный текущий пароль': 'Wrong current password',
  'Код уже использован — дождитесь следующего': 'This code was already used - wait for the next one',
  'Подтверждение заблокировано после неудач': 'Confirmation locked after failures',
  'Изменено название': 'Company name changed',
  'Заведен администратор из .env': 'Administrator created from .env',
  'Файл не найден': 'File not found',
  'Слишком много неверных попыток — подождите немного.': 'Too many failed attempts - wait a little.',
  'Слишком много неверных кодов 2FA — подождите несколько минут':
    'Too many wrong 2FA codes - wait a few minutes',
  // отказы сервера, которые TwoFAModal пропускает через t()
  '2FA уже включена': '2FA is already on',
  '2FA уже включена — сначала отключите её': '2FA is already on - turn it off first',
  '2FA не включена': '2FA is not on',
  '2FA включена. Вход требует код из приложения.':
    '2FA is on. Login requires a code from the app.',
  'Чтобы отключить, введите текущий пароль и код из приложения-аутентификатора.':
    'To turn it off, enter your current password and the code from your authenticator app.',
  'Отключить 2FA': 'Disable 2FA',
  'Отсканируйте QR в приложении-аутентификаторе (Google Authenticator, Aegis, 1Password) или введите ключ вручную, затем подтвердите кодом.':
    'Scan the QR in an authenticator app (Google Authenticator, Aegis, 1Password) or enter the key manually, then confirm with a code.',
  'Ключ:': 'Key:',
  'Включить': 'Enable',
  'генерация QR…': 'generating QR…',
  'Добавьте второй фактор к входу в панель — одноразовый код из приложения-аутентификатора (TOTP).':
    'Add a second factor to panel login — a one-time code from an authenticator app (TOTP).',
  'Включить 2FA': 'Enable 2FA',

  // --- смена пароля ---
  'Текущий пароль': 'Current password',
  'Скачать бэкап': 'Download backup',
  'В архиве база headscale, ключ CA и настройки панели — с ним доступна вся сеть. Подтвердите паролем.':
    'The archive holds the headscale database, the CA key and the panel settings: whoever has it has the whole network. Confirm with your password.',
  'Новый API-ключ': 'New API key',
  'Ключ дает полный доступ к API headscale в обход панели. Подтвердите паролем.':
    'The key gives full access to the headscale API, bypassing the panel. Confirm with your password.',
  'Подключение ноды': 'Connect a node',
  'Скрипт содержит ключ, которым любая машина подключится к сети. Подтвердите паролем.':
    'The script contains a key that lets any machine join the network. Confirm with your password.',
  'Получить скрипт': 'Get the script',
  'Скрипт содержит ключ, которым любая машина подключится к сети с ролями этой ноды. Подтвердите паролем.':
    'The script contains a key that lets any machine join the network with the roles of this node. Confirm with your password.',
  'Изменение доступов': 'Change access rules',
  'Новое правило или более долгий срок открывает доступ в сети. Подтвердите паролем.':
    'A new rule or a longer term opens access in the network. Confirm with your password.',
  'Админ-устройство': 'Admin device',
  'Флаг открывает устройству все серверы сети на всех портах. Подтвердите паролем.':
    'The flag opens every server in the network on every port to this device. Confirm with your password.',
  'Подтверждение паролем': 'Confirmed with password',
  'Расширение доступа': 'More access',
  'Изменение открывает ноде или через нее новый доступ в сети. Подтвердите паролем.':
    'The change gives the node, or others through it, new access in the network. Confirm with your password.',
  'Тип ноды': 'Node type',
  'Нода подключилась. Тип открывает ей или к ней доступ в сети. Подтвердите паролем.':
    'The node has connected. Its type gives it, or others to it, access in the network. Confirm with your password.',
  'Тип ноды не сохранен: задайте его в карточке ноды.':
    'The node type was not saved: set it in the node card.',
  'Маршрут или Exit-node открывает доступ через эту ноду. Подтвердите паролем.':
    'A route or an exit node gives access through this node. Confirm with your password.',
  'Новое направление': 'New direction',
  'Направление открывает источникам доступ к этому адресу. Подтвердите паролем.':
    'The direction gives its sources access to this address. Confirm with your password.',
  'Внутренний адрес': 'Internal address',
  'Домен направления стал указывать на внутренний адрес: источники получат доступ в сеть ноды-выхода. Подтвердите паролем.':
    'The domain of a direction now points to an internal address: its sources will reach the network of the exit node. Confirm with your password.',
  'Принять адрес': 'Accept the address',
  'Новый пароль (мин. 8 символов)': 'New password (min. 8 characters)',
  'Повторите новый пароль': 'Repeat new password',
  'Пароль изменён. Все прежние сессии завершены.':
    'Password changed. All previous sessions have been ended.',
  'Смена пароля завершит все другие активные сессии.':
    'Changing the password ends all other active sessions.',
  'Пароль должен быть не короче 8 символов':
    'Password must be at least 8 characters',
  'Пароли не совпадают': 'Passwords do not match',
  'Введите код из приложения-аутентификатора': 'Enter the code from your authenticator app',

  // --- списки нод, размеры, команды ---
  'Не удалось загрузить список нод: {error}': 'Could not load the node list: {error}',
  '(нода {id})': '(node {id})',
  '(удалена: {id})': '(deleted: {id})',
  '{n} КБ': '{n} KB',
  '{n} МБ': '{n} MB',
  'включить выход через exit-ноду:': 'route traffic through the exit node:',
  'выключить:': 'turn off:',

  // --- общее ---
  'Закрыть': 'Close',
  'Отмена': 'Cancel',
  'Готово': 'Done',
  'Ошибка': 'Error',
}

type Ctx = {
  lang: Lang
  setLang: (l: Lang) => void
  t: (s: string, params?: Record<string, string | number>) => string
}

const I18nContext = createContext<Ctx>({
  lang: 'ru',
  setLang: () => {},
  t: (s) => s,
})

// Множественное число. Ключ - формы через «|» в порядке one|few|many для
// русского («{n} нода|{n} ноды|{n} нод»), перевод - one|other для английского
// («{n} node|{n} nodes»). Форму выбирает Intl.PluralRules по числу: параметр
// count, а если его нет - n (count нужен, когда n передают уже отформатированной
// строкой, например с разрядами). t() делает выбор сама, поэтому такие ключи
// видит и проверка check-i18n, как обычные t('…').
const PLURAL_RULES: Record<Lang, Intl.PluralRules> = {
  ru: new Intl.PluralRules('ru'),
  en: new Intl.PluralRules('en'),
}
const PLURAL_ORDER: Record<Lang, string[]> = {
  ru: ['one', 'few', 'many'],
  en: ['one', 'other'],
}

function pickPlural(lang: Lang, n: number, forms: string): string {
  const list = forms.split('|')
  if (list.length < 2) return forms
  const cat = PLURAL_RULES[lang].select(n)
  let i = PLURAL_ORDER[lang].indexOf(cat)
  // в русском «other» бывает только у дробных (1,5 ноды) - ближе всего форма few
  if (i < 0 && lang === 'ru' && cat === 'other') i = 1
  return list[Math.min(i < 0 ? list.length - 1 : i, list.length - 1)]
}

function pluralCount(params?: Record<string, string | number>): number | null {
  if (!params) return null
  if (typeof params.count === 'number') return params.count
  if (typeof params.n === 'number') return params.n
  return null
}

function fill(s: string, params?: Record<string, string | number>): string {
  if (!params) return s
  return s.replace(/\{(\w+)\}/g, (_, k) =>
    k in params ? String(params[k]) : `{${k}}`,
  )
}

export function I18nProvider({ children }: { children: ReactNode }) {
  const [lang, setLangState] = useState<Lang>(
    () => (localStorage.getItem('noderoost_lang') as Lang) || 'ru',
  )
  const setLang = useCallback((l: Lang) => {
    localStorage.setItem('noderoost_lang', l)
    setLangState(l)
  }, [])
  // Язык документа: по нему скринридер читает страницу, а названия стран в
  // подсказках к флагам берутся именно отсюда - в английском режиме они всё
  // равно оставались русскими.
  useEffect(() => {
    document.documentElement.lang = lang
  }, [lang])
  const t = useCallback(
    (s: string, params?: Record<string, string | number>) => {
      const tr = lang === 'en' ? (EN[s] ?? serverEn(s)) : undefined
      let text = tr ?? s
      const count = text.includes('|') ? pluralCount(params) : null
      // нет перевода - формы русские, и выбирать их надо по русским правилам
      if (count !== null) text = pickPlural(tr !== undefined ? 'en' : 'ru', count, text)
      return fill(text, params)
    },
    [lang],
  )
  return (
    <I18nContext.Provider value={{ lang, setLang, t }}>
      {children}
    </I18nContext.Provider>
  )
}

// eslint-disable-next-line react-refresh/only-export-components
export const useI18n = () => useContext(I18nContext)
