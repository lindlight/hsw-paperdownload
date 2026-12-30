const $ = id => document.getElementById(id)
const form = document.querySelector("form")
const question = $("question")
const selected = new Set()
const sourceNames = {keyword:"OpenAlex 关键词", semantic:"OpenAlex 语义", chemcrow:"Europe PMC",
  europepmc:"Europe PMC", semantic_scholar:"Semantic Scholar"}

function needsOpenAlex(p) {
  return p.alternative_pdf ? 0 : 1
}

let current = location.hash.slice(1)
let state, timer, batch, sending = false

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

function savedLink(ids) {
  const params = new URLSearchParams({id:current})
  for (const id of ids) params.append("paper", id)
  const a = element("a", "保存 ZIP 文件（" + ids.length + " 篇）")
  a.href = "/papers.zip?" + params
  a.download = "Literature-papers.zip"
  return a
}

function finishBatch() {
  const saved = state.papers.filter(p => batch.includes(p.id) && p.pdf === "saved").map(p => p.id)
  batch = null
  if (!saved.length) return
  const a = savedLink(saved)
  $("archive").replaceChildren(a)
  for (const id of saved) selected.delete(id)
  a.click()
}

function toggle(p, checked) {
  if (checked) selected.add(p.id)
  else selected.delete(p.id)
  selection()
}

function selection() {
  const selectable = state.papers.filter(p => p.pdf !== "missing")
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
  $("selectText").textContent = capped ? "选满本批" : "全选"
  const saved = selected.size - used
  const details = []
  if (used) details.push("尝试获取 " + used + " 份 PDF")
  if (saved) details.push("复用本地 " + saved + " 份")
  if (capped) details.push("受本批数量或 OpenAlex 预算限制")
  if (needs.some(p => selected.has(p.id) && p.alternative_pdf))
    details.push("优先免费来源，未取得 PDF 时再尝试 OpenAlex")
  if (needs.some(p => p.pdf === "lookup")) details.push("勾选下载时查找全文，可能查不到")
  $("limit").textContent = details.join(" · ")
  $("download").disabled = locked || !selected.size
  $("download").textContent = selected.size ? "批量下载 PDF（" + selected.size + "）" : "批量下载 PDF"
}

function card(p) {
  const article = element("article")
  const body = element("div")
  const box = element("input")
  box.type = "checkbox"
  box.id = "check-" + p.id
  box.setAttribute("aria-label", "选择 " + p.title)
  box.disabled = p.pdf === "missing"
  box.onchange = () => toggle(p, box.checked)
  const label = element("label", p.title)
  label.htmlFor = box.id
  const title = element("h3")
  title.append(label)
  const authors = p.authors.slice(0,3).join(", ") + (p.authors.length > 3 ? " 等" : "")
  const meta = [authors, p.journal, p.year].filter(Boolean).join("  ·  ")
  if (Number.isFinite(p.score)) body.append(element("p","相关性 " + p.score + " / 100","score"))
  const sources = [...new Set(p.sources.map(s => sourceNames[s.route]).filter(Boolean))]
  body.append(title, element("p", [meta, p.preprint && "预印本", sources.join(" + ")].filter(Boolean).join("  ·  "), "meta"))
  const reason = element("p",null,"reason")
  reason.append(element("strong","入选理由"),document.createTextNode(p.reason || "人工纳入"))
  body.append(reason)
  const links = element("div",null,"links")
  const openalexId = p.openalex_id || (p.id.startsWith("W") && p.id)
  if (openalexId) links.append(link("OpenAlex ↗", "https://openalex.org/" + openalexId))
  if (p.pmcid) links.append(link("Europe PMC ↗", "https://europepmc.org/articles/" + p.pmcid))
  else if (p.epmc_ref) links.append(link("Europe PMC ↗","https://europepmc.org/article/" + p.epmc_ref))
  if (p.pmid) links.append(link("PubMed ↗","https://pubmed.ncbi.nlm.nih.gov/" + p.pmid + "/"))
  if (p.s2_id) links.append(link("Semantic Scholar ↗","https://www.semanticscholar.org/paper/" + p.s2_id))
  if (p.doi) links.append(link("DOI ↗","https://doi.org/" + p.doi))
  const status = p.pdf
  if (status === "saved") {
    if (p.pdf_source) links.append(element("small", p.pdf_source))
    links.append(link("打开 PDF ↗", "/pdf/" + p.id + ".pdf?id=" + current))
  } else {
    const labels = {ready:"可下载 PDF", missing:"暂无 PDF", failed:"下载失败，可重试", lookup:"查找 PDF"}
    const via = p.pmc_pdf && status === "ready" ? " · PMC" : ""
    links.append(element("span",labels[status] + via,status))
  }
  body.append(links)
  if (p.error) body.append(element("p",p.error,"error"))
  if (p.evidence || p.abstract) {
    const details = element("details")
    details.append(element("summary","查看摘要与原文依据"))
    if (p.evidence) details.append(element("blockquote",p.evidence))
    details.append(element("p",p.abstract))
    body.append(details)
  }
  article.append(box, body)
  return article
}

