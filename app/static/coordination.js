"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const names = {open:"Входящие",accepted:"В работе",waiting_review:"Ожидает проверки",resolved:"Решено"};
  const status = $("status"), error = $("error"), partial = $("partial"), columns = $("columns");
  const previous = $("previous"), next = $("next"), pageInfo = $("page-info");
  const params = new URLSearchParams(location.search);
  const chosen = params.get("project");
  if (chosen && /^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$/.test(chosen)) $("project").value = chosen;
  const savedOffset = Number(params.get("offset") || "0");
  let offset = Number.isInteger(savedOffset) && savedOffset >= 0 && savedOffset <= 499 ? savedOffset : 0;
  let previousOffset = null, nextOffset = null;
  let origin = null, project = $("project").value, pageData=null;
  const priorityFilter=$("priority-filter"), priorityOrder=$("priority-order");
  let threadGeneration=0;

  function safeIssueUrl(raw) {
    if (!origin || typeof raw !== "string") return null;
    try {
      const url = new URL(raw);
      if (url.protocol !== "https:" || url.origin !== origin) return null;
      if (!/^\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/issues\/[0-9]+$/.test(url.pathname)) return null;
      return url.href;
    } catch { return null; }
  }
  function text(tag, content, cls) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    el.textContent = String(content ?? "");
    return el;
  }
  const levels = ["P0","P1","P2","P3"];
  function confirmedPriority(item) {
    // Use the same validation for rendering, filtering and ordering.
    // Never derive an assigned priority from a title.

    if (item.priority_state === "assigned" && item.labels_complete === true
        && levels.includes(item.priority) && Number.isSafeInteger(item.priority_label_id)
        && item.priority_label_id > 0 && typeof item.priority_color === "string"
        && /^#?[0-9a-f]{6}$/i.test(item.priority_color)) {
      const color = item.priority_color.replace(/^#/,"").toLowerCase();
      if (item.priority !== "P0" || color === "ff0000") return item.priority;
    }
    return null;
  }
  function priorityView(item) {
    const wrap = text("span","","priority-view");
    const priority = confirmedPriority(item);
    if (priority !== null) {
      wrap.append(text("span",priority,priority === "P0" ? "priority-p0" : "priority-assigned"));
      wrap.append(text("span","Метка #"+item.priority_label_id+" · #"+item.priority_color.replace(/^#/,"").toLowerCase(),"priority-detail"));
      return wrap;
    }
    const warnings = {
      conflict:"Конфликт меток приоритета",
      noncanonical:"Неканоническая метка",
      invalid_color:"Некорректный цвет P0"
    };
    if (Object.hasOwn(warnings,item.priority_state)) {
      wrap.append(text("span",warnings[item.priority_state],"priority-warning"));
    } else if (item.priority_state === "unassigned" && item.labels_complete === true) {
      wrap.append(text("span",item.legacy_title_only_p0 === true
        ? "P0 только в заголовке · метка не назначена" : "Приоритет не назначен","priority-detail"));
    } else {
      wrap.append(text("span","Приоритет не подтверждён","priority-detail"));
    }
    return wrap;
  }
  async function json(url) {
    const response = await fetch(url, {credentials:"same-origin",headers:{"Accept":"application/json"},cache:"no-store"});
    if (!response.ok) {
      let reason = "";
      try { const body = await response.json(); if (typeof body.detail === "string") reason = body.detail; } catch {}
      throw new Error(reason || "HTTP " + response.status);
    }
    return response.json();
  }
  function fail(message) {error.hidden=false;error.textContent=message;}
  function loading(value) {
    $("refresh").disabled=value;
    priorityFilter.disabled=value || pageData === null;
    priorityOrder.disabled=value || pageData === null;
    $("project-form").querySelector('button[type="submit"]').disabled=value;
    previous.disabled=value || previousOffset === null;
    next.disabled=value || nextOffset === null;
  }
  function invalidateThread() {
    // A response belongs to the view and selection that requested it.
    threadGeneration++;
    $("discussion").hidden=true;
  }
  async function openThread(number, href) {
    invalidateThread();
    const generation=threadGeneration;
    error.hidden=true;status.textContent="Загрузка обсуждения…";
    try {
      const data = await json("/api/coordination/thread?"+new URLSearchParams({project,issue_number:String(number)}));
      if (generation !== threadGeneration) return;
      const thread = data.thread;
      $("thread-title").textContent=thread.title || ("Issue #"+number);
      $("thread-priority").replaceChildren(priorityView(thread));
      const list=$("thread-history");list.replaceChildren();
      for (const item of thread.history || []) {
        const entry=text("div","","entry");
        entry.append(text("div",(item.author || "Gitea")+" · "+(item.state || "комментарий")+" · "+(item.created_at || ""),"meta"));
        entry.append(text("div",item.body || ""));
        list.append(entry);
      }
      if (!list.children.length) list.append(text("div","Комментариев пока нет.","empty"));
      const link=$("gitea-link"), valid=safeIssueUrl(href || thread.url);
      link.hidden=!valid;if(valid)link.href=valid;else link.removeAttribute("href");
      $("discussion").hidden=false;$("discussion").scrollIntoView({behavior:"smooth",block:"start"});
      status.textContent="";
    } catch (e) {
      if (generation !== threadGeneration) return;
      status.textContent="";fail("Не удалось открыть обсуждение: "+e.message);
    }
  }
  function priorityMatches(card, filter) {
    if (filter === "all") return true;
    const priority=confirmedPriority(card);
    if (levels.includes(filter)) return priority === filter;
    const unassigned=card.priority_state === "unassigned" && card.labels_complete === true;
    if (filter === "unassigned") return unassigned;
    if (filter === "legacy") return unassigned && card.legacy_title_only_p0 === true;
    return filter === "uncertain" && priority === null && !unassigned;
  }
  function priorityRank(card) {
    const rank=levels.indexOf(confirmedPriority(card));
    return rank < 0 ? levels.length : rank;
  }
  function draw(data) {
    columns.replaceChildren();origin=data.source_origin;
    offset=data.offset;
    previousOffset=data.previous_offset;
    nextOffset=data.next_offset;
    pageInfo.textContent=data.page_scan_count
      ? "Позиции выборки Gitea: "+(offset+1)+"–"+(offset+data.page_scan_count)
      : "На этой странице обращений нет";
    let shown=0, total=0;
    const filter=priorityFilter.value, order=priorityOrder.value;
    for (const col of data.columns || []) {
      const allCards=col.cards || [];
      const visible=allCards.filter(card=>priorityMatches(card,filter));
      if (order === "priority") visible.sort((a,b)=>priorityRank(a)-priorityRank(b));
      shown+=visible.length;total+=allCards.length;
      const section=text("section","","column");
      const header=text("div","","column-header");
      header.append(text("span",names[col.state] || col.label || col.state),text("span",filter === "all" ? (col.count || 0) : visible.length+"/"+allCards.length,"count"));
      section.append(header);
      const list=text("div","","cards");
      for (const card of visible) {
        const btn=text("button","","card");btn.type="button";
        btn.append(text("span",card.title || "Issue #"+card.number,"card-title"));
        btn.append(priorityView(card));
        btn.append(text("span","#"+card.number+" · "+(card.source_project || "неизвестный проект"),"meta"));
        if (card.gitea_issue_state === "closed") {
          btn.classList.add("closed");
          btn.append(text("span","Закрыт в Gitea","issue-closed"));
        }
        btn.addEventListener("click",()=>openThread(card.number,card.url));list.append(btn);
      }
      if (!list.children.length) list.append(text("div",filter === "all" ? "Нет обращений" : "Нет совпадений на странице","empty"));
      section.append(list);columns.append(section);
    }
    $("priority-count").textContent="На странице: "+shown+" из "+total;
    partial.hidden=!data.truncated;
    status.textContent=String(data.count || 0)+" обращений"+(data.truncated?" · частичная выборка":"");
  }
  async function load(targetOffset=offset) {
    pageData=null;columns.replaceChildren();$("priority-count").textContent="";
    invalidateThread();error.hidden=true;loading(true);status.textContent="Чтение Gitea…";
    project=$("project").value.trim();
    try {
      const data=await json("/api/coordination/board?"+new URLSearchParams({
        project,limit:"25",offset:String(targetOffset)
      }));
      const urlParams={project};
      if (targetOffset) urlParams.offset=String(targetOffset);
      history.replaceState(null,"","/coordination?"+new URLSearchParams(urlParams));
      pageData=data;
      draw(data);
    } catch(e) {
      pageData=null;columns.replaceChildren();partial.hidden=true;status.textContent="Ошибка";
      pageInfo.textContent="";previousOffset=null;nextOffset=null;fail(e.message);
    } finally {loading(false);}
  }
  $("project-form").addEventListener("submit",(event)=>{event.preventDefault();load(0);});
  $("refresh").addEventListener("click",()=>load(offset));
  previous.addEventListener("click",()=>{if(previousOffset !== null)load(previousOffset);});
  next.addEventListener("click",()=>{if(nextOffset !== null)load(nextOffset);});
  for (const control of [priorityFilter,priorityOrder]) control.addEventListener("change",()=>{
    if (pageData !== null) { invalidateThread();draw(pageData); }
  });
  $("close-thread").addEventListener("click",invalidateThread);
  load(offset);
})();
