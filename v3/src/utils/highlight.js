// Python 语法高亮工具（移植自 v1 web/static/js/app.js 的 highlightPythonCode）
// 生成带 <span class="python-*"> 的 HTML，配合 index.css 中的 .python-* 样式使用。

export function escapeHtml(str) {
  if (str === null || str === undefined) return ''
  return String(str).replace(/[&<>"']/g, (s) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[s])
}

const keywordsControl = ['if', 'elif', 'else', 'for', 'while', 'try', 'except', 'finally', 'with', 'lambda', 'yield', 'async', 'await', 'pass', 'break', 'continue', 'return']
const keywordsDef = ['def', 'class']
const keywordsLogic = ['and', 'or', 'not', 'in', 'is']
const keywordsImport = ['import', 'from', 'as']
const keywordsOther = ['del', 'global', 'nonlocal', 'raise', 'assert']

const builtinTypes = ['list', 'dict', 'set', 'tuple', 'str', 'int', 'float', 'bool', 'type']

const builtinFuncs = ['print', 'len', 'range', 'open', 'input', 'abs', 'max', 'min', 'sum', 'sorted', 'reversed', 'enumerate', 'zip', 'map', 'filter', 'round', 'pow', 'divmod', 'chr', 'ord', 'hex', 'oct', 'bin', 'repr', 'format', 'hash', 'id', 'callable', 'isinstance', 'issubclass', 'globals', 'locals', 'dir', 'help']

const builtinConsts = ['True', 'False', 'None']

const exceptions = ['Exception', 'ValueError', 'TypeError', 'KeyError', 'IndexError', 'AttributeError', 'IOError', 'FileNotFoundError', 'RuntimeError', 'NotImplementedError', 'StopIteration', 'AssertionError', 'SyntaxError', 'ImportError', 'ModuleNotFoundError']

// 各语言的关键字配置：控制 / 定义 / 导入 / 类型 / 布尔
// 字符串用 Set 精确匹配，避免 partial match（如 "in" 不应匹配 "print" 中的 in）
const KEYWORD_CONFIG = {
  javascript: {
    control: ['if', 'else', 'for', 'while', 'do', 'switch', 'case', 'break', 'continue', 'return', 'try', 'catch', 'finally', 'throw', 'new', 'delete', 'typeof', 'instanceof'],
    def: ['function', 'const', 'let', 'var', 'class', 'extends', 'super', 'import', 'export', 'default', 'from', 'as'],
    logic: ['and', 'or', 'not', 'in', 'of'],
    builtinConst: ['true', 'false', 'null', 'undefined'],
    builtinFunc: ['console', 'Math', 'Array', 'Object', 'String', 'Number', 'Boolean', 'JSON', 'Promise', 'fetch', 'setTimeout', 'setInterval'],
  },
  typescript: {
    control: ['if', 'else', 'for', 'while', 'do', 'switch', 'case', 'break', 'continue', 'return', 'try', 'catch', 'finally', 'throw', 'new', 'delete', 'typeof', 'instanceof'],
    def: ['function', 'const', 'let', 'var', 'class', 'interface', 'type', 'enum', 'extends', 'implements', 'super', 'import', 'export', 'default', 'from', 'as', 'public', 'private', 'protected', 'readonly', 'abstract', 'static', 'async', 'await'],
    logic: ['and', 'or', 'not', 'in', 'of'],
    builtinConst: ['true', 'false', 'null', 'undefined', 'void', 'any', 'never'],
    builtinFunc: ['console', 'Math', 'Array', 'Object', 'String', 'Number', 'Boolean', 'JSON', 'Promise', 'fetch', 'setTimeout', 'setInterval'],
  },
  shell: {
    control: ['if', 'then', 'fi', 'elif', 'else', 'for', 'do', 'done', 'while', 'until', 'case', 'esac', 'return', 'function'],
    builtinConst: [],
    builtinFunc: ['echo', 'export', 'cd', 'pwd', 'ls', 'cat', 'grep', 'awk', 'sed', 'find', 'sort', 'head', 'tail', 'test', 'source', 'alias'],
  },
  sql: {
    control: ['SELECT', 'FROM', 'WHERE', 'AND', 'OR', 'NOT', 'IN', 'IS', 'NULL', 'LIKE', 'BETWEEN', 'ORDER', 'BY', 'ASC', 'DESC', 'GROUP', 'HAVING', 'LIMIT', 'OFFSET', 'DISTINCT', 'UNION', 'JOIN', 'INNER', 'LEFT', 'RIGHT', 'OUTER', 'CROSS', 'ON', 'AS', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE', 'CREATE', 'TABLE', 'ALTER', 'DROP', 'INDEX', 'PRIMARY', 'KEY', 'FOREIGN', 'REFERENCES', 'CONSTRAINT', 'DEFAULT', 'CHECK', 'UNIQUE', 'WITH', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'IF', 'EXISTS', 'ALL', 'ANY', 'SOME', 'GROUP', 'HAVING'],
    builtinConst: ['TRUE', 'FALSE', 'NULL'],
    builtinFunc: ['COUNT', 'SUM', 'AVG', 'MIN', 'MAX', 'NOW', 'CURRENT_DATE', 'CURRENT_TIMESTAMP', 'COALESCE', 'CAST', 'SUBSTRING', 'CONCAT', 'LOWER', 'UPPER', 'TRIM', 'LENGTH'],
  },
  yaml: {
    // YAML 关键字：带 '!' 前缀的 tag + true/false/null/on/off/yes/no 布尔
    control: [],
    builtinConst: ['true', 'false', 'null', '~', 'yes', 'no', 'on', 'off'],
    builtinFunc: [],
  },
  json: {
    builtinConst: ['true', 'false', 'null'],
  },
  css: {
    // CSS 关键字识别由标签选择器处理，这里仅作占位——实际高亮靠 <style> 块内正则
    control: [],
    builtinConst: [],
    builtinFunc: [],
  },
  html: {
    // HTML 不识别关键字，只高亮标签
    control: [],
    builtinConst: [],
    builtinFunc: [],
  },
}
// 别名归一化
const LANG_ALIAS = { py: 'python', 'c++': 'cpp', cpp: 'cpp', csharp: 'csharp', cs: 'csharp', sh: 'shell', bash: 'shell', tsx: 'typescript', jsx: 'javascript', yml: 'yaml', htm: 'html', }

function normLang(lang) {
  const l = (lang || '').toLowerCase()
  return LANG_ALIAS[l] || l
}

// 通用高亮：先提取字符串/注释/正则为占位符，再对干净文本做关键字/函数/类型/数字匹配，最后还原
export function highlightCode(code, lang) {
  const language = normLang(lang)
  if (language === 'python') return highlightPythonCode(code || '')
  if (!code) return ''

  // 1. 扫描并提取占位符（字符串、注释、HTML 标签、正则）
  const { cleaned, placeholders } = extractPlaceholders(code, language)

  // 2. 对 cleaned 文本做关键字/函数名/数字等高亮
  let highlighted = highlightTokens(cleaned, language)

  // 3. 还原占位符
  highlighted = restorePlaceholders(highlighted, placeholders)

  return highlighted
}

function extractPlaceholders(code, language) {
  const placeholders = []
  let src = code
  let out = ''
  let last = 0

  // 构造该语言的正则
  const patterns = []

  // 注释
  const commentStyles = getCommentPatterns(language)
  for (const c of commentStyles) patterns.push(c)

  // 字符串
  patterns.push('`(?:[^`\\\\]|\\\\.)*`')       // 模板串（JS/TS）
  patterns.push('"(?:[^"\\\\]|\\\\.)*"')      // 双引号
  patterns.push("'(?:[^'\\\\]|\\\\.)*'")      // 单引号

  // HTML / XML / SVG / Vue 标签
  if (['html', 'xml', 'svg', 'vue'].includes(language)) {
    patterns.push('<!--[\\s\\S]*?-->')         // html 注释（优先于 //）
    patterns.push('<\\/?[^>]+>')               // 标签
  }
  // CSS 块内注释 /* ... */
  if (language === 'css') {
    patterns.push('\\/\\*[\\s\\S]*?\\*\\/')
  }
  // SQL 注释
  if (language === 'sql') {
    patterns.push('--[^\\n]*')
    patterns.push('\\/\\*[\\s\\S]*?\\*\\/')
  }
  // Shell # 注释
  if (['shell', 'bash', 'yaml'].includes(language)) {
    patterns.push('#[^\\n]*')
  }
  // JS/TS 正则字面量（跳过字符串和注释已处理后，简化处理）
  if (['javascript', 'typescript'].includes(language)) {
    patterns.push('\\/(?:[^/\\\\]|\\\\.)+\\/[gimsuy]*')
  }

  const re = new RegExp(patterns.join('|'), 'g')
  let m
  while ((m = re.exec(src)) !== null) {
    out += src.slice(last, m.index)
    const raw = m[0]
    const phIdx = placeholders.length
    const phName = `__PH_${phIdx}__`
    const cls = classifyPseudo(raw, language)
    placeholders.push({ text: raw, cls })
    out += phName
    last = re.lastIndex
    if (raw === '') re.lastIndex++
  }
  out += src.slice(last)
  return { cleaned: out, placeholders }
}

function getCommentPatterns(language) {
  const patterns = []
  // 通用：// 行注释（JS/TS/Java/C/C++/Go/Swift/Rust 等）
  if (['javascript', 'typescript', 'cpp', 'csharp', 'css'].includes(language)) {
    patterns.push('\\/\\/[^\\n]*')
    patterns.push('\\/\\*[\\s\\S]*?\\*\\/')
  }
  return patterns
}

function classifyPseudo(text, language) {
  const t = text[0]
  if (t === '"' || t === "'" || t === '`') return 'code-string'
  if (text.startsWith('//') || text.startsWith('--') || text.startsWith('#') || text.startsWith('/*') || text.startsWith('<!--')) return 'code-comment'
  if (text.startsWith('/') && !['javascript', 'typescript'].includes(language)) return 'code-string'
  if (text.startsWith('/') && ['javascript', 'typescript'].includes(language)) return 'code-regex'
  if (text.startsWith('<')) return 'code-tag'
  return 'code-string'
}

function highlightTokens(cleaned, language) {
  let out = escapeHtml(cleaned)
  const cfg = KEYWORD_CONFIG[language]
  if (!cfg) return out

  // 数字：\\b\\d+\\.?\\d*\\b
  out = out.replace(/\b(\d+\.?\d*)\b/g, '<span class="code-number">$1</span>')

  // 布尔常量 / null
  const bools = new Set([...(cfg.builtinConst || [])].map((k) => k.toLowerCase()))
  // 构造正则：仅匹配整词且不与占位符标记重叠
  if (bools.size) {
    const sorted = [...bools].sort((a, b) => b.length - a.length)
    const re = new RegExp(`\\b(${sorted.map(escapeReg).join('|')})\\b`, 'gi')
    out = out.replace(re, (m) => {
      // 占位符保护
      if (/^__PH_\d+__$/.test(m)) return m
      return `<span class="code-bool">${m}</span>`
    })
  }

  // 控制关键字
  const control = new Set([...(cfg.control || [])].map((k) => k.toLowerCase()))
  if (control.size) {
    const sorted = [...control].sort((a, b) => b.length - a.length)
    const re = new RegExp(`\\b(${sorted.map(escapeReg).join('|')})\\b`, 'gi')
    out = out.replace(re, (m) => {
      if (/^__PH_\d+__$/.test(m)) return m
      return `<span class="code-keyword">${m}</span>`
    })
  }

  // 内置对象/函数（JS/TS: Math, console, fetch...；SQL: COUNT, SUM...）
  const builtins = new Set([...(cfg.builtinFunc || [])].map((k) => k.toLowerCase()))
  if (builtins.size) {
    const sorted = [...builtins].sort((a, b) => b.length - a.length)
    const re = new RegExp(`\\b(${sorted.map(escapeReg).join('|')})\\b`, 'gi')
    out = out.replace(re, (m) => {
      if (/^__PH_\d+__$/.test(m)) return m
      return `<span class="code-builtin">${m}</span>`
    })
  }

  // 函数名 / 方法调用识别：word followed by '('
  out = out.replace(/\b([a-zA-Z_$][a-zA-Z0-9_$]*)\s*(?=\()/g, (m, name) => {
    if (/^__PH_\d+__$/.test(name)) return m
    // 已高亮过的跳过
    if (name.includes('<span')) return m
    return `<span class="code-function">${name}</span>(`
  })

  return out
}

function restorePlaceholders(html, placeholders) {
  return html.replace(/__PH_(\d+)__/g, (_, idx) => {
    const ph = placeholders[+idx]
    if (!ph) return `__PH_${idx}__`
    return `<span class="${ph.cls}">${escapeHtml(ph.text)}</span>`
  })
}

function escapeReg(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

export function langFromFilename(name) {
  const ext = String(name || '').split('.').pop().toLowerCase()
  const map = {
    py: 'python', js: 'javascript', jsx: 'jsx', ts: 'typescript', tsx: 'tsx',
    json: 'json', html: 'html', htm: 'html', css: 'css', xml: 'xml',
    md: 'markdown', markdown: 'markdown', csv: 'csv', txt: 'text',
    yaml: 'yaml', yml: 'yaml', sh: 'bash', bash: 'bash', sql: 'sql',
  }
  return map[ext] || 'text'
}

export function isTextFile(name) {
  return /\.(txt|md|markdown|json|py|js|jsx|ts|tsx|html?|css|xml|csv|ya?ml|sh|sql|log|ini|conf|env)$/i.test(name || '')
}

export function isPdfFile(name) {
  return /\.pdf$/i.test(name || '')
}

export function isImageFile(name) {
  return /\.(png|jpe?g|gif|webp|bmp|svg|ico|avif|tiff?)$/i.test(name || '')
}

export function isOfficeFile(name) {
  return /\.(doc|docx|xls|xlsx|ppt|pptx)$/i.test(name || '')
}

export function highlightPythonCode(code) {
  if (!code) return ''

  // —— 阶段 1：在原始文本上提取占位符（正则基于原始字符，避免 escape 后 " 变 &quot; 匹配不到）
  // 占位符用 Unicode 尖括号 ⟨⟩ 包裹 + 数字前后加下划线：_N_ 让 \b\d+\b 不匹配（_ 是 \w，两侧都是 \w 不成 \b 边界）
  const PL = { STR: (i) => `⟨PYSTR:_${i}_⟩`, CMT: (i) => `⟨PYCMT:_${i}_⟩` }
  const placeholders = []
  let placeholderIndex = 0
  let raw = code

  // 三引号字符串（支持 f/r/b/u 前缀，跨行）
  raw = raw.replace(/((?:[frbuFRBU])?("""[\s\S]*?""")|(?:[frbuFRBU])?('''[\s\S]*?'''))/g, (match) => {
    const ph = PL.STR(placeholderIndex)
    placeholders.push({ idx: placeholderIndex, type: 'string', text: match })
    placeholderIndex++
    return ph
  })

  // 单/双引号字符串
  raw = raw.replace(/((?:[frbuFRBU])?("[^"]*")|(?:[frbuFRBU])?('[^']*'))/g, (match) => {
    const ph = PL.STR(placeholderIndex)
    placeholders.push({ idx: placeholderIndex, type: 'string', text: match })
    placeholderIndex++
    return ph
  })

  // 单行注释
  raw = raw.replace(/(#.*$)/gm, (match) => {
    const ph = PL.CMT(placeholderIndex)
    placeholders.push({ idx: placeholderIndex, type: 'comment', text: match })
    placeholderIndex++
    return ph
  })

  // —— 阶段 2：对干净文本做 escapeHtml
  let html = escapeHtml(raw)

  // —— 阶段 3：对 escape 后的干净文本做关键字/数字/装饰器/魔法方法替换
  html = html.replace(/\b(\d+\.?\d*)\b/g, '<span class="python-number">$1</span>')
  html = html.replace(/(@\w+)/g, '<span class="python-decorator">$1</span>')
  html = html.replace(/\b(class)\s+(\w+)/g, '<span class="python-keyword-def">$1</span> <span class="python-class">$2</span>')
  html = html.replace(/\b(def)\s+(\w+)/g, '<span class="python-keyword-def">$1</span> <span class="python-function">$2</span>')
  html = html.replace(/\b(__\w+__)\b/g, '<span class="python-magic">$1</span>')

  const wrapWords = (arr, cls) => {
    for (const kw of arr) {
      html = html.replace(new RegExp(`\\b(${kw})\\b`, 'g'), `<span class="${cls}">$1</span>`)
    }
  }
  wrapWords(exceptions, 'python-exception')
  wrapWords(builtinConsts, 'python-builtin-const')
  wrapWords(builtinTypes, 'python-builtin-type')
  wrapWords(builtinFuncs, 'python-builtin-func')
  wrapWords(keywordsControl, 'python-keyword-control')
  wrapWords(keywordsLogic, 'python-keyword-logic')
  wrapWords(keywordsImport, 'python-keyword-import')
  wrapWords(keywordsOther, 'python-keyword-control')

  // —— 阶段 4：还原占位符（原始文本再 escapeHtml；占位符用 ⟨⟩ 避免被前面阶段的正则误匹配）
  for (const ph of placeholders) {
    const tag = ph.type === 'comment' ? 'python-comment' : 'python-string'
    const phName = ph.type === 'comment' ? PL.CMT(ph.idx) : PL.STR(ph.idx)
    html = html.replace(phName, `<span class="${tag}">${escapeHtml(ph.text)}</span>`)
  }

  return html
}
