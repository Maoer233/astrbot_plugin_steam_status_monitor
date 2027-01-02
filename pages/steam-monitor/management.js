"use strict";

// Bind per-render controls; keep the page's original draft and submission lock.
function bindMaintenance({byId,panel,queueBatch,renderDraft,playerLabel,groupLabel,prefs}){
  const maintenance="/api/groups/maintenance";
  async function downloadFile(payload,name){
    try{
      const result=await API.post(maintenance,payload);
      if(!result?.file)throw new Error();
      const a=document.createElement("a");
      a.href=URL.createObjectURL(new Blob([JSON.stringify(result.file)],{type:"application/json"}));
      a.download=name+".json";
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),15000);
    }catch{toast("导出失败，请检查文件和管理权限。","error")}
  }
  async function planMaintenance(payload,label){
    if(!panel.isConnected||!allowIndependentAction()||mappingEdit||quickInput())return;
    groupCommit.busy=true;
    try{
      const data=await API.post(maintenance,payload);
      if(!panel.isConnected)return;
      if(data.error||data.status==="error")throw new Error();
      if(payload.kind==="upload"){
        if(!data.backup?.id)throw new Error();
        toast("快照已导入，请刷新备份列表再预览恢复。");
        return;
      }
      if(!Array.isArray(data.lines)||(data.lines.length&&!data.token))throw new Error();
      if(!data.lines.length){toast("没有可自动处理的变更");return}
      if(hasDraft()||quickInput()||mappingEdit)return;
      queueBatch({kind:"maintenance",expected:data.expected,label,lines:data.lines,
        request:{path:maintenance,payload:{...payload,token:data.token,confirmed:true}}},"请在 3 分钟内核对并提交。");
    }catch{toast("检查失败，请确认文件格式、完整性和管理权限。","error")}
    finally{groupCommit.busy=false;if(panel.isConnected)renderDraft()}
  }
  byId("repair-plan").onclick=()=>planMaintenance({kind:"repair"},"清理重复、孤立分发及补齐唯一会话");
  byId("export-settings").onclick=()=>downloadFile({kind:"export"},"steam-settings");
  byId("backup-upload").onclick=async()=>{
    const file=byId("backup-file").files?.[0],kind=byId("upload-kind").value;
    if(!file||file.size>8*1024*1024){toast("请选择 8 MB 以内的 JSON 文件","error");return}
    try{
      await planMaintenance({kind,raw:await file.text()},kind==="settings"?"恢复常规配置":"替换通知及榜单订阅");
    }catch{toast("读取文件失败","error")}
  };
  byId("monitor-history").onclick=async()=>{
    const out=byId("history-output");
    if(!out.hidden){out.hidden=true;return}
    try{
      const {history,backup}=await API.post(maintenance,{kind:"history"});
      const states={damaged:"核验异常",disabled:"已关闭",waiting:"等待调度",retry:"快照或清理失败，下分钟重试",failed:"多次失败，请检查健康、权限与磁盘",ok:"完成"};
      const status="自动备份："+(states[backup?.state]||"未知")+" "+(backup?.day||"")+(backup?.attempts?" · 尝试 "+backup.attempts+" 次":"");
      out.textContent=status+(backup?.latest?" · 快照 "+backup.latest:"")+(backup?.reason?" · "+backup.reason:"")+"\n"+(history.map(item=>new Date(item.at*1000).toLocaleString()+" · "+item.action).join("\n")||"本次运行暂无变更");
      out.hidden=false;
    }catch{toast("读取操作记录失败","error")}
  };

  async function inspectPlayer(p,button){
    button.disabled=true;
    const stamp=t=>t?new Date(t*1000).toLocaleString():"—";
    try{
      const info=await API.get("/api/poll/player?steamid="+encodeURIComponent(p.sid));
      if(!button.isConnected)return;
      const s=info.stats;
      const lines=[playerLabel(p)+" · 主群 "+groupLabel(info.primary)+(info.running?"":"（未运行）"),
        "最近成功 "+stamp(s.success)+" · 下次到期 "+stamp(info.due),
        (s.schedule||"暂无间隔记录")+" · 连续失败 "+(s.failures||0)+" "+(s.reason||""),
        "游戏会话 "+(info.game||"无")+" · 退出确认期限 "+stamp(info.exit_deadline)];
      for(const [gid,policies] of Object.entries(info.policies)){
        const names={global:"全局",group:"群",player:"玩家"};
        const rules=Object.entries(policies).map(([kind,item])=>prefs.kinds[kind]+"："+(item.eligible===false?"群停用或会话无效":!item.enabled?"关":item.allowed?"开":"静默")+"（"+names[item.source]+"）");
        lines.push(groupLabel(gid)+" · "+rules.join(" "));
      }
      const ready=info.running&&!info.wait;
      if(!ready){toast(info.wait?"刷新冷却 "+info.wait+" 秒":"未运行","error");await pageConfirm(lines.join("\n"));return}
      if(await pageConfirm([...lines,"立即仅刷新该玩家？与全局手动刷新共享 60 秒冷却。"].join("\n"))&&button.isConnected){
        const result=await API.post("/api/poll/player",{steamid:p.sid});
        toast(result.ok?"已刷新":result.error||"请核对轮询诊断",result.ok?"success":"error");
      }
    }catch{toast("请核对监控范围、Key 状态和冷却时间","error")}
    finally{button.disabled=false}
  }

  return {downloadFile,inspectPlayer};
}

