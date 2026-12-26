import { useEffect, useEffectEvent, useId, useRef, useState } from 'react'
import {
  ApiError,
  downloadBackup,
  getBackupConfig,
  getToken,
  listBackups,
  putBackupConfig,
  runBackup,
  type BackupConfig,
  type BackupFile,
} from './api'
import { useI18n } from './i18n'
import { StepUpModal } from './StepUpModal'
import { useModalDismiss } from './useModalDismiss'

function fmtSize(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

type Props = {
  onClose: () => void
  onUnauthorized: () => void
}

// Пресеты интервала автобэкапа, часы (0 - выключено).
const INTERVAL_OPTIONS = [0, 6, 12, 24, 72]

export function BackupsModal({ onClose, onUnauthorized }: Props) {
  const { t, lang } = useI18n()
  const titleId = useId()
  const [files, setFiles] = useState<BackupFile[] | 'error' | null>(null)
  const [cfg, setCfg] = useState<BackupConfig | null>(null)
  // «Хранить копий» правим строкой: числом поле нельзя было очистить, чтобы
  // вписать новое значение, - пустое сразу превращалось в 1. Проверяем при сохранении.
  const [keepInput, setKeepInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [saving, setSaving] = useState(false)
  const dismiss = useModalDismiss(onClose, busy || saving)
  const [error, setError] = useState<string | null>(null)
  const [msg, setMsg] = useState<string | null>(null)
  const listSequence = useRef(0)
  // Архив, для которого спрашиваем пароль перед скачиванием.
  const [pending, setPending] = useState<string | null>(null)

  function handle(err: unknown) {
    if (err instanceof ApiError && err.status === 401) onUnauthorized()
    else setError(err instanceof Error ? err.message : t('Ошибка'))
  }

  async function load() {
    const sequence = ++listSequence.current
    try {
      const next = await listBackups()
      if (sequence === listSequence.current) setFiles(next)
    } catch (err) {
      if (sequence !== listSequence.current) return
      handle(err)
      setFiles('error')
    }
  }

  const loadInitialFiles = useEffectEvent(load)
  const handleLoadError = useEffectEvent(handle)
  useEffect(() => {
    let active = true
    void loadInitialFiles()
    getBackupConfig()
      .then((next) => {
        if (!active) return
        setCfg(next)
        setKeepInput(String(next.keep))
      })
      .catch((err) => { if (active) handleLoadError(err) })
    return () => {
      active = false
      ++listSequence.current
    }
  }, [])

  async function create() {
    const token = getToken()
    setBusy(true)
    setError(null)
    setMsg(null)
    try {
      const r = await runBackup()
      if (getToken() !== token) return
      if (r.problems.length)
        setError(t('Бэкап создан, но self-тест: {p}', { p: r.problems.join('; ') }))
      else setMsg(t('Бэкап создан ({size}).', { size: fmtSize(r.size) }))
      await load()
    } catch (err) {
      if (getToken() === token) handle(err)
    } finally {
      setBusy(false)
    }
  }

  async function saveCfg() {
    if (!cfg) return
    setError(null)
    setMsg(null)
    const keep = Number(keepInput.trim())
    if (!keepInput.trim() || !Number.isInteger(keep) || keep < 1 || keep > 365) {
      setError(t('Хранить копий: целое число от 1 до 365'))
      return
    }
    setSaving(true)
    try {
      const saved = await putBackupConfig({ ...cfg, keep })
      setCfg(saved)
      setKeepInput(String(saved.keep))
      setMsg(t('Сохранено.'))
    } catch (err) {
      handle(err)
    } finally {
      setSaving(false)
    }
  }

  function dl(name: string) {
    setError(null)
    setPending(name)
  }

  return (
    <>
    <div className="modal-backdrop" onClick={dismiss}>
      <div
        className="card modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="clients-head">
          <h3 id={titleId}>{t('Бэкапы')}</h3>
          <button className="ghost" onClick={onClose} disabled={busy || saving}>
            {t('Закрыть')}
          </button>
        </div>
        <p className="muted small">
          {t(
            'В бэкап входит снимок состояния headscale (база + config + ключи: ноды, пользователи, ключи, ACL) и настройки панели. Метрики/история — нет.',
          )}
        </p>
        <p className="muted small">
          {t(
            'Храните архив как приватный ключ: внутри секрет второго фактора, хеш пароля администратора, токены агентов и ключи control-сервера. Кто получил файл — получил и сеть.',
          )}
        </p>

        <div className="modal-actions" style={{ justifyContent: 'flex-start' }}>
          <button onClick={create} disabled={busy || saving}>
            {busy ? t('Создание…') : t('Создать бэкап сейчас')}
          </button>
        </div>

        {cfg && (
          <div className="settings-group">
            <h4>{t('Автобэкап')}</h4>
            <div className="apikey-create">
              <label className="field-inline">
                <span>{t('Каждые')}</span>
                <select
                  className="select"
                  disabled={busy || saving}
                  value={cfg.interval_hours}
                  onChange={(e) => {
                    setMsg(null)
                    setCfg({ ...cfg, interval_hours: Number(e.target.value) })
                  }}
                >
                  {/* Значение не из пресетов (задано через API или старой версией)
                      добавляем в список, как в AlertsModal: иначе select показывал
                      первую опцию - «выключено», хотя автобэкап работал. */}
                  {(INTERVAL_OPTIONS.includes(cfg.interval_hours)
                    ? INTERVAL_OPTIONS
                    : [...INTERVAL_OPTIONS, cfg.interval_hours].sort((a, b) => a - b)
                  ).map((h) => (
                    <option key={h} value={h}>
                      {h === 0 ? t('выключено') : `${h} ${t('ч')}`}
                    </option>
                  ))}
                </select>
              </label>
              <label className="field-inline">
                <span>{t('Хранить копий')}</span>
                <input
                  type="number"
                  disabled={busy || saving}
                  min={1}
                  max={365}
                  style={{ width: '5rem' }}
                  value={keepInput}
                  onChange={(e) => {
                    setMsg(null)
                    setKeepInput(e.target.value)
                  }}
                />
              </label>
              <button className="ghost" onClick={saveCfg} disabled={busy || saving}>
                {saving ? t('Сохранение…') : t('Сохранить')}
              </button>
            </div>
          </div>
        )}

        {error && <p className="form-error">{error}</p>}
        {msg && <p className="form-ok">{msg}</p>}

        <div className="settings-group">
          <h4>{t('Копии на сервере')}</h4>
          {files === null ? (
            <p className="muted">{t('загрузка…')}</p>
          ) : files === 'error' ? (
            <button className="ghost" onClick={() => { setError(null); setFiles(null); void load() }}>
              {t('Обновить')}
            </button>
          ) : files.length === 0 ? (
            <p className="muted small">{t('Копий пока нет.')}</p>
          ) : (
            <div className="table-scroll">
              <table className="keys-table backup-files">
                <thead>
                  <tr>
                    <th>{t('Файл')}</th>
                    <th>{t('Размер')}</th>
                    <th>{t('Дата')}</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  {files.map((f) => (
                    <tr key={f.filename}>
                      <td className="mono">{f.filename}</td>
                      <td className="muted">{fmtSize(f.size)}</td>
                      <td className="muted">
                        {new Date(f.created).toLocaleString(lang)}
                      </td>
                      <td>
                        <button className="ghost" onClick={() => dl(f.filename)}>
                          {t('Скачать')}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <p className="muted small settings-note">
          {t(
            'Восстановление — на сервере, из каталога панели: sudo ops/restore.sh data/backups/имя-архива.tar.gz',
          )}
        </p>
      </div>
    </div>
    {pending && (
      <StepUpModal
        title={t('Скачать бэкап')}
        hint={t('В архиве база headscale, ключ CA и настройки панели — с ним доступна вся сеть. Подтвердите паролем.')}
        action={t('Скачать')}
        onConfirm={async (password, otp, signal) => {
          try {
            await downloadBackup(pending, password, otp, signal)
          } catch (err) {
            // архив успели удалить ротацией: пароль тут не поможет, обновляем список
            if (err instanceof ApiError && err.status === 404) {
              setPending(null)
              setError(t('Файл не найден'))
              void load()
              return
            }
            throw err
          }
        }}
        onClose={() => setPending(null)}
        onUnauthorized={onUnauthorized}
      />
    )}
    </>
  )
}
