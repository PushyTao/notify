"use strict";

(() => {
  const path = "/api/admin/failover";
  const form = byId("summary-backups");
  const priorities = byId("summary-priorities");
  const submit = form.querySelector('[type="submit"]');
  const whisper = byId("whisper-backup");
  const saveWhisper = whisper.querySelector('[type="submit"]');
  let generation = 0;

  async function refreshPolicy() {
    const ticket = ++generation;
    submit.disabled = true;
    saveWhisper.disabled = true;
    const data = await request(path);
    if (ticket !== generation) return;
    form.elements.enabled.checked = data.summary.enabled;
    fillForm(whisper, data.whisper);
    priorities.replaceChildren();
    for (const model of state.models.filter(m => !m.enabled)) {
      const field = element("label", null, "form-field");
      const input = element("input");
      input.type = "number";
      input.min = "1";
      input.placeholder = "不使用";
      input.dataset.id = model.id;
      input.value = data.summary.model_ids.indexOf(model.id) + 1 || "";
      field.append(element("span", `${model.name} · ${model.model_id} 的优先级`), input,
        element("span", model.base_url, "hint"));
      priorities.append(field);
    }
    if (!priorities.children.length) priorities.append(element("p", "请先添加其他模型作为备用。", "hint"));
    renderList("model-attempts", data.attempts, "暂无调用记录。", row => {
      const status = row.success ? "complete" : "failed";
      const role = row.fallback ? "备用" : "主用";
      const stage = row.stage === "asr" ? "转写" : "总结";
      const entry = item(`视频 #${row.video_id} · ${stage} · ${role} · ${row.model_name} (${row.model_id})`,
        [displayTime(row.created_at)], { status, error: row.error }).entry;
      if (row.requests?.length) {
        const info = entry.querySelector(".item-data");
        const reasons = {stop:"正常结束", length:"长度截断", content_filter:"内容过滤",
          repetition_truncation:"重复截断", tool_calls:"工具调用", other:"其他"};
        const lines = row.requests.map((r, index) => {
          const reason = r.reason ? `${reasons[r.reason]} (${r.reason})` : "未提供停止原因";
          const thinking = r.reasoning == null ? "" : `，其中思考 ${r.reasoning}`;
          return `第 ${index+1} 次 · ${reason} · 输入 ${r.input ?? "—"} / 输出 ${r.output ?? "—"} Token${thinking}`;
        });
        if (lines.length === 1) info.append(element("p", lines[0], "muted"));
        else {
          const details = element("details");
          details.append(element("summary", `查看 ${lines.length} 次响应的停止原因和 Token 用量`));
          for (const line of lines) details.append(element("p", line, "muted"));
          info.append(details);
        }
      }
      return entry;
    });
    submit.disabled = false;
    saveWhisper.disabled = false;
  }

  function refresh() {
    refreshPolicy().catch(error => announce(error.message, "error"));
  }
  document.addEventListener("admin-ready", refresh);
  if (state) refresh();

  bindSubmit(whisper, async () => {
    const body = formValues(whisper);
    if (body.enabled && !window.confirm(`确认使用本地 Whisper ${body.model} 作为备用转写？首次运行可能下载模型。`)) return;
    await mutate(path + "/whisper", { method: "PUT", body });
    await reloadAfterChange("已保存备用转写配置。");
  });

  bindSubmit(form, async () => {
    const inputs = [...priorities.querySelectorAll("input")].filter(input => input.value);
    if (new Set(inputs.map(i => i.valueAsNumber)).size !== inputs.length) {
      throw new Error("备用模型的优先级不能相同。");
    }
    const models = inputs.sort((a, b) => a.valueAsNumber - b.valueAsNumber).map(input => {
      const { id, model_id, base_url } = state.models.find(m => m.id === Number(input.dataset.id));
      return { id, model_id, base_url };
    });
    const enabled = form.elements.enabled.checked;
    if (enabled && !models.length) throw new Error("请为至少一个备用模型填写优先级。");
    const list = models.map(m => `${m.model_id} · ${m.base_url}`).join("\n");
    if (enabled && !window.confirm(`主模型失败后，以下服务将依次收到转写和提示词，可能产生额外费用。确定开启？\n${list}`)) return;
    await mutate(path + "/summary", { method: "PUT", body: { enabled, models } });
    await reloadAfterChange("已保存总结模型切换配置。");
  });
})();
