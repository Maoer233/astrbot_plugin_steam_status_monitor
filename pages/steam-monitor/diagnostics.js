// ====== Test ======
const keyEndpoint="/api/test/steam/keys";
const keyHealth={healthy:"正常",unknown:"未检测",degraded:"待恢复",cooling:"冷却中"};
const keyResults={
  ok:"检测成功",rate_limited:"请求受限",auth:"鉴权失败，请检查配置",network:"网络异常",
  http:"服务响应异常",invalid_response:"响应格式异常",
};
let steamTestPending=null;

const pollSources={startup:"启动初始化",scheduled:"定时轮询",manual:"手动刷新"};
const pollOutcomes={success:"成功",partial:"部分失败",failed:"失败",cancelled:"已取消"};
const pollReasons={
  ...keyResults,no_key:"未配置 Key",disabled:"请求已停用",all_cooling:"全部 Key 冷却中",
  key_busy:"Key 正在检测",scope_changed:"监控范围已变化，跳过旧目标",missing_players:"部分玩家未返回",fetch:"状态查询异常",
  process:"状态处理异常",settle:"会话结算或通知异常",cancelled:"操作已取消",
};
const pollCount=n=>Number.isSafeInteger(n)&&n>=0;
const pollTime=n=>Number.isFinite(n)&&n>=0&&n<=8640000000000;
const pollDate=n=>new Date(n*1000).toLocaleString("zh-CN",{hour12:false});
function validPollRound(round){
  const known=(labels,value)=>typeof value==="string"&&Object.hasOwn(labels,value);
  return known(pollSources,round?.source)&&known(pollOutcomes,round.outcome)&&
    pollTime(round.started_at)&&pollTime(round.finished_at)&&
    [round.requested,round.received,round.processing_errors].every(pollCount)&&
    (round.processed==null||(pollCount(round.processed)&&round.processed<=round.received))&&
    round.received<=round.requested&&Array.isArray(round.reasons)&&
    round.reasons.every(reason=>reason!=="ok"&&known(pollReasons,reason));
}

function checkedKeyReport(data){
  const counts=["requests","successes","failures","rate_limits","in_flight","cancelled",
    "consecutive_failures","cooldown_seconds","probe_wait_seconds"];
  if(data?.error||data?.status==="error"||typeof data?.revision!=="string"||
     !/^[0-9a-f]{24}$/.test(data.revision)||typeof data.probe_busy!=="boolean"||
     typeof data.probe_enabled!=="boolean"||!Array.isArray(data.keys)||
     !data.keys.every((row,i)=>row?.number===i+1&&typeof row.health==="string"&&Object.hasOwn(keyHealth,row.health)&&
       typeof row.last_error==="string"&&(!row.last_error||Object.hasOwn(keyResults,row.last_error))&&
       counts.every(field=>Number.isSafeInteger(row[field])&&row[field]>=0)))throw new Error();
  return data;
}

