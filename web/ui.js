const $ = id => document.getElementById(id)
const form = document.querySelector("form")
const question = $("question")
const selected = new Set()
const sourceNames = {local:"历史题录", catalog:"文献库", keyword:"OpenAlex 关键词", semantic:"OpenAlex 语义", openalex_doi:"OpenAlex DOI", chemcrow:"Europe PMC",
  europepmc:"Europe PMC", semantic_scholar:"Semantic Scholar"}

function needsOpenAlex(p) {
  return p.alternative_pdf ? 0 : 1
}

let current = location.hash.slice(1)
let state, timer, batch, single, sending = false, exporting = false
let refreshId = 0
let downloadNotice = ""

function element(tag, text, cls) {
  const node = document.createElement(tag)
  if (text) node.textContent = text
  if (cls) node.className = cls
  return node
}

function link(text, href) {
  const a = element("a", text)
  a.href = href
  a.target = "_blank"
  a.rel = "noopener noreferrer"
  return a
}

async function request(url, body) {
  const options = body ? {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)} : {}
  const response = await fetch(url, options)
  const result = await response.json()
  if (!response.ok) throw Error(result.error || "请求失败")
  return result
}

function savedLink(ids, count) {
  const params = new URLSearchParams({id:current})
  for (const id of ids) params.append("paper", id)
  const a = element("a", "保存 ZIP（" + count + " 份 PDF 和 " + ids.length + " 条清单记录）")
  a.href = "/papers.zip?" + params
  a.download = ""
  return a
}

function downloadResult(id) {
  return state.papers.find(p => p.id === id) || state.job.downloads?.find(p => p.id === id)
}

function downloadSummary(count, total) {
  return "下载 " + count + " 篇，失败 " + (total - count) + " 篇"
}

async function finishBatch() {
  const ids = [...new Set(batch)]
  const papers = ids.map(downloadResult).filter(Boolean)
  batch = null
  if (!papers.length) {
    downloadNotice = downloadSummary(0, ids.length) + "。未找到本批文献，请重新选择"
    render()
    return
  }
  const saved = papers.filter(p => p.pdf === "saved")
  const a = savedLink(papers.map(p => p.id), saved.length)
  a.onclick = event => {
    event.preventDefault()
    if (!sending && !state.busy) saveBatch(a, saved, ids.length)
  }
  $("archive").replaceChildren(a)
  await saveBatch(a, saved, ids.length)
}

async function saveBatch(a, saved, total) {
  sending = true
  downloadNotice = "正在接收 ZIP…"
  render()
  try {
    const response = await fetch(a.href)
    if (!response.ok || !response.headers.get("content-type")?.startsWith("application/zip"))
      throw Error("无法获取 ZIP")
    const count = Number(response.headers.get("X-PDF-Count") ?? saved.length)
    const file = await response.blob()
    if (!file.size || !Number.isInteger(count) || count < 0 || count > total)
      throw Error("下载内容异常")
    const name = response.headers.get("content-disposition")?.match(/Literature_\d{8}_\d{6}\.zip/)?.[0]
    saveBlob(file, name || "Literature.zip")
    downloadNotice = downloadSummary(count, total)
    for (const p of saved) selected.delete(p.id)
  } catch {
    downloadNotice = downloadSummary(0, total) + "。ZIP 接收失败，请点击「保存 ZIP」重试"
  } finally {
    sending = false
    render()
  }
}

function pdfUrl(p) {
  return "/pdf/" + p.id + ".pdf?id=" + encodeURIComponent(current)
}

function pdfDialog(heading, message, source = "") {
  $("pdfHeading").textContent = heading
  $("pdfMessage").textContent = message
  $("pdfSource").textContent = source
  $("pdfSource").hidden = !source
  $("pdfDialog").showModal()
}

$("pdfClose").onclick = () => $("pdfDialog").close()

function saveBlob(file, filename) {
  const url = URL.createObjectURL(file)
  const a = element("a")
  a.href = url
  a.download = filename
  document.body.append(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 60000)
}