async function renderPush(clean){
  const visit=viewVersion;
  const d=await API.get("/api/push/settings");
  if(visit!==viewVersion||(clean&&!clean()))return;
  const c=document.getElementById("content");
  const savedQuery=clean?document.getElementById("push-search")?.value:"";
  const savedFilter=clean?document.getElementById("push-filter")?.value:"";
  const scroll=c.scrollTop;
  c.innerHTML=`<div class="flex-between"><h2 class="page-title">每日排行榜</h2>
    <button class="btn" onclick="navigateTo('push')">重新读取</button></div>
    ${configStatus()}
    <p class="form-help mb-12">按服务器时间每天发送一次。时间、范围和订阅统一保存。实时上下线通知请到插件设置或群聊管理调整。</p>
    <div class="card mb-20">
      <div class="card-title">排行榜推送时间</div>
      <label class="flex gap-8 mb-12" style="align-items:center">
        <span class="toggle"><input id="push-enabled" type="checkbox"><span class="slider"></span></span>
        自动推送昨日排行榜
      </label>
      <p class="form-help mb-12" id="push-plan"></p>
      <div class="flex gap-8 push-time" style="align-items:center">
        <input id="push-hour" aria-label="排行榜推送小时" class="form-input" type="number" min="0" max="23" step="1" value="${escapeAttr(d.rank_push_hour)}" style="width:80px"><span>时</span>
        <input id="push-min" aria-label="排行榜推送分钟" class="form-input" type="number" min="0" max="59" step="1" value="${escapeAttr(d.rank_push_minute)}" style="width:80px"><span>分</span>
        <span>服务器本地时间</span>
      </div>
    </div>
    <div class="card mb-20"><div class="card-title">榜单内容范围</div><select id="push-rank-scope" class="form-input" style="max-width:360px"><option value="group" ${d.rank_push_all?"":"selected"}>每个群独立统计本群玩家</option><option value="global" ${d.rank_push_all?"selected":""}>所有目标群共享全局榜单</option></select><p class="permission-help" style="margin-top:8px">默认使用分群榜单；只有显式选择全局模式时，目标群才会收到同一张总榜。</p></div>
    <div class="card"><div class="card-title">接收每日榜单的群聊</div><div class="relation-tools">
      <input class="form-input" id="push-search" placeholder="搜索群名或群号" aria-label="搜索订阅群">
      <select class="form-input" id="push-filter" aria-label="按订阅状态筛选"><option value="">全部群聊</option><option value="on">已订阅</option><option value="off">未订阅</option><option value="stale">待核对</option></select>
      <button class="btn btn-sm" id="push-enable">订阅匹配群</button>
      <button class="btn btn-sm" id="push-disable">取消匹配群订阅</button>
    </div>${listPager("push")}<p id="push-count" class="form-help"></p><div id="push-group-list"></div></div>
    <div class="save-strip"><span role="status" id="push-status"></span><button class="btn btn-primary" onclick="updPush()">保存排行榜设置</button></div>`;
  const allG=d.all_groups||[],pushG=new Set(d.rank_push_groups||[]),stale=new Set(d.orphan_groups||[]);
  const subscriptions=document.getElementById("push-group-list"),search=document.getElementById("push-search");
  let names={},matched=[];
  const filter=document.getElementById("push-filter");
  const status=document.getElementById("push-status");
  const hour=document.getElementById("push-hour"),minute=document.getElementById("push-min");
  const scopeField=document.getElementById("push-rank-scope");
  scopeField.value=d.rank_push_all?"global":"group";
  const automatic=document.getElementById("push-enabled");
  automatic.checked=d.rank_push_enabled!==false;
  if(savedQuery)search.value=savedQuery;
  if(savedFilter)filter.value=savedFilter;
  const original=new Set(pushG);
  const changes=()=>({
    add:[...pushG].filter(id=>!original.has(id)),
    remove:[...original].filter(id=>!pushG.has(id)),
    scope:(scopeField.value==="global")!==!!d.rank_push_all
  });
  function summary(){
    const {add,remove,scope}=changes();
    const time=hour.valueAsNumber!==d.rank_push_hour||minute.valueAsNumber!==d.rank_push_minute;
    const changed=automatic.checked!==(d.rank_push_enabled!==false);
    const at=rankClock({rank_push_hour:hour.value,rank_push_minute:minute.value});
    document.getElementById("push-plan").textContent=!automatic.checked?"已选择暂停自动推送，保存后保留订阅和时间。":
      !pushG.size?"尚无接收群，请先在下方订阅。":`计划每天 ${at} 推送到 ${pushG.size} 个订阅群，实际发送遵循静默及通知偏好。`;
    status.textContent=[changed?"自动推送":"",time?"时间":"",scope?"范围":"",add.length?"订阅 "+add.length+" 群":"",remove.length?"取消 "+remove.length+" 群":""].filter(Boolean).join(" · ")||"无待保存修改";
    return !!(changed||time||scope||add.length||remove.length);
  }
  automatic.onchange=hour.oninput=minute.oninput=scopeField.onchange=summary;
  formChanged=summary;
  watchConfig("push",d,renderPush);
  function showSubscriptions(){
    const q=search.value.trim().toLowerCase();
    matched=allG.filter(id=>!filter.value||(filter.value==="stale"?stale.has(id):pushG.has(id)===(filter.value==="on")))
      .filter(gid=>[gid,names[gid]].some(v=>String(v||"").toLowerCase().includes(q)))
      .sort((a,b)=>groupCollator.compare(names[a]||a,names[b]||b)||groupCollator.compare(a,b));
    document.getElementById("push-count").textContent=`已订阅 ${pushG.size} 群 · 匹配 ${matched.length} / ${allG.length} · 批量操作包含所有匹配页`;
    summary();
    subscriptions.innerHTML=pushWindow.rows(matched).map(gid=>`<div class="form-group"><label class="flex gap-8"><input type="checkbox" ${pushG.has(gid)?"checked":""} ${stale.has(gid)&&!original.has(gid)?"disabled":""} onchange="togGroup(${jsArg(gid)},this.checked)"><span>群${escapeHtml(gid)} ${escapeHtml(names[gid]||"")}${stale.has(gid)?" · 仅剩订阅，建议核对":""}</span></label></div>`).join("");
    if(!matched.length)subscriptions.textContent=allG.length?"没有匹配的群聊":"请先到群聊管理添加监控。";
  }
  const pushWindow=listWindow(id=>document.getElementById(id),"push",subscriptions,showSubscriptions);
  search.oninput=filter.onchange=()=>{pushWindow.reset();showSubscriptions()};
  showSubscriptions();
  API.get("/api/groups/names").then(result=>{
    if(!subscriptions.isConnected)return;
    names=result.group_names||{};
    showSubscriptions();
  }).catch(()=>{});
  async function batchSubscribe(on){
    const ids=matched.filter(gid=>pushG.has(gid)!==on&&(!on||!stale.has(gid)||original.has(gid)));
    if(formBusy||!ids.length)return;
    if(await pageConfirm((on?"待订阅":"待取消订阅")+"以下 "+ids.length+" 个群？保存后生效。\n"+ids.join("、"))&&subscriptions.isConnected){
      for(const id of ids)on?pushG.add(id):pushG.delete(id);
      showSubscriptions();
    }
  }
  document.getElementById("push-enable").onclick=()=>batchSubscribe(true);
  document.getElementById("push-disable").onclick=()=>batchSubscribe(false);
  window.togGroup=(gid,on)=>{
    if(formBusy)return;
    on?pushG.add(gid):pushG.delete(gid);
    showSubscriptions();
  };
  // Separate stores. Only acknowledge verified steps, never replay a successful step.
  window.updPush=()=>saveForm(async()=>{
    const h=hour.valueAsNumber,m=minute.valueAsNumber;
    if(!Number.isInteger(h)||!Number.isInteger(m)||!hour.checkValidity()||!minute.checkValidity()){
      toast("小时应为 0–23 的整数，分钟应为 0–59 的整数","error");return;
    }
    const {add,remove,scope}=changes();
    const patch={};
    if(automatic.checked!==(d.rank_push_enabled!==false))patch.rank_push_enabled=automatic.checked;
    if(h!==d.rank_push_hour)patch.rank_push_hour=h;
    if(m!==d.rank_push_minute)patch.rank_push_minute=m;
    if(!summary()){toast("没有改动");return}
    const verified=[];
    async function update(path,payload){
      const result=await API.post("/api/push/"+path,versioned(d.config_revision,payload));
      if(!result?.ok)throw new Error(result?.error||result?.message||"保存失败");
      if(result.config_revision)d.config_revision=result.config_revision;
      return result;
    }
    try{
      if(Object.keys(patch).length){
        const result=await update("update",patch);
        d.rank_push_enabled=result.rank_push_enabled??patch.rank_push_enabled??d.rank_push_enabled;
        d.rank_push_hour=result.rank_push_hour??h;
        d.rank_push_minute=result.rank_push_minute??m;
        if(hour.valueAsNumber===h)hour.value=d.rank_push_hour;
        if(minute.valueAsNumber===m)minute.value=d.rank_push_minute;
        verified.push("推送计划");
      }
      for(const [path,ids] of [["groups/remove",remove],["rank-scope",scope],["groups/add",add]]){
        const mode=path==="rank-scope";
        if(!(mode?scope:ids.length))continue;
        await update(path,mode?{scope:scopeField.value}:{group_ids:ids});
        const current=await API.get("/api/push/settings");
        const on=path==="groups/add";
        if(d.config_revision&&current.config_revision!==d.config_revision)throw new Error("配置已更新，请重新读取核对");
        if(mode?current.rank_push_all!==(scopeField.value==="global"):
          !Array.isArray(current.rank_push_groups)||ids.some(id=>current.rank_push_groups.includes(id)!==on))
          throw new Error("回读不一致");
        if(mode)d.rank_push_all=current.rank_push_all;
        else for(const id of ids)on?original.add(id):original.delete(id);
        verified.push(mode?"范围":on?"新增订阅":"取消订阅");
      }
      toast("已保存排行榜设置");
    }catch(error){
      toast((verified.length?"已保存："+verified.join("、")+"。":"")+error.message+"，请核对剩余修改","error");
    }finally{showSubscriptions()}
  });
  if(clean)c.scrollTop=scroll;
}

