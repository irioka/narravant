import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App.tsx'
import { DesktopSettings } from './desktop/DesktopSettings'
import { createLocaleRuntime, LocaleProvider } from './i18n/LocaleProvider'
import { isLocale } from './i18n/locale'
import './index.css'

const isSettings = Boolean(window.narravantSettings)
const requested = new URLSearchParams(window.location.search).get('lang')
const initialLocale = (isSettings || window.narravantDesktop) && isLocale(requested) ? requested : undefined
const localeRuntime = createLocaleRuntime({ initialLocale })

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <LocaleProvider runtime={localeRuntime}>
      {isSettings ? <DesktopSettings /> : <App />}
    </LocaleProvider>
  </StrictMode>,
)