function render() {
  question.placeholder = "描述文献需求，可指定年份、类型和篇数。未指定篇数时默认找 " + state.default_count + " 篇。"
  document.body.classList.toggle("compact", Boolean(current))
  const locked = state.busy || sending
  $("ask").disabled = question.disabled = $("resume").disabled = locked
  $("home").disabled = $("history").disabled = locked
  $("recent").replaceChildren()
  for (const row of state.history) {
    const item = element("button",row.question)
    item.onclick = () => openQuery(row.id)
    $("recent").append(item)
  }
  const ownJob = state.job.action
  const previous = state.summary.status === "已完成" ? "" : state.summary.status
  $("notice").textContent = state.busy && !ownJob ? "正在完成另一项任务…" : state.job.message || previous || ""
  $("notice").classList.toggle("running", state.busy)
  const retry = $("retryRoutes")
  const routes = state.retryable || []
  retry.hidden = locked || !current || !routes.length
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
  const interrupted = state.summary.interrupted || (!state.targets.count && !state.summary.openalex && previous)
  $("results").hidden = !current || (state.busy && !state.papers.length) || Boolean(interrupted && !state.candidates)
  if (!current) return
  const {pool,count} = state.targets
  const parts = []
  const usage = state.summary
  if (!locked && Number.isInteger(usage.new)) {
    const prior = usage.prior_candidates ?? Math.max(0, state.candidates - usage.new)
    parts.push("历史候选 " + prior + " 篇", "本次新增 " + usage.new + " 篇")
    if (state.papers.length && (usage.new_includes || usage.include === 0)) {
      const fresh = new Set(usage.new_includes || [])
      const added = state.papers.filter(p => fresh.has(p.id)).length
      parts.push(added ? "返回中本次新入选 " + added + " 篇，历史 " + (state.papers.length - added) + " 篇"
                       : "返回的 " + state.papers.length + " 篇均来自历史记录")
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
  $("count").textContent = interrupted && !state.papers.length ? "检索未完成" :
    "返回 " + state.papers.length + (count ? " / " + count : "") + " 篇"
  const visible = new Set(state.papers.filter(p => p.pdf !== "missing").map(p => p.id))
  for (const id of selected) if (!visible.has(id)) selected.delete(id)
  $("papers").replaceChildren(...state.papers.map(card))
  if (!interrupted && !state.papers.length && !state.busy && !state.pending && !state.job.message) {
    $("papers").append(element("p","本次没有找到摘要证据充分的论文，可以放宽年份或研究条件后再试。","empty"))
  }
  $("resume").hidden = !state.pending || locked
  $("resume").textContent = "继续筛选剩余 " + state.pending + " 篇"
  if (batch && !state.busy) finishBatch()
  selection()
}

async function refresh(fill = false) {
  clearTimeout(timer)
  const id = current
  try {
    const result = await request("/state?id=" + encodeURIComponent(id))
    if (current !== id) return
    state = result
    if (fill && id) question.value = state.question
    render()
    if (state.busy) timer = setTimeout(() => refresh(), 1400)
  } catch (error) {
    $("notice").textContent = error.message
    if (state?.busy) timer = setTimeout(() => refresh(), 4000)
    else $("home").disabled = false
  }
}

function historyMenu(open) {
  $("recent").hidden = !open
  $("history").setAttribute("aria-expanded", String(open))
}

function openQuery(id) {
  historyMenu(false)
  current = id
  history.replaceState(null, "", location.pathname + (id ? "#" + id : ""))
  question.value = ""
  selected.clear()
  batch = null
  $("archive").replaceChildren()
  $("retryRoutes").hidden = true
  $("results").hidden = true
  window.scrollTo(0,0)
  refresh(true)
  if (!id) question.focus()
}

async function submit(action, routes) {
  if (sending || state?.busy) return
  sending = true
  $("ask").disabled = true
  $("notice").textContent = "正在提交…"
  try {
    const payload = {action,id:current}
    if (action === "retry") payload.routes = routes
    if (action === "ask") payload.question = question.value.trim()
    if (action === "download") payload.selected = [...selected]
    const result = await request("/action",payload)
    $("archive").replaceChildren()
    if (action === "ask") {
      current = result.id
      history.replaceState(null, "", location.pathname + "#" + current)
      selected.clear()
      $("results").hidden = true
      window.scrollTo(0,0)
    }
    if (action === "download") batch = payload.selected
    if (action === "retry") selected.clear()
    sending = false
    await refresh()
  } catch (error) {
    sending = false
    $("ask").disabled = false
    $("notice").textContent = error.message
  }
}

$("all").onchange = () => {
  selected.clear()
  let remaining = state.batch_limit
  let oa = state.limit
  if ($("all").checked) {
    for (const p of state.papers) {
      if (p.pdf === "saved") selected.add(p.id)
      else if (p.pdf !== "missing" && remaining > 0 && oa >= needsOpenAlex(p)) {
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