$("exportCsv").onclick = async () => {
  const id = state.id
  const mode = state.targets.mode === "doi" ? "DOI检索" : "主题检索"
  exporting = true
  $("exportCsv").disabled = true
  try {
    const response = await fetch("/search.csv?" + new URLSearchParams({id}))
    if (!response.ok || !response.headers.get("content-type")?.startsWith("text/csv")) {
      const error = await response.json().catch(() => ({}))
      throw Error(error.error || "无法读取检索记录")
    }
    const stamp = new Date().toISOString().replace(/[-:]/g, "").slice(0, 15) + "Z"
    saveBlob(await response.blob(), mode + "_" + stamp + ".csv")
  } catch (error) {
    if (current === id) $("notice").textContent = "导出失败，" + error.message
  } finally {
    exporting = false
    $("exportCsv").disabled = state.busy || sending
  }
}

async function saveSingle(p, cached) {
  sending = true
  downloadNotice = "正在接收 PDF…"
  render()
  try {
    if (p?.pdf !== "saved") throw Error(p?.error || state.job.message || "未能获取 PDF，请重试")
    const response = await fetch(pdfUrl(p))
    if (!response.ok || !response.headers.get("content-type")?.startsWith("application/pdf"))
      throw Error("无法读取 PDF，请刷新后重试")
    const file = await response.blob()
    if (!file.size) throw Error("PDF 文件为空，请重试")
    saveBlob(file, p.pdf_filename)
    downloadNotice = downloadSummary(1, 1)
    const origin = p.pdf_source || "未记录"
    const destination = state.shared_downloads ? "共享文献库" : "文献库"
    pdfDialog("PDF 已发送至浏览器", p.pdf_filename,
      cached ? "来自文献库 · 原下载来源为 " + origin : "已收入" + destination + " · 下载来源为 " + origin)
  } catch (error) {
    downloadNotice = downloadSummary(0, 1)
    pdfDialog("下载失败", error.message)
  } finally {
    sending = false
    render()
  }
}

function canSelect(p) {
  return ["ready", "saved", "failed"].includes(p.pdf)
}

function pdfAction(p, lookupUrl) {
  if (!canSelect(p) && lookupUrl) {
    const a = link("查找 PDF ↗", lookupUrl)
    a.className = "pdfButton pdfAction"
    a.title = "在新标签页打开论文详情"
    return a
  }
  if (!canSelect(p)) return element("span", "暂无 PDF", "missing")
  const actions = element("div", null, "pdfAction")
  const saved = p.pdf === "saved"
  if (saved) {
    actions.append(element("small", (p.in_library ? "已入库" : "历史文件") + (p.pdf_source ? " · " + p.pdf_source : "")))
    actions.append(link("打开 PDF ↗", pdfUrl(p)))
  } else if (p.pdf_hint && p.pdf === "ready") {
    actions.append(element("small", "可用来源 · " + p.pdf_hint))
  }
  const active = single === p.id
  const button = element("button", active ? "下载中…" : p.pdf === "failed" ? "重试下载" : "下载 PDF", "pdfButton")
  button.type = "button"
  button.disabled = state.busy || sending || Boolean(single)
  button.onclick = () => saved ? saveSingle(p, true) : submit("download", null, p.id)
  actions.append(button)
  return actions
}

function toggle(p, checked) {
  if (checked && canSelect(p)) selected.add(p.id)
  else selected.delete(p.id)
  selection()
}

