const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
test('所有后台扩展完成注册后才进行首次刷新',()=>{
  const admin=fs.readFileSync('app/static/admin.js','utf8');
  assert.match(admin,/addEventListener\("DOMContentLoaded", refresh/);
});
test('管理员可以区分队列空闲、待处理与监控中断',async()=>{
  let ready;
  const nodes = {};
  const byId = id=>nodes[id]??={dataset:{},replaceChildren(...items){this.items=items}};
  let current={fresh:true,at:2000,values:{queue:0,queued:163,oldest:1700,redis:true},today:{sent:4}};
  vm.runInNewContext(fs.readFileSync('app/static/alerts.js','utf8'),{
    byId,document:{addEventListener(_,fn){ready=fn}},request:async()=>current,
    fillForm(){},bindSubmit(){},displayTime:String,announce:assert.fail,
    element:(tag,text)=>({text,append(...items){ this.items=items }})
  });
  await ready();
  const result=JSON.stringify(nodes['monitor-values']);
  assert.match(result,/Redis 队列.*"text":0/);
  assert.match(result,/DTK 待处理.*163/);
  current={fresh:false};
  await ready();
  assert.match(nodes['monitor-status'].textContent,/心跳/);
});
