(() => {
  const form=byId("alert-form");
  const versions=byId("release-form");
  bindSubmit(versions,async()=>{
    await mutate("/api/admin/version",{method:"PUT",body:formValues(versions)});
    await reloadAfterChange("已保存版本提醒，将在下次巡检生效。");
  });
  document.addEventListener("admin-ready", async () => {
    try {
      if (!form.dataset.loaded) {
        fillForm(form, await request("/api/admin/alerts"));
        form.dataset.loaded = "1";
      }
      const data=await request("/api/admin/monitor");
      const errors=Object.values(data.issues || {});
      if (data.channel_error) errors.push("机器人告警失败，请检查群机器人地址和安全设置");
      if (!data.fresh) errors.unshift("未收到监控心跳，请确认 monitor 服务已启动。以下为上次巡检结果");
      if (data.mail_error) errors.push("告警或日报发送失败，请检查 SMTP");
      const status=errors.join(" · ") || "监控正常";
      byId("alert-status").textContent = byId("monitor-status").textContent = status;
      const v=data.values || {}, t=data.today || {};
      const age=v.oldest ? Math.max(0,Math.floor(data.at-v.oldest))+" 秒" : "—";
      const metrics=[
        ["今日新增", t.found],["今日完成", t.completed],["今日发信", t.sent],
        ["视频采集失败次数",t.collect_error],["媒体下载失败次数",t.download_error],["音频提取失败次数",t.extract_error],
        ["转写失败次数",t.asr_error],["总结失败次数",t.summary_error],["发信失败次数",t.mail_error],
        ["Redis 队列",v.queue],["DTK 待处理",v.queued],["最早已等待",age],
        ["磁盘用量",v.disk==null?"—":v.disk+"%"],["Redis 内存",v.redis_memory==null?"—":v.redis_memory+"%"]
      ];
      byId("monitor-values").replaceChildren(...metrics.map(([name,value])=>{
        const box=element("div",null,"metric");
        box.append(element("p",name,"muted"),element("strong",value??"—"));
        return box;
      }));
      const components=[["redis","Redis"],["persistence","持久化"],["postgres","PostgreSQL"],["dtk","DTK"]];
      const items=components.map(([key,name])=>name+" "+(v[key]==null?"未检测":v[key]?"正常":"异常"));
      for (const row of v.identity?.rows||[]) items.push(row.label+" "+row.status);
      for (const [name,at] of [["巡检",data.at],["最近采集",v.last_poll],["最近备份",v.last_backup]])
        items.push(name+" "+(at?displayTime(at):"—"));
      byId("monitor-detail").textContent=items.join(" · ");
      const policy=await request("/api/admin/version");
      const release=v.release||{};
      fillForm(versions,policy);
      byId("release-status").textContent="当前版本 "+policy.current+(!policy.enabled ? "" :
        release.error ? " · 检查失败，稍后重试" : !release.latest ? " · 等待巡检" :
        (release.update ? " · 可升级到 " : " · 最新数字版本 ")+release.latest);
    } catch(e) { announce(e.message,"error"); }
  });
  bindSubmit(form, async () => {
    await mutate("/api/admin/alerts",{method:"PUT",body:formValues(form)});
    announce("已保存告警配置。");
  });
})();
