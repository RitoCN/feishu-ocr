import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { bitable } from '@lark-base-open/js-sdk'
import { Activity, AlertTriangle, CheckCircle2, ChevronDown, ChevronRight, Clock3, FileUp, LoaderCircle, LogIn, RefreshCw, ShieldCheck, UploadCloud, X } from 'lucide-react'
import { ApiError, getHealth, getJob, getJobs, getLoginUrl, getMe, getResults, submitJob } from './api'
import type { AuditResult, Health, Job } from './types'

declare const __TARGET_TABLE_ID__: string

const TOKEN_KEY = 'lab-ocr-session-token'

function formatDate(value: string) {
  if (!value) return '—'
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }).format(new Date(value))
}

function formatSize(bytes: number) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function statusLabel(status: string) {
  return ({ queued: '排队中', processing: '处理中', completed: '已完成', partial: '部分完成', failed: '失败' } as Record<string, string>)[status] || status
}

function severityLabel(severity: string) {
  return ({ normal: '正常', review: '需核对', exception: '异常' } as Record<string, string>)[severity] || severity
}

export default function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem(TOKEN_KEY) || '')
  const [userName, setUserName] = useState('')
  const [tableId, setTableId] = useState('')
  const [tableError, setTableError] = useState('')
  const [health, setHealth] = useState<Health | null>(null)
  const [files, setFiles] = useState<File[]>([])
  const [dragging, setDragging] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [jobs, setJobs] = useState<Job[]>([])
  const [selectedId, setSelectedId] = useState('')
  const [selectedJob, setSelectedJob] = useState<Job | null>(null)
  const [results, setResults] = useState<AuditResult[]>([])
  const [nextCursor, setNextCursor] = useState<number | null>(null)
  const [filter, setFilter] = useState<'all' | 'review' | 'exception'>('all')
  const [expanded, setExpanded] = useState<number | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const popup = useRef<Window | null>(null)

  const refresh = useCallback(async (activeToken: string, jobId = selectedId) => {
    const [history, status] = await Promise.all([
      getJobs(activeToken),
      jobId ? getJob(activeToken, jobId) : Promise.resolve(null),
    ])
    setJobs(history.items)
    const latestId = jobId || history.items[0]?.id || ''
    if (!jobId && latestId) setSelectedId(latestId)
    const latest = status || (latestId ? await getJob(activeToken, latestId) : null)
    setSelectedJob(latest)
    if (latest && ['completed', 'partial', 'failed'].includes(latest.status)) {
      const first = await getResults(activeToken, latest.id)
      setResults(first.items)
      setNextCursor(first.next_cursor)
    } else {
      setResults([])
      setNextCursor(null)
    }
  }, [selectedId])

  useEffect(() => {
    getHealth().then(setHealth).catch(() => setHealth(null))
    bitable.base.getActiveTable().then(async (table) => {
      setTableId(table.id)
      setTableError('')
    }).catch(() => setTableError('无法读取当前多维表格。请从目标 Base 的扩展脚本入口打开。'))
  }, [])

  useEffect(() => {
    if (!token) return
    getMe(token).then((user) => setUserName(user.name || '已登录')).catch(() => {
      sessionStorage.removeItem(TOKEN_KEY)
      setToken('')
      setUserName('')
    })
  }, [token])

  useEffect(() => {
    if (!token) return
    let alive = true
    const poll = async () => {
      try {
        await refresh(token)
      } catch (cause) {
        if (alive && cause instanceof ApiError && cause.status === 401) {
          sessionStorage.removeItem(TOKEN_KEY)
          setToken('')
        }
      }
    }
    void poll()
    const timer = window.setInterval(poll, 2000)
    return () => {
      alive = false
      window.clearInterval(timer)
    }
  }, [token, refresh])

  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || event.data?.type !== 'ocr-auth' || typeof event.data.token !== 'string') return
      sessionStorage.setItem(TOKEN_KEY, event.data.token)
      setToken(event.data.token)
      setError('')
      popup.current?.close()
      popup.current = null
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [])

  const targetTable = tableId === __TARGET_TABLE_ID__
  const visibleResults = useMemo(() => results.filter((item) => filter === 'all' || item.severity === filter), [results, filter])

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

  function appendFiles(incoming: FileList | File[]) {
    const accepted = Array.from(incoming).filter((file) => /\.(jpe?g|png|pdf)$/i.test(file.name))
    const rejected = incoming.length - accepted.length
    setFiles((current) => [...current, ...accepted])
    if (rejected) setError(`${rejected} 个文件类型不支持；请选择 JPG、PNG 或 PDF。`)
    else setError('')
  }

  async function startJob() {
    if (!token || !files.length) return
    setBusy(true)
    setError('')
    try {
      const created = await submitJob(token, files)
      setFiles([])
      setSelectedId(created.job_id)
      setResults([])
      await refresh(token, created.job_id)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  async function selectJob(id: string) {
    setSelectedId(id)
    setExpanded(null)
    if (!token) return
    try {
      const job = await getJob(token, id)
      setSelectedJob(job)
      if (['completed', 'partial', 'failed'].includes(job.status)) {
        const page = await getResults(token, id)
        setResults(page.items)
        setNextCursor(page.next_cursor)
      } else {
        setResults([])
        setNextCursor(null)
      }
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '无法读取批次')
    }
  }

  async function loadMore() {
    if (!token || !selectedId || nextCursor === null) return
    try {
      const page = await getResults(token, selectedId, nextCursor)
      setResults((current) => [...current, ...page.items])
      setNextCursor(page.next_cursor)
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '无法继续读取核对结果')
    }
  }

  return (
    <main className="shell">
      <header className="topbar">
        <div className="brand-mark"><Activity size={18} strokeWidth={2.4} /></div>
        <div className="brand-copy"><strong>菌落总数 OCR</strong><span>实验室扫描件识别</span></div>
        {token ? <div className="user-chip"><ShieldCheck size={14} />{userName || '已授权'}</div> : <button className="login-button" onClick={login}><LogIn size={15} />登录飞书</button>}
      </header>

      <section className="context-line">
        <span className={`context-dot ${targetTable ? 'ok' : ''}`} />
        <span>{tableError || (tableId ? (targetTable ? '已连接目标多维表格' : '请在目标多维表格中使用插件') : '正在连接多维表格…')}</span>
      </section>

      {!token && <section className="notice muted"><ShieldCheck size={17} /><span>可登录范围由飞书应用的可用范围控制。登录后可上传并查看本人最近批次。</span></section>}
      {health && !health.configured && <section className="notice warning"><AlertTriangle size={17} /><span>服务端尚未完成配置：{health.missing_config.join('、')}</span></section>}
      {error && <section className="notice error"><AlertTriangle size={17} /><span>{error}</span><button aria-label="关闭" onClick={() => setError('')}><X size={15} /></button></section>}

      <section className="panel upload-panel">
        <div className="section-heading"><div><span className="eyebrow">新建批次</span><h1>上传扫描件</h1></div><span className="format-pill">JPG · PNG · PDF</span></div>
        <div
          className={`dropzone ${dragging ? 'dragging' : ''} ${files.length ? 'has-files' : ''}`}
          onDragOver={(event) => { event.preventDefault(); setDragging(true) }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => { event.preventDefault(); setDragging(false); appendFiles(event.dataTransfer.files) }}
        >
          <div className="upload-icon"><UploadCloud size={22} /></div>
          <strong>{files.length ? `已选择 ${files.length} 个文件` : '拖放扫描件到这里'}</strong>
          <span>支持多张图片和多页 PDF，不设单批文件上限</span>
          <button className="browse-button" onClick={() => fileInput.current?.click()}><FileUp size={15} />选择文件</button>
          <input ref={fileInput} hidden type="file" multiple accept=".jpg,.jpeg,.png,.pdf" onChange={(event) => { if (event.target.files) appendFiles(event.target.files); event.target.value = '' }} />
        </div>
        {files.length > 0 && <div className="selected-files">{files.map((file, index) => <div className="selected-file" key={`${file.name}-${index}`}><span className="file-type">{file.name.split('.').pop()?.toUpperCase()}</span><span className="file-name" title={file.name}>{file.name}</span><span className="file-size">{formatSize(file.size)}</span><button onClick={() => setFiles((items) => items.filter((_, i) => i !== index))} aria-label="移除文件"><X size={14} /></button></div>)}</div>}
        <div className="upload-footnote"><span>识别整页后按「单号＋样品序号」匹配</span><span>结果写入两个 OCR 字段</span></div>
        <button className="primary-button" disabled={!token || !targetTable || !files.length || busy} onClick={startJob}>
          {busy ? <LoaderCircle className="spin" size={17} /> : <FileUp size={17} />}
          {busy ? '正在提交…' : '加入识别队列'}
        </button>
      </section>

      <section className="panel progress-panel">
        <div className="section-heading compact"><div><span className="eyebrow">任务中心</span><h2>批次进度</h2></div>{health && <span className="queue-label"><span className="queue-dot" />排队 {health.queue_size}</span>}</div>
        {selectedJob ? <div className="active-job">
          <div className="active-job-top"><span className={`status-pill ${selectedJob.status}`}><span className="status-dot" />{statusLabel(selectedJob.status)}</span><span className="timestamp">{formatDate(selectedJob.created_at)}</span></div>
          <strong className="job-message">{selectedJob.message || statusLabel(selectedJob.status)}</strong>
          {selectedJob.status === 'queued' && <div className="queue-position"><Clock3 size={14} />前方还有 {Math.max(0, selectedJob.queue_position - 1)} 个批次</div>}
          {selectedJob.status === 'processing' && <div className="progress-track"><span style={{ width: `${selectedJob.progress_total ? Math.max(8, (selectedJob.progress_done / selectedJob.progress_total) * 100) : 8}%` }} /></div>}
          <div className="job-stats"><span><b>{selectedJob.progress_done}/{selectedJob.progress_total}</b> 文件</span><span><b>{selectedJob.written_count}</b> 条已回写</span><span><b>{selectedJob.exception_count}</b> 条异常</span></div>
          {selectedJob.error && <div className="job-error">{selectedJob.error}</div>}
        </div> : <div className="empty-state"><Clock3 size={20} /><span>上传扫描件后，这里会显示排队和识别进度。</span></div>}
      </section>

      <section className="panel history-panel">
        <div className="section-heading compact"><div><span className="eyebrow">最近 90 天</span><h2>最近批次</h2></div><button className="icon-button" title="刷新" onClick={() => token && refresh(token)}><RefreshCw size={15} /></button></div>
        {jobs.length ? <div className="history-list">{jobs.map((job) => <button className={`history-item ${selectedId === job.id ? 'selected' : ''}`} key={job.id} onClick={() => selectJob(job.id)}>
          <span className={`history-indicator ${job.status}`} />
          <span className="history-main"><strong>{formatDate(job.created_at)} · {statusLabel(job.status)}</strong><small>{job.progress_total} 个文件 · 已回写 {job.written_count} 条</small></span>
          {selectedId === job.id ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
        </button>)}</div> : <div className="empty-state small"><span>暂无批次记录。</span></div>}
      </section>

      {selectedJob && results.length > 0 && <section className="panel result-panel">
        <div className="section-heading compact result-heading"><div><span className="eyebrow">核对结果</span><h2>识别明细 <span className="result-total">{results.length}{nextCursor !== null ? '+' : ''}</span></h2></div></div>
        <div className="filters"><button className={filter === 'all' ? 'active' : ''} onClick={() => setFilter('all')}>全部</button><button className={filter === 'review' ? 'active' : ''} onClick={() => setFilter('review')}>需核对</button><button className={filter === 'exception' ? 'active' : ''} onClick={() => setFilter('exception')}>异常</button></div>
        <div className="result-list">{visibleResults.map((item, index) => <article className={`result-card ${item.severity}`} key={`${item.record_id}-${index}`}>
          <button className="result-summary" onClick={() => setExpanded(expanded === index ? null : index)}>
            <span className={`severity-mark ${item.severity}`}>{item.severity === 'normal' ? <CheckCircle2 size={15} /> : <AlertTriangle size={15} />}</span>
            <span className="result-identity"><strong>{String(item['单号(OCR)'] || '未识别单号')} · {String(item['样品序号(OCR)'] || '—')}</strong><small>{item['样品名称(总表)'] || item['样品名称(OCR)'] || item.来源图片}</small></span>
            <span className={`severity-text ${item.severity}`}>{severityLabel(item.severity)}</span>
            {expanded === index ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </button>
          <div className="value-pair"><span>细菌 <b>{String(item['新细菌总数'] || '—')}</b></span><span>真菌 <b>{String(item['新真菌总数'] || '—')}</b></span></div>
          {expanded === index && <div className="result-detail"><p>{item['处理状态']}</p>{item['复查结论'] && <p>{item['复查结论']}</p>}{item['写入错误'] && <p className="job-error">{item['写入错误']}</p>}<small>{item.来源图片}</small></div>}
        </article>)}</div>
        {nextCursor !== null && <button className="load-more" onClick={loadMore}>加载更多核对项</button>}
        <p className="review-hint">绿色和黄色结果仅写入 OCR 字段；红色异常需重新上传核对。</p>
      </section>}

      <footer className="footer"><span>多维表格 OCR 扩展脚本</span><span>结果由操作人员复核</span></footer>
    </main>
  )
}