// Only rows on screen are windowed. Batch actions always receive the entire filtered list.
// Display order only: never sort the selection Map, draft or succession list.
const groupCollator=new Intl.Collator("zh-CN",{numeric:true,sensitivity:"base"});
function orderedDirectory(directory,groups,mode){
  const compare=groupCollator.compare;
  function priority(g){
    const monitored=Boolean(groups[g.id]?.length);
    if(mode==="active")return Number(!monitored);
    if(mode==="new")return Number(monitored);
    return 0;
  }
  return directory.slice().sort((a,b)=>
    Number(!!a.conflict)-Number(!!b.conflict)||priority(a)-priority(b)||
    (mode==="id"?0:compare(a.name||a.id,b.name||b.id))||
    compare(a.id,b.id)||compare(a.platform||"",b.platform||""));
}

// Stable partition: a complete ID or exact name should not hide on a later page.
function searchMatches(rows,query,fields){
  const term=query.trim().toLowerCase();
  if(!term)return rows;
  const exact=[],partial=[];
  for(const row of rows){
    const values=fields(row).map(value=>String(value??"").toLowerCase());
    if(values.includes(term))exact.push(row);
    else if(values.some(value=>value.includes(term)))partial.push(row);
  }
  return exact.concat(partial);
}

function listPager(prefix){
  return `<div id="${prefix}-pager" class="relation-tools" hidden>
  <button id="${prefix}-prev" class="btn btn-sm">上一页</button><span id="${prefix}-page"></span>
  <button id="${prefix}-next" class="btn btn-sm">下一页</button>
</div>`;
}