function selection() {
  const selectable = state.papers.filter(canSelect)
  const needs = selectable.filter(p => p.pdf !== "saved")
  const used = needs.filter(p => selected.has(p.id)).length
  const oaUsed = needs.reduce((n,p) => n + (selected.has(p.id) ? needsOpenAlex(p) : 0), 0)
  const limit = state.batch_limit
  const capped = needs.length > limit || needs.reduce((n,p) => n + needsOpenAlex(p), 0) > state.limit
  const canAdd = p => p.pdf === "saved" || (used < limit && oaUsed + needsOpenAlex(p) <= state.limit)
  const more = selectable.some(p => !selected.has(p.id) && canAdd(p))
  const locked = state.busy || sending
  for (const p of selectable) {
    const box = $("check-" + p.id)
    box.checked = selected.has(p.id)
    box.disabled = locked || (!box.checked && !canAdd(p))
  }
  $("all").disabled = locked || (!more && !selected.size)
  $("all").checked = selected.size > 0 && !more
  $("all").indeterminate = selected.size > 0 && more
  $("selectText").textContent = capped ? "选满本批" : "全选可下载"
  const saved = selected.size - used
  const details = []
  if (state.shared_downloads && needs.length) details.push("新下载的 PDF 将先存入共享文献库，本站所有人可下载")
  if (selected.size) details.push("ZIP 内含按 DOI 命名的 PDF 和 CSV 清单")
  if (used) details.push("尝试获取 " + used + " 份 PDF")
  if (saved) details.push("从文献库读取 " + saved + " 份")
  if (capped) details.push("受本批数量或 OpenAlex 预算限制")
  if (needs.some(p => selected.has(p.id) && p.alternative_pdf))
    details.push("优先免费来源，未取得 PDF 时再尝试 OpenAlex")
  if (selectable.length < state.papers.length)
    details.push("可勾选 " + selectable.length + " 篇，未确认 PDF 来源的文献可点「查找 PDF」")
  $("limit").textContent = details.join(" · ")
  $("download").disabled = locked || !selected.size
  $("download").textContent = selected.size ? "批量下载 PDF（" + selected.size + "）" : "批量下载 PDF"
}

function titleLabel(p) {
  const label = element("label")
  if (!p.title_parts?.length) label.textContent = p.title
  else for (const [text, styles] of p.title_parts) {
    let parent = label
    for (const tag of styles) {
      if (!["sup", "sub", "i", "b"].includes(tag)) continue
      const node = element(tag)
      parent.append(node)
      parent = node
    }
    parent.append(document.createTextNode(text))
  }
  return label
}

function card(p) {
  const article = element("article")
  article.dataset.paperId = p.id
  const body = element("div")
  const box = element("input")
  box.type = "checkbox"
  box.id = "check-" + p.id
  box.setAttribute("aria-label", "选择 " + p.title)
  box.disabled = !canSelect(p)
  if (box.disabled) box.title = "尚未确认 PDF 来源，暂不可批量下载"
  box.onchange = () => toggle(p, box.checked)
  const label = titleLabel(p)
  label.htmlFor = box.id
  const title = element("h3")
  title.append(label)
  const authors = p.authors.slice(0,3).join(", ") + (p.authors.length > 3 ? " 等" : "")
  const meta = [authors, p.journal, p.year].filter(Boolean).join("  ·  ")
  if (Number.isFinite(p.score)) body.append(element("p","相关性 " + p.score + " / 100","score"))
  const sources = [...new Set(p.sources.map(s => sourceNames[s.route]).filter(Boolean))]
  body.append(title, element("p", [meta, p.preprint && "预印本", sources.join(" + ")].filter(Boolean).join("  ·  "), "meta"))
  const doi = element("p", p.doi ? "DOI  " : "暂无 DOI", "doi")
  const doiUrl = p.doi && "https://doi.org/" + p.doi.split("/").map(encodeURIComponent).join("/")
  if (doiUrl) doi.append(link(p.doi, doiUrl))
  body.append(doi)
  const reason = element("p",null,"reason")
  reason.append(element("strong",state.targets.mode === "doi" ? "匹配依据" : "入选理由"),document.createTextNode(p.reason || "人工纳入"))
  body.append(reason)
  const links = element("div",null,"links")
  const openalexId = p.openalex_id || (p.id.startsWith("W") && p.id)
  if (openalexId) links.append(link("OpenAlex ↗", "https://openalex.org/" + openalexId))
  if (p.pmcid) links.append(link("Europe PMC ↗", "https://europepmc.org/articles/" + p.pmcid))
  else if (p.epmc_ref) links.append(link("Europe PMC ↗","https://europepmc.org/article/" + p.epmc_ref))
  if (p.pmid) links.append(link("PubMed ↗","https://pubmed.ncbi.nlm.nih.gov/" + p.pmid + "/"))
  if (p.s2_id) links.append(link("Semantic Scholar ↗","https://www.semanticscholar.org/paper/" + p.s2_id))
  links.append(pdfAction(p, doiUrl || links.querySelector("a")?.href))
  body.append(links)
  if (p.error) body.append(element("p",p.error,"error"))
  if (p.evidence || p.abstract) {
    const details = element("details")
    details.append(element("summary",p.evidence ? "查看摘要与原文依据" : "查看摘要"))
    if (p.evidence) details.append(element("blockquote",p.evidence))
    details.append(element("p",p.abstract))
    body.append(details)
  }
  article.append(box, body)
  return article
}

