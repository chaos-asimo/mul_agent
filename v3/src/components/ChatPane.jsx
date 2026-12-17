import { useState, useEffect, useRef, useMemo, useCallback } from 'react'
import { Send, Paperclip, X, Check, Bot, Image as ImageIcon, BookOpen, ChevronDown, ChevronUp, Download, FileText, FileImage, FileType, ShieldAlert, CheckCircle, XCircle, Loader2, Package, TerminalSquare, Cpu, Puzzle, Wrench, Mic } from 'lucide-react'
import { apiGet, apiPost, apiPostBinary, apiStream, formatSize } from '../api/client'
import { isImageFile, isPdfFile, isOfficeFile, isTextFile, highlightPythonCode } from '../utils/highlight'
import MarkdownContent from './MarkdownContent'
import ToolCallCard from './ToolCallCard'
import FileViewer from './FileViewer'
import { parseAssistantContent } from '../utils/parseContent'
import { exportMarkdown, exportWord, exportImage } from '../utils/export'

// 会话内用户上传原始文件/图片的读取端点（后端按 user_id 校验归属）
const ATTACHMENT_URL = '/api/lobster-mu/chat/attachment/'

// 长任务完成提示音：WebAudio 合成上扬双音，无需音频资源文件；浏览器限制自动播放时静默降级
function playDoneChime() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext
    if (!AC) return
    const ctx = new AC()
    const play = () => {
      ;[880, 1174.66].forEach((freq, i) => {
        const t = ctx.currentTime + i * 0.16
        const osc = ctx.createOscillator()
        const gain = ctx.createGain()
        osc.type = 'sine'
        osc.frequency.value = freq
        gain.gain.setValueAtTime(0, t)
        gain.gain.linearRampToValueAtTime(0.18, t + 0.02)
        gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.34)
        osc.connect(gain).connect(ctx.destination)
        osc.start(t)
        osc.stop(t + 0.36)
      })
      // 播放结束后释放音频上下文，避免长会话累积
      setTimeout(() => ctx.close().catch(() => {}), 900)
    }
    if (ctx.state === 'suspended') ctx.resume().then(play).catch(() => {})
    else play()
  } catch (e) { /* 自动播放受限时忽略，不影响会话 */ }
}

// 仅长任务正常完成时提示：有工具/Agent 执行过程或思考链，或总耗时 ≥30 秒；主动停止/失败不响
function maybeChimeTaskDone(entry) {
  if (entry.soundPlayed || entry.error) return
  const elapsed = Date.now() - (entry.startTs || Date.now())
  const isLongTask = (entry.procEvents && entry.procEvents.length > 0) || !!entry.thinking || elapsed >= 30000
  if (!isLongTask) return
  entry.soundPlayed = true
  playDoneChime()
}

// ---- 应景的等待提示语：根据用户提问关键词挑选，让等待不那么枯燥 ----
// 每条都是"正在 + 动作 + …"的口语化句式，保持一行，避免状态条过长
const THINKING_HINTS = [
  // 编程 / 代码
  { keys: ['代码', '编程', '写个', '脚本', '函数', 'bug', '报错', 'python', 'java', 'javascript', '前端', '后端', 'api'],
    pool: [
      '正在构思代码…',
      '正在搭积木般组合代码…',
      '正在让代码跑起来…',
      '正在推敲逻辑…',
      '正在翻遍文档找线索…',
      '正在逐行梳理依赖…',
    ] },
  // 搜索 / 知识
  { keys: ['什么', '怎么', '如何', '为什么', '原理', '介绍', '解释', '区别', '对比', '谁', '哪里', '最新', '搜索', '查', '有没有'],
    pool: [
      '正在翻书查资料…',
      '正在联网搜线索…',
      '正在把知识点串起来…',
      '正在拨开迷雾…',
      '正在从知识库翻找…',
      '正在思考更深一层…',
      '正在比对多种说法…',
    ] },
  // 数据 / Excel / 表格 / 图表
  { keys: ['excel', '表格', '数据', '图表', '统计', '分析', '报表', '透视', '汇总', '对齐'],
    pool: [
      '正在整理数据…',
      '正在对齐表头…',
      '正在把数字排整齐…',
      '正在盘算数字…',
      '正在做数据清洗…',
    ] },
  // 文件 / 文档
  { keys: ['文件', '文档', 'pdf', 'word', 'ppt', '写', '生成', '报告', '总结', '邮件', '合同', '方案'],
    pool: [
      '正在起草文稿…',
      '正在把文字润色…',
      '正在组织章节…',
      '正在排版定稿…',
      '正在让文字变流畅…',
    ] },
  // 图片 / 设计
  { keys: ['图片', '画', '设计', 'ui', '海报', '头像', '封面', '生成图'],
    pool: [
      '正在构思画面…',
      '正在让画笔就绪…',
      '正在调色…',
      '正在想象成品…',
    ] },
  // 时间 / 今日 / 日程
  { keys: ['几点', '今天', '明天', '日期', '时间', '星期', '几号'],
    pool: [
      '正在核对日历…',
      '正在查一下时间…',
      '正在翻日历…',
    ] },
  // 计算 / 数学
  { keys: ['计算', '算', '数学', '公式', '求和', '平均', '百分比', '方程'],
    pool: [
      '正在拨算盘…',
      '正在演算式子…',
      '正在让数字跑一遍…',
      '正在草稿上验算…',
    ] },
  // 通用兜底（必须在最后，匹配不到上面意图时使用）
  { keys: [],
    pool: [
      '正在静静思考…',
      '正在认真琢磨…',
      '正在把想法捋顺…',
      '正在搜索脑中的知识…',
      '正在让齿轮转起来…',
      '正在琢磨最佳答案…',
      '正在酝酿回复…',
      '正在脑内走一遍流程…',
      '正在翻江倒海地想…',
      '正在思考中…',
    ] },
]

// 每条 session 用一个简单的轮询（取模）让同一会话内连续等待时文案有变化
function pickThinkingHint(query, seed = 0) {
  const q = (query || '').toLowerCase()
  let group = THINKING_HINTS[THINKING_HINTS.length - 1] // 兜底组
  for (const g of THINKING_HINTS) {
    if (g.keys.length === 0) continue
    if (g.keys.some((k) => q.includes(k))) {
      group = g
      break
    }
  }
  const list = group.pool
  return list[Math.abs(seed) % list.length]
}