function listWindow(byId,prefix,list,render,size=150){
  const node=id=>byId(prefix+"-"+id);
  let page=0;
  function move(step){
    page+=step;
    list.scrollTop=0;
    render();
  }
  node("prev").onclick=()=>move(-1);
  node("next").onclick=()=>move(1);
  return {
    reset(){page=0;list.scrollTop=0},
    rows(items){
      const pages=Math.max(1,Math.ceil(items.length/size));
      page=Math.max(0,Math.min(pages-1,page));
      node("pager").hidden=pages===1;
      node("prev").disabled=!page;
      node("next").disabled=page+1>=pages;
      node("page").textContent=(page+1)+" / "+pages+(["monitor","joined","routes","push"].includes(prefix)?" · 全选覆盖所有匹配页":"");
      return items.slice(page*size,(page+1)*size);
    }
  };
}

// 只索引编辑范围内已有的关系与草稿，不枚举所有玩家和群的组合。
function indexCandidates(ids,groups,players,pending){
  const index=new Map();
  const sessions=new Map(groups.filter(g=>!g.blocked).map(g=>[g.id,g.session]));
  function entry(id){
    if(!index.has(id))index.set(id,{
      existing:0,covered:new Set(),locked:new Set(),active:new Set(),edited:new Set(),
    });
    return index.get(id);
  }
  for(const sid of ids){
    const p=players.get(sid), change=pending.get(sid);
    const removed=change&&new Set(change.removed);
    for(const id of [p.primary,...p.routes]){
      if(!id)continue;
      const item=entry(id);
      if(item.covered.has(sid))continue;
      item.existing++;
      // 明确移除的原分发仍计为已覆盖，批量补齐不覆盖移除意图。
      item.covered.add(sid);
      if(id===p.primary||id===change?.preferred)item.locked.add(sid);
      else if(removed?.has(id))item.edited.add(sid);
      else item.active.add(sid);
    }
  }
  for(const sid of ids){
    const change=pending.get(sid);
    if(!change)continue;
    if(change.preferred)entry(change.preferred).locked.add(sid);
    for(const g of change.added){
      const item=entry(g.id);
      if(item.covered.has(sid))continue;
      item.covered.add(sid);
      // 同号群只在草稿锁定的会话上显示新增，目录外不推断会话。
      if(item.locked.has(sid)||sessions.get(g.id)!==g.session)continue;
      item.active.add(sid);
      item.edited.add(sid);
    }
  }
  return index;
}


