import { useCallback, useEffect, useRef, useState } from 'react'
import { Activity, AlertTriangle, LogIn, ShieldCheck, X } from 'lucide-react'
import { ApiError, getDefaultWorkflow, getHealth, getJob, getJobs, getLoginUrl, getMe } from './api'
import ColonyWorkflow from './ColonyWorkflow'
import DevelopmentWorkflow from './DevelopmentWorkflow'
import type { Health, Job, Workflow } from './types'

const TOKEN_KEY = 'lab-ocr-session-token'
const WORKFLOW_KEY = 'lab-ocr-workflow'
const WORKFLOW_DETECTION_TIMEOUT_MS = 1500
const workflows = [
  { id: 'colony', label: '菌落总数', Panel: ColonyWorkflow },
  { id: 'development', label: '开发原始记录', Panel: DevelopmentWorkflow },
] as const

interface BatchState {
  jobs: Job[]
  selectedId: string
  selectedJob: Job | null
  refreshVersion: number
  error: string
}

const emptyBatchState: BatchState = { jobs: [], selectedId: '', selectedJob: null, refreshVersion: 0, error: '' }

function preferredWorkflow(): Workflow {
  try {
    const saved = localStorage.getItem(WORKFLOW_KEY)
    return workflows.find(({ id }) => id === saved)?.id ?? 'colony'
  } catch {
    return 'colony'
  }
}

