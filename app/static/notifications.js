"use strict";

(() => {
  const path = "/api/admin/notifications";
  const options = byId("notify-options");
  const prefs = byId("notify-preferences");
  const selector = prefs.elements.subscriber;
  statuses.grouped = "等待每日汇总";
  let data;
  let generation = 0;

  function fillPreferences() {
    const values = data.subscribers[selector.value] ?? {};
    prefs.elements.content.value = values.content ?? "default";
    prefs.elements.mode.value = values.mode ?? "instant";
    prefs.elements.at.value = values.at ?? "18:00";
    prefs.elements.keywords.value = (values.keywords || []).join("\n");
  }
  selector.addEventListener("change", fillPreferences);
  async function load() {
    const ticket = ++generation;
    const next = await request(path);
    if (ticket !== generation) return;
    data = next;
    fillForm(options, data.global);
    options.elements.keywords.value = data.global.keywords.join("\n");
    const selected = selector.value;
    selector.replaceChildren(new Option("请选择", ""));
    for (const sub of state.subscribers) selector.add(new Option(sub.email, sub.id));
    selector.value = selected;
    fillPreferences();
    for (const form of [options, prefs]) form.querySelector("button").disabled = false;
  }
  const refresh = () => load().catch(error => announce(error.message, "error"));
  document.addEventListener("admin-ready", refresh);
  if (state) refresh();

  for (const form of [options, prefs]) {
    bindSubmit(form, async () => {
      const keywords = [...new Set(form.elements.keywords.value.split("\n").map(s => s.trim()).filter(Boolean))];
      const url = form === options ? path : path + "/" + selector.value;
      const body = { ...formValues(form), keywords };
      delete body.subscriber;
      await mutate(url, { method: "PUT", body });
      await reloadAfterChange("已保存通知设置。");
    });
  }
})();
