(() => {
  const log=byId("audit-log");
  async function load() {
    if (!log.open) return;
    try {
      const rows=await request("/api/admin/audit");
      const list=byId("audit-list");
      list.replaceChildren();
      for (const row of rows) {
        list.append(element("p", [displayTime(row.at),row.method,row.route,row.target,row.status].filter(Boolean).join(" · "),"hint"));
      }
      if (!rows.length) list.textContent="暂无操作记录。";
    } catch(e) { announce(e.message,"error"); }
  }
  log.addEventListener("toggle",load);
  document.addEventListener("admin-ready",load);
})();