function doiSummary() {
  const {dois, duplicates, invalid} = state.targets
  const parts = ["DOI 精确检索", "命中 " + state.papers.length + " / " + dois.length + " 篇", "按输入顺序显示"]
  if (duplicates) parts.push("已合并 " + duplicates + " 个重复 DOI")
  const usage = state.summary
  if (!state.busy && Number.isInteger(usage.doi_cache_hits)) {
    parts.push("本地命中 " + usage.doi_cache_hits + " 篇", "免费库新增 " + usage.doi_free_hits + " 篇",
      "需 OpenAlex 补查题录 " + usage.doi_fallback + " 篇")
  }
  if (!state.busy) parts.push("OpenAlex " + (state.summary.openalex || 0) + " 次，未调用模型")
  $("summary").textContent = parts.join("  ·  ")
  const issues = $("doiIssues")
  issues.replaceChildren()
  for (const value of invalid) issues.append(element("p", value + " · DOI 格式无效"))
  const matches = new Set(state.papers.map(p => p.doi))
  if (!state.busy) for (const value of dois) {
    if (matches.has(value)) continue
    const failed = Object.entries(state.summary.doi_errors || {})
      .filter(([,errors]) => errors[value]).map(([key]) => sourceNames[key])
    const reason = failed.length ? failed.join("、") + " 未完成查询，可重试" :
      state.summary.interrupted ? "查询中断" : "已查询的数据库中未找到精确匹配"
    issues.append(element("p", value + " · " + reason))
  }
  issues.hidden = !issues.childElementCount
}

function recoveryMessage(task) {
  const names = task.routes.map(route => sourceNames[route]).join("、")
  const stage = !task.attempt ? "正在准备后台补查" : task.wait ? "等待后台补查" : "正在后台补查"
  const step = task.attempt ? "（第 " + task.attempt + "/" + task.limit + " 次）" : ""
  return stage + " " + names + step + "，完成后自动更新结果"
}

function render() {
  question.placeholder = "描述文献需求，默认返回 " + state.default_count + " 篇。也可粘贴 DOI 或 DOI 链接，多个用换行或逗号分隔。"
  document.body.classList.toggle("compact", Boolean(current))
  const locked = state.busy || sending
  $("ask").disabled = question.disabled = $("resume").disabled = locked
  $("exportCsv").disabled = locked || exporting
  $("home").disabled = $("history").disabled = locked
  $("recent").replaceChildren()
  if (!state.history.length) $("recent").append(element("p", "暂无检索记录"))
  const seen = new Map()
  for (const row of state.history) {
    const newer = seen.get(row.question) || 0
    seen.set(row.question, newer + 1)
    const prefix = newer === 0 ? "" : newer === 1 ? "上一次 · " : "前 " + newer + " 次 · "
    const line = element("div", null, "historyRow")
    const label = prefix + row.question
    const item = element("button", label, "historyOpen")
    item.title = label
    item.onclick = () => openQuery(row.id)
    line.append(item)
    if (row.id !== "original") {
      const remove = element("button", "删除", "historyDelete")
      remove.setAttribute("aria-label", "删除检索记录 " + label)
      remove.disabled = locked
      remove.onclick = () => confirmHistoryDelete(row.id, label)
      line.append(remove)
    }
    $("recent").append(line)
  }
  const ownJob = state.job.action
  const previous = state.summary.status === "已完成" ? "" : state.summary.status
  const recovery = !state.busy && state.recovery
  const progress = state.busy && !ownJob ? "正在完成另一项任务…" :
    recovery ? recoveryMessage(recovery) : state.job.message || ""
  $("notice").textContent = [downloadNotice, progress].filter(Boolean).join("。") || previous || ""
  $("notice").classList.toggle("running", state.busy || Boolean(recovery))
  const retry = $("retryRoutes")
  const routes = state.retryable || []
  retry.hidden = locked || !current || !routes.length || Boolean(recovery)
  retry.replaceChildren()
  if (!retry.hidden) {
    retry.append(element("span","重试失败渠道"))
    for (const route of routes) {
      const button = element("button", sourceNames[route])
      button.onclick = () => submit("retry", [route])
      retry.append(button)
    }
    if (routes.length > 1) {
      const all = element("button","全部重试","retryAll")
      all.onclick = () => submit("retry", routes)
      retry.append(all)
    }
  }
  const exact = state.targets.mode === "doi"
  const interrupted = state.summary.interrupted || (!state.targets.count && !state.summary.openalex && previous)
  $("results").hidden = !current || (!exact && ((state.busy && !state.papers.length) || Boolean(interrupted && !state.candidates)))
  if (!current) return
  $("doiIssues").hidden = true
  if (exact) doiSummary()
  else topicSummary(locked)
  if (!state.busy && state.checking_pdf) {
    $("summary").textContent += "  ·  正在后台检查 PDF，可继续检索或下载"
  } else if (!state.busy && state.summary.pdf_checked) {
    const s = state.summary
    $("summary").textContent += "  ·  PDF 检查 " + s.pdf_checked + " 篇，免费来源确认 " + s.pdf_free +
      " 篇，OpenAlex 确认 " + s.pdf_openalex + " 篇（补查全文状态 " + s.pdf_oa_requests + " 次）"
  }
  const {count} = state.targets
  $("count").textContent = interrupted && !state.papers.length ? "检索未完成" :
    "返回 " + state.papers.length + (count ? " / " + count : "") + " 篇"
  renderPapers(locked, interrupted, exact)
}

