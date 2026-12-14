"use strict";

(() => {
  const form = byId("replay-form");
  const resend = byId("resend-form");
  const history = byId("history-export");
  history.elements.start.addEventListener("change", () => {
    history.elements.end.min = history.elements.start.value;
  });
  const path = "/api/admin/replays";
  const date = new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" });

  function setRange(days) {
    const today = Date.now();
    const { start, end } = form.elements;
    start.max = end.max = end.value = date.format(today);
    start.value = date.format(today - (days - 1) * 86400000);
  }
  for (const button of form.querySelectorAll("[data-days]")) {
    button.addEventListener("click", () => setRange(Number(button.dataset.days)));
  }
  setRange(1);

  function choices(select, rows, label) {
    const previous = select.value;
    select.replaceChildren(new Option(rows.length ? "请选择" : "暂无可选项", ""));
    for (const row of rows) select.add(new Option(label(row), row.id));
    if (rows.some(row => String(row.id) === previous)) select.value = previous;
  }

  let generation = 0;
  async function reports() {
    const ticket = ++generation;
    const jobs = await request(path);
    if (ticket !== generation) return;
    renderList("replay-reports", jobs, "还没有补抓记录。", job => {
      const info = [`#${job.id} · ${displayTime(job.created_at)} · ${job.notify ? "同时通知订阅者" : "仅前台"}`];
      if (job.status === "complete") {
        const waiting = job.added - job.completed - job.failed;
        const pending = job.mail_total - job.mail_sent - job.mail_failed - job.mail_cancelled;
        info.push(`发现 ${job.added + job.skipped} 条，新增 ${job.added} 条，跳过已有 ${job.skipped} 条`,
          `视频已完成 ${job.completed} 条，待处理 ${waiting} 条，失败 ${job.failed} 条`,
          `邮件已发 ${job.mail_sent} 封，待发 ${pending} 封，失败 ${job.mail_failed} 封，取消 ${job.mail_cancelled} 封`);
      }
      const status = job.status === "complete" ? "采集完成" : job.status;
      return item(`${job.name} · ${job.start} 至 ${job.end}`, info, { status, error: job.error }).entry;
    });
  }

  function refreshReplay() {
    choices(history.elements.author_id, state.authors, a => `${a.name} (#${a.id})`);
    history.elements.author_id.options[0].text = "全部博主";
    choices(form.elements.author_id, state.authors.filter(a => a.enabled), a => `${a.name} (#${a.id})`);
    choices(resend.elements.subscriber_id, state.subscribers.filter(s => s.enabled), s => s.email);
    reports().catch(error => announce(error.message, "error"));
  }
  document.addEventListener("admin-ready", refreshReplay);
  if (state) refreshReplay();
  const refreshReports = byId("refresh-replays");
  refreshReports.addEventListener("click", () => run(refreshReports, reports));

  bindSubmit(form, async () => {
    const body = formValues(form);
    body.author_id = Number(body.author_id);
    const author = form.elements.author_id.selectedOptions[0].text;
    if (body.notify && !window.confirm(`确定补抓「${author}」${body.start} 至 ${body.end} 的作品，并向匹配的订阅者发送新增视频通知？`)) return;
    const job = await mutate(path, { body });
    form.elements.notify.checked = false;
    await reloadAfterChange(`已提交补抓任务 #${job.id}，请刷新报告查看进度。`);
  });

  bindSubmit(resend, async () => {
    const id = resend.elements.video_id.valueAsNumber;
    const sub = state.subscribers.find(s => s.id === Number(resend.elements.subscriber_id.value));
    if (!sub?.enabled) throw new Error("请选择启用的收件人。");
    const video = await request(`${path}/videos/${id}`);
    if (sub.author_ids.length && !sub.author_ids.includes(video.author_id)) {
      throw new Error("该收件人未订阅此博主。");
    }
    if (!window.confirm(`确定给 ${sub.email} 补发以下视频的邮件？\n#${video.id} · ${video.author_name} · ${displayTime(video.published_at)}\n${video.title}\n已经收到过的邮件也会再次发送。`)) return;
    await mutate(`${path}/resend`, {
      body: { video_id: video.id, subscriber_id: sub.id, email: sub.email, confirm: true },
    });
    resend.reset();
    await reloadAfterChange("已加入单封邮件补发队列。");
  });
})();
