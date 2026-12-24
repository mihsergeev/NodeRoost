import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.tsx'
import { I18nProvider } from './i18n'

// применяем тему до рендера, чтобы не мигало (по умолчанию тёмная)
if (localStorage.getItem('noderoost_theme') === 'light') {
  document.documentElement.setAttribute('data-theme', 'light')
}

// печатаем всегда светлой палитрой: тёмная на белом листе блеклая
let darkBeforePrint = false
window.addEventListener('beforeprint', () => {
  darkBeforePrint = document.documentElement.getAttribute('data-theme') !== 'light'
  if (darkBeforePrint) document.documentElement.setAttribute('data-theme', 'light')
})
window.addEventListener('afterprint', () => {
  if (darkBeforePrint) document.documentElement.removeAttribute('data-theme')
})

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <I18nProvider>
      <App />
    </I18nProvider>
  </StrictMode>,
)
