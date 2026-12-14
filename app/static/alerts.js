(() => {
  const form=byId("alert-form");
  document.addEventListener("admin-ready", async () => {
    try {
      if (!form.dataset.loaded) {
        fillForm(form, await request("/api/admin/alerts"));
        form.dataset.loaded = "1";
      }
      const data=await request("/api/admin/monitor");
      byId("alert-status").textContent = !data.fresh ? "未收到监控心跳，请确认 monitor 服务已启动" :
        data.mail_error ? "告警邮件发送失败，请检查 SMTP" :
        Object.values(data.issues || {}).join(" · ") || "监控正常";
    } catch(e) { announce(e.message,"error"); }
  });
  bindSubmit(form, async () => {
    await mutate("/api/admin/alerts",{method:"PUT",body:formValues(form)});
    announce("已保存告警配置。");
  });
})();
