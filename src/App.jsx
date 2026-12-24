import { useEffect, useState } from 'react'
import { Navbar } from './components/layout/Navbar'
import { Hero } from './components/landing/Hero'
import { Workspace } from './components/workspace/Workspace'
import { DocsModal } from './components/layout/DocsModal'
import { apiRequest } from './lib/api'

const WAKE_TIMEOUT_MS = 90000

function App() {
  const [view, setView] = useState('landing')
  const [showDocs, setShowDocs] = useState(false)
  const [backendStatus, setBackendStatus] = useState('waking')

  // The free backend sleeps when idle and takes up to a minute to wake. Start that now,
  // while the visitor reads this page, instead of when they open the workspace.
  useEffect(() => {
    apiRequest('/health', { timeoutMs: WAKE_TIMEOUT_MS })
      .then(() => setBackendStatus('online'))
      .catch(() => setBackendStatus('offline'))
  }, [])

  const showWorkspace = () => setView('workspace')
  const showLanding = () => setView('landing')

  if (view === 'workspace') {
    return <Workspace onBack={showLanding} />
  }

  return (
    <div className="min-h-screen bg-black text-white selection:bg-white selection:text-black">
      <Navbar onDemoClick={showWorkspace} onDocsClick={() => setShowDocs(true)} />
      <main>
        <Hero onDemoClick={showWorkspace} backendStatus={backendStatus} />
      </main>
      <DocsModal isOpen={showDocs} onClose={() => setShowDocs(false)} />
    </div>
  )
}

export default App