// Keep the old response shape for SDKs/servers without compact snapshots.
// Dense fan-out needs at most two display objects per SteamID.
function expandGroupSnapshot(data){
  if(!data?.format)return data?.groups;
  if(data.format!=="groups-v1"||!data.groups||Array.isArray(data.groups)||typeof data.groups!=="object"||
     !data.players||Array.isArray(data.players)||typeof data.players!=="object")throw new Error("监控快照格式异常");
  const groups=Object.create(null),primary=new Map(),routes=new Map();
  for(const [gid,rows] of Object.entries(data.groups)){
    if(!Array.isArray(rows))throw new Error("监控群数据不完整");
    groups[gid]=rows.map(row=>{
      if(!Array.isArray(row)||row.length!==2)throw new Error("监控关系不完整");
      const [sid,pushed]=row, profile=data.players[sid];
      if(typeof sid!=="string"||typeof pushed!=="boolean"||profile?.sid!==sid)throw new Error("玩家数据不完整");
      const cache=pushed?routes:primary;
      if(!cache.has(sid))cache.set(sid,{...profile,is_push_group:pushed});
      return cache.get(sid);
    });
  }
  return groups;
}

async function verifyMaintenance({kind,raw,expected}){
  const result=await API.post("/api/groups/maintenance",{kind,raw,target_digest:expected,verify_only:true});
  if(typeof result?.matches!=="boolean")throw new Error("维护结果未确认，请重新读取，勿重复提交");
  return result.matches;
}
