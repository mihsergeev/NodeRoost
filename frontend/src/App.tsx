import { useCallback, useEffect, useEffectEvent, useRef, useState } from 'react'
import {
  ApiError,
  getBranding,
  getConfig,
  getToken,
  logoutServer,
  setToken,
  TOKEN_KEY,
  type Node,
  type PanelConfig,
} from './api'
import { LoginPage } from './LoginPage'
import { NodesPage } from './NodesPage'
import { AccessPage } from './AccessPage'
import { RoutingPage } from './RoutingPage'
import { DnsPage } from './DnsPage'
import { SettingsPage } from './SettingsPage'
import { Menu } from './Menu'
import { BrandHorizontal } from './Logo'
import { TwoFAModal } from './TwoFAModal'
import { PasswordModal } from './PasswordModal'
import { AlertsModal } from './AlertsModal'
import { BackupsModal } from './BackupsModal'
import { LogsModal } from './LogsModal'
import { clearDraft } from './dnsdraft'
import { useI18n } from './i18n'
import { mayLeave } from './unsaved'
import { DELETIONS_KEY, useNodeDeletion } from './useNodeDeletion'
import './App.css'

type View = 'servers' | 'devices' | 'access' | 'routing' | 'dns' | 'settings'

function linkedNodeId() {
  return /^#node-(\d+)$/.exec(window.location.hash)?.[1] ?? null
}

function clearNodeLink() {
  if (linkedNodeId()) {
    history.replaceState(null, '', window.location.pathname + window.location.search)
  }
}

