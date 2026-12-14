(() => {
  const form = byId("research-form");
  const digest = byId("digest-form");
  document.addEventListener("admin-ready", async () => {
    try {
      const data = await request("/api/admin/research");
      if (!form.dataset.loaded) {
        fillForm(form,data.policy);
        form.dataset.loaded = "1";
      }
      byId("research-error").textContent = data.error?.error || "";
      const report = await request("/api/admin/digest");
      if (!digest.dataset.loaded) {
        fillForm(digest,report.config);
        digest.dataset.loaded = "1";
      }
      byId("digest-status").textContent = report.error || (report.last ? "已发送 "+report.last : "尚未发送");
    } catch (e) { announce(e.message,"error"); }
  });
  bindSubmit(form,async () => {
    await mutate("/api/admin/research",{method:"PUT",body:formValues(form)});
    announce("复盘配置已保存。");
  });
  bindSubmit(digest,async () => {
    delete digest.dataset.loaded;
    await mutate("/api/admin/digest",{method:"PUT",body:formValues(digest)});
    announce("财经日报已保存。");
  });
})();