function topicSummary(locked) {
  const {pool} = state.targets
  const parts = []
  const usage = state.summary
  if (!locked && usage.recovered_routes?.length) {
    parts.push("后台已补查 " + usage.recovered_routes.map(route => sourceNames[route]).join("、"))
  }
  if (!locked && Number.isInteger(usage.new)) {
    const prior = usage.prior_candidates ?? Math.max(0, state.candidates - usage.new)
    if (prior) parts.push("原有候选 " + prior + " 篇", "本次新增 " + usage.new + " 篇")
    if (prior && state.papers.length && (usage.new_includes || usage.include === 0)) {
      const fresh = new Set(usage.new_includes || [])
      const added = state.papers.filter(p => fresh.has(p.id)).length
      parts.push("返回结果中本次新入选 " + added + " 篇")
    }
  }
  const consumed = key => usage.budget?.[key] ? usage[key] + "/" + usage.budget[key] : usage[key]
  if (usage.rounds && !locked) parts.push("检索 " + consumed("rounds") + " 轮")
  parts.push("去重候选 " + state.candidates + (pool ? " / " + pool : "") + " 篇", "符合条件 " + state.included + " 篇")
  if (state.papers.some(p => Number.isFinite(p.score))) parts.push("按相关性降序")
  if (usage.rounds && !locked) parts.push("OpenAlex " + consumed("openalex") + " 次，模型 " + consumed("model") + " 次")
  if (usage.chemcrow && !locked) {
    const hits = Object.entries(usage.source_hits || {}).filter(([key]) => sourceNames[key])
      .map(([key,n]) => sourceNames[key] + " " + n)
    if (hits.length) parts.push(hits.join("、") + " 篇（去重前）")
    else if (!usage.source_hits) parts.push("Europe PMC " + usage.chemcrow_hits + " 篇（去重前）")
  }
  $("summary").textContent = parts.join("  ·  ")
}

function renderPapers(locked, interrupted, exact) {
  const visible = new Set(state.papers.filter(canSelect).map(p => p.id))
  for (const id of selected) if (!visible.has(id)) selected.delete(id)
  const opened = new Set([...$("papers").querySelectorAll("details[open]")]
    .map(node => node.closest("article").dataset.paperId))
  $("papers").replaceChildren(...state.papers.map(p => {
    const node = card(p)
    const details = node.querySelector("details")
    if (details && opened.has(p.id)) details.open = true
    return node
  }))
  if (!exact && !interrupted && !state.papers.length && !state.busy && !state.pending && !state.job.message && !state.retryable?.length) {
    $("papers").append(element("p","本次没有找到摘要证据充分的论文，可以放宽年份或研究条件后再试。","empty"))
  }
  $("resume").hidden = !state.pending || locked || Boolean(state.recovery)
  $("resume").textContent = "继续筛选剩余 " + state.pending + " 篇"
  selection()
}