function App() {
  const { t, lang, setLang } = useI18n()
  const [authed, setAuthed] = useState(() => getToken() !== null)
  const [signingOut, setSigningOut] = useState(false)
  const [companyName, setCompanyName] = useState<string | null>(null)
  const [view, setView] = useState<View>('servers')
  // растёт при каждом клике по навигации — используется как key, чтобы страница
  // пересоздавалась (сбрасывала внутреннее состояние, напр. открытую деталь ноды)
  const [navSeq, setNavSeq] = useState(0)
  const [deepNodeId, setDeepNodeId] = useState(linkedNodeId)
  const [version, setVersion] = useState<string | null>(null)
  // панель обновили, а вкладка открыта с прежним кодом
  const loadedVersion = useRef<string | null>(null)
  const [stale, setStale] = useState(false)
  // статус control-сервера: раньше занимал целую карточку на страницах нод —
  // это фон, а не действие, поэтому живёт точкой в шапке
  const [hs, setHs] = useState<string | null>(null)
  const [cfg, setCfg] = useState<PanelConfig | null>(null)
  const [twoFaOpen, setTwoFaOpen] = useState(false)
  const [pwOpen, setPwOpen] = useState(false)
  const [alertsOpen, setAlertsOpen] = useState(false)
  const [backupsOpen, setBackupsOpen] = useState(false)
  const [logsOpen, setLogsOpen] = useState(false)
  const [theme, setTheme] = useState<'dark' | 'light'>(() =>
    document.documentElement.getAttribute('data-theme') === 'light'
      ? 'light'
      : 'dark',
  )

  // переход по навигации: меняем раздел и всегда показываем список (не деталь)
  function go(v: View) {
    if (!mayLeave(t('Изменения не сохранены и пропадут. Уйти со страницы?'))) return
    clearNodeLink()
    setDeepNodeId(null)
    setView(v)
    setNavSeq((s) => s + 1)
  }

  const openLinked = useEffectEvent(() => {
    const id = linkedNodeId()
    if (!id) return
    if (!mayLeave(t('Изменения не сохранены и пропадут. Уйти со страницы?'))) {
      clearNodeLink()
      return
    }
    setDeepNodeId(id)
    setView('servers')
    setNavSeq((s) => s + 1)
  })

  useEffect(() => {
    const onHashChange = () => openLinked()
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
  }, [])

  function toggleTheme() {
    const next = theme === 'dark' ? 'light' : 'dark'
    setTheme(next)
    if (next === 'light') {
      document.documentElement.setAttribute('data-theme', 'light')
    } else {
      document.documentElement.removeAttribute('data-theme')
    }
    localStorage.setItem('noderoost_theme', next)
  }

  // статус control-сервера опрашиваем периодически: индикатор в шапке должен
  // показывать «сейчас», а не момент загрузки страницы
  useEffect(() => {
    const poll = () =>
      fetch('/api/health')
        .then((res) => res.json())
        .then((body) => {
          if (body?.version) {
            loadedVersion.current ??= body.version
            setVersion(body.version)
            setStale(body.version !== loadedVersion.current)
          }
          setHs(body?.headscale ?? 'down')
        })
        .catch(() => setHs('down'))
    poll()
    const id = setInterval(poll, 30000)
    return () => clearInterval(id)
  }, [])

  useEffect(() => {
    if (!authed) return
    let active = true
    getConfig()
      .then((config) => { if (active) setCfg(config) })
      .catch(() => {})
    return () => { active = false }
  }, [authed])

  const clearSession = useCallback(() => {
    setToken(null)
    setCompanyName(null)
    setCfg(null)
    setTwoFaOpen(false)
    setPwOpen(false)
    setAlertsOpen(false)
    setBackupsOpen(false)
    setLogsOpen(false)
    setAuthed(false)
  }, [])

  // Панель сменялась формой входа без объяснений: похоже на поломку.
  const [sessionEnded, setSessionEnded] = useState(false)
  const endSession = useCallback(() => {
    clearSession()
    setSessionEnded(true)
  }, [clearSession])

  async function logout() {
    setSessionEnded(false)
    setSigningOut(true)
    const controller = new AbortController()
    const deadline = setTimeout(() => controller.abort(), 10000)
    const revocation = logoutServer(controller.signal)
    clearSession()
    deletions.clear()
    clearDraft()
    try {
      // Не пускаем новый вход, пока сервер отзывает прежние токены.
      await revocation
    } catch {
      // Локальный выход состоялся даже без ответа от сервера.
    } finally {
      clearTimeout(deadline)
      setSigningOut(false)
    }
  }

  const deletions = useNodeDeletion(endSession)

  // Вышли в соседней вкладке - выходим и здесь: иначе ноды и показанные ключи
  // остаются на экране. Смена пароля и 2FA там же только меняет токен, новый
  // запросы подхватят сами; вошли - открываем панель и тут.
  const onStorage = useEffectEvent((e: StorageEvent) => {
    // key === null - хранилище очистили целиком
    if (e.key === TOKEN_KEY || e.key === null) {
      if (getToken() !== null) setAuthed(true)
      else clearSession()
    }
    // список удалений стирает только явный выход, истекшая сессия его оставляет
    if ((e.key === DELETIONS_KEY || e.key === null) && e.newValue === null) deletions.clear()
  })
  useEffect(() => {
    const listener = (e: StorageEvent) => onStorage(e)
    window.addEventListener('storage', listener)
    return () => window.removeEventListener('storage', listener)
  }, [])

  const nodePageProps = {
    onUnauthorized: endSession,
    openNodeId: deepNodeId,
    onOpened: () => {
      setDeepNodeId(null)
      clearNodeLink()
    },
    onOpenOtherKind: (kind: Node['kind'], id?: string) => {
      if (id) setDeepNodeId(id)
      setView(kind === 'server' ? 'servers' : 'devices')
    },
    deletions,
  }

  useEffect(() => {
    if (!authed) return
    const token = getToken()
    const controller = new AbortController()
    getBranding(controller.signal)
      .then(({ company_name }) => {
        if (!controller.signal.aborted && getToken() === token) {
          setCompanyName((current) => current ?? company_name)
        }
      })
      .catch((err) => {
        if (controller.signal.aborted || getToken() !== token) return
        if (err instanceof ApiError && err.status === 401) endSession()
      })
    return () => controller.abort()
  }, [authed, endSession])

  useEffect(() => {
    document.title = authed && companyName ? `${companyName} · NodeRoost` : 'NodeRoost'
  }, [authed, companyName])

  return (
    <main className="page">
      <header className="header">
        {/* на экране входа лого уже есть в карточке — в шапке не дублируем */}
        {authed && (
          <button className="brand" onClick={() => go('servers')} title={t('На главную')}>
            <BrandHorizontal />
          </button>
        )}
        {authed && (
          <nav className="topnav">
            <button
              className={view === 'servers' ? 'navlink navlink-active' : 'navlink'}
              aria-current={view === 'servers' ? 'page' : undefined}
              onClick={() => go('servers')}
            >
              {t('Серверы')}
            </button>
            <button
              className={view === 'devices' ? 'navlink navlink-active' : 'navlink'}
              aria-current={view === 'devices' ? 'page' : undefined}
              onClick={() => go('devices')}
            >
              {t('Устройства')}
            </button>
            <button
              className={view === 'access' ? 'navlink navlink-active' : 'navlink'}
              aria-current={view === 'access' ? 'page' : undefined}
              onClick={() => go('access')}
            >
              {t('Доступы')}
            </button>
            <button
              className={view === 'routing' ? 'navlink navlink-active' : 'navlink'}
              aria-current={view === 'routing' ? 'page' : undefined}
              onClick={() => go('routing')}
            >
              {t('Маршрутизация')}
            </button>
            {/* DNS — рядом с доступами и маршрутизацией: это тоже про то, как
                машины сети находят друг друга, а не техническая настройка */}
            <button
              className={view === 'dns' ? 'navlink navlink-active' : 'navlink'}
              aria-current={view === 'dns' ? 'page' : undefined}
              onClick={() => go('dns')}
            >
              DNS
            </button>
          </nav>
        )}
        <span className="header-right">
          {authed && hs && (
            <span
              className="hs-status"
              title={
                (hs === 'ok'
                  ? t('headscale доступен')
                  : hs === 'down'
                    ? t('headscale недоступен')
                    : hs === 'unauthorized'
                      ? t('headscale не принимает ключ панели — выпустите новый и впишите в .env')
                      : t('API-ключ headscale не задан')) +
                (cfg?.headscale_server_url ? ` · ${cfg.headscale_server_url}` : '')
              }
            >
              <span
                className={`dot ${hs === 'ok' ? 'dot-ok' : hs === 'down' || hs === 'unauthorized' ? 'dot-fail' : 'dot-unknown'}`}
              />
              <span className="muted small hs-status-label">headscale</span>
            </span>
          )}
          {stale && (
            <button
              className="small"
              onClick={() => window.location.reload()}
              title={t('Панель обновлена, а страница открыта с прежней версией')}
            >
              {t('Перезагрузить')}
            </button>
          )}
          {version && (
            <a
              className="muted source-link"
              href="https://github.com/mihsergeev/noderoost"
              target="_blank"
              rel="noopener noreferrer"
              title={t('Исходный код (BSD-3-Clause)')}
            >
              v{version}
            </a>
          )}
          <button className="ghost icon-btn" onClick={toggleTheme} title={t('Тема')}>
            {theme === 'dark' ? '☀' : '☾'}
          </button>
          <button
            className="ghost icon-btn"
            onClick={() => setLang(lang === 'ru' ? 'en' : 'ru')}
            title={t('Язык')}
          >
            {lang === 'ru' ? 'EN' : 'RU'}
          </button>
          {authed && (
            <Menu
              className="ghost icon-btn"
              caret={false}
              title={t('Меню')}
              label={<span className="menu-gear">⚙</span>}
              items={[
                // Настройки — полноценная страница, а не модалка: сюда ходят
                // редко (ключи API, DNS, диапазон меша), и в верхней навигации
                // они занимали место наравне с тем, чем пользуются каждый день
                { label: t('Настройки'), onClick: () => go('settings') },
                { divider: true },
                { label: t('Журнал и диагностика'), onClick: () => setLogsOpen(true) },
                { label: t('Алерты'), onClick: () => setAlertsOpen(true) },
                { label: t('Бэкапы'), onClick: () => setBackupsOpen(true) },
                {
                  label: t('Двухфакторная аутентификация'),
                  onClick: () => setTwoFaOpen(true),
                },
                { label: t('Сменить пароль'), onClick: () => setPwOpen(true) },
                { divider: true },
                { label: t('Выйти'), danger: true, onClick: logout },
              ]}
            />
          )}
        </span>
      </header>

      {authed ? (
        view === 'access' ? (
          <AccessPage onUnauthorized={endSession} />
        ) : view === 'routing' ? (
          <RoutingPage key={navSeq} onUnauthorized={endSession} />
        ) : view === 'dns' ? (
          <DnsPage key={navSeq} onUnauthorized={endSession} />
        ) : view === 'settings' ? (
          <SettingsPage
            companyName={companyName}
            onCompanyNameChange={setCompanyName}
            onUnauthorized={endSession}
          />
        ) : view === 'devices' ? (
          <NodesPage key={'device-' + navSeq} kind="device" {...nodePageProps} />
        ) : (
          <NodesPage key={'server-' + navSeq} kind="server" {...nodePageProps} />
        )
      ) : signingOut ? (
        <p className="muted" role="status">{t('Выход…')}</p>
      ) : (
        <LoginPage
          sessionEnded={sessionEnded}
          onLogin={() => {
            setSessionEnded(false)
            setAuthed(true)
          }}
        />
      )}

      {twoFaOpen && (
        <TwoFAModal onClose={() => setTwoFaOpen(false)} onUnauthorized={endSession} />
      )}

      {pwOpen && (
        <PasswordModal onClose={() => setPwOpen(false)} onUnauthorized={endSession} />
      )}

      {alertsOpen && (
        <AlertsModal onClose={() => setAlertsOpen(false)} onUnauthorized={endSession} />
      )}

      {backupsOpen && (
        <BackupsModal onClose={() => setBackupsOpen(false)} onUnauthorized={endSession} />
      )}

      {logsOpen && <LogsModal onClose={() => setLogsOpen(false)} onUnauthorized={endSession} />}
    </main>
  )
}

export default App
