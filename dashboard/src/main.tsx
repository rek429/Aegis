import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import SessionShell from './SessionShell'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <SessionShell />
  </StrictMode>,
)