async function refresh(fill = false, polling = false) {
  clearTimeout(timer)
  const id = current
  const requestId = ++refreshId
  try {
    const result = await request("/state?id=" + encodeURIComponent(id))
    if (current !== id || requestId !== refreshId) return
    const backgroundOnly = polling && (state?.checking_pdf && result.checking_pdf ||
      state?.recovery && result.recovery && JSON.stringify(state.recovery) === JSON.stringify(result.recovery)) &&
      !state.busy && !result.busy && !single && !batch && result.id === state.id
    if (backgroundOnly && state.papers.length === result.papers.length &&
        result.papers.every((p,i) => p.id === state.papers[i].id && p.pdf === state.papers[i].pdf)) {
      timer = setTimeout(() => refresh(false, true), 1500)
      return
    }
    state = result
    if (fill && id) question.value = state.question
    if (single && !state.busy) {
      const paper = downloadResult(single)
      single = null
      await saveSingle(paper, false)
    } else if (batch && !state.busy) await finishBatch()
    else render()
    if (state.busy || state.checking_pdf || state.recovery) timer = setTimeout(() => refresh(false, true), state.busy ? 800 : 1500)
  } catch (error) {
    if (current !== id || requestId !== refreshId) return
    $("notice").textContent = error.message
    if (state?.busy || state?.checking_pdf || state?.recovery || single) timer = setTimeout(() => refresh(), 4000)
    else $("home").disabled = false
  }
}

function historyMenu(open) {
  $("recent").hidden = !open
  $("history").setAttribute("aria-expanded", String(open))
}

function confirmHistoryDelete(id, label) {
  const dialog = $("deleteDialog")
  const confirm = $("confirmDelete")
  const cancel = $("cancelDelete")
  const error = $("deleteError")
  historyMenu(false)
  $("deleteQuestion").textContent = label
  error.hidden = true
  cancel.onclick = () => dialog.close()
  dialog.oncancel = event => { if (confirm.disabled) event.preventDefault() }
  dialog.onclose = () => {
    confirm.onclick = null
    $("deleteQuestion").textContent = ""
    $("history").focus()
  }
  confirm.onclick = async () => {
    confirm.disabled = cancel.disabled = true
    confirm.textContent = "正在删除…"
    error.hidden = true
    clearTimeout(timer)
    refreshId++
    try {
      await request("/action", {action:"delete", id})
      dialog.close()
      if (id === current) {
        $("papers").replaceChildren()
        $("notice").textContent = ""
        openQuery("")
      } else {
        await refresh()
        historyMenu(true)
      }
    } catch (err) {
      error.textContent = err.message
      error.hidden = false
      await refresh()
    } finally {
      confirm.disabled = cancel.disabled = false
      confirm.textContent = "确认删除"
    }
  }
  dialog.showModal()
}

function openQuery(id) {
  historyMenu(false)
  downloadNotice = ""
  current = id
  history.replaceState(null, "", location.pathname + (id ? "#" + id : ""))
  question.value = ""
  selected.clear()
  batch = null
  single = null
  $("archive").replaceChildren()
  $("retryRoutes").hidden = true
  $("results").hidden = true
  window.scrollTo(0,0)
  refresh(true)
  if (!id) question.focus()
}

async function submit(action, routes, paperId) {
  if (sending || state?.busy || single) return
  downloadNotice = ""
  clearTimeout(timer)
  refreshId++
  sending = true
  if (paperId) {
    single = paperId
    render()
  }
  $("ask").disabled = true
  $("notice").textContent = "正在提交…"
  try {
    const payload = {action,id:current}
    if (action === "retry") payload.routes = routes
    if (action === "ask") payload.question = question.value.trim()
    if (action === "download") payload.selected = paperId ? [paperId] : [...selected]
    const result = await request("/action",payload)
    if (!paperId) $("archive").replaceChildren()
    if (action === "ask") {
      current = result.id
      history.replaceState(null, "", location.pathname + "#" + current)
      selected.clear()
      $("results").hidden = true
      window.scrollTo(0,0)
    }
    if (action === "download" && !paperId) batch = payload.selected
    if (action === "retry") selected.clear()
    sending = false
    await refresh()
  } catch (error) {
    sending = false
    if (paperId) {
      single = null
      render()
      pdfDialog("下载失败", error.message)
    }
    $("ask").disabled = false
    $("notice").textContent = error.message
    if (state?.checking_pdf || state?.recovery) timer = setTimeout(() => refresh(), 1500)
  }
}