async function renderTest(){
  const c=document.getElementById("content");
  c.innerHTML=`<div class="flex-between mb-12"><h2 class="page-title">运行诊断</h2><button class="btn" onclick="navigateTo('settings')">修改连接设置</button></div>
    <p class="form-help mb-12">没收到通知？先看最近轮询结果，再检查密钥和网络。如仅个别群异常，请在群聊管理检查通知偏好与静默时段。</p>
    <section class="card key-panel" aria-labelledby="poll-title">
      <div class="flex-between"><h3 id="poll-title" class="card-title">轮询诊断</h3>
        <div class="poll-actions"><button id="poll-read" class="btn btn-sm">更新诊断</button>
          <button id="poll-run" class="btn btn-sm btn-primary" disabled>手动刷新玩家状态</button></div></div>
      <dl class="poll-summary">
        <div><dt>上次执行</dt><dd id="poll-last"></dd></div>
        <div><dt>执行结果</dt><dd id="poll-result"></dd></div>
        <div><dt>下次计划检查</dt><dd id="poll-next"></dd></div>
      </dl>
      <p id="poll-reasons"></p><p id="delivery-report"></p>
      <p>更新诊断只读取记录。手动刷新会查询运行中的监控玩家，可能触发结算和通知。所有管理员共享 60 秒间隔。</p>
      <p id="poll-notice" role="status" aria-live="polite"></p>
    </section>
    <section class="card key-panel" aria-labelledby="key-title">
      <div class="flex-between"><h3 id="key-title" class="card-title">Steam API Key 状态</h3>
        <button id="key-batch" class="btn btn-sm">依次检测可用 Key</button>
        <button id="key-refresh" class="btn btn-sm">刷新状态</button></div>
      <p>按当前配置顺序编号，状态查询与检测统计成功率，辅助请求与限流单列。刷新不发送 Steam 请求。</p>
      <p>每次只检测一个 Key，同一 Key 间隔至少 60 秒，全池间隔至少 5 秒。综合测试也会检测首个 Key。</p>
      <p id="key-notice" role="status" aria-live="polite"></p>
      <div id="key-list"></div>
    </section>
    <div class="card mb-20"><div class="flex-between mb-12"><div class="card-title">服务连通性 · Steam API</div><button class="btn btn-sm btn-primary" id="test-steam-start">综合测试 Steam 与 SGDB</button></div>
      <p style="color:var(--text-muted);font-size:12px;margin-bottom:12px">Steam Web API · Steam Store · 横版封面获取</p><div id="test-steam-result" class="test-grid" style="grid-template-columns:repeat(auto-fill,minmax(140px,1fr))"></div></div>
    <div class="card mb-20"><div class="flex-between mb-12"><div class="card-title">SteamGridDB</div></div>
      <p style="color:var(--text-muted);font-size:12px;margin-bottom:12px">API连通性 · 竖版封面获取</p><div id="test-sgdb-result" class="test-grid" style="grid-template-columns:repeat(auto-fill,minmax(140px,1fr))"></div></div>
    <div class="card"><div class="card-title" style="margin-bottom:12px">SteamID查询</div>
      <div class="flex gap-8"><input id="test-sid-input" class="form-input" placeholder="7656119..." style="max-width:280px"><button class="btn btn-primary" onclick="runSidTest()">查询</button></div>
      <div id="test-sid-result" style="margin-top:12px"></div></div>`;
  const get=id=>document.getElementById(id);
  const list=get("key-list"),notice=get("key-notice"),refresh=get("key-refresh");
  const combined=get("test-steam-start");
  const pollRead=get("poll-read"),pollRun=get("poll-run"),pollNotice=get("poll-notice");
  const last=get("poll-last"),result=get("poll-result"),next=get("poll-next"),reasons=get("poll-reasons");
  let poll=null,pollReadyAt=0;
  let busy=false,report=null,rows=[],received=0,timer;
  function updateControls(){
    clearTimeout(timer);
    if(!list.isConnected)return;
    refresh.disabled=busy;
    get("key-batch").disabled=busy||!report?.probe_enabled||!rows.length||report.probe_busy;
    combined.disabled=busy||!!report?.probe_busy;
    const elapsed=Math.floor((performance.now()-received)/1000);
    const wait=Math.max(0,Math.ceil((pollReadyAt-performance.now())/1000));
    const unavailable=!report?.probe_enabled||!rows.length||report.probe_busy||
      rows.every(({row})=>row.cooldown_seconds>elapsed);
    pollRead.disabled=busy;
    pollRun.disabled=busy||!poll||poll.in_progress||poll.next_poll_at===null||unavailable||wait>0;
    pollRun.textContent=wait?wait+" 秒后可刷新":"手动刷新玩家状态";
    let ticking=wait>0;
    for(const {row,health,button} of rows){
      const cooling=Math.max(0,row.cooldown_seconds-elapsed);
      const wait=Math.max(cooling,row.probe_wait_seconds-elapsed,0);
      health.textContent=cooling?"冷却中 · "+cooling+" 秒":row.health==="cooling"?"待恢复":keyHealth[row.health];
      button.disabled=busy||!report.probe_enabled||report.probe_busy||row.in_flight>0||wait>0;
      button.textContent=row.in_flight?"请求中":wait?wait+" 秒后可检测":"检测";
      if(wait)ticking=true;
    }
    // 只更新本地倒计时，不轮询、不自动检测。页面替换后停止。
    if(ticking)timer=setTimeout(updateControls,1000);
  }
  function clearPoll(message){
    poll=null;
    pollReadyAt=0;
    last.textContent=result.textContent=next.textContent="—";
    reasons.textContent="";
    get("delivery-report").textContent="";
    pollNotice.textContent=message;
  }
  async function readPoll(message=""){
    try{
      const data=await API.get("/api/poll/diagnostics");
      if(!list.isConnected)return;
      if(data?.error||data?.status==="error"||data?.ok===false||typeof data?.in_progress!=="boolean"||
         !pollCount(data.wait_seconds)||(data.next_poll_at!==null&&!pollTime(data.next_poll_at))||
         (data.last!==null&&!validPollRound(data.last)))throw data;
      const labels={submitted:"已提交平台（不代表已送达）",blocked:"会话不安全，已拦截",rejected:"平台未匹配，请核对账号",failed:"发送异常，请检查连接和权限"};
      const delivery=data.delivery;
      get("delivery-report").textContent=delivery&&Object.hasOwn(labels,delivery.result)&&pollTime(delivery.at)?
        "最近一次群投递："+pollDate(delivery.at)+" · "+labels[delivery.result]:"本次运行暂无群投递记录";
      poll=data;
      pollReadyAt=performance.now()+data.wait_seconds*1000;
      const round=data.last;
      last.textContent=round?pollSources[round.source]+" · "+pollDate(round.started_at):"暂无执行记录";
      result.textContent=round?pollOutcomes[round.outcome]+" · 返回 "+round.received+"/"+round.requested+" 人"+(round.processed==null?"":" · 实际处理 "+round.processed+" 人"):"—";
      result.dataset.outcome=round?.outcome||"";
      next.textContent=data.next_poll_at===null?"暂无运行中的监控玩家":pollDate(data.next_poll_at);
      reasons.textContent=round?.reasons.length?"原因："+round.reasons.map(r=>pollReasons[r]).join("；"):"";
      pollNotice.textContent=message+(data.in_progress?" 轮询进行中，请稍后更新诊断。":"");
    }catch(error){
      if(!list.isConnected)return;
      const code=Number(error?.statusCode??error?.status);
      clearPoll(message+(code===401||code===403?" 请先登录管理后台。":" 读取轮询记录失败，请更新诊断。"));
    }
  }
  async function manualPoll(){
    let message;
    try{
      const data=await API.post("/api/poll/refresh",{});
      if(data?.error||data?.status==="error"||!validPollRound(data?.result)||data.result.source!=="manual"||
         data.ok!==(data.result.outcome==="success")||!pollCount(data.wait_seconds))throw data;
      message="本次手动刷新："+pollOutcomes[data.result.outcome]+"。";
    }catch(error){
      if(!list.isConnected)return;
      const code=Number(error?.statusCode??error?.status);
      if(code===401||code===403){
        clearPoll("请先登录管理后台，再更新诊断。");
        return;
      }
      message=code===429?"刷新间隔未结束或全部 Key 正在冷却。":
        code===409?"当前状态不允许刷新，请核对轮询和 Key 状态。":"刷新结果未确认，请核对记录，勿重复提交。";
    }
    // 提交后只回读最新计划和 Key 统计；超时也不重发。
    if(list.isConnected)await Promise.all([readPoll(message),readKeys()]);
  }
  function showReport(data,message=""){
    if(!list.isConnected)return;
    const changed=report&&report.revision!==data.revision;
    report=data;
    received=performance.now();
    const info=!data.keys.length?"尚未配置 Steam API Key，请先在设置中保存。":
      !data.probe_enabled?"请求次数上限为零，检测已停用。":
      data.probe_busy?"已有检测进行中，请稍后刷新。":"共 "+data.keys.length+" 个 Key。";
    notice.textContent=[message,changed?"配置已变化，请重新核对序号。":"",info].filter(Boolean).join(" ");
    list.replaceChildren();
    rows=data.keys.map(row=>{
      const item=document.createElement("div"),title=document.createElement("strong");
      const health=document.createElement("span"),stats=document.createElement("div");
      const button=document.createElement("button");
      title.textContent="Key #"+row.number;
      health.className="key-health "+row.health;
      stats.textContent="请求 "+row.requests+" · 成功 "+row.successes+" · 失败 "+row.failures+
        " · 限流 "+row.rate_limits+(row.auxiliary?" · 辅助请求 "+Object.values(row.auxiliary).reduce((a,b)=>a+Number(b),0)+"（限流 "+(row.auxiliary_limits||0)+"）"+(row.auxiliary_error?" · 辅助："+(keyResults[row.auxiliary_error]||"异常"):""):"")+" · 在途 "+row.in_flight+" · 取消 "+row.cancelled+
        " · 连续失败 "+row.consecutive_failures+(row.last_error?" · "+keyResults[row.last_error]:"")+
        " · 成功率 "+(Number.isFinite(row.success_percent)?row.success_percent+"%":"—")+
        " · 平均 "+(Number.isFinite(row.average_ms)?row.average_ms+" ms":"—")+
        " · 最近成功 "+(Number.isFinite(row.last_success_at)?new Date(row.last_success_at*1000).toLocaleString():"—");
      button.className="btn btn-sm btn-primary";
      button.setAttribute("aria-label","检测 Key #"+row.number);
      button.onclick=()=>{
        if(report!==data||button.disabled)return;
        return runTest(()=>probe(row.number),"正在检测 Key #"+row.number+"…");
      };
      item.append(title,health,stats,button);
      list.append(item);
      return {row,health,button};
    });
  }
  async function readKeys(message=""){
    try{
      const data=await API.get(keyEndpoint);
      if(data?.ok===false||data?.error||data?.status==="error")throw data;
      showReport(checkedKeyReport(data),message);
    }catch(error){
      if(!list.isConnected)return;
      report=null;
      rows=[];
      list.replaceChildren();
      const code=Number(error?.statusCode??error?.status);
      notice.textContent=message+(code===401||code===403?" 请先登录管理后台。":" 读取状态失败，请刷新重试。");
    }
  }
  async function probe(number){
    const revision=report.revision;
    try{
      const result=await API.post(keyEndpoint,{number,revision});
      if(result?.error||result?.status==="error")throw result;
      if(result?.number!==number||result.revision!==revision||typeof result.result!=="string"||
         !Object.hasOwn(keyResults,result.result)||result.ok!==(result.result==="ok"))throw new Error();
      showReport(checkedKeyReport(result),"Key #"+number+"："+keyResults[result.result]+"。");
    }catch(error){
      if(!list.isConnected)return;
      const code=Number(error?.statusCode??error?.status);
      if(code===401||code===403){
        rows=[];report=null;list.replaceChildren();
        notice.textContent="请先登录管理后台，再刷新状态。";
        return;
      }
      await readKeys(code===429?"尚在冷却或检测间隔内。":code===409?"状态已变化或请求在途，请核对后再操作。":
        "检测结果未确认，请核对统计，勿重复提交。");
    }
  }
  async function combinedTest(){
    const steam=get("test-steam-result"),sgdb=get("test-sgdb-result");
    steam.textContent=sgdb.textContent="测试中…";
    try{
      const result=await API.get("/api/test/steam");
      if(!list.isConnected)return;
      if(!result||result.error||result.status==="error")throw new Error();
      const labels={...keyResults,no_key:"未配置",not_found:"未找到",unknown:"未知",waiting:"等待冷却",
        busy:"请求中",disabled:"已停用",changed:"配置已变化",ok:"正常"};
      const titles={steam_api:"玩家接口",steam_store:"Steam 商店",cover_horizontal:"横版封面",sgdb:"封面接口",sgdb_cover:"竖版封面"};
      for(const [target,fields] of [[steam,["steam_api","steam_store","cover_horizontal"]],[sgdb,["sgdb","sgdb_cover"]]]){
        target.innerHTML=fields.map(k=>{
          const value=result[k];
          const label=typeof value==="string"&&Object.hasOwn(labels,value)?labels[value]:
            typeof value==="string"&&/^http_[0-9]{3}$/.test(value)?value:"检测失败";
          return `<div class="test-stat"><div class="test-stat-val" style="color:${value==="ok"?"var(--accent-green)":"var(--accent-red)"}">${label}</div><div class="test-stat-lbl">${titles[k]}</div></div>`;
        }).join("");
      }
    }catch{
      steam.textContent=sgdb.textContent="结果未确认，请先核对状态。";
    }
    if(list.isConnected)await readKeys();
  }
  async function runTest(action,message){
    if(!list.isConnected||busy||steamTestPending||report?.probe_busy)return;
    busy=true;
    updateControls();
    if(action===manualPoll)pollNotice.textContent="正在刷新玩家状态…";
    else notice.textContent=message;
    try{
      steamTestPending=action();
      await steamTestPending;
    }finally{
      steamTestPending=null;
      busy=false;
      updateControls();
    }
  }
  get("key-batch").onclick=()=>runTest(async()=>{
    const revision=report.revision;
    const ids=rows.filter(x=>!x.row.in_flight&&x.row.cooldown_seconds===0).map(x=>x.row.number);
    for(const number of ids){
      if(!list.isConnected||report?.revision!==revision)break;
      const row=report.keys.find(k=>k.number===number);
      const delay=row.probe_wait_seconds*1000-(performance.now()-received);
      if(row.in_flight||row.cooldown_seconds||delay>5500)continue;
      if(delay>0)await new Promise(resolve=>setTimeout(resolve,delay+100));
      if(!list.isConnected||report?.revision!==revision)break;
      await probe(number);
    }
    if(list.isConnected)notice.textContent+=" 批次结束，冷却中或忙碌项跳过。";
  },"正在按序检测，每次至少间隔 5 秒…");
  combined.onclick=()=>runTest(combinedTest,"正在进行综合测试…");
  pollRun.onclick=()=>{if(!pollRun.disabled)return runTest(manualPoll);};
  async function reload(includePoll){
    if(!list.isConnected||busy)return;
    busy=true;
    updateControls();
    notice.textContent=steamTestPending?"等待上次操作完成…":"正在读取状态…";
    if(includePoll)pollNotice.textContent=notice.textContent;
    try{
      if(steamTestPending)await steamTestPending;
      if(list.isConnected)await Promise.all([readKeys(),includePoll&&readPoll()]);
    }finally{
      busy=false;
      updateControls();
    }
  }
  refresh.onclick=()=>reload(false);
  pollRead.onclick=()=>reload(true);
  await reload(true);
}
let sidRequest=0;
window.runSidTest=async()=>{
  const request=++sidRequest;
  const sid=document.getElementById("test-sid-input").value.trim();
  if(!/^\d{17}$/.test(sid)){toast("输入17位SteamID","error");return}
  const rs=document.getElementById("test-sid-result");
  rs.innerHTML='<span style="color:var(--text-muted)">查询中...</span>';
  try{
    const r=await API.get(`/api/test/steamid/${sid}`);
    if(request!==sidRequest||!rs.isConnected)return;
    if(r.from_cache||r.from_api){
      const pl=r.player||r;
      const avatar=safeImageUrl(pl.avatar||r.avatar);
      const name=escapeHtml(pl.name||r.name||sid);
      const game=pl.gameextrainfo||r.game;
      rs.innerHTML=`<div style="display:flex;gap:12px;padding:16px;background:var(--bg-primary);border-radius:var(--border-radius-lg);border:1px solid var(--border-color)"><img src="${avatar}" style="width:56px;height:56px;border-radius:8px;background:var(--bg-tertiary)" onerror="this.style.display='none'"><div><div style="font-size:15px;font-weight:500;color:var(--text-bright)">${name}</div><div style="font-size:12px;color:var(--text-muted)">${escapeHtml(sid)}</div>${game?`<div style="font-size:12px;color:var(--accent-green);margin-top:4px">🎮${escapeHtml(game)}</div>`:""}<div style="font-size:11px;color:var(--text-muted);margin-top:4px">来源:${r.from_cache?"本地缓存":"Steam API"}</div></div></div>`
    }else{
      rs.innerHTML=`<span style="color:var(--accent-red)">${escapeHtml(r.error||"查询失败")}</span>`
    }
  }catch(e){
    if(request!==sidRequest||!rs.isConnected)return;
    rs.innerHTML=`<span style="color:var(--accent-red)">${escapeHtml(e.message)}</span>`
  }
};
