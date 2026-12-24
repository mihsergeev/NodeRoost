import { useEffect, useId, useRef, useState, type ReactNode } from 'react'

export type MenuItem = {
  label?: string
  onClick?: () => void
  danger?: boolean
  disabled?: boolean
  divider?: boolean
}

type Props = {
  label: ReactNode
  items: MenuItem[]
  className?: string
  align?: 'left' | 'right'
  caret?: boolean
  title?: string
}

/** Лёгкое выпадающее меню: закрывается по клику вне, Escape и скролле. */
export function Menu({
  label,
  items,
  className = 'ghost',
  align = 'right',
  caret = true,
  title,
}: Props) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const button = useRef<HTMLButtonElement>(null)
  const popId = useId()

  useEffect(() => {
    if (!open) return
    function onDoc(e: MouseEvent) {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    function onKey(e: KeyboardEvent) {
      if (e.key !== 'Escape') return
      setOpen(false)
      button.current?.focus()
    }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDoc)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  return (
    <div className="menu-wrap" ref={ref}>
      <button
        ref={button}
        className={className}
        title={title}
        aria-label={title}
        aria-haspopup="true"
        aria-expanded={open}
        aria-controls={open ? popId : undefined}
        onClick={() => setOpen((v) => !v)}
      >
        {label}
        {caret && <span className="menu-caret"> ▾</span>}
      </button>
      {open && (
        <div id={popId} className={`menu-pop menu-pop-${align}`}>
          {items.map((it, i) =>
            it.divider ? (
              <div key={i} className="menu-divider" role="separator" />
            ) : (
              <button
                key={i}
                className={`menu-item${it.danger ? ' menu-item-danger' : ''}`}
                disabled={it.disabled}
                onClick={() => {
                  // пункт сейчас исчезнет: без этого окну некуда вернуть фокус
                  button.current?.focus()
                  setOpen(false)
                  it.onClick?.()
                }}
              >
                {it.label}
              </button>
            ),
          )}
        </div>
      )}
    </div>
  )
}