$("all").onchange = () => {
  selected.clear()
  let remaining = state.batch_limit
  let oa = state.limit
  if ($("all").checked) {
    for (const p of state.papers) {
      if (p.pdf === "saved") selected.add(p.id)
      else if (canSelect(p) && remaining > 0 && oa >= needsOpenAlex(p)) {
        oa -= needsOpenAlex(p)
        selected.add(p.id)
        remaining--
      }
    }
  }
  selection()
}
$("download").onclick = () => submit("download")
$("resume").onclick = () => submit("resume")
$("home").onclick = () => openQuery("")
let shelfOffset = 0, shelfRequest = 0, shelfTimer
async function showShelf(offset) {
  const seq = ++shelfRequest
  const list = $("shelfItems")
  $("shelfStatus").textContent = "正在读取文献库…"
  $("prevPage").disabled = $("nextPage").disabled = true
  try {
    const params = new URLSearchParams({q:$("shelfQuery").value.trim(), offset})
    const {total, items} = await request("/library?" + params)
    if (seq !== shelfRequest) return
    shelfOffset = offset
    $("shelfStatus").textContent = total ? (offset+1) + "–" + (offset+items.length) + " / " + total + " 篇" :
      params.get("q") ? "库中没有匹配的文献" : "下载成功的 PDF 会自动收录到这里"
    $("prevPage").disabled = offset === 0
    $("nextPage").disabled = offset + items.length >= total
    list.replaceChildren()
    list.scrollTop = 0
    for (const item of items) {
      const block = element("section")
      const url = "/library/" + item.key
      block.append(element("strong", item.title))
      if (item.doi && item.title !== item.doi) block.append(element("p", item.doi))
      if (item.available) {
        const save = element("a", "下载 PDF")
        save.href = url
        save.download = ""
        block.append(link("打开 PDF ↗", url), save)
      } else block.append(element("span", "文件缺失，请重新上传"))
      list.append(block)
    }
  } catch (error) {
    if (seq === shelfRequest) $("shelfStatus").textContent = error.message
  }
}
let uploads = [], uploading = false

function updateQueue() {
  const pending = uploads.filter(row => !row.done)
  const saved = uploads.filter(row => row.saved).length
  const duplicates = uploads.length - pending.length - saved
  const counts = ["共 " + uploads.length + " 篇", "新增 " + saved + " 篇"]
  if (duplicates) counts.push("已存在 " + duplicates + " 篇")
  if (pending.length) counts.push("待上传 " + pending.length + " 篇")
  $("uploadStatus").textContent = counts.join(" · ")
  $("uploadPanel").hidden = !uploads.length
  $("shelfList").hidden = Boolean(uploads.length)
  $("chooseText").textContent = "继续添加 PDF"
  $("choosePdf").disabled = uploading
  $("leaveUpload").disabled = uploading
  $("leaveUpload").textContent = pending.length ? "取消并返回" : "返回文献库"
  $("submitUpload").hidden = !pending.length
  $("submitUpload").disabled = uploading
  $("submitUpload").textContent = uploading ? "正在上传…" : "共享上传 " + pending.length + " 篇"
}

function leaveUpload() {
  if (uploading) return
  uploads = []
  $("uploadQueue").replaceChildren()
  $("uploadPanel").hidden = true
  $("shelfList").hidden = false
  $("chooseText").textContent = "上传到共享库"
  $("shelfQuery").value = ""
  showShelf(0)
  $("shelfQuery").focus()
}

