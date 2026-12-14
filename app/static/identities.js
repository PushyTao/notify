(() => {
  const form = byId("identity-form");
  const status = byId("identity-status");
  const url = "/api/admin/identities";
  const date = (value) => value == null ? "未知" :
    new Date(value * 1000).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false });

  async function refresh() {
    const data = await request(url);
    if (!form.dataset.loaded) {
      fillForm(form, data);
      form.dataset.loaded = "1";
    }
    status.replaceChildren();
    if (!data.enabled) status.textContent = "身份检查未启用。";
    else if (!data.rows.length) status.textContent = "等待监控服务检查。";
    for (const row of data.rows) {
      status.append(element("p", `${row.label} · ${row.id} · ${row.status || "等待检查"}`));
      status.append(element("p", `到期 ${date(row.expires_at)} · 最近使用 ${date(row.last_used_at)} · 最近检查 ${date(row.checked_at)}（北京时间）`, "hint"));
    }
  }

  document.addEventListener("admin-ready", () => refresh().catch((e) => announce(e.message, "error")));
  bindSubmit(form, async () => {
    await mutate(url, {method: "PUT", body: formValues(form)});
    await refresh();
    announce("已保存身份检查。");
  });
})();