// 思考 + 执行过程合并为一个状态条：流式期间只显示一行当前阶段（不再堆叠多个进度框），
// 点击可展开查看思考内容与每一步执行明细；结束后自动折叠。
function ActivityBlock({ thinking, events, streaming, elapsed, liveStatus, userQuery, onOpenFile }) {
  const [open, setOpen] = useState(false)
  const [codeOpen, setCodeOpen] = useState(false)
  useEffect(() => {
    if (!streaming) setOpen(false)
  }, [streaming])

  const hasThinking = !!(thinking && thinking.trim())
  const evs = events || []
  const stepCount = evs.filter((e) => e.stage !== 'install_log').length
  if (!streaming && !hasThinking && stepCount === 0) return null

  // 当前活跃阶段：取最近一条未完成的过程事件
  const running = [...evs].reverse().find(
    (e) => e.stage === 'generating' || e.stage === 'executing' || e.stage === 'fixing'
      || (e.stage === 'install' && e.success === undefined)
  )
  const RUNNING_TEXT = {
    generating: '正在编写脚本…',
    executing: '正在沙箱中执行…',
    fixing: '出错，正在修复脚本…',
    install: '正在安装依赖…',
  }
  let status = ''
  if (streaming) {
    if (running) status = running.text || RUNNING_TEXT[running.stage] || '处理中…'
    else if (liveStatus) status = liveStatus
    else status = pickThinkingHint(userQuery || '', elapsed)
  }

  const header = streaming
    ? `${status}${elapsed > 0 ? ` · ${elapsed}s` : ''}`
    : `思考与执行过程${stepCount > 0 ? ` · ${stepCount} 步` : ''}`
  const expandable = hasThinking || stepCount > 0

  // 编写脚本时把模型正在输出的代码尾部提示到前台（单行摘要，无需展开面板）
  const draftTail = (() => {
    const d = running?.draft
    if (!d) return ''
    const lines = d.split('\n').map((s) => s.trim()).filter(Boolean)
    return lines.length ? lines[lines.length - 1].slice(-80) : ''
  })()

  return (
    <div className="mb-2 max-w-[92%]">
      <button
        onClick={() => expandable && setOpen((v) => !v)}
        className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full t-bg-panel border t-border text-[11px] t-text-muted transition-opacity ${expandable ? 'hover:opacity-80' : 'cursor-default'}`}
      >
        {streaming ? (
          <Loader2 className="w-3 h-3 animate-spin t-text-accent shrink-0" />
        ) : (
          <TerminalSquare className="w-3 h-3 shrink-0" />
        )}
        <span className="truncate">{header}</span>
        {expandable && (open ? <ChevronUp className="w-3 h-3 shrink-0" /> : <ChevronDown className="w-3 h-3 shrink-0" />)}
      </button>
      {streaming && running?.stage === 'generating' && draftTail && (
        <div className="mt-1 ml-3 text-[10px] font-mono t-text-fainter truncate max-w-full" title={draftTail}>
          {draftTail}
        </div>
      )}
      {open && (
        <div className="mt-1.5 px-3 py-2.5 rounded-lg t-bg-bubble border t-border text-xs space-y-2 max-h-96 overflow-y-auto">
          {hasThinking && (
            <div className="t-text-muted whitespace-pre-wrap break-words leading-relaxed">
              {thinking}
              {streaming && <span className="inline-block w-2 h-3.5 bg-current animate-pulse ml-0.5" />}
            </div>
          )}
          {evs.map((ev, i) => {
            // 只有"当前正在进行的步骤"才转圈：任务结束（streaming=false）或已有更新的
            // 步骤接替后，旧的 generating/executing 事件一律显示静态图标，
            // 否则展开面板后会看到结束后仍在无限旋转的转圈图标。
            const isActive = streaming && running === ev
            if (ev.stage === 'generating') {
              return (
                <div key={i}>
                  <div className="flex items-center gap-1.5 t-text-muted">
                    {isActive ? (
                      <Loader2 className="w-3 h-3 animate-spin t-text-accent shrink-0" />
                    ) : (
                      <CheckCircle className="w-3 h-3 shrink-0" />
                    )}
                    <span>{ev.text || '正在让模型编写脚本…'}</span>
                  </div>
                  {ev.draft && (
                    <pre
                      className="python-highlight mt-1 p-2 rounded-md t-bg-panel border t-border text-[11px] leading-relaxed overflow-x-auto whitespace-pre-wrap break-words max-h-40 overflow-y-auto"
                      dangerouslySetInnerHTML={{
                        __html: highlightPythonCode(ev.draft)
                          + (isActive ? '<span class="inline-block w-1.5 h-3 bg-current animate-pulse ml-0.5 align-middle"></span>' : ''),
                      }}
                    />
                  )}
                </div>
              )
            }
            if (ev.stage === 'script') {
              return (
                <div key={i}>
                  <button
                    onClick={() => setCodeOpen((v) => !v)}
                    className="flex items-center gap-1.5 t-text-2 hover:opacity-80 transition-opacity"
                  >
                    <FileText className="w-3 h-3 t-text-accent shrink-0" />
                    <span className="font-medium">脚本《{ev.name}》已生成</span>
                    {ev.desc && <span className="t-text-faint">— {ev.desc}</span>}
                    {codeOpen ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
                  </button>
                  {codeOpen && (
                    <pre
                      className="python-highlight mt-1.5 p-2 rounded-md t-bg-panel border t-border text-[11px] leading-relaxed overflow-x-auto whitespace-pre-wrap break-words max-h-60 overflow-y-auto"
                      dangerouslySetInnerHTML={{
                        __html: highlightPythonCode(ev.code)
                          + (ev.truncated ? '\n<span class="t-text-fainter">…（代码过长已截断展示，完整代码见产物文件）</span>' : ''),
                      }}
                    />
                  )}
                </div>
              )
            }
            if (ev.stage === 'executing') {
              return (
                <div key={i} className="flex items-center gap-1.5 t-text-muted">
                  {isActive ? (
                    <Loader2 className="w-3 h-3 animate-spin t-text-accent shrink-0" />
                  ) : (
                    <TerminalSquare className="w-3 h-3 shrink-0" />
                  )}
                  <span>{ev.text || '正在沙箱中执行…'}</span>
                </div>
              )
            }
            if (ev.stage === 'install') {
              const done = ev.success !== undefined
              return (
                <div key={i} className="flex items-center gap-1.5 t-text-muted">
                  {done ? (
                    ev.success ? <CheckCircle className="w-3 h-3 shrink-0" /> : <XCircle className="w-3 h-3 shrink-0 t-text-danger" />
                  ) : (
                    <Package className="w-3 h-3 shrink-0 t-text-accent animate-pulse" />
                  )}
                  <span>{ev.text || '正在安装第三方库…'}</span>
                </div>
              )
            }
            if (ev.stage === 'install_log') {
              return (
                <div key={i} className="font-mono text-[11px] t-text-faint break-all leading-relaxed">
                  {ev.line}
                </div>
              )
            }
            if (ev.stage === 'fixing') {
              return (
                <div key={i}>
                  <div className="flex items-center gap-1.5 t-text-warn">
                    <Wrench className="w-3 h-3 shrink-0" />
                    <span>{ev.text || '执行出错，正在让模型修复脚本…'}</span>
                  </div>
                  {ev.error && (
                    <pre className="mt-1 p-2 rounded-md t-bg-danger-soft border t-border-danger t-text-danger text-[11px] leading-relaxed whitespace-pre-wrap break-words max-h-24 overflow-y-auto">
                      {ev.error}
                    </pre>
                  )}
                </div>
              )
            }
            if (ev.stage === 'output') {
              const ok = ev.stage_success !== false
              return (
                <div key={i}>
                  <div className={`flex items-center gap-1.5 ${ok ? 't-text-2' : 't-text-danger'}`}>
                    {ok ? <CheckCircle className="w-3 h-3 shrink-0" /> : <XCircle className="w-3 h-3 shrink-0" />}
                    <span className="font-medium">{ok ? '执行完成' : '执行失败'}</span>
                  </div>
                  {ev.output && (
                    <pre className="mt-1 p-2 rounded-md t-bg-panel border t-border t-text-muted text-[11px] leading-relaxed overflow-x-auto whitespace-pre-wrap break-words max-h-48 overflow-y-auto">
                      {ev.output}
                    </pre>
                  )}
                  {ev.error && (
                    <pre className="mt-1 p-2 rounded-md t-bg-danger-soft border t-border-danger t-text-danger text-[11px] leading-relaxed whitespace-pre-wrap break-words max-h-32 overflow-y-auto">
                      {ev.error}
                    </pre>
                  )}
                  {ev.files && ev.files.length > 0 && (
                    <div className="mt-1">
                      <GeneratedFiles files={ev.files} onOpenFile={onOpenFile} />
                    </div>
                  )}
                </div>
              )
            }
            if (ev.stage === 'error') {
              return (
                <div key={i} className="flex items-center gap-1.5 t-text-danger">
                  <XCircle className="w-3 h-3 shrink-0" />
                  <span>{ev.text}</span>
                </div>
              )
            }
            return null
          })}
        </div>
      )}
    </div>
  )
}

// 知识库参考来源（助手消息下方可折叠展示）
function KnowledgeSources({ sources }) {
  const [open, setOpen] = useState(false)
  if (!sources || sources.length === 0) return null
  return (
    <div className="mt-1.5">
      <button
        onClick={() => setOpen((v) => !v)}
        className="inline-flex items-center gap-1.5 px-2 py-1 rounded-md t-bg-accent-soft t-border-accent t-text-accent text-[11px] hover:opacity-80 transition-opacity"
      >
        <BookOpen className="w-3 h-3" />
        参考知识库 · {sources.length} 条
        {open ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
      </button>
      {open && (
        <div className="mt-1.5 space-y-1.5 max-w-[70%]">
          {sources.map((s, i) => (
            <div key={i} className="px-2.5 py-1.5 rounded-md t-bg-bubble border t-border text-[11px]">
              <div className="flex items-center justify-between gap-2">
                <span className="t-text-2 font-medium truncate">{s.filename}</span>
                <span className="t-text-fainter shrink-0">相关度 {(s.score || 0).toFixed(2)}</span>
              </div>
              <div className="t-text-faint whitespace-pre-wrap break-words mt-0.5 line-clamp-3">{s.content}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

// 模型回答结束后给出的 2-3 条启发式追问：仅展示在最后一条助手消息下方，
// 点击任意一条即可作为新消息直接发送给模型（复用 sendMessage 的覆盖文本入参）。
function SuggestedQuestions({ questions, onSuggest, disabled }) {
  if (!questions || questions.length === 0) return null
  return (
    <div className="mt-2 flex flex-wrap gap-2 max-w-[80%]">
      {questions.map((q, i) => (
        <button
          key={i}
          onClick={() => !disabled && onSuggest && onSuggest(q)}
          disabled={disabled}
          title="点击发送此问题"
          className="px-3 py-1.5 rounded-full t-bg-accent-soft t-border-accent t-text-accent text-xs border hover:opacity-80 transition-opacity disabled:opacity-50 disabled:cursor-not-allowed text-left"
        >
          {q}
        </button>
      ))}
    </div>
  )
}

// 是否可在内嵌查看器直接打开（与 FileViewer 支持的渲染类型保持一致）：
// markdown / pdf / 图片 / Office(doc(x)/xls(x)/ppt(x)) / 文本代码
const isOpenableFile = (name) =>
  /\.md|markdown$/i.test(name || '') ||
  isPdfFile(name) || isImageFile(name) || isOfficeFile(name) || isTextFile(name)

// 本轮后台生成的产物文件：文件名点击可在线打开（不可打开的类型改为下载），
// 右侧下载图标始终保留下载功能；与「脚本」Tab 的产物文件同源。
// 点击文件名通过 onOpenFile 交给 ChatPane 根层渲染查看器（与 HITL 弹窗同级）。
function GeneratedFiles({ files, onOpenFile, label = '生成的文件' }) {
  if (!files || files.length === 0) return null
  return (
    <div className="mt-1.5 space-y-1.5 max-w-[78%]">
      <p className="text-[11px] t-text-faint flex items-center gap-1">
        <Package className="w-3 h-3" />
        {label}（{files.length}）
      </p>
      {files.map((f) => {
        const rawUrl = f.download_url
        const dlUrl = `${rawUrl}${rawUrl.includes('?') ? '&' : '?'}download=1`
        const openable = isOpenableFile(f.name)
        return (
          <div
            key={f.name}
            className="flex items-center gap-2 px-3 py-2 t-bg-panel border t-border rounded-lg t-hover-border-accent transition-colors"
            title={f.summary ? `内容简介：${f.summary}` : f.name}
          >
            {isImageFile(f.name)
              ? <ImageIcon className="w-3.5 h-3.5 t-text-accent shrink-0" />
              : <FileText className="w-3.5 h-3.5 t-text-accent shrink-0" />}
            {openable ? (
              // 可直接打开的文件（Office/PDF/图片/文本等）：点文件名在线预览
              <button
                type="button"
                onClick={() => onOpenFile({ filename: f.name, rawUrl, downloadUrl: dlUrl })}
                className="text-xs t-text-2 truncate flex-1 text-left hover:underline hover:t-text-accent cursor-pointer"
              >
                {f.name}
              </button>
            ) : (
              // 无法在内嵌查看器打开的文件：点文件名直接下载
              <a
                href={dlUrl}
                download={f.name}
                className="text-xs t-text-2 truncate flex-1 text-left hover:underline hover:t-text-accent cursor-pointer"
              >
                {f.name}
              </a>
            )}
            <span className="text-[10px] t-text-faint shrink-0">{formatSize(f.size)}</span>
            <a
              href={dlUrl}
              download={f.name}
              title="下载文件"
              className="t-text-faint hover:t-text-accent shrink-0"
            >
              <Download className="w-3.5 h-3.5" />
            </a>
          </div>
        )
      })}
    </div>
  )
}

function formatTimestamp(timestamp) {
  if (!timestamp) return ''
  const date = new Date(timestamp)
  if (isNaN(date.getTime())) return ''
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

// 耗时展示：不足 1 分钟显示秒（保留 1 位小数），否则显示“X分Y秒”
function formatDuration(ms) {
  const value = Number(ms)
  if (!isFinite(value) || value <= 0) return ''
  const seconds = value / 1000
  if (seconds < 60) return `${seconds.toFixed(1)}s`
  const total = Math.round(seconds)
  return `${Math.floor(total / 60)}分${total % 60}秒`
}

// 字数：去掉空白后的内容长度
const countChars = (content) => (content || '').replace(/\s/g, '').length

// 服务器部署后，历史消息/脚本输出里可能残留 http://localhost:8888 的本机地址；
// 去掉 scheme+host 后按当前站点 origin 解析，避免用户点到无法访问的 localhost 链接
const LOCAL_URL_RE = /https?:\/\/(?:localhost|127\.0\.0\.1)(?::8888)?/gi
function normalizeLocalUrls(src) {
  return String(src || '').replace(LOCAL_URL_RE, '')
}

// 助手消息内容：解析工具调用/结果，渲染为 WorkBuddy 风格卡片 + Markdown
function AssistantContent({ content, streaming }) {
  const segments = useMemo(
    () => parseAssistantContent(normalizeLocalUrls(content)),
    [content],
  )
  // 跟踪已完成的工具调用，用于配对结果
  const callStack = []
  return (
    <div className="space-y-1">
      {segments.map((seg, idx) => {
        if (seg.type === 'text') {
          return <MarkdownContent key={idx} content={seg.content} streaming={streaming} />
        }
        if (seg.type === 'tool_call') {
          callStack.push({ name: seg.name, icon: seg.icon })
          return (
            <ToolCallCard
              key={idx}
              icon={seg.icon}
              name={seg.name}
              status="done"
            />
          )
        }
        if (seg.type === 'tool_result') {
          // 尝试与最近的工具调用配对
          const call = callStack.pop()
          return (
            <ToolCallCard
              key={idx}
              icon={call?.icon || '📋'}
              name={call?.name || '工具结果'}
              status="done"
              result={seg.content}
            />
          )
        }
        return null
      })}
    </div>
  )
}

function MessageBubble({ msg, onOpenFile, elapsedSec, liveStatus, userQuery, onSuggest, isLast, suggestDisabled }) {
  const isUser = msg.role === 'user'
  const isError = msg.role === 'error'
  const images = msg.images || []
  const attachments = msg.attachments || []
  const bubbleRef = useRef(null)
  const [showExportMenu, setShowExportMenu] = useState(false)
  const [exporting, setExporting] = useState(false)
  const exportMenuRef = useRef(null)

  // 点击外部关闭导出菜单
  useEffect(() => {
    if (!showExportMenu) return
    const handleClickOutside = (e) => {
      if (exportMenuRef.current && !exportMenuRef.current.contains(e.target)) {
        setShowExportMenu(false)
      }
    }
    document.addEventListener('mousedown', handleClickOutside)
    return () => document.removeEventListener('mousedown', handleClickOutside)
  }, [showExportMenu])

  const handleExport = async (type) => {
    setShowExportMenu(false)
    if (exporting) return
    setExporting(true)
    try {
      const single = [msg]
      if (type === 'markdown') {
        exportMarkdown(single)
      } else if (type === 'word') {
        await exportWord(single)
      } else if (type === 'image') {
        await exportImage(bubbleRef.current)
      }
    } finally {
      setExporting(false)
    }
  }

  return (
    <div className={`flex ${isUser ? 'justify-end' : 'justify-start'}`}>
      <div ref={bubbleRef} className={`${isUser ? 'max-w-[78%]' : 'w-full'} ${isUser ? 'items-end' : 'items-start'} flex flex-col group`}>
        {images.length > 0 && (
          <div className={`flex flex-wrap gap-2 mb-2 ${isUser ? 'justify-end' : ''}`}>
            {images.map((img, i) => (
              <a
                key={i}
                href={img.url || img.data_url}
                target="_blank"
                rel="noopener noreferrer"
                title="点击查看原图"
              >
                <img
                  src={img.data_url || img.url}
                  alt={img.name || `图片${i + 1}`}
                  className="max-w-[200px] max-h-[200px] rounded-lg border t-border object-cover hover:opacity-90 transition-opacity"
                />
              </a>
            ))}
          </div>
        )}
        {!isUser && !isError && (
          <ActivityBlock
            thinking={msg.thinking}
            events={msg.procEvents}
            streaming={msg.streaming}
            elapsed={msg.streaming ? elapsedSec : 0}
            liveStatus={msg.streaming ? liveStatus : ''}
            userQuery={userQuery}
            onOpenFile={onOpenFile}
          />
        )}
        {/* 流式期间还没有任何正文时，不渲染空白气泡，避免出现“空框”等待 */}
        {!(msg.streaming && !(msg.content || '').trim()) && (
        <div
            className={`px-4 py-3 rounded-xl text-sm ${
              isUser
                ? 't-bg-accent text-white rounded-br-none'
                : isError
                  ? 't-bg-danger-soft border t-border-danger t-text-danger rounded-bl-none'
                  : 't-bg-bubble t-text border t-border rounded-bl-none'
            }`}
          >
            {isUser || isError ? (
              <div className="whitespace-pre-wrap break-words leading-relaxed">{msg.content}</div>
            ) : (
              <AssistantContent content={msg.content} streaming={msg.streaming} />
            )}
          </div>
        )}
        {isUser && attachments.length > 0 && (
          <GeneratedFiles files={attachments} onOpenFile={onOpenFile} label="附件" />
        )}
        {!isUser && !isError && (
          <GeneratedFiles files={msg.files} onOpenFile={onOpenFile} />
        )}
        {!isUser && !isError && (
          <KnowledgeSources sources={msg.knowledge_sources} />
        )}
        {!isUser && !isError && isLast && !msg.streaming && (
          <SuggestedQuestions questions={msg.suggestions} onSuggest={onSuggest} disabled={suggestDisabled} />
        )}
        <div className={`flex items-center gap-2 mt-1 px-1 text-[10px] t-text-faint ${isUser ? 'flex-row-reverse' : ''}`}>
          {isUser || isError ? (
            <>
              <span>{formatTimestamp(msg.timestamp)}</span>
              {msg.seq != null && (
                <span className="t-text-fainter">
                  ({msg.seq}号/{countChars(msg.content)}字)
                </span>
              )}
            </>
          ) : (
            <>
              {msg.seq != null && (
                <span className="t-text-fainter">
                  ({msg.seq}号/{countChars(msg.content)}字)
                </span>
              )}
              {msg.model_name && (
                <span className="t-text-fainter">
                  模型: {msg.model_name}
                  {msg.token_stats && (msg.token_stats.prompt_tokens > 0 || msg.token_stats.completion_tokens > 0) && (
                    <> | 输入 {msg.token_stats.prompt_tokens} → 输出 {msg.token_stats.completion_tokens} tokens{msg.token_stats.tokens_per_second > 0 ? ` (${msg.token_stats.tokens_per_second.toFixed(1)}/s)` : ''}</>
                  )}
                  {formatDuration(msg.duration_ms) && <> | 耗时 {formatDuration(msg.duration_ms)}</>}
                  {' | '}{formatTimestamp(msg.timestamp)}
                </span>
              )}
              {!msg.model_name && (
                <span>
                  {formatDuration(msg.duration_ms) && <>耗时 {formatDuration(msg.duration_ms)} | </>}
                  {formatTimestamp(msg.timestamp)}
                </span>
              )}
            </>
          )}
          {/* 单条消息导出按钮 */}
          <div className="relative" ref={exportMenuRef}>
            <button
              onClick={() => setShowExportMenu((v) => !v)}
              disabled={exporting}
              className="p-1 rounded hover:t-bg-accent-soft t-text-faint hover:t-text-accent disabled:opacity-50 transition-colors"
              title="导出此条消息"
            >
              <Download className="w-3 h-3" />
            </button>
            {showExportMenu && (
              <div className={`absolute ${isUser ? 'right-0' : 'left-0'} bottom-full mb-1 w-32 t-bg-panel border t-border rounded-lg shadow-lg py-1 z-50`}>
                <button
                  onClick={() => handleExport('image')}
                  className="w-full px-3 py-1.5 text-left text-xs t-text-2 hover:t-bg-accent-soft flex items-center gap-2"
                >
                  <FileImage className="w-3.5 h-3.5" />
                  导出图片
                </button>
                <button
                  onClick={() => handleExport('markdown')}
                  className="w-full px-3 py-1.5 text-left text-xs t-text-2 hover:t-bg-accent-soft flex items-center gap-2"
                >
                  <FileText className="w-3.5 h-3.5" />
                  导出 MD
                </button>
                <button
                  onClick={() => handleExport('word')}
                  className="w-full px-3 py-1.5 text-left text-xs t-text-2 hover:t-bg-accent-soft flex items-center gap-2"
                >
                  <FileType className="w-3.5 h-3.5" />
                  导出 Word
                </button>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}

// 流式执行中的状态指示器：解析状态文本，显示对应图标 + 动画 + 已耗时
function StreamingIndicator({ status, elapsed, userQuery }) {
  const elapsedLabel = elapsed > 0 ? ` · ${elapsed}s` : ''
  if (!status) {
    const hint = pickThinkingHint(userQuery || '', elapsed)
    return (
      <div className="flex items-center gap-2.5">
        <div className="typing-indicator">
          <span></span>
          <span></span>
          <span></span>
        </div>
        <span className="text-xs t-text-faint">{hint}{elapsedLabel}</span>
      </div>
    )
  }
  // 解析工具名
  let icon = '💭'
  let label = status
  let stepBadge = null
  if (status.includes('思考')) {
    icon = '💭'
    // 提取"第 N/M 步"作为分步徽章单独展示，突出分步思考过程
    const stepMatch = status.match(/^第\s*(\d+\/\d+)\s*步/)
    if (stepMatch) stepBadge = `第 ${stepMatch[1]} 步`
    label = status.replace(/^第\s*\d+\/\d+\s*步/, '').trim()
  } else if (status.includes('搜索') || status.includes('web_search')) {
    icon = '🔍'
    label = status.includes('正在') ? status : `搜索中…`
  } else if (status.includes('脚本') || status.includes('script')) {
    icon = '📝'
  } else if (status.includes('MCP')) {
    icon = '🔌'
  } else if (status.includes('技能') || status.includes('skill')) {
    icon = '🧩'
  } else if (status.includes('工具')) {
    icon = '🔧'
  }
  return (
    <div className="flex items-center gap-2.5">
      <span className="text-base leading-none animate-pulse">{icon}</span>
      {stepBadge && (
        <span className="px-1.5 py-0.5 rounded t-bg-accent-soft border t-border-accent t-text-accent text-[10px] font-medium">
          {stepBadge}
        </span>
      )}
      <span className="text-sm t-text-muted">{label}</span>
      {elapsed > 0 && <span className="text-[11px] t-text-faint tabular-nums">{elapsed}s</span>}
    </div>
  )
}

function ChatPane({
  sessionId,
  messages,
  setMessages,
  onSessionCreated,
  onRefreshSessions,
  onStreamsChange,
  pendingFiles,
  onAddFiles,
  onRemoveFile,
  onFilesSent,
}) {
  const [inputValue, setInputValue] = useState('')
  const [isSending, setIsSending] = useState(false)
  const [models, setModels] = useState([])
  const [selectedModel, setSelectedModel] = useState('')
  const [modelMenuOpen, setModelMenuOpen] = useState(false)
  const [streamError, setStreamError] = useState('')
  const [pendingImages, setPendingImages] = useState([])
  const [streamStatus, setStreamStatus] = useState('') // 后台运行状态文本（思考中、执行工具…）
  const [sendStartTs, setSendStartTs] = useState(0) // 本轮发送起始时间，用于显示"已思考 Ns"
  const [elapsedSec, setElapsedSec] = useState(0)
  const [currentUserQuery, setCurrentUserQuery] = useState('') // 当前正在回答的用户消息（用于选应景等待文案）
  const messagesEndRef = useRef(null)
  const scrollContainerRef = useRef(null)
  const fileInputRef = useRef(null)
  const textareaRef = useRef(null)
  const prevMsgLenRef = useRef(0)
  const prevSessionRef = useRef(sessionId)
  const [showJumpBottom, setShowJumpBottom] = useState(false)
  const userScrolledUpRef = useRef(false) // 用户主动向上滚动后暂停自动跟随
  const isSendingRef = useRef(false) // 发送状态 ref，供 ResizeObserver 读取（避免闭包捕获旧值）
  const pendingRafRef = useRef(null)
  const [pendingConfirm, setPendingConfirm] = useState(null) // {request_id, summary, meta}
  const confirmResolverRef = useRef(null) // 当前视图所显示确认弹窗的 resolver（镜像自对应 entry）
  // ---- 语音输入（前端采集 16k PCM → 后端本地 sherpa-onnx 离线识别）----
  // 不用浏览器 Web Speech API：其识别服务在 Google/Azure 云端，国内网络不可用。
  const voiceSupported = typeof window !== 'undefined'
    && !!navigator.mediaDevices?.getUserMedia
    && typeof window.AudioWorkletNode !== 'undefined'
  const [voiceListening, setVoiceListening] = useState(false)
  const [voiceTranscribing, setVoiceTranscribing] = useState(false)
  const [voiceError, setVoiceError] = useState('')
  const voiceListeningRef = useRef(false)
  const voiceErrorTimerRef = useRef(null)
  const audioCtxRef = useRef(null)
  const voiceStreamRef = useRef(null)
  const voiceNodeRef = useRef(null)
  const pcmChunksRef = useRef([]) // 采集到的 Float32 片段
  const pcmSampleRateRef = useRef(16000)
  const voiceBaseRef = useRef('') // 开始录音时输入框已有文本（识别结果追加其后）
  // 已勾选"本次会话全部批准执行"的会话集合：键为 session_id，命中后后续高风险工具不再弹窗
  const approveAllSessionsRef = useRef(new Set())
  const [approveAllChecked, setApproveAllChecked] = useState(false) // 当前弹窗的勾选状态
  const sessionIdRef = useRef(sessionId) // 当前正在浏览的会话
  // 每个会话各自独立的流式任务：sid -> entry。切换会话只切换镜像显示，
  // 各会话的后台流式互不影响，可并发执行、随时切回继续查看。
  const streamsRef = useRef({})
  const pendingEntryRef = useRef(null) // 从未命名新会话发起、尚未分配到 session_id 的 entry
  useEffect(() => {
    sessionIdRef.current = sessionId
  }, [sessionId])

  // 当前视图对应的流式任务（若有）
  const entryForView = useCallback(() => {
    const sid = sessionIdRef.current
    if (sid) return streamsRef.current[sid] || null
    return pendingEntryRef.current
  }, [])

  // ---------------- 语音输入 ----------------
  // 说明：前端用 AudioWorklet 直接采集 16kHz 单声道 PCM，POST 给后端本地
  // sherpa-onnx 模型识别。全程不依赖云服务，也不需要 ffmpeg 转码。
  const showVoiceError = useCallback((msg) => {
    setVoiceError(msg)
    if (voiceErrorTimerRef.current) clearTimeout(voiceErrorTimerRef.current)
    voiceErrorTimerRef.current = setTimeout(() => setVoiceError(''), 5000)
  }, [])

  // 采集链路统一释放（不发起识别请求）
  const teardownVoice = useCallback(() => {
    voiceListeningRef.current = false
    setVoiceListening(false)
    const node = voiceNodeRef.current
    voiceNodeRef.current = null
    if (node) {
      try { node.port.onmessage = null } catch { /* ignore */ }
      try { node.disconnect() } catch { /* ignore */ }
    }
    const stream = voiceStreamRef.current
    voiceStreamRef.current = null
    if (stream) {
      try { stream.getTracks().forEach((t) => t.stop()) } catch { /* ignore */ }
    }
    const ctx = audioCtxRef.current
    audioCtxRef.current = null
    if (ctx && ctx.state !== 'closed') {
      try { ctx.close() } catch { /* ignore */ }
    }
  }, [])

  const startVoice = useCallback(async () => {
    if (!voiceSupported) {
      showVoiceError('当前浏览器不支持录音（需 Chrome / Edge 等现代浏览器）')
      return
    }
    // 输入框已有内容时，识别结果接在其后，避免覆盖
    const base = inputValue
    voiceBaseRef.current = base ? (/\s$/.test(base) ? base : `${base} `) : ''
    pcmChunksRef.current = []

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      })
      voiceStreamRef.current = stream

      const Ctx = window.AudioContext || window.webkitAudioContext
      const ctx = new Ctx({ sampleRate: 16000 })
      audioCtxRef.current = ctx
      pcmSampleRateRef.current = ctx.sampleRate
      if (ctx.state === 'suspended') await ctx.resume()

      // 内联 worklet：把每个渲染帧的 PCM 片段回传主线程
      const code = `class PCMCollector extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0]
    if (ch) this.port.postMessage(ch.slice(0))
    return true
  }
}
registerProcessor('pcm-collector', PCMCollector)`
      const blobUrl = URL.createObjectURL(new Blob([code], { type: 'application/javascript' }))
      try {
        await ctx.audioWorklet.addModule(blobUrl)
      } finally {
        URL.revokeObjectURL(blobUrl)
      }

      const node = new AudioWorkletNode(ctx, 'pcm-collector')
      node.port.onmessage = (e) => {
        if (e.data?.length) pcmChunksRef.current.push(e.data)
      }
      const source = ctx.createMediaStreamSource(stream)
      // 必须接入 destination 才会被驱动渲染；用 0 增益静音，避免回授啸叫
      const mute = ctx.createGain()
      mute.gain.value = 0
      source.connect(node)
      node.connect(mute)
      mute.connect(ctx.destination)
      voiceNodeRef.current = node

      voiceListeningRef.current = true
      setVoiceListening(true)
      setVoiceError('')
    } catch (e) {
      teardownVoice()
      const name = e?.name || ''
      if (name === 'NotAllowedError') {
        showVoiceError('麦克风权限被拒绝，请在浏览器地址栏允许麦克风访问')
      } else if (name === 'NotFoundError') {
        showVoiceError('未检测到麦克风设备')
      } else {
        showVoiceError(`无法启动录音：${e?.message || e}`)
      }
    }
  }, [inputValue, showVoiceError, teardownVoice, voiceSupported])

  const stopVoice = useCallback(async () => {
    if (!voiceListeningRef.current) return
    const chunks = pcmChunksRef.current
    pcmChunksRef.current = []
    const sampleRate = pcmSampleRateRef.current
    const base = voiceBaseRef.current
    voiceBaseRef.current = ''
    teardownVoice()

    // 合并 Float32 片段
    let total = 0
    for (const c of chunks) total += c.length
    if (total < sampleRate * 0.3) {
      showVoiceError('说话时间太短，请重试')
      return
    }
    const merged = new Float32Array(total)
    let offset = 0
    for (const c of chunks) { merged.set(c, offset); offset += c.length }

    // 设备采样率可能不是 16k（如 44.1k/48k），线性重采样到 16k
    const target = 16000
    let pcm = merged
    if (sampleRate !== target) {
      const ratio = sampleRate / target
      const outLen = Math.max(1, Math.round(merged.length / ratio))
      const resampled = new Float32Array(outLen)
      for (let i = 0; i < outLen; i += 1) {
        const pos = i * ratio
        const i0 = Math.floor(pos)
        const i1 = Math.min(i0 + 1, merged.length - 1)
        const frac = pos - i0
        resampled[i] = merged[i0] * (1 - frac) + merged[i1] * frac
      }
      pcm = resampled
    }

    // Float32 → Int16（后端按 16bit PCM 解析）
    const pcm16 = new Int16Array(pcm.length)
    for (let i = 0; i < pcm.length; i += 1) {
      const s = Math.max(-1, Math.min(1, pcm[i]))
      pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7fff
    }

    setVoiceTranscribing(true)
    try {
      const result = await apiPostBinary('/asr/transcribe?sample_rate=16000', pcm16.buffer)
      const text = (result?.text || '').trim()
      if (!text) {
        showVoiceError('没有识别出内容，请靠近麦克风重试')
        return
      }
      setInputValue(`${base}${text}`)
      requestAnimationFrame(() => {
        const ta = textareaRef.current
        if (ta) {
          ta.focus()
          const end = ta.value.length
          ta.setSelectionRange(end, end)
        }
      })
    } catch (e) {
      showVoiceError(e?.message || '语音识别失败，请重试')
    } finally {
      setVoiceTranscribing(false)
    }
  }, [showVoiceError, teardownVoice])

  const toggleVoice = useCallback(() => {
    if (voiceTranscribing) return
    if (voiceListeningRef.current) stopVoice()
    else startVoice()
  }, [startVoice, stopVoice, voiceTranscribing])

  // 组件卸载时释放麦克风，避免录音设备被长期占用
  useEffect(() => () => {
    if (voiceErrorTimerRef.current) clearTimeout(voiceErrorTimerRef.current)
    teardownVoice()
  }, [teardownVoice])

  // 通知父组件：正在执行任务的会话集合（会话列表据此显示执行态标识）
  const streamsNotifyRef = useRef(onStreamsChange)
  useEffect(() => { streamsNotifyRef.current = onStreamsChange }, [onStreamsChange])
  const notifyStreams = useCallback(() => {
    const cb = streamsNotifyRef.current
    if (!cb) return
    // 会话 id 为字符串（如 mu_s_667_...），原样上报，勿做数字转换
    const sids = Object.keys(streamsRef.current).filter((k) => k !== '__pending__')
    cb(sids)
  }, [])

  // 把消息更新写入指定会话：正在浏览该会话才上屏；否则只记录在 entry 上，切回时再合并
  const writeMessages = useCallback(
    (sid, updater) => {
      const viewing = sessionIdRef.current
      const isViewed = viewing ? viewing === sid : pendingEntryRef.current?.sid === sid
      if (isViewed) setMessages((prev) => updater(prev))
    },
    [setMessages]
  )

  // 更新 entry 并把最新内容写入其所属会话的消息列表
  const applyToEntry = useCallback(
    (entry, content, done, extraMeta) => {
      entry.content = content
      entry.done = done
      if (extraMeta) entry.meta = { ...(entry.meta || {}), ...extraMeta }
      // 完成时记录“结束时间”和总耗时（时间戳取结束时刻，而非开始接收问题的时刻）
      if (done && !entry.finishedAt) {
        entry.finishedAt = Date.now()
        entry.meta = {
          ...(entry.meta || {}),
          duration_ms: entry.finishedAt - (entry.startTs || entry.finishedAt),
          finished_at: new Date(entry.finishedAt).toISOString(),
        }
      }
      const stamp = new Date(entry.finishedAt || Date.now()).toISOString()
      writeMessages(entry.sid, (prev) => {
        const arr = [...prev]
        // 按本轮流式任务的唯一标识定位气泡：刷新续流时历史消息与实时内容可能交错写入，
        // 若只判断"最后一条是不是流式中"，时序错位会把同一轮输出新建出第二个气泡。
        const idx = entry.streamKey
          ? arr.findIndex((m) => m.streamKey && m.streamKey === entry.streamKey)
          : -1
        if (idx >= 0) {
          arr[idx] = { ...arr[idx], content, timestamp: stamp, streaming: !done, ...(entry.meta || {}) }
        } else {
          const last = arr[arr.length - 1]
          if (last && last.role === 'assistant' && last.streaming) {
            arr[arr.length - 1] = { ...last, content, timestamp: stamp, streaming: !done, ...(entry.meta || {}) }
          } else {
            arr.push({
              role: 'assistant', content, timestamp: stamp, streaming: !done,
              streamKey: entry.streamKey, ...(entry.meta || {}),
            })
          }
        }
        return arr
      })
      if (done && entryForView() === entry) maybeChimeTaskDone(entry)
    },
    [writeMessages, entryForView]
  )

  const finalizeEntry = useCallback(
    (entry, options = {}) => {
      entry.done = true
      if (!entry.finishedAt) {
        entry.finishedAt = Date.now()
        entry.meta = {
          ...(entry.meta || {}),
          duration_ms: entry.finishedAt - (entry.startTs || entry.finishedAt),
          finished_at: new Date(entry.finishedAt).toISOString(),
        }
      }
      const stamp = new Date(entry.finishedAt).toISOString()
      writeMessages(entry.sid, (prev) => {
        const idx = entry.streamKey
          ? prev.findIndex((m) => m.streamKey && m.streamKey === entry.streamKey)
          : -1
        if (idx >= 0) {
          const arr = [...prev]
          arr[idx] = { ...arr[idx], timestamp: stamp, streaming: false, ...(entry.meta || {}) }
          return arr
        }
        const last = prev[prev.length - 1]
        if (last && last.role === 'assistant' && last.streaming) {
          return [...prev.slice(0, -1), { ...last, timestamp: stamp, streaming: false, ...(entry.meta || {}) }]
        }
        return prev
      })
      if (!options.quiet && entryForView() === entry) maybeChimeTaskDone(entry)
    },
    [writeMessages, entryForView]
  )

  // 若该 entry 正被浏览，把它的指示器状态（状态条/计时/确认弹窗）镜像到渲染态
  const syncEntryUi = useCallback(
    (entry) => {
      if (entryForView() !== entry) return
      setIsSending(!entry.done)
      isSendingRef.current = !entry.done
      setStreamStatus(entry.status || '')
      setStreamError(entry.error || '')
      setSendStartTs(entry.startTs || 0)
      setPendingConfirm(entry.confirm || null)
      confirmResolverRef.current = entry.confirmResolve || null
    },
    [entryForView]
  )
  const [viewingFile, setViewingFile] = useState(null) // 对话中产物文件的在线查看器（根层渲染）

  // 输入框自适应高度：随内容增长，最多 200px（Trae 式单行起、无滚动条突兀感）
  useEffect(() => {
    const ta = textareaRef.current
    if (!ta) return
    ta.style.height = 'auto'
    ta.style.height = `${Math.min(ta.scrollHeight, 200)}px`
  }, [inputValue])

  useEffect(() => {
    const loadModels = async () => {
      try {
        const result = await apiGet('/chat/models')
        if (result.success && Array.isArray(result.models)) {
          setModels(result.models.map((m) => (typeof m === 'object' ? m.name : m)))
        }
      } catch (error) {
        console.error('加载模型失败:', error)
      }
    }
    loadModels()
  }, [])

  // 发送期间的已耗时秒数：让用户直观感知后台正在处理（思考/工具执行）
  useEffect(() => {
    if (!isSending) return
    const t = setInterval(() => {
      setElapsedSec(Math.max(0, Math.floor((Date.now() - sendStartTs) / 1000)))
    }, 1000)
    return () => clearInterval(t)
  }, [isSending, sendStartTs])

  // 判断滚动容器是否在底部附近（容错小数像素）
  const isAtBottom = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return true
    return Math.ceil(el.scrollTop + el.clientHeight) >= el.scrollHeight - 80
  }, [])

  const syncJumpButton = useCallback(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const canScroll = el.scrollHeight > el.clientHeight + 80
    setShowJumpBottom(canScroll && !isAtBottom())
  }, [isAtBottom])

  // 监听滚动：用户向上滚动时暂停自动跟随，回到底部时恢复
  useEffect(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const onScroll = () => {
      const atBottom = isAtBottom()
      if (!atBottom) {
        userScrolledUpRef.current = true
      } else {
        userScrolledUpRef.current = false
      }
      setShowJumpBottom(el.scrollHeight > el.clientHeight + 80 && !atBottom)
    }
    el.addEventListener('scroll', onScroll, { passive: true })
    syncJumpButton()
    return () => el.removeEventListener('scroll', onScroll)
  }, [isAtBottom, syncJumpButton])

  // 消息变化：会话切换 / 新增消息 → 强制到底部；流式更新（长度不变）→ 用户未上滚时跟随。
  // 滚动放进 requestAnimationFrame，确保 DOM 已完成布局（规避非 iframe 下不定位底部）。
  useEffect(() => {
    const el = scrollContainerRef.current
    const len = messages.length
    const sessionChanged = sessionId !== prevSessionRef.current
    const lenChanged = len !== prevMsgLenRef.current
    prevSessionRef.current = sessionId
    prevMsgLenRef.current = len
    if (!el) return
    const forceBottom = sessionChanged || lenChanged
    // 新增消息 / 会话切换：重置用户上滚标记，恢复自动跟随
    if (forceBottom) userScrolledUpRef.current = false
    const last = messages[len - 1]
    const isStreaming = !!(last && last.role === 'assistant' && last.streaming)
    const raf = requestAnimationFrame(() => {
      // 会话切换/新增消息强制跟随；流式更新时只要用户没有主动上滚就跟随（解决"有时不自动滚"）
      if (forceBottom || (isStreaming && !userScrolledUpRef.current)) {
        el.scrollTo({ top: el.scrollHeight, behavior: 'auto' })
      }
      syncJumpButton()
    })
    return () => cancelAnimationFrame(raf)
  }, [messages, sessionId, isAtBottom, syncJumpButton])

  // ResizeObserver：流式输出导致容器高度增长时，若用户未在顶部则自动滚动到底部
  // 解决 messages 状态更新频率低于实际内容变化时 scrollHeight 已增长但 scrollTo 未执行的问题
  useEffect(() => {
    const el = scrollContainerRef.current
    if (!el) return
    const observer = new ResizeObserver(() => {
      if (pendingRafRef.current) cancelAnimationFrame(pendingRafRef.current)
      pendingRafRef.current = requestAnimationFrame(() => {
        pendingRafRef.current = null
        if (isSendingRef.current && !userScrolledUpRef.current && isAtBottom()) {
          el.scrollTop = el.scrollHeight
        }
      })
    })
    observer.observe(el)
    return () => {
      observer.disconnect()
      if (pendingRafRef.current) cancelAnimationFrame(pendingRafRef.current)
    }
  }, [isAtBottom])

  const jumpToBottom = () => {
    const el = scrollContainerRef.current
    if (!el) return
    userScrolledUpRef.current = false
    el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' })
  }

  // 中断后补拉：把服务端已挂载的本轮产物文件补到当前最后一条助手消息上
  const refreshLastMessageFiles = async (sid) => {
    if (!sid) return
    // 仅当正浏览的正是该会话时才补挂；切到别的会话或未命名新会话页一律不挂
    const viewing = sessionIdRef.current || pendingEntryRef.current?.sid || null
    if (sid !== viewing) return
    try {
      const result = await apiGet(`/chat/session/${sid}`)
      const serverMsgs = result.session?.messages || []
      for (let i = serverMsgs.length - 1; i >= 0; i--) {
        const m = serverMsgs[i]
        if (m.role === 'assistant' && m.files && m.files.length > 0) {
          setMessages((prev) => {
            const arr = [...prev]
            for (let j = arr.length - 1; j >= 0; j--) {
              if (arr[j].role === 'assistant') {
                arr[j] = { ...arr[j], files: m.files }
                break
              }
            }
            return arr
          })
          return
        }
      }
    } catch {
      // 补拉失败不影响主流程
    }
  }

  // 会话切换：恢复该会话自己的流式任务显示（指示器 + 在途气泡）。各会话独立执行互不干扰；
  // 依赖 messages.length——历史加载完成后会再次执行，把在途气泡合并回视图。
  useEffect(() => {
    if (sessionId && pendingEntryRef.current && pendingEntryRef.current.sid !== sessionId) {
      pendingEntryRef.current = null
    }
    const entry = entryForView()
    if (entry && !entry.done) {
      syncEntryUi(entry)
      if (entry.content || entry.meta) {
        // 幂等合并：视图中尚无在途气泡时把 entry 的最新内容补回来
        setMessages((prev) => {
          const last = prev[prev.length - 1]
          if (last && last.role === 'assistant' && last.streaming) return prev
          return [
            ...prev,
            { role: 'assistant', content: entry.content || '', timestamp: new Date().toISOString(), streaming: true, ...(entry.meta || {}) },
          ]
        })
      }
    } else if (!entry) {
      setIsSending(false)
      isSendingRef.current = false
      setStreamStatus('')
      setStreamError('')
      setSendStartTs(0)
      setElapsedSec(0)
      setPendingConfirm(null)
      confirmResolverRef.current = null
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId, messages.length])

  // ---- 图片处理 ----
  const fileToDataUrl = (file) =>
    new Promise((resolve) => {
      const reader = new FileReader()
      reader.onload = (e) => resolve(e.target.result)
      reader.onerror = () => resolve('')
      reader.readAsDataURL(file)
    })

  const addImageFiles = useCallback(async (files) => {
    const list = Array.from(files).filter((f) => f.type.startsWith('image/'))
    if (!list.length) return
    const max = 10 * 1024 * 1024
    const items = []
    for (const f of list) {
      if (f.size > max) {
        setStreamError(`图片「${f.name}」超过 10MB 限制`)
        continue
      }
      const data_url = await fileToDataUrl(f)
      if (data_url) items.push({ data_url, name: f.name })
    }
    if (items.length) setPendingImages((prev) => [...prev, ...items])
  }, [])

  const removeImage = (index) => {
    setPendingImages((prev) => prev.filter((_, i) => i !== index))
  }

  const handlePaste = useCallback(
    (e) => {
      const items = e.clipboardData?.items
      if (!items) return
      const imageFiles = []
      for (const item of items) {
        if (item.type.startsWith('image/')) {
          const file = item.getAsFile()
          if (file) imageFiles.push(file)
        }
      }
      if (imageFiles.length) {
        e.preventDefault()
        addImageFiles(imageFiles)
      }
    },
    [addImageFiles]
  )

  // 续流解析：与 sendMessage 内联的帧解析保持一致（新增帧类型时两处需同步）。
  // 用于刷新/重进页面后，把后台已产出的内容补回来并继续接收后续输出。
  const consumeResumeStream = useCallback(
    async (entry, response) => {
      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() || ''
        for (const line of lines) {
          const trimmed = line.trim()
          if (!trimmed.startsWith('data:')) continue
          let data
          try {
            data = JSON.parse(trimmed.substring(5).trim())
          } catch {
            continue
          }
          if (data.type === 'not_running') {
            entry.notRunning = true
            return
          }
          if (data.type === 'resumed') {
            // 服务端确认仍在生成：此刻才点亮"执行中"，避免切会话时的状态闪烁
            entry.resumed = true
            if (data.started_at) entry.startTs = data.started_at
            // 后端已确认真在跑 → 正式加入 streamsRef（之前只挂在局部探测）
            streamsRef.current[entry.sid] = entry
            notifyStreams()
            syncEntryUi(entry)
            continue
          }
          if (data.success === false) {
            entry.error = data.error || '请求失败'
            continue
          }
          if (data.type === 'status' && data.text != null) {
            entry.status = data.text
            syncEntryUi(entry)
            continue
          }
          if (data.type === 'confirm') {
            // 续流不重复弹确认框（后端回放已跳过，实时帧也一律忽略）
            continue
          }
          if (data.type === 'thinking' && data.content) {
            entry.status = ''
            entry.thinking += data.content
            applyToEntry(entry, entry.content, false, { thinking: entry.thinking })
            continue
          }
          if (data.type === 'tool_progress') {
            const ev = {
              stage: data.stage || '',
              text: data.text || '',
              name: data.name || '',
              desc: data.desc || '',
              code: data.code || '',
              truncated: !!data.truncated,
              output: data.output || '',
              error: data.error || '',
              files: Array.isArray(data.files) ? data.files : [],
              draft: data.draft || '',
              stage_success: data.stage_success,
            }
            const prev = entry.procEvents[entry.procEvents.length - 1]
            const mergeable = prev && prev.stage === ev.stage
              && (ev.stage === 'generating' || ev.stage === 'fixing')
            entry.procEvents = mergeable
              ? [...entry.procEvents.slice(0, -1), { ...prev, ...ev }]
              : [...entry.procEvents, ev]
            applyToEntry(entry, entry.content, false, {
              thinking: entry.thinking,
              procEvents: entry.procEvents,
            })
            continue
          }
          if (data.type === 'reclassify' && data.to === 'thinking') {
            entry.thinking += entry.content
            entry.content = ''
            applyToEntry(entry, '', false, { thinking: entry.thinking })
            continue
          }
          if (data.content) {
            entry.status = ''
            entry.content += data.content
            applyToEntry(entry, entry.content, false)
            syncEntryUi(entry)
          }
          if (data.done) {
            entry.status = ''
            const meta = {}
            if (data.model_name) meta.model_name = data.model_name
            if (data.token_stats) meta.token_stats = data.token_stats
            if (data.knowledge_sources && data.knowledge_sources.length > 0) {
              meta.knowledge_sources = data.knowledge_sources
            }
            if (data.files && data.files.length > 0) meta.files = data.files
            if (data.suggestions && data.suggestions.length > 0) meta.suggestions = data.suggestions
            if (entry.thinking) meta.thinking = entry.thinking
            applyToEntry(entry, entry.content, true, meta)
          }
        }
      }
      if (entry.content) finalizeEntry(entry)
    },
    [applyToEntry, syncEntryUi, finalizeEntry, notifyStreams]
  )

  // 刷新/重进/切回会话时：若该会话仍在后台生成，接上续流把已产出的内容补回来。
  // 不在生成中时后端返回 not_running，此处静默收尾（不留空气泡、不闪状态条）。
  // 关键：探测阶段 entry 不进 streamsRef，等后端确认 resumed 才正式加入，
  // 避免把"正在探测但实际不在跑"的会话 id 带进 runningSids 列表，
  // 导致 Workbench 的 loadSessionMessages 守卫误拦、历史消息永远不被 setMessages——页面空白。
  useEffect(() => {
    const sid = sessionId
    if (!sid || streamsRef.current[sid]) return
    const entry = {
      sid,
      controller: new AbortController(),
      // 本轮流式任务的唯一标识：写入消息时据此定位气泡，避免重复创建
      streamKey: `${sid}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      startTs: Date.now(),
      status: '',
      error: '',
      confirm: null,
      confirmResolve: null,
      done: false,
      content: '',
      thinking: '',
      procEvents: [],
      meta: null,
      newSessionId: sid,
      resumed: false,
      notRunning: false,
    }
    let cancelled = false
    // ⚠️ 不在此处 streamsRef.current[sid] = entry —— 避免污染 runningSids
    ;(async () => {
      try {
        const resp = await apiStream(
          `/chat/stream/resume/${sid}`,
          { session_id: sid },
          entry.controller.signal
        )
        if (cancelled) return
        await consumeResumeStream(entry, resp)
      } catch (e) {
        if (e.name !== 'AbortError') console.error('续流失败:', e)
      } finally {
        entry.done = true
        // 只有后端确认过 resumed（真在跑）才需要正式清理 + 通知
        if (entry.resumed && !entry.notRunning) {
          syncEntryUi(entry)
          delete streamsRef.current[sid]
          notifyStreams()
          onRefreshSessions?.()
        }
        // not_running 或探测失败：entry 从未进过 streamsRef，无需清理 UI
      }
    })()
    return () => {
      cancelled = true
      try {
        entry.controller.abort()
      } catch {
        // 忽略
      }
      // cleanup 时若已正式加入 streamsRef（比如 resumed 后又立即被切走），也要清理
      if (streamsRef.current[sid] === entry) delete streamsRef.current[sid]
    }
    // 只依赖 sessionId：其余回调内部只读写 ref / 稳定的 setter，
    // 若把它们列入依赖，messages 变化会反复中断重连，导致续流反复重放。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId])

  const sendMessage = async (overrideText) => {
    const message = (typeof overrideText === 'string' ? overrideText : inputValue).trim()
    const curEntry = entryForView()
    if ((!message && pendingFiles.length === 0 && pendingImages.length === 0) || (curEntry && !curEntry.done)) return

    // 发送时丢弃进行中的录音，避免识别结果写回已提交的输入框
    if (voiceListeningRef.current) {
      pcmChunksRef.current = []
      voiceBaseRef.current = ''
      teardownVoice()
    }

    // 记住当前正在处理的用户消息，用于挑选应景的等待提示语
    setCurrentUserQuery(message || (pendingFiles.length > 0 ? `上传了 ${pendingFiles.length} 个文件` : ''))

    // 本会话的独立流式任务：切换会话/其他会话发送互不影响
    const entry = {
      sid: sessionId || '__pending__',
      controller: new AbortController(),
      // 本轮流式任务的唯一标识：写入消息时据此定位气泡，避免重复创建
      streamKey: `k-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      startTs: Date.now(),
      status: '',
      error: '',
      confirm: null,
      confirmResolve: null,
      done: false,
      content: '',
      thinking: '',
      procEvents: [],
      meta: null,
      newSessionId: null,
    }
    streamsRef.current[entry.sid] = entry
    if (!sessionId) pendingEntryRef.current = entry
    notifyStreams()

    setIsSending(true)
    isSendingRef.current = true
    setStreamError('')
    setStreamStatus('')
    setSendStartTs(entry.startTs)
    setElapsedSec(0)

    const parts = []
    if (message) parts.push(message)
    if (pendingFiles.length > 0)
      parts.push(`📎 已上传文件: ${pendingFiles.map((f) => f.filename).join(', ')}`)
    if (pendingImages.length > 0) parts.push(`🖼️ 附带 ${pendingImages.length} 张图片`)
    const displayMessage = parts.join('\n\n')

    setMessages((prev) => [
      ...prev,
      {
        role: 'user',
        content: displayMessage,
        images: pendingImages.length > 0 ? pendingImages : undefined,
        attachments: pendingFiles.length > 0
          ? pendingFiles
              .filter((f) => f.stored_name)
              .map((f) => ({
                name: f.filename,
                size: f.size,
                download_url: `${ATTACHMENT_URL}${encodeURIComponent(f.stored_name)}?filename=${encodeURIComponent(f.filename)}`,
              }))
          : undefined,
        timestamp: new Date().toISOString(),
      },
    ])

    try {
      const response = await apiStream(
        '/chat/stream',
        {
          message: message || '请分析我上传的图片/文件',
          session_id: sessionId || undefined,
          model_name: selectedModel || undefined,
          files:
            pendingFiles.length > 0
              ? pendingFiles.map(({ filename, content, stored_name }) => ({ filename, content, stored_name }))
              : undefined,
          images: pendingImages.length > 0 ? pendingImages : undefined,
        },
        entry.controller.signal,
      )

      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''

      while (true) {
        const { done, value } = await reader.read()
        if (done) break

        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() || ''

        for (const line of lines) {
          const trimmed = line.trim()
          if (!trimmed.startsWith('data:')) continue
          try {
            const data = JSON.parse(trimmed.substring(5).trim())
            if (data.success === false) {
              entry.error = data.error || '请求失败'
              finalizeEntry(entry)
              syncEntryUi(entry)
              continue
            }
            if (data.session_id) {
              entry.newSessionId = data.session_id
              if (entry.sid === '__pending__') {
                delete streamsRef.current['__pending__']
                entry.sid = data.session_id
                streamsRef.current[entry.sid] = entry
                notifyStreams()
              }
              // 首个事件即刷新会话列表：新会话的行立即出现在侧栏，
              // 执行期间就能看到标题旁的"执行中"标识（此前要等到任务结束才刷新）
              if (!entry.listRefreshed) {
                entry.listRefreshed = true
                onRefreshSessions?.()
              }
            }
            if (data.type === 'status' && data.text != null) {
              // 后台运行状态：思考中、执行工具… → 替换静默的 typing 提示
              entry.status = data.text
              syncEntryUi(entry)
              continue
            }
            if (data.type === 'confirm' && data.request_id) {
              // 中等/高风险工具需要用户确认：弹窗并等待用户选择
              const sid = data.session_id || entry.sid
              // 已勾选"本次会话全部批准执行"：直接放行，不弹窗
              // 注意：预算续期/熔断等流程控制类确认（meta.kind）必须人工决策，不能被放行
              if (!data.meta?.kind && approveAllSessionsRef.current.has(sid)) {
                try {
                  await apiPost('/chat/confirm', { request_id: data.request_id, approved: true })
                } catch (e) {
                  console.error('确认回调失败:', e)
                }
                continue
              }
              entry.confirm = {
                request_id: data.request_id,
                summary: data.summary,
                meta: data.meta || {},
                sessionId: sid,
              }
              setApproveAllChecked(false) // 每次新弹窗重置勾选
              syncEntryUi(entry)
              const approved = await new Promise((resolve) => {
                entry.confirmResolve = resolve
                syncEntryUi(entry)
              })
              entry.confirmResolve = null
              entry.confirm = null
              syncEntryUi(entry)
              try {
                await apiPost('/chat/confirm', {
                  request_id: data.request_id,
                  approved,
                })
              } catch (e) {
                console.error('确认回调失败:', e)
              }
              continue
            }
            if (data.type === 'thinking' && data.content) {
              // 中间步骤的思考过程：实时展示在折叠区（思考区已接管"思考中"提示，状态条让位）
              entry.status = ''
              entry.thinking += data.content
              applyToEntry(entry, entry.content, false, { thinking: entry.thinking })
              syncEntryUi(entry)
              continue
            }
            if (data.type === 'tool_progress') {
              // 执行过程事件（脚本编写/沙箱执行/输出），实时上屏
              const ev = {
                stage: data.stage || '',
                text: data.text || '',
                name: data.name || '',
                desc: data.desc || '',
                code: data.code || '',
                truncated: !!data.truncated,
                output: data.output || '',
                error: data.error || '',
                files: Array.isArray(data.files) ? data.files : [],
                draft: data.draft || '',
                stage_success: data.stage_success,
              }
              const prev = entry.procEvents[entry.procEvents.length - 1]
              // 同一阶段的连续进度（编写/修复脚本）原地覆盖，避免每 300 字符堆一条记录
              const mergeable = prev && prev.stage === ev.stage
                && (ev.stage === 'generating' || ev.stage === 'fixing')
              entry.procEvents = mergeable
                ? [...entry.procEvents.slice(0, -1), { ...prev, ...ev }]
                : [...entry.procEvents, ev]
              applyToEntry(entry, entry.content, false, {
                thinking: entry.thinking,
                procEvents: entry.procEvents,
              })
              continue
            }

            if (data.type === 'reclassify' && data.to === 'thinking') {
              // 中间步骤修正：把已流式输出的 content 归入 thinking 折叠区
              entry.thinking += entry.content
              entry.content = ''
              applyToEntry(entry, '', false, { thinking: entry.thinking })
              continue
            }
            if (data.content) {
              // 收到实际内容输出后，状态条不再需要（下一状态事件会重新设置）
              entry.status = ''
              entry.content += data.content
              applyToEntry(entry, entry.content, false)
              syncEntryUi(entry)
            }
            if (data.done) {
              entry.status = ''
              const meta = {}
              if (data.model_name) meta.model_name = data.model_name
              if (data.token_stats) meta.token_stats = data.token_stats
              if (data.knowledge_sources && data.knowledge_sources.length > 0) {
                meta.knowledge_sources = data.knowledge_sources
              }
              if (data.files && data.files.length > 0) {
                meta.files = data.files
              }
              if (data.suggestions && data.suggestions.length > 0) {
                meta.suggestions = data.suggestions
              }
              if (entry.thinking) {
                meta.thinking = entry.thinking
              }
              applyToEntry(entry, entry.content, true, meta)
            }
          } catch (e) {
            // 忽略无法解析的行
          }
        }
      }

      if (entry.content) {
        finalizeEntry(entry)
      }
    } catch (error) {
      // 用户主动点击「停止」触发的 abort，不视为错误
      if (error.name === 'AbortError') {
        if (entry.content) {
          // 用户主动停止：收尾但不播放完成提示音
          finalizeEntry(entry, { quiet: true })
        }
        // 中断时 done 事件不会到达：从会话详情补拉本轮已产出文件（后端在 finally 中已挂载）
        refreshLastMessageFiles(entry.newSessionId || entry.sid)
      } else {
        console.error('发送消息失败:', error)
        finalizeEntry(entry, { quiet: true })
        entry.error = `发送失败: ${error.message}`
        syncEntryUi(entry)
      }
    } finally {
      entry.done = true
      // 仅当本 entry 属于当前视图时才复位指示器，避免并发任务互相清状态
      const wasViewed = sessionIdRef.current
        ? sessionIdRef.current === entry.sid
        : pendingEntryRef.current === entry
      delete streamsRef.current[entry.sid]
      notifyStreams()
      if (wasViewed) {
        setInputValue('')
        setPendingImages([])
        onFilesSent?.()
        setIsSending(false)
        isSendingRef.current = false
        setStreamStatus('')
        confirmResolverRef.current = null
      }
      if (entry.newSessionId && entry.newSessionId !== sessionId) {
        onSessionCreated?.(entry.newSessionId)
      } else {
        onRefreshSessions?.()
      }
    }
  }

  // 停止当前会话的流式请求：仅中断当前视图所对应任务的 fetch 流
  const stopMessage = () => {
    entryForView()?.controller.abort()
  }

  // 计算每条消息在同角色内的序号
  let userSeq = 0
  let assistantSeq = 0
  const renderedMessages = messages.map((msg) => {
    if (msg.role === 'user') {
      userSeq += 1
      return { ...msg, seq: userSeq }
    }
    if (msg.role === 'assistant') {
      assistantSeq += 1
      return { ...msg, seq: assistantSeq }
    }
    return { ...msg, seq: null }
  })

  const isEmpty = renderedMessages.length === 0

  return (
    <div className="flex-1 flex flex-col min-h-0">
      {/* 消息区 */}
      <div ref={scrollContainerRef} className="flex-1 overflow-y-auto px-6 py-5 space-y-4">
        {isEmpty ? (
          <div className="flex flex-col items-center justify-center h-full t-text-fainter">
            <div className="w-20 h-20 rounded-full t-bg-panel flex items-center justify-center mb-4 border t-border">
              <Bot className="w-10 h-10 t-text-faint" />
            </div>
            <p className="text-lg font-medium t-text-muted">开始与龙虾Claw对话</p>
            <p className="text-sm">输入消息发送，或在右侧「文件」面板上传附件</p>
          </div>
        ) : (
          renderedMessages.map((msg, index) => (
            <MessageBubble
              key={index}
              msg={msg}
              onOpenFile={setViewingFile}
              elapsedSec={elapsedSec}
              liveStatus={streamStatus}
              userQuery={currentUserQuery}
              onSuggest={sendMessage}
              isLast={index === renderedMessages.length - 1}
              suggestDisabled={isSending}
            />
          ))
        )}
        {isSending && !renderedMessages.some((m) => m.role === 'assistant' && m.streaming) && (
          <div className="flex justify-start">
            <div className="px-4 py-3 rounded-xl t-bg-bubble border t-border rounded-bl-none flex items-center gap-3 min-w-[200px]">
              <StreamingIndicator status={streamStatus} elapsed={elapsedSec} userQuery={currentUserQuery} />
            </div>
          </div>
        )}
        {/* 后台状态已并入每条助手消息的状态条，这里不再重复展示，避免多个进度框堆叠 */}
        <div className="flex justify-end">
          {showJumpBottom && (
            <button
              onClick={jumpToBottom}
              title="滚动到底部"
              className="sticky bottom-4 w-8 h-8 rounded-full t-bg-panel border t-border shadow-lg flex items-center justify-center t-text-muted hover:t-text-accent transition-colors"
            >
              <ChevronDown className="w-4 h-4" />
            </button>
          )}
        </div>
        <div ref={messagesEndRef} />
      </div>

      {/* 输入区 */}
      <div className="border-t t-border p-4 shrink-0 t-bg-app">
        {streamError && (
          <div className="mb-3 p-2.5 t-bg-danger-soft border t-border-danger rounded-lg t-text-danger text-xs flex items-start justify-between gap-2">
            <span>{streamError}</span>
            <button onClick={() => setStreamError('')} className="t-hover-text-danger shrink-0">
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}

        {pendingFiles.length > 0 && (
          <div className="flex flex-wrap gap-2 mb-3">
            {pendingFiles.map((file, index) => (
              <span
                key={index}
                className="inline-flex items-center gap-2 px-3 py-1 t-bg-accent-soft border t-border-accent t-text-accent rounded-full text-xs"
              >
                <Paperclip className="w-3 h-3" />
                {file.filename}
                <button onClick={() => onRemoveFile(index)} className="t-hover-text-danger">
                  <X className="w-3 h-3" />
                </button>
              </span>
            ))}
          </div>
        )}

        {pendingImages.length > 0 && (
          <div className="flex flex-wrap gap-2 mb-3">
            {pendingImages.map((img, index) => (
              <div key={index} className="relative group">
                <img
                  src={img.data_url}
                  alt={img.name}
                  className="w-20 h-20 object-cover rounded-lg border t-border"
                />
                <button
                  onClick={() => removeImage(index)}
                  className="absolute -top-1.5 -right-1.5 w-5 h-5 rounded-full t-bg-danger text-white flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity"
                >
                  <X className="w-3 h-3" />
                </button>
              </div>
            ))}
          </div>
        )}

        {/* Trae 手机版风格：整体一张圆角卡片，输入在上、操作栏在下 */}
        <div className="t-composer relative border t-border-strong t-bg-input rounded-2xl shadow-sm transition-all">
          <textarea
            ref={textareaRef}
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onPaste={handlePaste}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                sendMessage()
              }
            }}
            rows={1}
            placeholder="发消息…（Shift+Enter 换行，可粘贴图片）"
            className="w-full bg-transparent border-0 outline-none resize-none px-4 pt-3 pb-1.5 text-sm t-text t-placeholder leading-relaxed min-h-[52px] max-h-[200px]"
          />

          <div className="flex items-center justify-between gap-2 px-2 pb-2">
            <div className="flex items-center gap-1 min-w-0">
              <label
                className="w-8 h-8 rounded-full flex items-center justify-center cursor-pointer t-hover-card transition-colors t-text-muted shrink-0"
                title="上传文件"
              >
                <Paperclip className="w-4 h-4" />
                <input
                  type="file"
                  multiple
                  className="hidden"
                  onChange={(e) => {
                    if (e.target.files?.length) onAddFiles(e.target.files)
                    e.target.value = ''
                  }}
                />
              </label>
              <label
                className="w-8 h-8 rounded-full flex items-center justify-center cursor-pointer t-hover-card transition-colors t-text-muted shrink-0"
                title="上传图片（或直接粘贴）"
              >
                <ImageIcon className="w-4 h-4" />
                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  accept="image/*"
                  className="hidden"
                  onChange={(e) => {
                    if (e.target.files?.length) addImageFiles(e.target.files)
                    e.target.value = ''
                  }}
                />
              </label>
              <div className="ml-0.5 relative shrink-0">
                <button
                  type="button"
                  onClick={() => {
                    setModelMenuOpen((v) => !v)
                    textareaRef.current?.blur()
                  }}
                  className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-full bg-transparent text-[11px] t-text-2 t-hover-card transition-colors max-w-[132px]"
                  title="选择模型"
                >
                  <span className="truncate">{selectedModel || '默认模型'}</span>
                  <ChevronDown className={`w-3 h-3 shrink-0 transition-transform ${modelMenuOpen ? 'rotate-180' : ''}`} />
                </button>

                {modelMenuOpen && (
                  <>
                    {/* 点击遮罩关闭：解决手机端原生 select 弹层不稳定的问题 */}
                    <div className="fixed inset-0 z-20" onClick={() => setModelMenuOpen(false)} />
                    <div className="absolute bottom-full left-0 mb-2 z-30 w-52 max-w-[72vw] max-h-72 overflow-y-auto rounded-xl border t-border-strong t-bg-card shadow-xl py-1">
                      {[{ value: '', label: '默认模型' }, ...models.map((m) => ({ value: m, label: m }))].map((opt) => (
                        <button
                          key={opt.value || '__default'}
                          type="button"
                          onClick={() => {
                            setSelectedModel(opt.value)
                            setModelMenuOpen(false)
                          }}
                          className="w-full flex items-center justify-between gap-2 px-3 py-2.5 text-xs text-left t-text-2 t-hover-bg transition-colors"
                        >
                          <span className="truncate">{opt.label}</span>
                          {selectedModel === opt.value && <Check className="w-3.5 h-3.5 shrink-0 t-text-accent" />}
                        </button>
                      ))}
                    </div>
                  </>
                )}
              </div>
            </div>

            <div className="flex items-center gap-2 shrink-0">
              {/* 语音输入：录音后由后端本地模型离线识别，结果写入输入框（发送左侧） */}
              <div className="relative">
                {voiceError && (
                  <div className="absolute bottom-full right-0 mb-2 px-2.5 py-1.5 rounded-lg text-[11px] leading-tight t-bg-card t-text-2 border t-border-strong shadow-lg z-30 max-w-[220px]">
                    {voiceError}
                  </div>
                )}
                <button
                  type="button"
                  onClick={toggleVoice}
                  title={
                    !voiceSupported
                      ? '当前浏览器不支持录音（请用 Chrome / Edge）'
                      : voiceTranscribing
                        ? '正在识别…'
                        : voiceListening
                          ? '正在录音，点击结束并识别'
                          : '语音输入'
                  }
                  aria-label={voiceListening ? '结束录音并识别' : '语音输入'}
                  className={`w-9 h-9 rounded-full flex items-center justify-center transition-all ${
                    voiceListening
                      ? 't-bg-danger text-white animate-pulse'
                      : 't-text-muted t-hover-card'
                  } ${voiceSupported ? '' : 'opacity-40 cursor-not-allowed'}`}
                  disabled={!voiceSupported || voiceTranscribing}
                >
                  {voiceTranscribing ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <Mic className="w-4 h-4" />
                  )}
                </button>
              </div>

              <button
                onClick={isSending ? stopMessage : sendMessage}
                title={isSending ? '停止生成' : '发送'}
                className={`w-9 h-9 rounded-full flex items-center justify-center shrink-0 transition-all ${
                  isSending
                    ? 't-bg-danger t-hover-danger text-white'
                    : 't-bg-accent t-hover-accent text-white disabled:opacity-40 disabled:cursor-not-allowed'
                }`}
                disabled={!isSending && !inputValue.trim()}
              >
                {isSending ? (
                  <X className="w-4 h-4" />
                ) : (
                  <Send className="w-4 h-4" />
                )}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* 对话中产物文件的在线查看器（根层渲染，与 HITL 弹窗同级） */}
      {viewingFile && (
        <FileViewer
          filename={viewingFile.filename}
          rawUrl={viewingFile.rawUrl}
          downloadUrl={viewingFile.downloadUrl}
          onClose={() => setViewingFile(null)}
        />
      )}

      {/* HITL 工具执行确认弹窗 */}
      {pendingConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm" onClick={() => confirmResolverRef.current?.(false)}>
          <div
            className="w-[90%] max-w-lg t-bg-panel border t-border rounded-2xl shadow-2xl overflow-hidden"
            onClick={(e) => e.stopPropagation()}
          >
            {/* 头部：图标 + 工具名 + 风险标签 */}
            <div className="px-5 py-4 border-b t-border flex items-center gap-3">
              <div className={`w-10 h-10 rounded-xl flex items-center justify-center shrink-0 ${
                pendingConfirm.meta?.risk === 'high'
                  ? 't-bg-danger-soft t-text-danger'
                  : 't-bg-accent-soft t-text-accent'
              }`}>
                {pendingConfirm.meta?.tool === 'run_python_script'
                  ? <TerminalSquare className="w-5 h-5" />
                  : pendingConfirm.meta?.tool === 'call_mcp_tool'
                  ? <Cpu className="w-5 h-5" />
                  : <ShieldAlert className="w-5 h-5" />}
              </div>
              <div className="flex-1 min-w-0">
                <h3 className="text-sm font-semibold t-text truncate">
                  {pendingConfirm.meta?.kind === 'budget'
                    ? '任务继续执行？'
                    : pendingConfirm.meta?.kind === 'stall'
                      ? '检测到原地打转'
                      : pendingConfirm.meta?.kind === 'tool_fail'
                        ? '工具连续失败'
                        : (pendingConfirm.meta?.tool || '工具执行')}
                </h3>
                <p className="text-[11px] t-text-faint mt-0.5">
                  {pendingConfirm.meta?.kind
                    ? '选择继续或结束当前任务'
                    : '需要你的确认后才能继续'}
                </p>
              </div>
              <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-medium shrink-0 ${
                pendingConfirm.meta?.risk === 'high'
                  ? 't-bg-danger-soft t-text-danger'
                  : 't-bg-accent-soft t-text-accent'
              }`}>
                <ShieldAlert className="w-3 h-3" />
                {pendingConfirm.meta?.kind
                  ? '流程控制'
                  : (pendingConfirm.meta?.risk === 'high' ? '高风险' : '中风险')}
              </span>
            </div>

            {/* 参数详情区 */}
            <div className="px-5 py-4 max-h-[50vh] overflow-y-auto">
              <div className="t-bg-card border t-border rounded-xl px-4 py-3 space-y-2">
                {pendingConfirm.summary.split('\n').map((line, i) => (
                  <div key={i} className="flex items-start gap-2 text-xs">
                    <span className="t-text-faint shrink-0 mt-0.5">
                      {line.startsWith('任务：') && <Puzzle className="w-3.5 h-3.5" />}
                      {line.startsWith('代码：') && <TerminalSquare className="w-3.5 h-3.5" />}
                      {(line.startsWith('MCP 服务：') || line.startsWith('工具：') || line.startsWith('参数：') || line.startsWith('技能 ID：')) && <Cpu className="w-3.5 h-3.5" />}
                      {!line.startsWith('任务：') && !line.startsWith('代码：') && !line.startsWith('MCP 服务：') && !line.startsWith('工具：') && !line.startsWith('参数：') && !line.startsWith('技能 ID：') && <span className="inline-block w-3.5 h-3.5" />}
                    </span>
                    <span className="t-text-2 break-all whitespace-pre-wrap leading-relaxed">{line}</span>
                  </div>
                ))}
              </div>
            </div>

            {/* 底部按钮区 */}
            <div className="px-5 py-3 border-t t-border flex items-center justify-between gap-3">
              {pendingConfirm.meta?.kind ? (
                <span className="text-[11px] t-text-faint">
                  结束会保留当前已完成的内容
                </span>
              ) : (
                <label className="flex items-center gap-2 cursor-pointer select-none min-w-0">
                  <input
                    type="checkbox"
                    checked={approveAllChecked}
                    onChange={(e) => setApproveAllChecked(e.target.checked)}
                    className="w-4 h-4 rounded border-2 t-border-strong accent-current text-t-accent cursor-pointer"
                  />
                  <span className="text-[11px] t-text-faint whitespace-nowrap">本次会话全部批准执行</span>
                </label>
              )}
              <div className="flex items-center gap-2 shrink-0">
                <button
                  onClick={() => confirmResolverRef.current?.(false)}
                  className="inline-flex items-center gap-1.5 px-4 py-2 text-xs rounded-lg border t-border-strong t-text-2 t-hover-card transition-colors"
                >
                  <XCircle className="w-3.5 h-3.5" />
                  {pendingConfirm.meta?.kind ? '结束并总结' : '拒绝'}
                </button>
                <button
                  onClick={() => {
                    if (approveAllChecked && pendingConfirm?.sessionId) {
                      approveAllSessionsRef.current.add(pendingConfirm.sessionId)
                    }
                    confirmResolverRef.current?.(true)
                  }}
                  className={`inline-flex items-center gap-1.5 px-4 py-2 text-xs rounded-lg text-white transition-colors ${
                    pendingConfirm.meta?.risk === 'high'
                      ? 't-bg-danger hover:opacity-90'
                      : 't-bg-accent t-hover-accent'
                  }`}
                >
                  <CheckCircle className="w-3.5 h-3.5" />
                  {pendingConfirm.meta?.kind ? '继续执行' : '批准执行'}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

export default ChatPane
