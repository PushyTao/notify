(() => {
  const form = byId("research-form");
  document.addEventListener("admin-ready", async () => {
    try {
      const data = await request("/api/admin/research");
      if (!form.dataset.loaded) {
        fillForm(form,data.policy);
        form.dataset.loaded = "1";
      }
      byId("research-error").textContent = data.error?.error || "";
    } catch (e) { announce(e.message,"error"); }
  });
  bindSubmit(form,async () => {
    await mutate("/api/admin/research",{method:"PUT",body:formValues(form)});
    announce("复盘配置已保存。");
  });
})();
