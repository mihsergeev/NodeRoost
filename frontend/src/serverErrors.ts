// Тексты отказов бэкенда на английском. Сервер отвечает по-русски, а переводит их
// api.ts в одном месте - там, где разбирает ответ. Отдельно от i18n.tsx: api.ts
// грузят node-тесты без сборки, а тот тянет React.
//
// {a}, {b}... - подставленные сервером значения (имя, адрес, причина). Они тоже
// переводятся: причина отказа сама бывает строкой из этого списка. Полноту списка
// проверяет backend/tests/test_error_translations.py. Частный шаблон - раньше общего.
export const SERVER_EN: [string, string][] = [
  // api/agent.py
  ['Нода «{a}» ждет переподключения, и ее настройки вернет только «Новый скрипт» в приглашениях на странице нод. Если это другая машина, выберите другое имя или уберите там прежнюю.', 'Node “{a}” is waiting to be reconnected, and only “New script” in the invitations on the nodes page brings its settings back. If this is a different machine, choose another name or remove the old one there.'],
  ['Слишком много запросов', 'Too many requests'],
  ['Нода не найдена', 'Node not found'],
  [
    'Скрипт агента не подписан этой версией панели: ноды отвергнут обновление. Подпишите релиз (agent-signing/release.py) и выкатите панель.',
    'This panel version has no signed agent script: nodes would refuse the update. Sign the release (agent-signing/release.py) and deploy the panel.',
  ],
  [
    'Скрипт агента не подписан этой версией панели: нода отвергнет обновление. Подпишите релиз (agent-signing/release.py) и выкатите панель.',
    'This panel version has no signed agent script: the node would refuse the update. Sign the release (agent-signing/release.py) and deploy the panel.',
  ],
  [
    'Сначала снимите «Шлюз выхода в интернет» в карточке ноды.',
    'First turn off "Internet exit gateway" in the node card.',
  ],
  [
    'Маршруты и выход в интернет раздает только сервер. Задайте ноде тип «Сервер» или «Авто».',
    'Only a server can hand out routes and internet exit. Set the node type to "Server" or "Auto".',
  ],
  [
    'Нода выходит в интернет через шлюз и сама выход раздавать не может. Сначала снимите принудительный выход в карточке ноды.',
    'This node goes online through a gateway and cannot be an exit itself. First remove the forced exit in the node card.',
  ],
  // api/enroll.py, api/logs.py
  [
    'Приглашение не найдено: его срок вышел или его уже отозвали',
    'Invitation not found: it has expired or has already been revoked',
  ],
  [
    'По этому приглашению машина уже подключилась. Если она чужая, удалите ноду.',
    'A machine has already joined with this invitation. If it is not yours, delete the node.',
  ],
  ['Журнал хранится не меньше {a} дней', 'The log is kept for at least {a} days'],
  // api/alerts.py
  [
    'Введите токен бота заново при смене адреса API',
    'Enter the bot token again when changing the API address',
  ],
  [
    'Введите логин и пароль прокси заново при смене адреса API',
    'Enter the proxy login and password again when changing the API address',
  ],
  [
    'Настройки алертов изменили в другом окне. Закройте окно и откройте его заново.',
    'The alert settings were changed in another window. Close this window and open it again.',
  ],
  ['Каналы алертов не настроены', 'No alert channels are configured'],
  // api/auth.py
  ['Слишком много неверных попыток — подождите немного.', 'Too many failed attempts - wait a little.'],
  ['Неверный текущий пароль', 'Wrong current password'],
  ['Код уже использован — дождитесь следующего', 'This code was already used - wait for the next one'],
  ['Неверный код', 'Invalid code'],
  [
    'Слишком много попыток входа — подождите несколько минут',
    'Too many sign-in attempts - wait a few minutes',
  ],
  ['Неверный логин или пароль', 'Wrong login or password'],
  ['Устройство не найдено', 'Device not found'],
  ['2FA уже включена — сначала отключите её', '2FA is already on - turn it off first'],
  ['Настройки 2FA изменились, повторите запрос', '2FA settings have changed, try again'],
  ['2FA уже включена', '2FA is already on'],
  ['Сначала запросите настройку (setup)', 'Request the setup first'],
  ['2FA не включена', '2FA is not on'],
  ['Учётные данные изменились, повторите запрос', 'The credentials have changed, try again'],
  [
    'Слишком много неверных кодов 2FA — подождите несколько минут',
    'Too many wrong 2FA codes - wait a few minutes',
  ],
  // api/backup.py
  ['Некорректное имя файла', 'Invalid file name'],
  ['Файл не найден', 'File not found'],
  [
    'Не удалось записать бэкап: {a}: {b}. Проверьте место на диске и каталог data/backups.',
    'Could not write the backup: {a}: {b}. Check the disk space and the data/backups directory.',
  ],
  ['Бэкап не сохранён, self-тест не пройден: {a}', 'The backup was not saved, the self-test failed: {a}'],
  // api/enroll.py
  [
    'Ссылка не найдена, устарела или уже была использована — создайте подключение в панели заново',
    'The link was not found, has expired or was already used - create the connection in the panel again',
  ],
  [
    'Центр сертификации ещё не создан — он появится с первым именем, которому включён сертификат',
    'The certificate authority does not exist yet - it appears with the first name that has a certificate turned on',
  ],
  ['Имя уже занято другой нодой', 'Another node already uses this name'],
  // api/nodes.py
  [
    '{a} уже занято DNS-записью панели. Выберите другое имя или сначала уберите эту запись.',
    '{a} is already taken by a DNS record of the panel. Choose another name or remove that record first.',
  ],
  ['Headscale не подтвердил теги ноды', 'Headscale did not confirm the node tags'],
  [
    'Роль «{a}» - цель правил доступа, а на устройстве роль из целей выпадает (иначе доступ открылся бы к личной машине): эти правила перестали бы работать для всех серверов с этой ролью. {b}',
    'Role "{a}" is a target of access rules, and a role on a device drops out of the targets (otherwise access to a personal machine would open): these rules would stop working for all servers with this role. {b}',
  ],
  [
    'Маршруты и выход в интернет раздает только сервер. Сначала снимите маршруты ноды или задайте тип «Сервер».',
    'Only a server can hand out routes and internet exit. First remove the node\'s routes or set the type to "Server".',
  ],
  [
    'Шлюзом выхода в интернет может быть только сервер. Сначала снимите «Шлюз выхода в интернет» у этой ноды.',
    'Only a server can be an internet exit gateway. First turn off "Internet exit gateway" for this node.',
  ],
  [
    'Нода служит выходом в разделе «Маршрутизация». Сначала уберите эти направления или задайте тип «Сервер».',
    'This node is an exit in the "Routing" section. First remove those directions or set the type to "Server".',
  ],
  [
    'Эти ноды уже приняты или их id не занят другой машиной. Обновите список.',
    'These nodes are already accepted or their id is not taken by another machine. Refresh the list.',
  ],
  [
    'Эти ноды уже вернулись или их настройки сняты. Обновите список.',
    'These nodes are already back or their settings were removed. Refresh the list.',
  ],
  ['Headscale не вернул ключ переподключения', 'Headscale did not return a reconnection key'],
  [
    'Служебные теги шлюза выхода назначаются только галкой «Шлюз выхода в интернет» — вручную их задавать нельзя.',
    'The service tags of the exit gateway are set only by the "Internet exit gateway" checkbox - they cannot be set by hand.',
  ],
  [
    'Недопустимое имя роли «{a}»: латиница, цифры, дефис, точка, _, первой идет буква',
    'Invalid role name "{a}": Latin letters, digits, hyphen, dot, _, starting with a letter',
  ],
  [
    'Нода - цель правил доступа, а к устройствам доступ не открывают: эти правила перестали бы работать. Сначала уберите их в «Доступах» или задайте ноде тип «Сервер».',
    'This node is a target of access rules, and devices cannot be opened for access: these rules would stop working. First remove them in "Access" or set the node type to "Server".',
  ],
  ['Нода не может выходить в интернет через саму себя.', 'A node cannot go online through itself.'],
  [
    'Шлюз выхода сам не выходит через другой шлюз. Сначала снимите принудительный выход у этой ноды.',
    'An exit gateway does not go out through another gateway. First remove the forced exit for this node.',
  ],
  [
    'Нода сама раздает выход в интернет (окно «Маршруты») и не может выходить через шлюз. Сначала снимите у нее Exit-node.',
    'This node hands out internet exit itself (the "Routes" window) and cannot go out through a gateway. First turn off its Exit-node.',
  ],
  ['Сервер не помечен шлюзом выхода', 'The server is not marked as an exit gateway'],
  [
    'Имя ноды «{a}» не годится для скрипта подключения: переименуйте ноду и повторите.',
    'Node name "{a}" cannot be used in the connection script: rename the node and try again.',
  ],
  [
    'Выход возможен только через сервер, помеченный «Шлюз выхода в интернет».',
    'Exit is possible only through a server marked "Internet exit gateway".',
  ],
  ['У шлюза выхода нет IPv4-адреса в сети', 'The exit gateway has no IPv4 address in the network'],
  [
    'Маршруты {a} заданы в разделе «Маршрутизация» — снимите их там.',
    'Routes {a} are set in the "Routing" section - remove them there.',
  ],
  // api/policy.py
  [
    'Политику собирает сама панель из правил в разделе «Доступы» (API: /api/policy/rules) и возвращает её при любом расхождении. Ручная правка была бы отменена в течение минуты, поэтому не принимается.',
    'The panel builds the policy itself from the rules in the "Access" section (API: /api/policy/rules) and restores it on any difference. A manual edit would be undone within a minute, so it is not accepted.',
  ],
  [
    'Правила доступа изменились или версия не указана. Обновите страницу и повторите.',
    'The access rules have changed or no version was given. Refresh the page and try again.',
  ],
  [
    'Роль «{a}» висит и на устройстве, поэтому целью быть не может: иначе доступ открылся бы и к личной машине. Снимите роль с устройства или выберите другую.',
    'Role "{a}" is also set on a device, so it cannot be a target: access to a personal machine would open too. Remove the role from the device or choose another one.',
  ],
  [
    'Имена изменили в другом окне. Список обновлен - повторите правку.',
    'The names were changed in another window. The list has been refreshed - make your change again.',
  ],
  ['Ноды {a} больше нет — обновите список', 'Node {a} no longer exists - refresh the list'],
  [
    '{a}: сертификат выпускается для имени до {b} символов',
    '{a}: a certificate can be issued for a name of up to {b} characters',
  ],
  ['Срок доступа уже прошел - выберите дату в будущем', 'The access term has already passed - choose a date in the future'],
  // accesscheck.py
  ['headscale вернул пустой список нод', 'headscale returned an empty list of nodes'],
  [
    '«{a}» — устройство, а к устройствам доступ не открывают: они видят серверы, но не видны никому. Сделайте его сервером, если к нему нужно ходить.',
    '"{a}" is a device, and devices cannot be opened for access: they see servers but nobody sees them. Make it a server if others need to reach it.',
  ],
  [
    '«{a}» и источник, и цель: сама с собой нода и так разговаривает, такое правило ничего не меняет.',
    '"{a}" is both the source and the target: a node can already talk to itself, such a rule changes nothing.',
  ],
  // api/routing.py
  [
    'Источник и нода-выход совпадают — трафику некуда идти',
    'The source and the exit node are the same - the traffic has nowhere to go',
  ],
  [
    '«{a}» — адрес внутри самого меша. Ноды и так достижимы напрямую. Весь трафик сервера через другой узел настраивается exit-нодой (см. «Шлюз выхода»), а не направлением.',
    '"{a}" is an address inside the mesh itself. Nodes are already reachable directly. To send all traffic of a server through another host, use an exit node (see "Exit gateway"), not a direction.',
  ],
  [
    '«{a}» — у каждой машины свой собственный. 127.0.0.1 — это она сама, 169.254.x.x — её провод и служба метаданных облака с токенами доступа. Через чужой узел такие адреса не ведут: запросы уйдут не туда.',
    '"{a}" is different on every machine. 127.0.0.1 is the machine itself, 169.254.x.x is its own link and the cloud metadata service with access tokens. Such addresses are not routed through another host: the requests would go to the wrong place.',
  ],
  [
    '«{a}» — слишком широкая публичная сеть (нужен префикс /{b} или уже). Такой маршрут подхватят и другие ноды, и через шлюз уйдёт их трафик. Весь трафик сервера через другой узел настраивается exit-нодой («Шлюз выхода»).',
    '"{a}" is too wide a public network (prefix /{b} or narrower is required). Other nodes would pick up such a route too, and their traffic would go through the gateway. To send all traffic of a server through another host, use an exit node ("Exit gateway").',
  ],
  ['Не удалось определить адрес: {a}', 'Could not determine the address: {a}'],
  ['Нода-выход не найдена', 'Exit node not found'],
  [
    'Через устройство ходить нельзя — выберите сервер. Иначе чужой трафик пойдёт через личную машину пользователя.',
    'Traffic cannot go through a device - choose a server. Otherwise other people\'s traffic would go through a user\'s personal machine.',
  ],
  ['Направление не найдено', 'Direction not found'],
  // api/settings.py
  [
    'Настройки DNS изменили в другом окне. Показаны новые, повторите правку.',
    'The DNS settings were changed in another window. The new ones are shown, make your change again.',
  ],
  ['Нельзя истечь ключ, которым работает сама панель', 'The key the panel itself uses cannot be expired'],
  ['config.yaml пуст или не читается', 'config.yaml is empty or cannot be read'],
  [
    'Свой центр сертификации ещё не создан — он появится с первым именем, которому выбран издатель «своя CA»',
    'Your own certificate authority does not exist yet - it appears with the first name that uses the "own CA" issuer',
  ],
  [
    'DNS-зона {a} перекрывает имя control-сервера {b}. Выберите более точное имя вне зоны control-сервера',
    'DNS zone {a} covers the control server name {b}. Choose a more specific name outside the control server zone',
  ],
  [
    'Базовый домен не должен совпадать с доменом control-сервера или быть его суффиксом',
    'The base domain must not equal the control server domain or be its suffix',
  ],
  ['Не удалось записать config.yaml: {a}', 'Could not write config.yaml: {a}'],
  [
    '{a} — имя control-сервера. Уведи его внутрь сети, и ноды потеряют связь с ним без возможности узнать об отмене',
    '{a} is the control server name. Point it inside the network and the nodes will lose the server with no way to learn about the undo',
  ],
  [
    '{a} — это MagicDNS-имя ноды, оно и так работает внутри сети',
    '{a} is the MagicDNS name of a node, it already works inside the network',
  ],
  ['Не удалось записать файл имён: {a}', 'Could not write the names file: {a}'],
  [
    'В домене {a} имя {b} досталось бы и ноде, и DNS-записи панели. Уберите эту запись или переименуйте ноду.',
    'In domain {a} the name {b} would belong to both a node and a DNS record of the panel. Remove that record or rename the node.',
  ],
  [
    'Не удалось записать маршруты зон в config.yaml: {a}',
    'Could not write the zone routes to config.yaml: {a}',
  ],
  // ca.py
  [
    '.{a} — публичный домен верхнего уровня, и корень его не подписывает: иначе он мог бы подделать настоящий сайт для ваших же машин. Возьмите внутреннее имя (например loki.lab)',
    '.{a} is a public top-level domain, and the root does not sign it: otherwise it could forge a real website for your own machines. Use an internal name (for example loki.lab)',
  ],
  [
    'ключ корня не подходит к его сертификату - выпустите корень заново',
    'the root key does not match its certificate - issue the root again',
  ],
  [
    'срок корневого сертификата истек - выпустите корень заново',
    'the root certificate has expired - issue the root again',
  ],
  ['подпись CSR неверна', 'the CSR signature is invalid'],
  [
    '«{a}» похоже на IP-адрес: сертификат на него как на DNS-имя не выдается. Возьмите имя (например nas.lab)',
    '"{a}" looks like an IP address: a certificate for it as a DNS name is not issued. Use a name (for example nas.lab)',
  ],
  [
    'этому корню разрешены только домены {a}. Выпустите корень заново (раздел DNS) — новый подписывает любые внутренние имена, кроме публичных доменов',
    'this root may sign only the domains {a}. Issue the root again (DNS section) - the new one signs any internal names except public domains',
  ],
  // certs.py
  ['CSR выписан не на {a}', 'the CSR was not made for {a}'],
  // deps.py
  ['Недействительный или отсутствующий токен', 'Invalid or missing token'],
  // hs_client.py
  ['headscale отдал слишком много страниц', 'headscale returned too many pages'],
  ['политика доступа больше, чем принимает headscale (4 МБ): сократите число правил и направлений', 'the access policy is larger than headscale accepts (4 MB): reduce the number of rules and directions'],
  ['headscale вернул JSON не-объект', 'headscale returned JSON that is not an object'],
  ['headscale недоступен: не ответил за {a} с', 'headscale is unavailable: no reply within {a} s'],
  ['headscale недоступен: {a}', 'headscale is unavailable: {a}'],
  ['headscale вернул не-JSON: {a}', 'headscale returned something that is not JSON: {a}'],
  ['headscale вернул ответ без поля {a}', 'headscale returned a reply without the {a} field'],
  ['headscale повторил страницу списка', 'headscale repeated a page of the list'],
  // hs_util.py
  [
    'headscale API-ключ не настроен — задайте NODEROOST_HEADSCALE_API_KEY',
    'The headscale API key is not set - set NODEROOST_HEADSCALE_API_KEY',
  ],
  // policy_apply.py
  ['Не удалось собрать политику для объявления тегов', 'Could not build the policy to declare the tags'],
  // routing.py
  ['Headscale не подтвердил одобрения маршрутов', 'Headscale did not confirm the route approvals'],
  // schemas.py
  ['срок доступа - дата и время с часовым поясом (ISO 8601)', 'the access term is a date and time with a time zone (ISO 8601)'],
  ['«Интернет» может быть только целью правила', '"Internet" can only be the target of a rule'],
  ['Имя роли начинается с латинской буквы', 'A role name starts with a Latin letter'],
  ['Недопустимые символы', 'Invalid characters'],
  ['заметка к правилу длиннее 200 символов', 'the rule note is longer than 200 characters'],
  ['укажите цель: ноду или IP-адрес', 'specify the target: a node or an IP address'],
  ['цель проверки - один IP-адрес, без маски и порта', 'the target is one IP address, without a mask or a port'],
  [
    'Имя ноды — латинские буквы, цифры и дефис (до 63 символов), без точек, подчёркиваний и дефиса по краям',
    'A node name is Latin letters, digits and hyphens (up to 63 characters), with no dots or underscores and no hyphen at either end',
  ],
  [
    'Порты: «*», номера и диапазоны через запятую (напр. 22,80,8000-8080)',
    'Ports: "*", numbers and ranges separated by commas (e.g. 22,80,8000-8080)',
  ],
  [
    '{a} — адрес самой машины (loopback, link-local, служба метаданных облака): через другую ноду его не ведут',
    '{a} is an address of the machine itself (loopback, link-local, cloud metadata service): it is not routed through another node',
  ],
  [
    '{a} — слишком широкая публичная сеть (шире /{b}): такие маршруты уводят через ноду чужой интернет-трафик; для всего трафика есть шлюз выхода',
    '{a} is too wide a public network (wider than /{b}): such routes pull other nodes\' internet traffic through this node; for all traffic there is the exit gateway',
  ],
  [
    'Название компании должно быть одной строкой без управляющих символов',
    'Enter a company name on one line without control characters.',
  ],
  [
    'Диапазон «{a}» задом наперёд: начало больше конца',
    'Range "{a}" is reversed: the start is greater than the end',
  ],
  ['Нужен именно IPv4-диапазон', 'An IPv4 range is required'],
  [
    'IPv4-диапазон должен быть внутри 100.64.0.0/10 (Tailscale CGNAT)',
    'The IPv4 range must be inside 100.64.0.0/10 (Tailscale CGNAT)',
  ],
  [
    'Некорректный базовый домен (пример: noderoost.internal)',
    'Invalid base domain (example: noderoost.internal)',
  ],
  ['Для MagicDNS нужен базовый домен', 'MagicDNS needs a base domain'],
  ['Некорректное имя: {a} (пример: nas.example.com)', 'Invalid name: {a} (example: nas.example.com)'],
  [
    'У имени должна быть одна цель: либо нода, либо адрес',
    'A name must have one target: either a node or an address',
  ],
  [
    'Сертификат выпускается только для имени, ведущего на ноду: ключ генерится на ней, и положить его больше некуда',
    'A certificate is issued only for a name that points to a node: the key is generated there, and there is nowhere else to put it',
  ],
  ['управляющие символы в значении недопустимы', 'control characters are not allowed in the value'],
  ['укажите адрес назначения', 'enter the destination address'],
  ['Порт {a} вне диапазона 1–65535', 'Port {a} is outside the range 1-65535'],
  ['в маршруте не должно быть пробелов: {a}', 'a route must not contain spaces: {a}'],
  ['IPv6 не используется в этой сети: {a}', 'IPv6 is not used in this network: {a}'],
  [
    '{a} — адрес внутри самого меша; одобрив такой маршрут, вы разрешили бы этой ноде перехватывать трафик к соседям',
    '{a} is an address inside the mesh itself; approving such a route would let this node intercept traffic to its neighbours',
  ],
  [
    '{a} — адрес внутри меша. Ноды выбираются селектором «нода» или «роль», здесь указываются внешние адреса',
    '{a} is an address inside the mesh. Choose nodes with the "node" or "role" selector, only external addresses go here',
  ],
  [
    'недопустимое имя роли {a}: латиница, цифры, дефис, точка, _',
    'invalid role name {a}: Latin letters, digits, hyphen, dot, _',
  ],
  [
    '{a} — служебный тег шлюза выхода, он не роль: доступ к шлюзу выдаётся обычными правилами на саму ноду',
    '{a} is a service tag of the exit gateway, not a role: access to the gateway is given by ordinary rules for the node itself',
  ],
  [
    '0.0.0.0/0 — это exit-нода, а не маршрут: включается отдельной галкой «Exit-node», потому что уводит ВЕСЬ трафик клиента',
    '0.0.0.0/0 is an exit node, not a route: it is turned on with the separate "Exit-node" checkbox because it takes ALL traffic of the client',
  ],
  [
    '{a} — адрес внутри самого меша; такой маршрут перехватывал бы трафик к соседней ноде',
    '{a} is an address inside the mesh itself; such a route would intercept traffic to a neighbouring node',
  ],
  ['Некорректный IPv4-диапазон (пример: 100.64.0.0/10)', 'Invalid IPv4 range (example: 100.64.0.0/10)'],
  [
    'Базовый домен {a} слишком широкий ({b}). Укажите свой домен, например noderoost.internal',
    'Base domain {a} is too wide ({b}). Use your own domain, e.g. noderoost.internal',
  ],
  [
    '{a} - резолвер самого клиента на ноде, внешним DNS-сервером он быть не может (запрос ушел бы по кругу). Укажите внешний резолвер',
    '{a} is the resolver of the client on the node, it cannot be an external DNS server (the query would go in a circle). Use an external resolver',
  ],
  ['Некорректный адрес: {a}', 'Invalid address: {a}'],
  ['Имя встречается дважды: {a}', 'The name occurs twice: {a}'],
  ['не выбрано ни одного источника', 'no source is selected'],
  ['id ноды должен быть числом', 'the node id must be a number'],
  ['неверный маршрут: {a}', 'invalid route: {a}'],
  ['неверный IP/подсеть: {a}', 'invalid IP or subnet: {a}'],
  ['Некорректный IP DNS-сервера: {a}', 'Invalid DNS server IP: {a}'],
  // urlguard.py
  ['Некорректный адрес', 'Invalid address'],
  [
    'Адрес должен начинаться с https:// — иначе алерты уйдут открытым текстом',
    'The address must start with https:// - otherwise the alerts would go out in clear text',
  ],
  ['Некорректный токен Telegram', 'Invalid Telegram token'],
  ['Адреса внутренних сетей недопустимы', 'Addresses of internal networks are not allowed'],
  ['Имя не резолвится', 'The name does not resolve'],
  ['Имя указывает на внутренний адрес', 'The name points to an internal address'],
  // api/alerts.py
  ['Вебхук: {a}', 'Webhook: {a}'],
  ['Адрес Bot API: {a}', 'Bot API address: {a}'],
  // api/nodes.py
  [
    'Сначала снимите роль с ноды или уберите ее из правил в «Доступах».',
    'First remove the role from the node or from the rules in "Access".',
  ],
  ['Сделайте ноду сервером или выберите другую роль.', 'Make the node a server or choose another role.'],
  // hs_util.py
  [
    'Недопустимое имя: латинские буквы, цифры и дефис, без точек и подчёркиваний',
    'Invalid name: Latin letters, digits and hyphens, no dots or underscores',
  ],
  // noderefs.py
  [
    'Эта нода получила id, который раньше принадлежал другой машине. Сначала примите машину в карточке ноды: настройки прежней будут сняты.',
    'This node got an id that used to belong to another machine. Accept the machine in the node card first: the previous machine\'s settings will be removed.',
  ],
  // main.py
  ['Запрос слишком большой', 'The request is too large'],
  // policy_apply.py
  [
    'не удалось собрать политику (headscale недоступен?) — изменение не применено',
    'could not build the policy (is headscale down?) - the change was not applied',
  ],
  // api/logs.py
  [
    'Логи headscale недоступны: не установлен хостовый помощник (systemd noderoost-hs-logs.path).',
    'Headscale logs are unavailable: the host helper is not installed (systemd noderoost-hs-logs.path).',
  ],
  [
    'Логи могут быть устаревшими — хостовый помощник не ответил.',
    'The logs may be out of date - the host helper did not reply.',
  ],
  // api/settings.py
  ['Некорректный формат версии (X.Y.Z)', 'Invalid version format (X.Y.Z)'],
  ['Не удалось определить версию из pkgs.tailscale.com', 'Could not get the version from pkgs.tailscale.com'],
  ['Ошибка запроса: {a}', 'Request error: {a}'],
  ['HTTP {a} — версия не найдена', 'HTTP {a} - version not found'],
  [
    'так же называется нода сети - переименуйте ее или уберите запись',
    'a node in the network has the same name - rename it or remove the record',
  ],
  // routing.py
  [
    '{a}; адреса сняты: домен не резолвится больше {b} дней',
    '{a}; the addresses were removed: the domain has not resolved for more than {b} days',
  ],
  [
    'домен стал указывать на внутренний адрес ({a}) - прежние адреса оставлены; если так и задумано, нажмите «Обновить»',
    'the domain now points to an internal address ({a}) - the previous addresses are kept; if this is intended, press "Refresh"',
  ],
  [
    'адрес указывает внутрь меша или на саму машину — так маршрут не заводим',
    'the address points inside the mesh or to the machine itself - such a route is not created',
  ],
  ['пустой адрес', 'empty address'],
  ['нет адресов', 'no addresses'],
  ['IPv6 не используется', 'IPv6 is not used'],
  ['резолвер не ответил за {a} с', 'the resolver did not reply within {a} s'],
  // tsmirror.py
  ['нет sha256: {a}', 'no sha256: {a}'],
  ['нет sha256 ({a})', 'no sha256 ({a})'],
  // dnsrecords.py
  [
    'Имя {a} перехватило бы зону {b} целиком ({c}). Укажите имя внутри своего домена',
    'Name {a} would take over the whole zone {b} ({c}). Use a name inside your own domain',
  ],
  ['корень DNS: все имена', 'DNS root: all names'],
  ['обратная зона адресов (in-addr.arpa, ip6.arpa)', 'reverse address zone (in-addr.arpa, ip6.arpa)'],
  ['домен верхнего уровня: все имена в .{a}', 'top-level domain: all names in .{a}'],
  [
    'публичный суффикс: под ним домены разных владельцев',
    'public suffix: it holds domains of different owners',
  ],
  ['зона внутри базового домена MagicDNS', 'zone inside the MagicDNS base domain'],
  // проверка алертов: канал и вид ошибки - по-английски, причина - наша
  ['Webhook: {a}', 'Webhook: {a}'],
  ['Telegram: {a}', 'Telegram: {a}'],
  ['UrlNotAllowed: {a}', 'UrlNotAllowed: {a}'],
  // self-тест бэкапа
  ['архив не читается: {a}', 'the archive cannot be read: {a}'],
  // несколько причин подряд; выше одиночных, иначе «нет {a}» забрал бы весь список
  ['{a}; {b}', '{a}; {b}'],
  ['нет {a}', 'no {a}'],
  ['{a} не является обычным файлом', '{a} is not a regular file'],
  ['panel.json не парсится как объект', 'panel.json does not parse as an object'],
  ['непригодный db.sqlite: {a}', 'unusable db.sqlite: {a}'],
  ['db.sqlite не похож на базу sqlite', 'db.sqlite does not look like an SQLite database'],
  ['db.sqlite не прошёл SQLite quick_check', 'db.sqlite failed the SQLite quick_check'],
]

const EXACT = new Map(SERVER_EN)
const TEMPLATES = SERVER_EN.filter(([ru]) => ru.includes('{')).map(([ru, en]) => ({
  re: new RegExp(
    `^${ru
      .split(/\{\w\}/)
      .map((part) => part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'))
      .join('([\\s\\S]+?)')}$`,
  ),
  names: [...ru.matchAll(/\{(\w)\}/g)].map((m) => m[1]),
  en,
}))

// Английский текст ответа сервера; undefined - такого в списке нет.
export function serverEn(s: string, depth = 0): string | undefined {
  const exact = EXACT.get(s)
  if (exact !== undefined || depth > 2) return exact
  for (const { re, names, en } of TEMPLATES) {
    const m = re.exec(s)
    if (!m) continue
    return en.replace(/\{(\w)\}/g, (_, name: string) => {
      const value = m[names.indexOf(name) + 1]
      return serverEn(value, depth + 1) ?? value
    })
  }
  return undefined
}