function Workbench({ token, onUnauthorized }: { token: string; onUnauthorized: () => void }) {
  const [fallbackWorkflow] = useState(preferredWorkflow)
  const [{ workflow, opened }, setNavigation] = useState<{ workflow: Workflow | null; opened: Workflow[] }>(() => {
    if (window.self !== window.top) return { workflow: null, opened: [] }
    return { workflow: fallbackWorkflow, opened: [fallbackWorkflow] }
  })
  const [batches, setBatches] = useState<Partial<Record<Workflow, BatchState>>>({})
  const [health, setHealth] = useState<Health | null>(null)
  const { selectedId, refreshVersion } = (workflow ? batches[workflow] : undefined) ?? emptyBatchState

  useEffect(() => {
    if (!token || workflow !== null) return
    const controller = new AbortController()
    const timer = window.setTimeout(() => finish(fallbackWorkflow), WORKFLOW_DETECTION_TIMEOUT_MS)

    function finish(id: Workflow) {
      if (controller.signal.aborted) return
      controller.abort()
      window.clearTimeout(timer)
      setNavigation((current) => current.workflow === null ? { workflow: id, opened: [id] } : current)
    }

    async function detect() {
      try {
        const { bitable } = await import('@lark-base-open/js-sdk')
        if (controller.signal.aborted) return
        const { tableId } = await bitable.base.getSelection()
        if (controller.signal.aborted) return
        if (!tableId) {
          finish(fallbackWorkflow)
          return
        }
        const { workflow: detected } = await getDefaultWorkflow(token, tableId, controller.signal)
        const match = workflows.find(({ id }) => id === detected)
        finish(match?.id ?? fallbackWorkflow)
      } catch {
        finish(fallbackWorkflow)
      }
    }

    void detect()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [fallbackWorkflow, token, workflow])

  useEffect(() => {
    if (!token || !workflow) return
    const activeWorkflow = workflow
    const controller = new AbortController()
    let timer: number | undefined

    async function poll() {
      void getHealth(controller.signal).then((value) => {
        if (!controller.signal.aborted) setHealth(value)
      }).catch(() => {})
      try {
        const history = await getJobs(token, activeWorkflow, controller.signal)
        if (controller.signal.aborted) return
        const latestId = history.items[0]?.id || ''
        let id = selectedId || latestId
        let job: Job | null = null
        if (id) {
          try {
            job = await getJob(token, id, controller.signal)
          } catch (cause) {
            if (!(cause instanceof ApiError) || cause.status !== 404 || id === latestId) throw cause
            id = latestId
            job = id ? await getJob(token, id, controller.signal) : null
          }
        }
        if (controller.signal.aborted) return
        setBatches((current) => {
          const batch = current[activeWorkflow] ?? emptyBatchState
          if (batch.selectedId !== selectedId || batch.refreshVersion !== refreshVersion) return current
          return { ...current, [activeWorkflow]: { ...batch, jobs: history.items, selectedId: id, selectedJob: job, error: '' } }
        })
      } catch (cause) {
        if (controller.signal.aborted) return
        if (cause instanceof ApiError && cause.status === 401) {
          onUnauthorized()
          return
        }
        setBatches((current) => {
          const batch = current[activeWorkflow] ?? emptyBatchState
          if (batch.selectedId !== selectedId || batch.refreshVersion !== refreshVersion) return current
          return { ...current, [activeWorkflow]: { ...batch, error: cause instanceof Error ? cause.message : '无法读取批次' } }
        })
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 2000)
    }

    void poll()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [token, workflow, selectedId, refreshVersion, onUnauthorized])

  function openWorkflow(value: string) {
    const entry = workflows.find(({ id }) => id === value)
    if (!entry) return
    setNavigation((current) => ({
      workflow: entry.id,
      opened: current.opened.includes(entry.id) ? current.opened : [...current.opened, entry.id],
    }))
    try {
      localStorage.setItem(WORKFLOW_KEY, entry.id)
    } catch {
      // The selected module still works when embedded storage is blocked.
    }
  }

  function selectJob(workflowId: Workflow, id: string, previousId?: string) {
    setBatches((current) => {
      const batch = current[workflowId] ?? emptyBatchState
      if (previousId !== undefined && batch.selectedId !== previousId) {
        return { ...current, [workflowId]: { ...batch, refreshVersion: batch.refreshVersion + 1 } }
      }
      if (batch.selectedId === id) return current
      return { ...current, [workflowId]: { ...batch, selectedId: id, selectedJob: null, error: '' } }
    })
  }

  function refresh(workflowId: Workflow) {
    setBatches((current) => {
      const batch = current[workflowId] ?? emptyBatchState
      return { ...current, [workflowId]: { ...batch, refreshVersion: batch.refreshVersion + 1 } }
    })
  }

  return <>
    <label className="workflow-picker">
      <span>OCR 模块</span>
      <select value={workflow ?? ''} onChange={(event) => openWorkflow(event.currentTarget.value)}>
        {workflow === null && <option value="" disabled>{token ? '正在识别当前表格…' : '选择模块'}</option>}
        {workflows.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
      </select>
    </label>
    {!token && <section className="notice muted"><ShieldCheck size={17} /><span>登录飞书后可上传扫描件并查看本人的批次。</span></section>}
    {health && !health.configured && <section className="notice warning"><AlertTriangle size={17} /><span>服务端尚未完成配置：{health.missing_config.join('、')}</span></section>}
    {workflows.map(({ id, label, Panel }) => {
      if (!token || !opened.includes(id)) return null
      const batch = batches[id] ?? emptyBatchState
      return <section key={id} aria-label={label} hidden={workflow !== id}>
        {batch.error && <section className="notice error" role="alert"><AlertTriangle size={17} /><span>{batch.error}</span></section>}
        <Panel token={token} jobs={batch.jobs} selectedId={batch.selectedId} selectedJob={batch.selectedJob}
          onSelectJob={(jobId) => selectJob(id, jobId)}
          onJobCreated={(jobId) => selectJob(id, jobId, batch.selectedId)}
          onRefresh={() => refresh(id)} queueSize={health?.queue_size} />
      </section>
    })}
  </>
}

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(TOKEN_KEY) || '')
  const [session, setSession] = useState<{ token: string; name: string } | null>(null)
  const [workbenchVersion, setWorkbenchVersion] = useState(0)
  const [error, setError] = useState('')
  const popup = useRef<Window | null>(null)
  const invalidateSession = useCallback(() => {
    sessionStorage.removeItem(TOKEN_KEY)
    setToken('')
    setSession(null)
    setWorkbenchVersion((version) => version + 1)
  }, [])

  useEffect(() => {
    if (!token) return
    let alive = true
    getMe(token).then((user) => {
      if (alive) setSession({ token, name: user.name || '已授权' })
    }).catch((cause) => {
      if (!alive) return
      invalidateSession()
      setError(cause instanceof Error ? cause.message : '无法验证飞书登录')
    })
    return () => { alive = false }
  }, [token, invalidateSession])

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || !popup.current || event.source !== popup.current ||
        event.data?.type !== 'ocr-auth' || typeof event.data.token !== 'string') return
      sessionStorage.setItem(TOKEN_KEY, event.data.token)
      setToken(event.data.token)
      setError('')
      popup.current.close()
      popup.current = null
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [])

  async function login() {
    setError('')
    const loginWindow = window.open('about:blank', 'feishu-oauth', 'popup,width=520,height=720')
    if (!loginWindow) {
      setError('浏览器阻止了登录窗口，请允许弹出窗口后重试。')
      return
    }
    popup.current = loginWindow
    try {
      const { url } = await getLoginUrl()
      loginWindow.location.href = url
    } catch (cause) {
      loginWindow.close()
      popup.current = null
      setError(cause instanceof Error ? cause.message : '无法开始飞书登录')
    }
  }

  const authorized = session?.token === token

  return (
    <main className="shell">
      <header className="topbar">
        <div className="brand-mark"><Activity size={18} strokeWidth={2.4} /></div>
        <div className="brand-copy"><strong>实验室 OCR 工作台</strong></div>
        {authorized ? <div className="user-chip"><ShieldCheck size={14} />{session.name}</div>
          : <button className="login-button" disabled={Boolean(token)} onClick={login}><LogIn size={15} />{token ? '正在验证…' : '登录飞书'}</button>}
      </header>
      {error && <section className="notice error" role="alert"><AlertTriangle size={17} /><span>{error}</span><button aria-label="关闭" onClick={() => setError('')}><X size={15} /></button></section>}
      <Workbench key={workbenchVersion} token={authorized ? token : ''} onUnauthorized={invalidateSession} />
      <footer className="footer"><span>结果由操作人员复核</span></footer>
    </main>
  )
}