function addUpload(file) {
  const block = element("section")
  const head = element("div", null, "shelfRow")
  const remove = element("button", "移除")
  head.append(element("strong", file.name), remove)
  block.append(head)
  const progress = element("progress")
  progress.hidden = true
  const message = element("p")
  block.append(progress, message)
  const row = {file, remove, progress, message}
  remove.onclick = () => {
    if (uploading) return
    uploads = uploads.filter(item => item !== row)
    block.remove()
    if (uploads.length) updateQueue()
    else leaveUpload()
  }
  uploads.push(row)
  $("uploadQueue").append(block)
}

async function sendPdf(row) {
  const headers = {
    "Content-Type": "application/pdf",
    "X-Paper-Visibility": "shared",
    "X-Paper-Name": encodeURIComponent(row.file.name)
  }
  row.message.textContent = "正在核对 DOI 和可用空间…"
  const check = await fetch("/library/prepare", {
    method:"POST", headers:{...headers,"X-Paper-Size":String(row.file.size)}
  })
  if (check.status === 409) return 409
  if (!check.ok) throw Error((await check.json()).error || "无法上传，请重试")
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open("POST", "/library/upload")
    xhr.responseType = "json"
    for (const [key, value] of Object.entries(headers)) xhr.setRequestHeader(key, value)
    row.progress.hidden = false
    row.progress.value = 0
    row.message.textContent = "正在上传…"
    xhr.upload.onprogress = e => {
      if (!e.lengthComputable) return
      row.progress.value = e.loaded / e.total
      row.message.textContent = e.loaded === e.total ? "正在校验 PDF…" :
        "已上传 " + Math.floor(row.progress.value * 100) + "%"
    }
    xhr.onload = () => {
      if (xhr.status === 201 || xhr.status === 409) resolve(xhr.status)
      else reject(Error(xhr.response?.error || "上传失败（HTTP " + xhr.status + "），请重试"))
    }
    xhr.onerror = xhr.onabort = () => reject(Error("连接中断，请重试"))
    xhr.send(row.file)
  })
}

$("choosePdf").onclick = () => $("pdfFiles").click()
$("pdfFiles").onchange = () => {
  for (const file of $("pdfFiles").files) addUpload(file)
  $("pdfFiles").value = ""
  if (uploads.length) updateQueue()
}
$("leaveUpload").onclick = leaveUpload
$("submitUpload").onclick = async () => {
  if (uploading) return
  uploading = true
  const queue = uploads.filter(row => !row.done)
  for (const row of queue) row.remove.disabled = true
  updateQueue()
  for (const row of queue) {
    row.message.className = ""
    try {
      const status = await sendPdf(row)
      row.done = true
      row.saved = status === 201
      row.message.textContent = row.saved ? "已共享，所有人可下载" : "共享库已有该 DOI，已跳过"
      row.file = null
      row.remove.hidden = true
    } catch (error) {
      row.message.className = "error"
      row.message.textContent = error.message
    } finally {
      row.progress.hidden = true
      updateQueue()
    }
  }
  uploading = false
  for (const row of uploads) if (!row.done) row.remove.disabled = false
  updateQueue()
  if (current && !sending && !state?.busy && queue.some(row => row.saved)) refresh()
}

$("library").onclick = () => {
  historyMenu(false)
  $("shelf").showModal()
  if (uploads.length) return
  $("shelfQuery").focus()
  showShelf(0)
}
$("closeShelf").onclick = () => $("shelf").close()
$("shelfQuery").oninput = () => {
  clearTimeout(shelfTimer)
  shelfTimer = setTimeout(() => showShelf(0), 200)
}
$("prevPage").onclick = () => showShelf(Math.max(0, shelfOffset - 25))
$("nextPage").onclick = () => showShelf(shelfOffset + 25)
$("history").onclick = () => historyMenu($("recent").hidden)
document.addEventListener("click",e => {
  if (!e.target.closest(".history")) historyMenu(false)
})
document.addEventListener("keydown",e => {
  if (e.key === "Escape") historyMenu(false)
})
for (const button of document.querySelectorAll(".examples button")) {
  button.onclick = () => {
    question.value = button.textContent
    question.focus()
  }
}
form.onsubmit = e => {
  e.preventDefault()
  if (question.value.trim()) submit("ask")
  else question.focus()
}
question.onkeydown = e => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault()
    form.requestSubmit()
  }
}
refresh(true)
