(() => {
  const panel=byId("model-usage"), form=byId("rate-form");
  const names={summary:"视频总结",asr:"转写",research:"观点",digest:"财经日报",test:"连通性测试"};
  let rates=[];
  async function load() {
    if (!panel.open) return;
    try {
      const data=await request("/api/admin/usage");
      rates=data.rates;
      const list=byId("usage-list");
      list.replaceChildren();
      const models=new Set(rates.map(r=>r.model));
      for (const row of data.rows) {
        models.add(row.model);
        const card=element("div",null,"metric");
        const cost=row.cost==null?"费用未知":"估算 "+row.cost+" 元";
        card.append(element("b",row.model+" · "+names[row.stage]+" · "+cost),
          element("p",row.calls+" 次 · 输入 "+row.tokens_in+" / 输出 "+row.tokens_out+" Token · "+
          row.missing+" 次无 Token 数据 · 音频 "+(row.seconds/60).toFixed(2)+" 分钟"));
        list.append(card);
      }
      if (!data.rows.length) list.textContent="本月暂无记录";
      byId("used-models").replaceChildren(...[...models].map(m=>new Option(m,m)));
    } catch (e) { announce(e.message,"error"); }
  }
  form.elements.namedItem("model").addEventListener("change",e=>{
    const model=e.target.value;
    fillForm(form,rates.find(r=>r.model===model)||{model,input:0,output:0,minute:0});
  });
  panel.addEventListener("toggle",load);
  document.addEventListener("admin-ready",load);
  bindSubmit(form,async()=>{
    await mutate("/api/admin/usage",{method:"PUT",body:formValues(form)});
    await load();
    announce("费率已更新。");
  });
})();
