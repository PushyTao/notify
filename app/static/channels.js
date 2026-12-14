(() => {
  const form=byId("channel-form"), path="/api/admin/channels";
  async function load() {
    try {
      const cfg=await request(path);
      for (const name of ["wechat","feishu"]) {
        form.elements[name].placeholder=cfg[name]?"已配置，留空保留":"未配置";
      }
    } catch(e) { announce(e.message,"error"); }
  }
  document.addEventListener("admin-ready",load);
  bindSubmit(form, async () => {
    const {wechat,feishu}=formValues(form);
    const clear=["wechat","feishu"].filter(k=>byId("remove-"+k).checked);
    await mutate(path,{method:"PUT",body:{wechat,feishu,clear}});
    form.reset();
    await load();
    announce("告警渠道已保存。");
  });
})();
