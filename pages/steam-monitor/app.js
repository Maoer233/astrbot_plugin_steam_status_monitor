// Steam Monitor Admin
const bridge = window.AstrBotPluginPage;

function parsePluginEndpoint(url) {
  const [rawPath, rawQuery = ""] = String(url).split("?", 2);
  const endpoint = rawPath
    .replace(/^\/?api\/?/, "")
    .replace(/^\/+|\/+$/g, "");
  const params = {};
  for (const [key, value] of new URLSearchParams(rawQuery)) {
    params[key] = value;
  }
  return {endpoint, params};
}

const API = {
  async get(url) {
    const {endpoint, params} = parsePluginEndpoint(url);
    return bridge.apiGet(endpoint, Object.keys(params).length ? params : undefined);
  },
  async post(url, data) {
    const {endpoint} = parsePluginEndpoint(url);
    return bridge.apiPost(endpoint, data || {});
  },
};
document.querySelectorAll(".nav-item").forEach(item=>{
  item.addEventListener("click",()=>navigateTo(item.dataset.page));
  item.addEventListener("keydown",event=>{
    if(event.key==="Enter"||event.key===" "){event.preventDefault();item.click()}
  });
});

// A response belongs to a specific visit, not just a route (A → B → A).
let viewVersion=0,formBusy=false,formChanged=()=>false;
// Watch one visible editor at a time. Poll only opaque revisions; read values on change.
let configWatch=null;
function stopConfigWatch(){
  if(configWatch)clearTimeout(configWatch.timer);
  configWatch=null;
}
function versioned(revision,data){
  return revision?{...data,config_revision:revision}:data;
}
function watchConfig(scope,source,refresh,dirty=()=>formChanged()){
  stopConfigWatch();
  if(!source.config_revision)return;
  const watch=configWatch={source,scope,refresh,dirty,busy:false};
  watch.timer=setTimeout(checkConfig,4000);
}
async function checkConfig(){
  const w=configWatch;
  if(!w||w.busy)return;
  clearTimeout(w.timer);
  w.busy=true;
  const revision=w.source.config_revision;
  const current=()=>configWatch===w&&!formBusy&&!groupCommit.busy&&!pageDialogResolve&&
    !document.hidden&&revision===w.source.config_revision;
  const notice=msg=>{
    const el=document.getElementById(w.scope==="mapping"?"mapping-status":"config-live");
    if(el&&configWatch===w)el.textContent=msg;
  };
  try{
    if(!current())return;
    const result=await API.get("/api/settings/revision?scope="+w.scope);
    if(!current())return;
    if(!result?.config_revision)throw new Error();
    if(revision===result.config_revision){
      if(w.scope!=="mapping")notice("已连接插件配置 · 自动检查更新");
      return;
    }
    const clean=()=>current()&&!w.dirty();
    if(clean()){
      await w.refresh(clean);
      if(configWatch!==w||!current())return;
    }
    if(w.dirty())notice("插件配置已在别处更改。已保留未提交的内容，请先复制要保留的修改，再重新读取。");
  }catch{
    if(current())notice("暂时未能同步配置，正在重试。当前内容已保留。");
  }finally{
    w.busy=false;
    if(configWatch===w)w.timer=setTimeout(checkConfig,4000);
  }
}
window.addEventListener("focus",checkConfig);
document.addEventListener?.("visibilitychange",checkConfig);
function configStatus(){
  return '<p id="config-live" class="form-help mb-12" role="status">已连接插件配置 · 自动检查更新</p>';
}
function watchForm(selector,extra=()=>null){
  const snapshot=()=>JSON.stringify([Array.from(document.querySelectorAll(selector),el=>
    el.type==="checkbox"?el.checked:el.value),extra()]);
  const saved=snapshot();
  formChanged=()=>saved!==snapshot();
}
async function saveForm(action){
  if(formBusy||pageDialogResolve)return;
  const root=document.getElementById("content");
  formBusy=true;
  root.inert=true;
  try{await action()}
  catch(error){toast(error.message||"保存失败，请核对后重试","error")}
  finally{formBusy=false;root.inert=false}
}
async function navigateTo(page,params){
  if(groupCommit.busy||pageDialogResolve||formBusy){
    toast("请先完成当前操作。","error");
    return;
  }
  if(formChanged()&&!await pageConfirm("有尚未保存的修改。确认放弃并离开？取消可继续编辑。"))return;
  const panel=document.getElementById("monitored-panel");
  if(panel){
    if(document.querySelector("#content .modal-overlay.show")){
      toast("请先处理或关闭当前弹窗。","error");
      return;
    }
    const input=quickInput();
    if(hasDraft()||groupCommit.readRequired||input||mappingEdit){
      const message="群聊管理还有未提交的内容或待核对的结果。继续切换页面？"+
        "草稿仅在本页内存中保留，刷新或关闭会丢失。"+
        (input?"输入内容会保留，返回后请重新核对目标群。":"");
      if(!await pageConfirm(message)||!panel.isConnected||groupCommit.busy)return;
      pendingInput=input;
    }
  }
  stopConfigWatch();
  const visit=++viewVersion;
  avatarObserver?.disconnect();
  formChanged=()=>false;
  document.querySelectorAll("#content [_echarts_instance_]").forEach(el=>disposeChart(el.id));
  const t=document.getElementById("hplayer-tooltip");if(t)t.style.display="none"
  document.querySelectorAll(".nav-item").forEach(i=>i.classList.toggle("active",i.dataset.page===page));
  const c=document.getElementById("content");
  c.scrollTop=0;
  c.innerHTML='<div class="page-loading"><span class="mdi mdi-loading mdi-spin"></span><p>加载中...</p></div>';
  try{const pages={dashboard:renderDashboard,gantt:renderGantt,heatmap:()=>renderHeatmap(params),groups:renderGroups,push:renderPush,qqofficial:renderQQOfficial,settings:renderSettings,test:renderTest};await(pages[page]||renderDashboard)();if(visit===viewVersion&&params?.scroll)c.scrollTop=params.scroll}
  catch(e){if(visit!==viewVersion)return;c.innerHTML=`<div class="empty-state"><span class="mdi mdi-alert-circle"></span><p>加载失败: ${escapeHtml(e.message)}</p><button class="btn btn-primary mt-8" onclick="navigateTo(${jsArg(page)})">重试</button></div>`}
}

function toast(msg,t){const e=document.createElement("div");e.className=`toast toast-${t||"success"}`;e.textContent=msg;document.body.appendChild(e);setTimeout(()=>e.remove(),3000)}
let pageDialogResolve=null;
let pageDialogMode="confirm";
function showPageDialog({title,label="",mode="confirm",value=""}){
  const overlay=document.getElementById("page-dialog");
  const inputWrap=document.getElementById("page-dialog-input-wrap");
  const input=document.getElementById("page-dialog-input");
  document.getElementById("page-dialog-title").textContent=title;
  document.getElementById("page-dialog-label").textContent=label;
  inputWrap.style.display=mode==="prompt"?"block":"none";
  input.value=value;
  pageDialogMode=mode;
  overlay.classList.add("show");
  if(mode==="prompt")setTimeout(()=>input.focus(),0);
  return new Promise(resolve=>{pageDialogResolve=resolve})
}
function pagePrompt(title,label){return showPageDialog({title,label,mode:"prompt"})}
function pageConfirm(title){return showPageDialog({title,mode:"confirm"})}
window.resolvePageDialog=confirmed=>{
  const overlay=document.getElementById("page-dialog");
  const input=document.getElementById("page-dialog-input");
  overlay.classList.remove("show");
  if(!pageDialogResolve)return;
  const resolve=pageDialogResolve;
  pageDialogResolve=null;
  resolve(confirmed?(pageDialogMode==="prompt"?input.value.trim():true):(pageDialogMode==="prompt"?null:false))
};
function steamTheme(){return{backgroundColor:"transparent",textStyle:{color:"#e1e8ed"},legend:{textStyle:{color:"#aeb9c2"}},tooltip:{backgroundColor:"#2a475e",borderColor:"#355066",textStyle:{color:"#e1e8ed"}}}}
function disposeChart(id){const el=document.getElementById(id);if(el&&typeof echarts!=="undefined"){const inst=echarts.getInstanceByDom(el);if(inst)inst.dispose()}}
function initChart(id){disposeChart(id);const el=document.getElementById(id);if(!el)return null;
  if(typeof echarts!=="undefined")return echarts.init(el);
  el.textContent="图表组件未加载，以下为数据摘要。";
  el.classList.add("report-fallback");
  return null}
const coverCache=new Map();
async function loadCover(gameid){
  if(!gameid)return"";
  if(coverCache.has(gameid))return coverCache.get(gameid);
  try{
    const data=await API.get(`/api/games/cover/${gameid}`);
    const url=data.data_url||"";
    coverCache.set(gameid,url);
    return url
  }catch(_){
    coverCache.set(gameid,"");
    return""
  }
}

// ====== Dashboard ======
let dashPeriod="week";
const dashFilters={search:"",group:"",status:""};
async function renderDashboard(){
  const visit=viewVersion;
  const data=await API.get("/api/dashboard/stats");
  if(visit!==viewVersion)return;
  const c=document.getElementById("content");
  c.innerHTML=`<div class="flex-between mb-20"><h2 class="page-title">仪表盘</h2>
    <div class="relation-tools">
      <button class="btn btn-primary" onclick="navigateTo('groups')">添加监控</button>
      <button class="btn" onclick="navigateTo('test')">运行诊断</button></div></div>
    ${data.key_count===0?`<div class="card mb-20">首次使用？先 <button class="btn" onclick="navigateTo('settings')">配置 Steam Key</button>，再选择群聊添加玩家。</div>`:""}
    <p class="form-help mb-12">当前监控 · 今日按服务器 04:00 换日 · 读取于 ${escapeHtml(data.last_update||"刚刚")}</p>
    <div class="stats-grid">
      <div class="stat-card"><div class="stat-value">${data.total_groups}</div><div class="stat-label">监控群聊</div></div>
      <div class="stat-card"><div class="stat-value">${data.total_players}</div><div class="stat-label">监控玩家</div></div>
      <div class="stat-card"><div class="stat-value">${data.today_active_players}</div><div class="stat-label">今日活跃</div></div>
      <div class="stat-card"><div class="stat-value">${data.total_bindings}</div><div class="stat-label">账号绑定</div></div>
    </div>
    <div class="flex-between mb-12"><h3>游玩排行</h3>
    <div class="tab-bar" id="dash-tabs">
      <button class="tab-btn" data-p="today">今天</button><button class="tab-btn" data-p="yesterday">昨天</button>
      <button class="tab-btn" data-p="week">近7天</button><button class="tab-btn" data-p="month">近30天</button>
    </div></div>
    <div class="charts-row">
      <div class="card"><div class="card-title">玩家排行</div><div id="rank-summary"></div><div class="rank-img-wrapper"><img alt="玩家游玩时长排行" id="rank-image" style="max-width:100%;border-radius:var(--border-radius-lg)" onclick="document.getElementById('img-overlay').classList.add('show');document.getElementById('overlay-img').src=this.src"></div></div>
      <div class="card"><div class="card-title">热门游戏</div><div id="chart-top-games" class="chart-box" style="height:480px"></div></div>
    </div>
    <div class="card"><div class="card-title">玩家状态 · 在线 ${data.online_players??0} 人</div>
      <div class="relation-tools mb-12">${playerFilters("dash")}
        <select id="dash-status" class="form-input" aria-label="在线状态"><option value="">全部状态</option><option value="0">游戏中</option><option value="1">在线空闲</option><option value="2">离线</option></select>
      </div><p class="form-help">选择玩家查看个人活跃日历</p>${listPager("dash")}<div id="dash-player-cards" class="flex flex-wrap gap-8"></div></div>`;
  const players=data.players||[],status=p=>p.gameid?0:p.personastate>0?1:2;
  const field=document.getElementById("dash-status");
  const pager=listWindow(id=>document.getElementById(id),"dash",document.getElementById("dash-player-cards"),show,24);
  function show(){
    for(const key of Object.keys(dashFilters))dashFilters[key]=document.getElementById("dash-"+key).value;
    renderDashPlayerCards(pager.rows(filterPlayers("dash",players)
      .filter(p=>!field.value||String(status(p))===field.value)
      .sort((a,b)=>status(a)-status(b)||comparePlayer(a,b))));
  }
  bindPlayerFilters("dash",players,()=>{pager.reset();show()});
  for(const [key,value] of Object.entries(dashFilters)){
    const input=document.getElementById("dash-"+key);
    input.value=value;
    if(!input.value)input.value="";
  }
  show();
  document.querySelectorAll("#dash-tabs .tab-btn").forEach(btn=>{btn.classList.toggle("active",btn.dataset.p===dashPeriod);btn.addEventListener("click",async()=>{document.querySelectorAll("#dash-tabs .tab-btn").forEach(b=>b.classList.remove("active"));btn.classList.add("active");dashPeriod=btn.dataset.p;await loadDashboardCharts()})});
  await loadDashboardCharts();
}

function playerFilters(prefix){
  return `<input class="form-input" type="search" id="${prefix}-search" placeholder="昵称或 SteamID" aria-label="搜索玩家">
    <select class="form-input" id="${prefix}-group" aria-label="按群筛选"><option value="">全部群聊</option></select>`;
}
function comparePlayer(a,b){
  return groupCollator.compare(a.name,b.name)||groupCollator.compare(a.sid,b.sid);
}
function filterPlayers(prefix,players){
  const q=document.getElementById(prefix+"-search").value.trim().toLowerCase();
  const group=document.getElementById(prefix+"-group").value;
  return players.filter(p=>(!q||`${p.name} ${p.sid}`.toLowerCase().includes(q))&&(!group||p.group_ids?.includes(group)));
}
function bindPlayerFilters(prefix,players,onChange){
  const group=document.getElementById(prefix+"-group");
  const ids=[...new Set(players.flatMap(p=>p.group_ids||[]))].sort(groupCollator.compare);
  const previous=group.value;
  group.innerHTML='<option value="">全部群聊</option>'+ids.map(id=>`<option value="${escapeAttr(id)}">群 ${escapeHtml(id)}</option>`).join("");
  group.value=ids.includes(previous)?previous:"";
  group.onchange=onChange;
  document.getElementById(prefix+"-search").oninput=onChange;
  document.getElementById(prefix+(prefix==="dash"?"-status":"-order")).onchange=onChange;
  if(ids.length)labelGroups(group);
}
async function labelGroups(select){
  const options=Array.from(select.options||[]);
  try{
    const {group_names:names}=await API.get("/api/groups/names");
    for(const option of options){
      if(option.isConnected&&option.value&&names?.[option.value])option.textContent=names[option.value]+" · "+option.textContent;
    }
  }catch{/* 群号仍可用于选择 */}
}
function reportText(id,rows){
  const el=document.getElementById(id);
  el.classList.add("report-fallback");
  el.textContent=rows.join("\n")||"所选时段暂无记录";
}
function renderDashPlayerCards(players){
  const container=document.getElementById("dash-player-cards");if(!container)return;
  if(!players.length){container.innerHTML='<span style="color:var(--text-muted)">暂无玩家</span>';return}
  container.innerHTML=players.map(p=>{
    const playing=!!p.gameid;const online=p.personastate>0;
    const border=playing?"var(--accent-green)":online?"var(--accent)":"var(--border-color)";
    const stxt=playing?`🎮 ${escapeHtml(p.game||"游戏中")}`:online?"● 在线":"○ 离线";
    const sc=playing?"var(--accent-green)":online?"var(--accent)":"var(--text-muted)";
    return `<div class="dash-pcard" role="button" tabindex="0" onkeydown="if(event.key==='Enter')this.click()"  data-sid="${escapeAttr(p.sid)}" style="border-color:${border}" onclick="navigateTo('heatmap',{from:'dashboard',player:${jsArg(p.sid)},backScroll:document.getElementById('content').scrollTop})">
      <div class="dash-pav"><span class="mdi mdi-loading mdi-spin"></span></div>
      <div><div style="font-size:13px;font-weight:500;color:var(--text-bright)">${escapeHtml(p.name)}</div><div style="font-size:11px;color:${sc}">${stxt}</div></div></div>`
  }).join("");
  lazyAvatars(container,".dash-pcard",".dash-pav");
}

let chartRequest=0;
async function loadDashboardCharts(){
  const visit=viewVersion,request=++chartRequest;
  const stale=()=>visit!==viewVersion||request!==chartRequest;
  const summary=document.getElementById("rank-summary");
  const img=document.getElementById("rank-image");
  img.style.display="none";
  summary.textContent="正在读取排行…";
  disposeChart("chart-top-games");
  document.getElementById("chart-top-games").textContent="";
  const [days,offset]={today:[1,0],yesterday:[1,-1],week:[7,0],month:[30,0]}[dashPeriod];
  const query=`?days=${days}&offset=${offset}`;
  const [rank,gd]=await Promise.all([
    API.get("/api/dashboard/rank-image"+query).catch(()=>null),
    API.get("/api/gantt/data"+query).catch(()=>null)
  ]);
  if(stale())return;
  const url=safeImageUrl(rank?.data_url||"");
  const fallback=()=>{
    if(stale())return;
    img.style.display="none";
    reportText("rank-summary",gd?(gd.players||[]).slice(0,10).map(p=>p.name+" · "+formatDuration(p.sessions.reduce((sum,s)=>sum+s.duration_min,0))):["读取失败，请重新选择时段。"]);
  };
  if(url){img.onerror=fallback;img.src=url;img.style.display="block";summary.textContent=""}
  else fallback();
  if(!gd){reportText("chart-top-games",["游戏统计读取失败，请重新选择时段。"]);return}
  const players=gd.players||[];const details=gd.game_details||{};const gameColors=gd.game_colors||{};
  const gm=Object.create(null);
  players.forEach(p=>(p.sessions||[]).forEach(s=>{gm[s.gameid]=gm[s.gameid]||{name:s.game_name,minutes:0,gameid:s.gameid};gm[s.gameid].minutes+=s.duration_min||0}));
  const tg=Object.values(gm).sort((a,b)=>b.minutes-a.minutes);const top9=tg.slice(0,9);const restMins=tg.slice(9).reduce((s,g)=>s+g.minutes,0);if(restMins>0)top9.push({name:"其他",minutes:restMins,gameid:""});
  if(!tg.length||typeof echarts==="undefined"){
    reportText("chart-top-games",top9.map(g=>g.name+" · "+formatDuration(g.minutes)));
    return;
  }
  const covers={};
  await Promise.all(top9.filter(g=>g.gameid).map(async g=>{covers[g.gameid]=await loadCover(g.gameid)}));
  if(stale())return;
  const gc=initChart("chart-top-games");if(!gc)return;
  const cols=["#5aa9d6","#b2d430","#e8a030","#b37cd4","#e05050","#50c8c8","#ff8c60","#60b0e0","#e0a0c0","#80d080"];
  gc.setOption({...steamTheme(),tooltip:{trigger:"item",backgroundColor:"#1e2c38",borderColor:"#2e4254",borderWidth:1,extraCssText:"border-radius:8px;box-shadow:0 4px 12px rgba(0,0,0,0.5)",formatter:p=>{
    const det=details[p.data.gameid];if(!det||!det.players)return`<b>${escapeHtml(p.name)}</b><br/>${formatDuration(p.value)}`;
    const cover=covers[p.data.gameid]||"";
    let h=`<div style="min-width:200px;max-width:260px"><b style="font-size:14px">${escapeHtml(det.name)}</b>${cover?`<img src="${safeImageUrl(cover)}" style="width:100%;max-width:240px;border-radius:6px;margin:8px 0;display:block">`:""}`;
    det.players.slice(0,5).forEach(pl=>{h+=`<div style="display:flex;justify-content:space-between;font-size:12px;margin:3px 0"><span>${escapeHtml(pl.name)}</span><span style="color:var(--accent)">${(pl.minutes/60).toFixed(1)}h</span></div>`});
    if(det.players.length>5){const om=det.players.slice(5).reduce((s,pl)=>s+pl.minutes,0);h+=`<div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted)"><span>其他${det.players.length-5}位</span><span>${(om/60).toFixed(1)}h</span></div>`}
    h+="</div>";return h}},legend:{bottom:0,textStyle:{color:"#aeb9c2"}},series:[{type:"pie",radius:["35%","60%"],center:["50%","32%"],data:top9.map((g,i)=>({name:g.name,value:g.minutes,gameid:g.gameid,itemStyle:{color:g.name==="其他"?"#555":cols[i%cols.length]}})),label:{color:"#e1e8ed",formatter:"{d}%",fontSize:12},emphasis:{label:{fontSize:16,fontWeight:"bold"}}}]});
}

// ====== Gantt ======
const GC=["#5aa9d6","#b2d430","#e8a030","#b37cd4","#e05050","#50c8c8","#ff8c60","#60b0e0","#e0a0c0","#80d080","#d0b060","#90c0f0"];
function gch(gid){let h=0;for(let i=0;i<gid.length;i++)h=((h<<5)-h)+gid.charCodeAt(i);return GC[Math.abs(h)%GC.length]}
let ganttState={days:1,offset:0,activeGames:new Set(),sessions:[],players:[],timeRange:{}};
function ganttWeekday(d){return["周日","周一","周二","周三","周四","周五","周六"][d.getDay()]}
function ganttDateText(d){return`${d.getMonth()+1}/${d.getDate()}`}
function ganttClock(ts){const d=new Date(ts);return`${String(d.getHours()).padStart(2,"0")}:${String(d.getMinutes()).padStart(2,"0")}`}
function ganttParse(value){if(!value)return null;const d=new Date(String(value).replace(" ","T"));return isNaN(d.getTime())?null:d}
async function renderGantt(){
  const c=document.getElementById("content");
  c.innerHTML=`<div class="flex-between mb-20"><h2 class="page-title">游玩时间轴</h2>
    <div class="tab-bar" id="gantt-tabs">
      <button class="tab-btn active" data-d="1" data-o="0">今天</button><button class="tab-btn" data-d="1" data-o="-1">昨天</button>
      <button class="tab-btn" data-d="7" data-o="0">近7天</button><button class="tab-btn" data-d="30" data-o="0">近30天</button>
    </div></div>
    <div class="relation-tools mb-12">${playerFilters("gantt")}
      <select id="gantt-order" class="form-input" aria-label="玩家排序"><option value="time">游玩时长优先</option><option value="name">昵称顺序</option></select></div>
    <p class="form-help mb-12">服务器 04:00 换日。点击下方游戏高亮对应记录，再次点击取消。仅有日汇总时从 04:00 起示意排列，并非实际开始时间。</p>
    <div class="card gantt-card"><div class="gantt-meta" id="gantt-meta">正在统计…</div><div id="gantt-chart" class="gantt-container"></div></div>
    <div id="gantt-legend" class="gantt-legend"></div>`;
  ganttState={days:1,offset:0,activeGames:new Set(),sessions:[],players:[],timeRange:{}};
  document.querySelectorAll("#gantt-tabs .tab-btn").forEach(btn=>{btn.addEventListener("click",async()=>{document.querySelectorAll("#gantt-tabs .tab-btn").forEach(b=>b.classList.remove("active"));btn.classList.add("active");ganttState.activeGames=new Set();await loadGantt(parseInt(btn.dataset.d),parseInt(btn.dataset.o))})});
  await loadGantt(1,0);
}
let ganttRequest=0;
async function loadGantt(days,offset){
  ganttState.days=days;ganttState.offset=offset;
  const visit=viewVersion,request=++ganttRequest;
  const meta=document.getElementById("gantt-meta");
  meta.textContent="正在统计…";
  disposeChart("gantt-chart");
  document.getElementById("gantt-chart").textContent="";
  document.getElementById("gantt-legend").textContent="";
  const data=await API.get(`/api/gantt/data?days=${days}&offset=${offset}`).catch(()=>null);
  if(visit!==viewVersion||request!==ganttRequest)return;
  if(!data){meta.textContent="统计失败，请重新选择时段。";return}
  bindPlayerFilters("gantt",data.players||[],()=>{if(request===ganttRequest)showTimeline(data)});
  showTimeline(data);
}
function showTimeline(data){
  const players=filterPlayers("gantt",data.players||[]),sessions=[];
  if(document.getElementById("gantt-order").value==="name")players.sort(comparePlayer);
  ganttState.activeGames.clear();
  players.forEach((p,pi)=>(p.sessions||[]).forEach(s=>{if(s.start>0&&s.end>0)sessions.push({pi,estimated:s.estimated,player:p.name,start:Number(s.start),end:Number(s.end),gameid:String(s.gameid||""),game_name:s.game_name||s.gameid||"未知游戏",duration_min:Number(s.duration_min||0)})}));
  ganttState.players=players;ganttState.sessions=sessions;ganttState.timeRange=data.time_range||{};
  const totalMinutes=sessions.reduce((sum,s)=>sum+s.duration_min,0);
  const meta=document.getElementById("gantt-meta");const tr=ganttState.timeRange;
  if(meta)meta.textContent=sessions.length?`${tr.start||""} – ${tr.end||""} · ${players.length} 位玩家 · ${sessions.length} 段会话 · 合计 ${formatDuration(totalMinutes)}`:"暂无会话记录";
  if(sessions.some(s=>s.estimated))meta.textContent+=" · 含日汇总估算";
  if(typeof echarts==="undefined"){
    reportText("gantt-chart",sessions.map(s=>s.player+" · "+s.game_name+" · "+(s.estimated?"估算":new Date(s.start*1000).toLocaleString())+" · "+formatDuration(s.duration_min)));
    return;
  }
  ganttBuildLegend();
  const chart=initChart("gantt-chart");if(!chart)return;
  if(!sessions.length){chart.clear?.();return}
  ganttDraw(chart);
}
function ganttBuildLegend(){
  const leg=document.getElementById("gantt-legend");if(!leg)return;
  const totals=Object.create(null);
  ganttState.sessions.forEach(s=>{if(!s.gameid)return;if(!totals[s.gameid])totals[s.gameid]={name:s.game_name,minutes:0};totals[s.gameid].minutes+=s.duration_min});
  const list=Object.entries(totals).sort((a,b)=>b[1].minutes-a[1].minutes);
  const top=list.slice(0,10),rest=list.slice(10);
  const chips=top.map(([gid,item])=>`<button class="gantt-chip" data-gids="${escapeAttr(gid)}" type="button"><i style="background:${gch(gid)}"></i><span>${escapeHtml(item.name)}</span><em>${formatDuration(item.minutes)}</em></button>`);
  if(rest.length){const gids=rest.map(([gid])=>gid).join(",");const minutes=rest.reduce((sum,[,item])=>sum+item.minutes,0);chips.push(`<button class="gantt-chip is-other" data-gids="${escapeAttr(gids)}" type="button"><i style="background:#6b7683"></i><span>其他 ${rest.length} 款</span><em>${formatDuration(minutes)}</em></button>`)}
  leg.innerHTML=chips.length?chips.join(""):'<span style="color:var(--text-muted);font-size:12px">暂无记录</span>';
  leg.querySelectorAll(".gantt-chip").forEach(chip=>chip.addEventListener("click",()=>{
    const gids=(chip.dataset.gids||"").split(",").filter(Boolean);
    const active=gids.length&&gids.every(gid=>ganttState.activeGames.has(gid));
    gids.forEach(gid=>{if(active)ganttState.activeGames.delete(gid);else ganttState.activeGames.add(gid)});
    ganttApplyFilter();
  }));
}
function ganttApplyFilter(){
  const leg=document.getElementById("gantt-legend");
  if(leg)leg.querySelectorAll(".gantt-chip").forEach(chip=>{
    const gids=(chip.dataset.gids||"").split(",").filter(Boolean);
    const active=gids.length&&gids.every(gid=>ganttState.activeGames.has(gid));
    chip.classList.toggle("is-active",active);
    chip.classList.toggle("is-dim",ganttState.activeGames.size>0&&!active);
  });
  if(typeof echarts==="undefined")return;
  const chart=echarts.getInstanceByDom(document.getElementById("gantt-chart"));
  if(chart)ganttDraw(chart);
}
function ganttDraw(chart){
  const sessions=ganttState.sessions||[],players=ganttState.players||[];
  if(!sessions.length){chart.clear();return}
  const tr=ganttState.timeRange||{};
  let start=ganttParse(tr.start),end=ganttParse(tr.end);
  if(!start)start=new Date(Math.min(...sessions.map(s=>s.start))*1000);
  if(!end)end=new Date(Math.max(...sessions.map(s=>s.end))*1000);
  const axisStart=new Date(start.getFullYear(),start.getMonth(),start.getDate());
  const axisStartMs=axisStart.getTime(),axisEndMs=end.getTime();
  const spanMs=Math.max(axisEndMs-axisStartMs,3600000);
  const shortSpan=spanMs<=8*86400000;
  const active=ganttState.activeGames;const todayKey=new Date().toDateString();
  const dayStarts=[];
  for(let cursor=new Date(axisStart);cursor<end;cursor=new Date(cursor.getFullYear(),cursor.getMonth(),cursor.getDate()+1))dayStarts.push(new Date(cursor));
  const bands=dayStarts.map((d,i)=>{
    const next=new Date(d.getFullYear(),d.getMonth(),d.getDate()+1);
    const isToday=d.toDateString()===todayKey;
    const color=isToday?"rgba(102,217,139,0.06)":(i%2===0?"rgba(255,255,255,0.018)":"rgba(255,255,255,0)");
    return[{xAxis:d.getTime(),itemStyle:{color}},{xAxis:Math.min(next.getTime(),axisEndMs)}];
  });
  const marks=dayStarts.slice(1).map(d=>{
    const isToday=d.toDateString()===todayKey;
    return{xAxis:d.getTime(),lineStyle:{color:isToday?"rgba(102,217,139,0.16)":"rgba(255,255,255,0.06)",width:0.5}};
  });
  const labelStep=shortSpan?1:Math.max(2,Math.ceil((spanMs/86400000)/8));
  const tickStep=spanMs<=2*86400000?21600000:86400000;
  const zoomStart=shortSpan?0:Math.max(0,100-(3/(spanMs/86400000))*100);
  const labelColor=v=>{const d=new Date(v);return d.getMinutes()===0&&d.getHours()===0?(d.toDateString()===todayKey?"#8be9a8":"#aeb9c2"):"#7f8c99"};
  chart.setOption({...steamTheme(),animationDuration:200,
    grid:{left:112,right:26,top:22,bottom:70},
    tooltip:{trigger:"item",backgroundColor:"#111a23",borderColor:"#2e4254",borderWidth:1,textStyle:{color:"#e1e8ed",fontSize:12},extraCssText:"border-radius:8px",formatter:p=>{const s=new Date(p.data.value[1]),e=new Date(p.data.value[2]);const same=s.toDateString()===e.toDateString();const date=`${ganttDateText(s)}${same?"":` – ${ganttDateText(e)}`}`;return`<b>${escapeHtml(p.name)}</b> · ${escapeHtml(p.data.game_name)}<br/>${date} ${p.data.estimated?"日汇总估算":ganttClock(s.getTime())+" → "+ganttClock(e.getTime())}<br/>时长 ${formatDuration(p.data.duration_min)}`}},
    xAxis:{type:"time",min:axisStartMs,max:axisEndMs,minInterval:tickStep,maxInterval:tickStep,axisLine:{lineStyle:{color:"#2a475e"}},axisTick:{show:false},
      axisLabel:{show:true,color:labelColor,fontSize:10,lineHeight:13,hideOverlap:true,formatter:v=>{
        const d=new Date(v);
        if(d.getMinutes()!==0)return"";
        if(d.getHours()===0){
          const dayIndex=Math.round((new Date(d.getFullYear(),d.getMonth(),d.getDate()).getTime()-axisStartMs)/86400000);
          if(dayIndex%labelStep!==0)return"";
          const isToday=d.toDateString()===todayKey;
          return shortSpan?`${ganttDateText(d)}\n${isToday?"今天":ganttWeekday(d)}`:`${ganttDateText(d)}`;
        }
        if(shortSpan&&d.getHours()%6===0)return`${String(d.getHours()).padStart(2,"0")}:00`;
        return"";
      }},
      splitLine:{show:false}},
    yAxis:{type:"category",data:players.map(p=>p.name),axisLabel:{color:"#dfe7ee",fontSize:12,width:96,overflow:"truncate",formatter:v=>String(v).length>8?`${String(v).slice(0,8)}…`:v},axisTick:{show:false},axisLine:{show:false},splitArea:{show:true,areaStyle:{color:["rgba(255,255,255,0.012)","rgba(255,255,255,0)"]}}},
    dataZoom:[{type:"inside",start:zoomStart,end:100},{type:"slider",height:18,bottom:10,start:zoomStart,end:100,borderColor:"#223140",backgroundColor:"#111a23",fillerColor:"rgba(90,169,214,0.16)",handleStyle:{color:"#5aa9d6",borderColor:"#5aa9d6"},moveHandleStyle:{color:"#2a475e"},dataBackground:{lineStyle:{color:"#2a475e"},areaStyle:{color:"rgba(90,169,214,0.10)"}},selectedDataBackground:{lineStyle:{color:"#5aa9d6"},areaStyle:{color:"rgba(90,169,214,0.22)"}},textStyle:{color:"#7f8c99",fontSize:10}}],
    series:[{type:"custom",renderItem:(params,api)=>{const row=api.value(0);const s=api.coord([api.value(1),row]);const e=api.coord([api.value(2),row]);const h=Math.min(20,Math.max(10,api.size([0,1])[1]*0.42));const w=Math.max(e[0]-s[0],6);return{type:"rect",shape:{x:s[0],y:s[1]-h/2,width:w,height:h,r:3},style:api.style()}},encode:{x:[1,2],y:0},
      data:sessions.map(s=>({name:s.player,value:[s.pi,new Date(s.start*1000),new Date(s.end*1000)],gameid:s.gameid,game_name:s.game_name,estimated:s.estimated,duration_min:s.duration_min,itemStyle:{color:gch(s.gameid||"0"),opacity:active.size&&!active.has(s.gameid)?0.12:0.95}})),
      markArea:{silent:true,data:bands},
      markLine:{silent:true,symbol:"none",animation:false,label:{show:false},data:marks}}]});
}

// ====== Heatmap ======
let heatmapState={period:90,group:"",selectedDate:"",activityOpen:false};
function toWholeMinutes(value){
  let minutes;
  try{minutes=Number(value)}catch(_){return 0}
  if(!Number.isFinite(minutes)||minutes<=0)return 0;
  return Math.round(minutes);
}
function formatDuration(value){
  const total=toWholeMinutes(value);
  if(total<60)return`${total} 分钟`;
  const hours=Math.floor(total/60);
  const rest=total%60;
  return rest?`${hours} 小时 ${rest} 分钟`:`${hours} 小时`;
}
function heatmapDateLabel(date){const d=new Date(`${date}T00:00:00`);return`${d.getMonth()+1}月${d.getDate()}日`}
async function renderHeatmap(params){
  const visit=viewVersion;
  if(params&&params.player){await renderPlayerHeatmap(params.player,params);return}
  if(params&&params.period)heatmapState.period=Number(params.period)||90;
  if(params&&Object.prototype.hasOwnProperty.call(params,"group"))heatmapState.group=String(params.group||"");
  const query=new URLSearchParams({period:String(heatmapState.period)});if(heatmapState.group)query.set("group_id",heatmapState.group);
  const data=await API.get(`/api/heatmap/data?${query.toString()}`);
  if(visit!==viewVersion)return;
  const c=document.getElementById("content");const groups=data.groups||[];
  c.innerHTML=`<section class="heatmap-page">
    <div class="heatmap-hero"><div><div class="heatmap-eyebrow">STEAM MONITOR</div><h2 class="page-title">活跃热力图</h2><p>服务器 04:00 换日，按累计游玩时长统计，点击日期可展开主要贡献玩家。</p></div>
      <div class="heatmap-controls"><label>数据范围<select id="heatmap-period"><option value="30">近 30 天</option><option value="90">近 90 天</option><option value="180">近 180 天</option><option value="366">近一年</option></select></label><label>群组<select id="heatmap-group"><option value="">全部群组</option>${groups.map(g=>`<option value="${escapeAttr(g.id)}">群 ${escapeHtml(g.id)} · ${g.player_count} 人</option>`).join("")}</select></label><button class="btn btn-sm heatmap-activity-toggle" id="heatmap-activity-toggle" type="button">${heatmapState.activityOpen?"收起活跃热度":"用户平均活跃热度图"}</button></div></div>
    <div class="heatmap-summary"><div><span>累计活跃</span><strong>${formatDuration(Object.values(data.heatmap_data||{}).reduce((a,b)=>a+b,0))}</strong></div><div><span>活跃玩家</span><strong>${(data.players||[]).length}</strong></div><div><span>活跃日期</span><strong>${Object.values(data.heatmap_data||{}).filter(v=>v>0).length}</strong></div></div>
    <div class="heatmap-layout"><div class="card heatmap-calendar-card"><div class="heatmap-card-head"><div><div class="card-title">每日活跃日历</div><p>圆环越明亮代表当日累计游玩时长越高，点击日期查看贡献玩家</p></div><div class="heatmap-legend"><span>少</span><i></i><i></i><i></i><i></i><i></i><span>多</span></div></div><div id="heatmap-cal" class="heatmap-calendar"></div></div>
      <aside class="card heatmap-detail"><div id="heatmap-detail"></div></aside></div>
    <div class="card heatmap-ranking"><div class="heatmap-card-head"><div><div class="card-title">周期贡献排行</div><p>当前范围内累计游玩时长</p></div></div><div id="heatmap-players" class="heatmap-player-grid"></div></div>
    <div class="card heatmap-activity-card" id="heatmap-activity-card"${heatmapState.activityOpen?"":' style="display:none"'}>
      <div class="heatmap-card-head"><div><div class="card-title">用户平均活跃热度图</div><p id="heatmap-activity-note">每 10 分钟一个时段 · 平均同时游戏人数与峰值</p></div></div>
      <div id="heatmap-activity" class="chart-box-lg heatmap-activity-chart"></div>
    </div>
  </section>`;
  const periodSelect=document.getElementById("heatmap-period"),groupSelect=document.getElementById("heatmap-group");periodSelect.value=String(heatmapState.period);groupSelect.value=data.selected_group||"";
  labelGroups(groupSelect);
  periodSelect.onchange=groupSelect.onchange=()=>navigateTo("heatmap",{period:periodSelect.value,group:groupSelect.value});
  const activityToggle=document.getElementById("heatmap-activity-toggle");
  if(activityToggle)activityToggle.addEventListener("click",()=>{
    heatmapState.activityOpen=!heatmapState.activityOpen;
    const card=document.getElementById("heatmap-activity-card");
    if(card)card.style.display=heatmapState.activityOpen?"":"none";
    activityToggle.textContent=heatmapState.activityOpen?"收起活跃热度":"用户平均活跃热度图";
    if(heatmapState.activityOpen)loadHeatmapActivity(true);else disposeChart("heatmap-activity");
  });
  if(heatmapState.activityOpen)loadHeatmapActivity();
  const hd=data.heatmap_data||{},dates=Object.keys(hd).sort(),activeDates=dates.filter(d=>hd[d]>0);if(!heatmapState.selectedDate||!Object.prototype.hasOwnProperty.call(hd,heatmapState.selectedDate))heatmapState.selectedDate=activeDates[activeDates.length-1]||dates[dates.length-1]||"";
  const showDay=date=>{heatmapState.selectedDate=date;document.querySelectorAll(".heatmap-day-contributor").forEach(el=>el.remove());const detail=document.getElementById("heatmap-detail"),players=(data.daily_contributors||{})[date]||[],total=hd[date]||0;detail.innerHTML=`<div class="heatmap-detail-date"><span>${date?heatmapDateLabel(date):"选择日期"}</span><small>${date||"点击日历中的方块"}</small></div><div class="heatmap-detail-total"><span>当日累计</span><strong>${formatDuration(total)}</strong></div><div class="heatmap-contributors">${players.length?players.map((p,i)=>{const top=(p.games||[])[0];const pct=total?Math.round(p.total_minutes/total*100):0;return`<button class="heatmap-contributor" onclick="navigateTo('heatmap',{player:${jsArg(p.sid)},backScroll:document.getElementById('content').scrollTop})"><span class="heatmap-rank">${i+1}</span><span class="heatmap-contributor-avatar" data-day-sid="${escapeAttr(p.sid)}"><span class="mdi mdi-account"></span></span><span class="heatmap-contributor-main"><b>${escapeHtml(p.name)}</b><small>${top?escapeHtml(top.name):"游戏记录"} · ${pct}%</small><i><em style="width:${pct}%"></em></i></span><strong>${formatDuration(p.total_minutes)}</strong></button>`}).join(""):'<div class="heatmap-empty"><span class="mdi mdi-calendar-blank"></span><p>当日暂无游玩记录</p></div>'}</div>`;Promise.all(players.map(p=>loadAvatar(p.sid).then(av=>{const el=document.querySelector(`[data-day-sid="${CSS.escape(String(p.sid))}"]`);if(el&&av)el.innerHTML=`<img src="${safeImageUrl(av)}">`})))};
  if(dates.length){const calendar=document.getElementById("heatmap-cal"),maxV=Math.max(...Object.values(hd),60),start=new Date(`${dates[0]}T00:00:00`),end=new Date(`${dates[dates.length-1]}T00:00:00`),today=dates[dates.length-1],months=[];for(let cursor=new Date(start.getFullYear(),start.getMonth(),1);cursor<=end;cursor.setMonth(cursor.getMonth()+1))months.push([cursor.getFullYear(),cursor.getMonth()+1]);calendar.innerHTML=months.map(([year,month])=>{const monthKey=`${year}-${String(month).padStart(2,"0")}`,days=new Date(year,month,0).getDate(),cells=[];for(let day=1;day<=days;day++){const date=`${monthKey}-${String(day).padStart(2,"0")}`;if(date<dates[0]||date>dates[dates.length-1])continue;const minutes=toWholeMinutes(hd[date]),level=minutes<=0?0:Math.max(1,Math.min(5,Math.ceil(minutes/maxV*5))),selected=date===heatmapState.selectedDate?" is-selected":"",todayBadge=date===today?'<span class="heatmap-today">今天</span>':"";cells.push(`<button class="heatmap-day-circle level-${level}${selected}" data-date="${date}" type="button" title="${date} · ${formatDuration(minutes)}"><strong>${day}</strong><span>${minutes?`+${minutes<60?`${minutes}m`:`${(minutes/60).toFixed(1)}h`}`:"0h"}</span>${todayBadge}</button>`)}return`<section class="heatmap-month"><h3>${year} 年 ${month} 月</h3><div class="heatmap-circle-grid">${cells.join("")}</div></section>`}).join("");calendar.querySelectorAll(".heatmap-day-circle").forEach(el=>el.addEventListener("click",()=>{calendar.querySelectorAll(".heatmap-day-circle").forEach(day=>day.classList.remove("is-selected"));el.classList.add("is-selected");showDay(el.dataset.date)}))}
  showDay(heatmapState.selectedDate);
  const pd=document.getElementById("heatmap-players"),players=data.players||[];pd.innerHTML=players.length?players.map((p,i)=>`<button class="heatmap-player-card" data-sid="${escapeAttr(p.sid)}" onclick="navigateTo('heatmap',{player:${jsArg(p.sid)},backScroll:document.getElementById('content').scrollTop})"><span class="heatmap-player-position">${String(i+1).padStart(2,"0")}</span><span class="player-avatar"><span class="mdi mdi-account"></span></span><span><b>${escapeHtml(p.name)}</b><small>${escapeHtml(p.sid)}</small></span><strong>${formatDuration(p.total_minutes)}</strong></button>`).join(""):'<div class="empty-state"><span class="mdi mdi-calendar-blank"></span><p>当前范围暂无记录</p></div>';
  lazyAvatars(pd,".heatmap-player-card",".player-avatar");
}
let activityRequest=0;
async function loadHeatmapActivity(force=false){
  const el=document.getElementById("heatmap-activity");if(!el)return;
  const key=`${heatmapState.period}|${heatmapState.group}`;
  if(!force&&el.dataset.key===key)return;
  const request=++activityRequest;
  el.innerHTML='<div class="page-loading">正在统计活跃时段…</div>';
  try{
    const query=new URLSearchParams({period:String(heatmapState.period)});if(heatmapState.group)query.set("group_id",heatmapState.group);
    const data=await API.get(`/api/heatmap/activity?${query.toString()}`);
    if(!el.isConnected||!heatmapState.activityOpen||request!==activityRequest)return;
    const buckets=data.buckets||[];const summary=data.summary||{};
    const noteEl=document.getElementById("heatmap-activity-note");
    if(noteEl)noteEl.textContent=`每 10 分钟一个时段 · 最近 ${data.days} 天（有效 ${data.days_with_data} 天）· 平均同时在线 ${summary.avg_online??0} 人 · 峰值 ${summary.peak??0} 人${data.note?` · ${data.note}`:""}`;
    if(!buckets.length||!summary.sessions){el.innerHTML='<div class="empty-state"><p>当前范围没有可用于统计的会话记录</p></div>';return}
    const step=Number(data.bucket_minutes||10);
    const labels=buckets.map(b=>b.label);
    const chart=initChart("heatmap-activity");if(!chart){reportText(el.id,buckets.map(b=>b.label+" · 平均 "+b.avg+" · 峰值 "+b.peak));return}
    chart.setOption({...steamTheme(),
      grid:{left:52,right:52,top:38,bottom:62},
      tooltip:{trigger:"axis",backgroundColor:"#1e2c38",borderColor:"#2e4254",borderWidth:1,extraCssText:"border-radius:8px",formatter:items=>{const i=(items&&items[0])?items[0].dataIndex:0;const b=buckets[i]||{};const endMinute=(b.start_minute??0)+step;const endLabel=`${String(Math.floor(endMinute/60)%24).padStart(2,"0")}:${String(endMinute%60).padStart(2,"0")}`;return`<b>${b.label} - ${endLabel}</b><br/>平均 ${b.avg} 人 · 峰值 ${b.peak} 人`}},
      legend:{data:["平均同时在线","峰值"],textStyle:{color:"#aeb9c2"},top:2},
      xAxis:{type:"category",data:labels,axisTick:{show:false},axisLine:{lineStyle:{color:"#2a475e"}},axisLabel:{color:"#aeb9c2",interval:(index)=>index%6===0}},
      yAxis:[{type:"value",name:"平均",nameTextStyle:{color:"#aeb9c2"},axisLabel:{color:"#aeb9c2"},splitLine:{lineStyle:{color:"rgba(255,255,255,0.06)"}}},{type:"value",name:"峰值",nameTextStyle:{color:"#aeb9c2"},axisLabel:{color:"#aeb9c2"},splitLine:{show:false}}],
      dataZoom:[{type:"inside",start:0,end:100},{type:"slider",height:16,bottom:16,borderColor:"#243343",fillerColor:"rgba(90,169,214,0.15)",textStyle:{color:"#aeb9c2"}}],
      series:[
        {name:"平均同时在线",type:"bar",data:buckets.map(b=>b.avg),barMaxWidth:6,itemStyle:{color:"#5aa9d6",borderRadius:[2,2,0,0]}},
        {name:"峰值",type:"line",yAxisIndex:1,data:buckets.map(b=>b.peak),smooth:true,symbol:"none",lineStyle:{width:1.5,color:"#b2d430"}}
      ]});
    el.dataset.key=key;
  }catch(e){if(request!==activityRequest)return;el.innerHTML='<div class="empty-state"><p>活跃热度统计失败，请稍后重试</p></div>'}
}
let avatarObserver;
function lazyAvatars(list,selector,target){
  avatarObserver?.disconnect();
  async function fill(card){
    const avatar=await loadAvatar(card.dataset.sid);
    if(!card.isConnected)return;
    card.querySelector(target).innerHTML=avatar?`<img alt="" loading="lazy" src="${safeImageUrl(avatar)}">`:"•";
  }
  const cards=list.querySelectorAll(selector);
  if(typeof IntersectionObserver==="undefined"){cards.forEach(fill);return}
  avatarObserver=new IntersectionObserver((entries,observer)=>{
    for(const {isIntersecting,target} of entries)if(isIntersecting&&target.isConnected){
      observer.unobserve(target);
      fill(target);
    }
  },{rootMargin:"120px"});
  cards.forEach(card=>avatarObserver.observe(card));
}
async function loadAvatar(sid){try{const r=await API.get(`/api/players/avatar/${sid}`);return r.avatar_url||""}catch(e){return""}}
async function showTooltip(e,sid){
  const visit=viewVersion;
  const t=document.getElementById("hplayer-tooltip");try{
    const info=await API.get(`/api/players/info/${sid}`);const av=await loadAvatar(sid);
    if(visit!==viewVersion)return;
    t.innerHTML=`<div style="display:flex;gap:12px;align-items:flex-start"><img src="${safeImageUrl(av)}" style="width:48px;height:48px;border-radius:8px;background:var(--bg-tertiary)" onerror="this.style.display='none'"><div><div style="font-size:15px;font-weight:500;color:var(--text-bright)">${escapeHtml(info.name)}</div><div style="font-size:11px;color:var(--text-muted)">SteamID:${escapeHtml(info.steamid)}</div>${info.current_game?`<div style="font-size:12px;color:var(--accent-green);margin-top:2px">🎮 ${escapeHtml(info.current_game)}</div>`:""}<div style="font-size:12px;color:var(--text-secondary);margin-top:6px">总计${(info.total_minutes/60).toFixed(1)}h·${info.total_sessions}次</div></div></div>`;
    t.style.display="block";t.style.left=(e.clientX+16)+"px";t.style.top=(e.clientY+16)+"px"}catch(ex){t.style.display="none"}
}
async function renderPlayerHeatmap(sid,params){
  const visit=viewVersion,from=params.from==="dashboard"?"dashboard":"heatmap";
  const period=from==="dashboard"?90:heatmapState.period;
  const [data,av]=await Promise.all([API.get(`/api/heatmap/player/${sid}?period=${period}`),loadAvatar(sid)]);
  if(visit!==viewVersion)return;
  const c=document.getElementById("content");
  c.innerHTML=`<div class="flex-between mb-20"><h2 class="page-title"><img src="${safeImageUrl(av)}" style="width:28px;height:28px;border-radius:6px;vertical-align:middle;margin-right:8px;background:var(--bg-tertiary)" onerror="this.style.display='none'">${escapeHtml(data.name)}的游玩记录 · 近 ${period} 天</h2><button class="btn btn-primary" onclick="navigateTo('${from}',{scroll:${Number(params.backScroll)||0}})">← 返回${from==="dashboard"?"仪表盘":"活跃热力图"}</button></div>
    <div class="stats-grid mb-20"><div class="stat-card"><div class="stat-value">${(data.total_minutes/60).toFixed(1)}h</div><div class="stat-label">总时长</div></div><div class="stat-card"><div class="stat-value">${data.avg_daily_minutes}min</div><div class="stat-label">日均</div></div><div class="stat-card"><div class="stat-value">${data.days_played}</div><div class="stat-label">活跃天数</div></div></div>
    <div class="charts-row"><div class="card"><div class="card-title">日历热力图</div><div id="heatmap-player-cal" class="chart-box"></div></div><div class="card"><div class="card-title">游戏占比</div><div id="heatmap-player-pie" class="chart-box-lg" style="height:480px"></div></div></div>`;
  if(typeof echarts==="undefined"){
    reportText("heatmap-player-cal",Object.entries(data.heatmap_daily||{}).filter(([,m])=>m).map(([d,m])=>d+" · "+formatDuration(m)));
    reportText("heatmap-player-pie",(data.top_games||[]).map(g=>g.name+" · "+formatDuration(g.minutes)));
  }else{
    const hd=data.heatmap_daily||{};const dates=Object.keys(hd).sort();const cd=dates.map(d=>[d,hd[d]]);const maxV=Math.max(...Object.values(hd),60);
    const hm=initChart("heatmap-player-cal");if(hm)hm.setOption({...steamTheme(),tooltip:{formatter:p=>{const total=toWholeMinutes(p.data[1]);const hrs=(total/60).toFixed(1);return`${p.data[0]}<br/><b>${formatDuration(total)}</b>（${hrs}h）`}},visualMap:{min:0,max:maxV,orient:"horizontal",left:"center",bottom:0,inRange:{color:["rgb(17,22,28)","rgb(2,46,18)","#006d32","#26a641","#39d353","#6ae07a"]},textStyle:{color:"#aeb9c2"}},calendar:{range:dates.length?[dates[0],dates[dates.length-1]]:"2026-07",left:36,right:12,cellSize:["auto",20],dayLabel:{color:"#aeb9c2"},monthLabel:{color:"#aeb9c2"},itemStyle:{borderColor:"#0a0e12",borderWidth:3,borderRadius:2}},series:[{type:"heatmap",coordinateSystem:"calendar",data:cd}]});
    const cols=["#5aa9d6","#b2d430","#e8a030","#b37cd4","#e05050","#50c8c8","#ff8c60","#60b0e0"];
    const pc=initChart("heatmap-player-pie");
    if(pc){
      const pg=(data.top_games||[]).sort((a,b)=>b.minutes-a.minutes);
      const pt9=pg.slice(0,9);
      const pr=pg.slice(9).reduce((s,g)=>s+g.minutes,0);
      if(pr>0)pt9.push({name:"其他",minutes:pr,gameid:""});
      const covers={};
      await Promise.all(pt9.filter(g=>g.gameid).map(async g=>{covers[g.gameid]=await loadCover(g.gameid)}));
      if(visit!==viewVersion)return;
      pc.setOption({
        ...steamTheme(),
        tooltip:{
          backgroundColor:"#1e2c38",
          borderColor:"#2e4254",
          borderWidth:1,
          extraCssText:"border-radius:8px",
          trigger:"item",
          formatter:p=>{
            const gi=p.data.gameid;
            const cover=covers[gi]||"";
            return`<div style="min-width:160px"><b>${escapeHtml(p.name)}</b>${cover?`<br><img src="${safeImageUrl(cover)}" style="width:100%;max-width:220px;border-radius:6px;margin:8px 0">`:""}<br>${formatDuration(p.value)}</div>`
          },
        },
        legend:{bottom:0,textStyle:{color:"#aeb9c2"}},
        series:[{
          type:"pie",
          radius:["35%","60%"],
          center:["50%","32%"],
          data:pt9.map((g,i)=>({
            name:g.name,
            value:g.minutes,
            gameid:g.gameid,
            itemStyle:{color:g.name==="其他"?"#555":cols[i%cols.length]},
          })),
          label:{color:"#e1e8ed",formatter:"{d}%",fontSize:12},
          emphasis:{label:{fontSize:16,fontWeight:"bold"}},
        }],
      });
    }
  }
}

// ====== Groups ======

function monitorPlayerIndex(groups){
  const players=new Map();
  for(const [gid,rows] of Object.entries(groups)){
    for(const row of rows){
      const sid=String(row.sid);
      if(!players.has(sid))players.set(sid,{sid,name:row.name||sid,steam:"",primary:"",routes:new Set()});
      const player=players.get(sid);
      if(row.is_push_group)player.routes.add(gid);
      else player.primary=gid;
      if(row.steam_name)player.steam=row.steam_name;
    }
  }
  return players;
}

function monitorCoverage(player,selected){
  // Count each group once, independently of the role filter.
  const primary=selected.has(player.primary);
  let pushCount=0;
  for(const gid of player.routes)if(gid!==player.primary&&selected.has(gid))pushCount++;
  return {primary,push:pushCount>0,count:Number(primary)+pushCount};
}

const healthLabels=new Map([
  ["successor","可手动切主 · 单人候选，提交时重新核对容量"],
  ["stale_subscription","仅剩榜单订阅 · 请到每日推送核对"],
  ["stale_poll","轮询超期 15 分钟或连续失败 3 次"],
  ["invalid_settings","启动配置异常或容量不足 · 请检查插件设置和日志"],
  ["migration_pending","旧版数据迁移未完成 · 核对群绑定及源文件后重载"],
  ["missing_primary_graph","主群表为空但仍有分发 · 修复前请核对原文件和历史快照"],
  ["backup_damaged","最近自动备份损坏或已变化 · 请检查备份列表并新建快照"],
  ["backup_isolated","轮换时保留了异常旧副本 · 请检查备份列表"],
  ["backup_failed","自动备份未完成 · 请查看操作记录"],
  ["idle_running","无主监控玩家的群仍在运行"],
  ["orphan_session","游玩会话不属于当前主群"],
  ["stale_achievement","成就任务与当前会话不符"],
  ["stale_preference","玩家偏好已不在本群监控范围"],
  ["keys_unavailable","没有可用 Key · 请查看轮询诊断"],
  ["invalid_session","推送会话缺失、失效或与群不符"],
  ["qq_official_sdk_truncates_group_openid","QQ 官方适配器可能截断含下划线的群 OpenID，已暂停主动投递。请核对宿主版本；群内指令仍可用。"],
  ["left_group","已退群 · 绑定账号的完整群目录中没有此群"],
  ["directory_unknown","群目录未知 · 未取得完整目录，尚未确认入群状态"],
  ["disabled","监控已停用"],
  ["capacity_full","主监控容量已满"],
  ["capacity_exceeded","主监控容量超限"],
  ["duplicate_primary","同群重复主监控"],
  ["multiple_primaries","同一玩家有多个主群"],
  ["duplicate_push","重复分发"],
  ["primary_as_push","主群同时被设为分发群"],
  ["orphan_push","孤立分发 · 玩家没有主群"],
  ["storage_readonly","监控文件异常 · 已保护原文件，请检查日志、格式及权限后重载"],
  ["invalid_relationships","监控关系格式异常"],
  ["invalid_group","群标识无效"],
  ["invalid_player","玩家标识无效"],
  ["invalid_capacity","监控容量配置无效"],
]);

// Relationship edits outlive renderGroups, filter changes and directory refreshes.
let groupDraft=GroupDraft.create();
// Text input may contain unresolved players; deleting a group also cleans up
// group-level state. Neither operation can be mixed into a relationship request.
let groupBatch=null, draftRevision=null;
const hasDraft=()=>!!groupBatch||groupDraft.rows.size>0;
// Shared across page rebuilds so a second view cannot submit the same snapshot.
const groupCommit={busy:false,readRequired:"",message:"",result:"",mappingCheck:null,maintenanceCheck:null,restoreCheck:null,notificationCheck:null};

// Only the displayed diff travels with the draft. Never serialize a restore
// credential into its lines, a generic batch request or a DOM attribute.
const restoreTickets=new WeakMap();
function dismissRestore(batch,message){
  if(groupBatch!==batch)return;
  clearTimeout(restoreTickets.get(batch)?.timer);
  restoreTickets.delete(batch);
  groupBatch=null;
  groupCommit.message=message;
  const status=document.getElementById("backup-status");
  if(status)status.textContent=message;
  document.getElementById("monitored-panel")?.repaintDraft?.();
}

// Retain the public, ordered diff only. Ignore object key order and never
// include unknown response fields in the pending read-back or the dialog.
function restoreProof(report){
  const relation=({primary,routes})=>({primary,routes});
  const group=view=>view===null?null:{
    registered:view.registered,primary:view.primary,push:view.push,session:view.session,
    monitor:view.monitor,achievement:view.achievement,
  };
  const impact=report.high_impact;
  return JSON.stringify({
    changed:report.changed,
    players:report.players.map(({steamid,before,after,bindings})=>({
      steamid,before:relation(before),after:relation(after),
      bindings:[bindings.added,bindings.removed,bindings.renamed],
    })),
    groups:report.groups.map(({group_id,before,after,session_changed})=>({
      group_id,before:group(before),after:group(after),session_changed,
    })),
    issues:report.issues.map(({code,group_id,steamid})=>[code,group_id,steamid]),
    impact:[impact.removed_groups,impact.stopped,impact.switched,impact.removed_routes,
      impact.removed_bindings,impact.changed_sessions],
  });
}

function attachRestoreTicket(batch,target,preview,token,expiresAt){
  const proof=restoreProof(preview);
  const timer=setTimeout(()=>{
    if(restoreTickets.has(batch))dismissRestore(batch,"恢复预览已过期，未提交。请重新预览。");
  },expiresAt-Date.now());
  restoreTickets.set(batch,{id:target.id,target,proof,token,expiresAt,timer});
}

// Only retain typed input in this document. Never persist account/session data.
let pendingInput=null;
let mappingEdit=null;
function quickInput(){
  const ids=document.getElementById("quick-ids")?.value||"";
  const manual=document.getElementById("quick-group")?.value||"";
  const mode=document.getElementById("quick-mode")?.value||"ids";
  return ids.trim()||manual.trim()?{ids,manual,mode}:null;
}

window.addEventListener("beforeunload",event=>{
  const modal=document.querySelector("#content .modal-overlay.show");
  const typed=modal&&Array.from(modal.querySelectorAll("input,textarea")).some(field=>field.value.trim());
  if(!formBusy&&!formChanged()&&!hasDraft()&&!groupCommit.busy&&groupCommit.readRequired!=="unknown"&&
     !pendingInput&&!quickInput()&&!mappingEdit&&!typed)return;
  event.preventDefault();
  event.returnValue=true;
});

function allowIndependentAction(){
  let reason="";
  if(groupCommit.busy||pageDialogResolve)reason="请先完成当前操作。";
  else if(groupCommit.readRequired)reason="请先在群聊管理中重新读取关系并核对结果。";
  else if(hasDraft())reason="此操作需单独执行，请先在群聊管理中提交或撤销现有草稿。";
  if(reason)toast(reason,"error");
  return !reason;
}

async function postGroupChange(request,rejected){
  // Even a lost response can mean that the server applied the change.
  document.getElementById("monitored-panel")?.invalidateHealth?.();
  let response,transportError;
  try{
    response=await API.post(request.path,request.payload);
  }catch(error){
    const body=error?.response?.data??error;
    const status=error?.response?.status??error?.statusCode??error?.status;
    if(body?.ok===false||body?.status==="error"||[400,403,404,409,422].includes(Number(status))){
      rejected(body,status);
      return;
    }
    // Losing the bridge response is not proof that the server rolled back.
    transportError=error?.message;
  }
  if(response?.ok===false||response?.status==="error"||response?.error){
    rejected(response);
    return;
  }
  if(response?.ok!==true){
    groupCommit.readRequired="unknown";
    const retained=hasDraft()?"草稿已保留，":"";
    groupCommit.message="提交结果未知："+(transportError||"未收到有效响应")+"。"+retained+"请重新读取关系并核对，勿重复提交。";
    return;
  }
  return response;
}

async function readMapping(){
  const settings=await API.get("/api/settings/mapping");
  const rows=settings?.steam_group_mapping;
  if(!settings||typeof settings!=="object"||Array.isArray(settings)||settings.error||
     settings.ok===false||settings.status==="error"||!Array.isArray(rows)||rows.some(row=>typeof row!=="string"))
    throw new Error(settings?.error||settings?.message||"监控映射格式异常，请检查插件配置");
  const copy=rows.slice();
  if(settings.config_revision)Object.defineProperty(copy,"config_revision",{value:settings.config_revision});
  return copy;
}

const sameRows=(a,b)=>JSON.stringify(a)===JSON.stringify(b);

async function readGroupSnapshot(){
  const [data,bindings]=await Promise.all([API.get("/api/groups?compact=1"),API.get("/api/bindings")]);
  const groups=expandGroupSnapshot(data);
  if([data,bindings].some(reply=>reply?.error||reply?.ok===false||reply?.status==="error")||
     !groups||typeof groups!=="object"||Array.isArray(groups)||
     !Object.values(groups).every(Array.isArray)||!Array.isArray(bindings?.bindings)){
    throw new Error(data?.error||bindings?.error||"群聊或绑定数据不完整");
  }
  const binds=Object.create(null);
  for(const b of bindings.bindings){
    if(b.steamid)binds[b.steamid]={qq:b.qq,nickname:b.nickname};
  }
  const gids=Object.keys(groups).sort((a,b)=>Number(!groups[a].length)-Number(!groups[b].length)||groupCollator.compare(a,b));
  const players=monitorPlayerIndex(groups);
  const orderedPlayers=[...players.values()].sort((a,b)=>
    groupCollator.compare(a.steam||a.name,b.steam||b.name)||groupCollator.compare(a.sid,b.sid));
  return {groups,binds,gids,players,orderedPlayers,revision:data.graph_revision};
}

async function renderGroups(restored=[],restorePlayers=[],filters={}){
  const visit=viewVersion;
  let {groups,binds,gids,players,orderedPlayers,revision}=await readGroupSnapshot();
  if(visit!==viewVersion)return;
  const prefs=GroupDraft.notifications;
  const c=document.getElementById("content");
  c.innerHTML=`<div class="relation-tools mb-20 group-heading">
      <h2 class="page-title">群聊管理</h2>
      <span id="monitor-group-count">${gids.length}个监控群</span>
      <nav class="group-jumps" aria-label="群聊管理快速定位">
        <button id="jump-players">找玩家</button>
        <button id="jump-bind">账号绑定</button>
        <button id="jump-notify">通知偏好</button>
        <button id="jump-maintain">维护与备份</button>
        <button id="jump-import">高级导入</button>
        <button id="jump-draft" hidden>查看待提交</button>
      </nav>
    </div>
    <section class="card mb-20" id="group-filters" aria-labelledby="add-title">
      <div class="relation-tools">
        <h3 class="card-title" id="add-title">添加监控</h3>
        <button class="btn btn-sm" onclick="refreshGroupNames()">刷新群列表</button>
      </div>
      <p class="group-intro">选择收通知的群，填入玩家，点「暂存添加」。核对后再提交，暂存不会立即生效。</p>
      <details class="group-help" id="first-use">
        <summary>第一次用？看一个多群监控的例子</summary>
        <p>例如，让 A 群和 B 群都收到小明的游戏通知。依次勾选 A、B，打开小明的 Steam 个人资料页，复制页面链接粘贴到「输入玩家」，再暂存并确认。</p>
        <p><b>主群</b>负责查询玩家状态。新玩家按勾选顺序优先分给有空位的群，例如 A 群。<b>分发群</b>（例如 B 群）接收同一份状态变化，不会重复查询。已监控的玩家保留原主群。</p>
        <p>要按输入移除监控？只选要移除的群，填写玩家后点「按输入暂存移除」。若移除最后一个群，提交后将停止监控并清理绑定。</p>
        <p>只想给已有玩家增加收通知的群？点页面顶部「找玩家」，勾选玩家后直接选择分发群，不必再填 SteamID。</p>
      </details>
      <div class="settings-grid">
        <div>
          <label class="form-label" for="group-search"><span class="group-step">1</span>选择目标群（可多选）</label>
          <input type="search" class="form-input" id="group-search" aria-describedby="group-note" placeholder="搜索群名或群号" autocomplete="off">
          <div class="relation-tools mt-8">
            <select class="form-input" id="group-sort" aria-label="群聊排序">
              <option value="active">已监控优先</option>
              <option value="new">未监控优先</option>
              <option value="name">按群名</option>
              <option value="id">按群号</option>
            </select>
            <button class="btn btn-sm" id="select-matches">全选匹配群</button>
            <button class="btn btn-sm" id="clear-groups">清空选群</button>
          </div>
          ${listPager("joined")}
          <div id="joined-groups" class="mt-8" role="group" aria-label="匹配的群聊"></div>
          <div id="selected-groups" class="relation-tools mt-8"></div>
          <p id="group-note" class="form-help">勾选的群也会筛选下方玩家。搜索保留已选群；清空选群不会删除监控。</p>
          <p class="form-help" role="status" id="joined-status">正在获取机器人群列表…</p>
        </div>
        <details id="quick-input" open>
          <summary><span class="group-step">2</span>输入玩家</summary>
          <label class="relation-tools mt-8">输入格式
            <select id="quick-mode" class="form-input">
              <option value="ids">普通添加 · 可输入多位玩家</option>
              <option value="lines">逐行导入 · 可附带账号和备注</option>
            </select>
          </label>
          <label for="quick-ids" class="form-label">SteamID、好友码或主页链接</label>
          <textarea class="form-input" id="quick-ids" rows="3" placeholder="粘贴 SteamID、好友码或 Steam 主页链接" aria-describedby="quick-help quick-target"></textarea>
          <p class="form-help" id="quick-help"></p>
          <p id="quick-target" role="status" class="form-help"></p>
          <div class="relation-tools mt-8">
            <button class="btn btn-primary" id="add-monitors">暂存添加</button>
            <button class="btn btn-danger" id="delete-monitors">按输入暂存移除</button>
          </div>
          <details id="manual-target"><summary>找不到群？手动指定群号或完整会话</summary>
            <p id="manual-help" class="form-help">先确认机器人已入群，再刷新群列表。也可以在这里填一个目标，输入后会清空上方选群。多个机器人加入同号群时，请填写完整会话。</p>
            <input class="form-input" id="quick-group" aria-label="手动指定目标群" aria-describedby="manual-help" list="monitor-targets" placeholder="群号 / 平台:GroupMessage:会话ID">
            <datalist id="monitor-targets">${gids.map(g=>`<option value="${escapeAttr(g)}"></option>`).join("")}</datalist>
          </details>
        </details>
      </div>
    </section>
    <section class="card mb-20" id="monitored-panel">
      <div class="relation-tools">
        <h3 class="card-title">管理已监控玩家</h3>
        <strong id="monitor-scope"></strong>
        <label class="filter-switch"><input type="checkbox" id="all-scope"> 查看所有玩家（上方所选群仍为批量增删目标）</label>
        <button class="btn btn-sm" id="all-monitors">查看全部监控玩家</button>
      </div>
      <details class="group-help" id="scope-guide">
        <summary>如何找出漏加的玩家？主群和分发群有什么区别？</summary>
        <p>每位玩家只有一个主群负责查询，其他接收通知的群是分发群。勾选 A、B 两群后，「共同监控」指两群都有的玩家，「仅部分」指只加了一群的玩家。两种角色都算覆盖。</p>
        <p>想补齐漏加的玩家？选「仅部分所选群监控」，勾选玩家，再点「补齐所选群」。想只看由 A 群查询的玩家？只选 A 群，将群聊角色设为「仅主监控群」。</p>
        <p>搜索不会清空勾选，批量操作也包含被搜索隐藏的玩家。「查看全部监控玩家」会清除上方选群和玩家搜索。</p>
      </details>
      <div class="player-filters">
          <div><label class="form-label" for="monitor-search">查找玩家</label>
          <input class="form-input" type="search" id="monitor-search" placeholder="搜索 Steam 昵称、SteamID 或备注"></div>
          <div><label class="form-label" for="monitor-coverage">群聊覆盖范围</label>
          <select class="form-input" id="monitor-coverage" aria-describedby="role-help" disabled>
            <option value="any">任一所选群监控</option>
            <option value="common">所有所选群共同监控</option>
            <option value="partial">仅部分所选群监控</option>
          </select></div>
          <div><label class="form-label" for="monitor-role">群聊角色</label>
          <select class="form-input" id="monitor-role" aria-describedby="role-help" disabled>
            <option value="all">全部关系（主监控或分发）</option>
            <option value="primary">仅主监控群</option>
            <option value="push">仅分发群</option>
          </select></div>
      </div>
      <p class="form-help" id="role-help"></p>
      <div class="settings-grid">
        <div>
          <p id="player-count" role="status"></p>
          <p id="hidden-selection" class="group-intro" hidden>批量操作也会修改搜索隐藏的已选玩家。只想改搜索结果？请先清空勾选，再全选匹配玩家。</p>
          <div class="relation-tools mt-8">
            <button class="btn btn-sm" id="check-players">全选匹配玩家</button>
            <button class="btn btn-sm" id="clear-players">清空勾选</button>
          </div>
          ${listPager("monitor")}
          <div id="monitor-players" class="mt-8" role="group" aria-label="监控玩家"></div>
        </div>
        <div id="relation-editor">
          <div class="relation-tools">
            <strong id="edit-scope"></strong>
            <button class="btn btn-sm" id="edit-selection">结束单人编辑</button>
          </div>
          <p id="edit-hint" class="form-help"></p>
          <details class="group-help" id="edit-guide">
            <summary>分发、补齐、切换主群和移除分别做什么？</summary>
            <p><b>分发：</b>勾选群让它接收通知，取消则移除分发。半选表示部分玩家已有分发，点击可补齐。主群受保护，不参与分发勾选。</p>
            <p><b>补齐：</b>「所选群」只指页面上方勾选的群；「匹配群」指下方搜索结果的所有页，留空时可能是全部群。数字表示待新增的玩家与群的关系数。</p>
            <p><b>设为主群：</b>改由该群查询状态，缺少的关系自动添加。原主群默认继续接收通知，取消保留则移除原主群。取消指定主群可恢复自动选择。</p>
            <p><b>移除：</b>有选群时按群和角色移除。移除主群后由剩余分发群接管；没有剩余群会停止监控并清理绑定。未选群时，停止监控会影响这些玩家的所有群。</p>
          </details>
          <div id="route-panel" hidden>
            <div class="relation-tools mt-8">
              <button class="btn btn-sm" id="fill-missing">补齐所选群</button>
              <button class="btn btn-sm btn-danger" aria-describedby="stop-impact" id="remove-players"></button>
            </div>
            <p id="stop-impact" class="form-help" hidden>未选群。停止监控会移除这些玩家在所有群的监控并清理绑定。只想移除某个群？先在页面上方选群。</p>
            <label class="relation-tools mt-8" id="keep-policy">
              <input type="checkbox" id="keep-old" checked> 更换主群后，原主群继续接收通知
            </label>
            <div class="relation-tools mt-8">
              <input type="search" class="form-input" id="route-search" aria-label="搜索目标群" placeholder="搜索目标群名或群号">
              <button class="btn btn-sm" id="fill-matches" aria-describedby="route-impact">补齐匹配群</button>
            </div>
            <p id="route-impact" class="form-help"></p>
            ${listPager("routes")}
          <div id="route-list" role="group" aria-label="分发与主监控群"></div>
            <button class="btn btn-sm mt-8" id="automatic">取消指定主群</button>
          </div>
        </div>
      </div>
    </section>
    <section class="card mb-20" id="draft-panel" aria-label="监控关系待提交">
      <div class="relation-tools">
        <strong id="draft-count" role="status"></strong>
        <button class="btn btn-sm" id="draft-undo">撤销上次操作</button>
        <button class="btn btn-sm" id="draft-clear">清空草稿</button>
        <button class="btn btn-primary" id="draft-submit">核对并提交</button>
      </div>
      <p id="draft-notice" class="group-intro" hidden></p>
      <details class="mt-8" id="draft-review">
        <summary id="draft-summary">查看变更明细</summary>
        <div id="draft-items"></div>
      </details>
      <div class="relation-tools">
        <span id="draft-status" role="status"></span>
        <button class="btn btn-sm" id="draft-read" hidden>重新读取关系</button>
      </div>
      <div id="quick-result" role="status" style="white-space:pre-wrap;overflow-wrap:anywhere"></div>
    </section>
    <div class="relation-tools mb-16">
      <h3 class="card-title" id="bind-title">群详情与账号绑定</h3>
      <button class="btn btn-sm" onclick="addGroup()">手动添加空监控组</button>
    </div>
    <p class="group-intro mb-16">点群名查看已保存的玩家，不会改变上方选群。绑定可将 Steam 玩家关联到 QQ 或用户 OpenID；点绑定账号或备注可修改备注，点 × 解绑。</p>
    <details class="group-help mb-16">
      <summary>哪些操作立即保存？删除群会让机器人退群吗？</summary>
      <p>添加空监控组只建立群记录，不添加玩家。建空组、绑定、修改备注和解绑在各自弹窗确认后直接保存，不进入草稿。</p>
      <p>「添加或导入」只预填目标群。「暂存移除」只针对该群的一位玩家。「删除群」会预览整个群受影响的玩家，提交后清理该群的监控和投递设置，不会让机器人退群。</p>
    </details>
    <div class="groups-layout"><div class="card">${listPager("detail-groups")}<div id="group-list"></div></div><div class="card" id="group-detail">
      <div id="group-detail-header"></div>${listPager("detail-players")}
      <div id="group-detail-body"><div class="empty-state">暂无监控群，请先在上方添加监控</div></div>
    </div></div>
    <details class="card mb-20" id="notify-panel">
      <summary>通知偏好 · 按接收群设置</summary>
      <p class="form-help">先选实际接收消息的群，点「读取偏好」，再决定修改全群还是某位玩家。这里只控制播报，不会停止监控或时长记录。</p>
      <div class="relation-tools mt-8">
        <label for="notify-target">接收群</label>
        <input class="form-input" id="notify-target" list="monitor-targets" placeholder="选择或输入群号 / 群 OpenID" autocomplete="off">
        <button class="btn btn-sm" id="notify-load">读取偏好</button>
      </div>
      <p class="form-help" role="status" id="notify-status"></p>
      <div id="notify-editor" hidden>
        <p class="form-help">先看玩家设置，再看群设置，最后看全局设置。「恢复继承」会移除当前范围的自定义设置；静默时段内不播报。</p>
        <label class="form-label" for="notify-scope">编辑范围</label>
        <select class="form-input" id="notify-scope"></select>
        <div class="settings-grid mt-8">
          <label>静默时段<select class="form-input" id="notify-quiet"></select></label>
          <div class="relation-tools" id="notify-hours">
            <label>开始<select class="form-input" id="notify-start-hour"></select></label>
            <label>结束<select class="form-input" id="notify-end-hour"></select></label>
          </div>
        </div>
        <p class="form-help" id="notify-effective"></p>
        <div class="settings-grid mt-8">
          ${Object.entries(prefs.kinds).map(([kind,label])=>`<label id="notify-row-${kind}">${label}<select class="form-input" id="notify-kind-${kind}"></select></label>`).join("")}
        </div>
        <div class="relation-tools mt-8">
          <button class="btn btn-sm" id="notify-reset">当前范围恢复继承</button>
          <span class="form-help">修改自动加入下方草稿，核对并提交后生效。</span>
        </div>
      </div>
    </details>
    <section class="card mb-20" id="group-maintenance">
      <div class="relation-tools">
        <h3 class="card-title">监控维护</h3>
        <button class="btn btn-sm" id="health-check" aria-controls="health-status health-report">监控健康检查</button>
        <button class="btn btn-sm" id="repair-plan">预览可修复项</button>
        <button class="btn btn-sm" id="monitor-history">近期变更</button>
      </div>
      <p class="group-intro">收不到通知？先做「监控健康检查」，只检查已保存的数据。点「预览可修复项」查看建议，确认提交后才会修改。「近期变更」可查本次运行的操作和自动备份状态。</p>
      <pre class="form-help" hidden id="history-output"></pre>
      <p class="form-help" id="health-status" role="status"></p>
      <details id="health-report" class="mt-8" hidden>
        <summary>检查明细</summary>
        <ul id="health-items" aria-label="监控健康检查明细"></ul>
      </details>
      <details id="backup-panel" class="mt-8">
        <summary>监控备份、恢复与配置导出</summary>
        <p class="form-help">大批量修改前先「创建备份」。要回到旧状态，在备份列表里预览差异。恢复会替换全部监控关系，不限于上方选群。</p>
        <p class="form-help">仅备份全部已提交的主群、分发关系、群投递会话、监控与成就开关、监控玩家绑定和备注。不含草稿、配置、密钥、游戏进度或历史记录。</p>
        <div class="relation-tools mt-8">
          <button class="btn btn-primary btn-sm" id="backup-create" aria-describedby="backup-guard" disabled>创建备份</button>
          <button class="btn btn-sm" id="backup-refresh">刷新备份列表</button>
          <button class="btn btn-sm" id="export-settings">导出配置</button>
          <select class="form-input" style="max-width:14em" id="upload-kind">
            <option value="upload">导入监控快照文件</option>
            <option value="settings">恢复常规配置</option>
            <option value="delivery">恢复通知及榜单订阅</option>
          </select>
          <input type="file" id="backup-file" accept=".json,application/json" aria-label="备份文件">
          <button class="btn btn-sm" id="backup-upload">读取文件</button>
          <span id="backup-guard" class="form-help"></span>
        </div>
        <p class="form-help">「导出配置」保存常用轮询、通知及榜单设置，不含密钥。恢复前先导出当前配置，再选择恢复类型和对应的可信 JSON 文件，点「读取文件」预览。上传不会直接恢复。</p>
        <p class="form-help" id="backup-status" role="status"></p>
        <ul id="backup-items" aria-label="监控备份列表"></ul>
      </details>
    </section>
    <details class="card mb-20" id="advanced-import">
      <summary>高级导入 · 监控映射</summary>
      <p class="form-help">仅在已有「玩家与群的对应清单」时使用。普通添加请用页面第一项。这是配置中的增量导入清单，不是实时监控列表。删行只移出清单，不会停止监控。要重新导入已处理的行，请先删行并保存，再添加。</p>
      <label class="form-label" for="cfg-mapping">每行 SteamID64|群号 或 SteamID64|平台:GroupMessage:会话ID</label>
      <textarea id="cfg-mapping" class="form-input" placeholder="格式示例：76561198000000001|123456789" rows="5" spellcheck="false" disabled></textarea>
      <div class="relation-tools mt-8">
        <button class="btn btn-primary" id="mapping-stage" disabled>暂存映射变更</button>
        <button class="btn btn-sm" id="mapping-reload">重新读取映射</button>
        <span role="status" id="mapping-status"></span>
      </div>
    </details>
    <div class="modal-overlay" id="bind-modal"><div class="modal" style="max-width:360px"><div class="modal-title">绑定账号</div>
      <div class="form-group"><label class="form-label">QQ号 / 用户 OpenID</label><input id="bind-qq" class="form-input"></div>
      <div class="form-group"><label class="form-label">备注名（可选）</label><input id="bind-nick" class="form-input"></div>
      <div class="modal-actions"><button class="btn" onclick="document.getElementById('bind-modal').classList.remove('show')">取消</button><button class="btn btn-primary" id="bind-confirm">确认</button></div></div></div>`;
  let sel=gids[0]||null;
  let groupNames=Object.create(null),groupAliases=Object.create(null),groupEnabled=Object.create(null);
  async function editGroupOption(gid,rename){
    if(!allowIndependentAction()||!revision)return;
    const change={group_id:gid,graph_revision:revision};
    if(rename){
      const previous=groupAliases[gid]||"";
      const value=await showPageDialog({title:"群备注 · "+gid,label:"仅作本地显示，最多 48 字。清空恢复群名。",mode:"prompt",value:previous});
      if(value===null||value===previous)return;
      if(Array.from(value).length>48){toast("备注最多 48 字","error");return}
      Object.assign(change,{alias:value,previous});
    }else{
      change.enabled=!groupEnabled[gid];
      const action=change.enabled?"恢复监控或分发接收":"暂停监控及分发接收";
      if(!await pageConfirm(`${action}：${groupNames[gid]||gid}（${gid}）？立即保存，不删除玩家。主群暂停后，依赖它的分发群也会停止获取新状态。`))return;
    }
    if(!panel.isConnected||!allowIndependentAction())return;
    groupCommit.busy=true;
    renderDraft();
    try{
      const result=await API.post("/api/groups/preferences",change);
      if(!result?.ok)throw new Error(result?.message||result?.error||"群设置未确认");
      if(!rename){
        groupCommit.readRequired="saved";
        await readBack();
        if(groupCommit.readRequired)throw new Error("未能回读监控关系");
      }
      const read=await loadNames(false);
      if(!read||(rename?(groupAliases[gid]||"")!==change.alias:groupEnabled[gid]!==change.enabled))
        throw new Error("群设置回读不一致");
      toast(rename?"已更新本地备注":change.enabled?"已恢复监控或分发接收":"已暂停监控或分发接收");
    }catch(error){
      toast((error.message||"请求失败")+"，请重新读取核对，勿重复提交","error");
    }finally{groupCommit.busy=false;if(panel.isConnected)renderDraft()}
  }
  const list=document.getElementById("group-list");
  const groupRows=new Map();
  const detailHeader=document.getElementById("group-detail-header");
  const detailBody=document.getElementById("group-detail-body");
  function listLabel(gid){
    const name=groupNames[gid]||`群${gid}`;
    const label=name===gid?escapeHtml(gid):`<div style="font-weight:500">${escapeHtml(name)}</div><div style="font-size:11px;color:var(--text-muted)">${escapeHtml(gid)}</div>`;
    return label+`<span style="color:var(--text-muted);margin-left:8px">(${groups[gid].length}人)</span>`;
  }
  function renderList(){
    groupRows.clear();
    list.replaceChildren(...detailGroups.rows(gids).map(gid=>{
      const row=element("div","","group-list-item");
      if(gid===sel)row.classList.add("active");
      row.style.cssText="display:flex;justify-content:space-between;align-items:center";
      row.onclick=()=>window.selG(gid);
      const label=element("div");
      label.style.flex="1";
      label.innerHTML=listLabel(gid);
      groupRows.set(gid,{row,label});
      const remove=element("button","删除群","btn btn-danger btn-sm");
      remove.style.cssText="padding:2px 6px;font-size:11px";
      remove.title="暂存整群删除";
      remove.onclick=event=>{event.stopPropagation();window.delGroup(gid)};
      row.append(label,remove);
      return row;
    }));
  }
  window.selG=g=>{
    if(g===sel)return;
    groupRows.get(sel)?.row.classList.remove("active");
    sel=g;
    groupRows.get(sel)?.row.classList.add("active");
    detailPlayers.reset();
    renderDetail(g);
  };
  function renderDetailHeader(gid){
    const gname=groupNames[gid]||`群${gid}`;
    const tools=revision&&Object.hasOwn(groupEnabled,gid)?`
      <button id="group-alias" class="btn btn-sm">群备注</button>
      <button id="group-switch" class="btn btn-sm">${groupEnabled[gid]?"暂停监控":"恢复监控"}</button>`:"";
    detailHeader.innerHTML=`<div class="flex-between mb-16"><div><span class="card-title" style="margin-bottom:0">${escapeHtml(gname)}</span>${gname!==`群${gid}`&&gname!==gid?`<div style="font-size:12px;color:var(--text-muted);margin-top:4px">ID: ${escapeHtml(gid)}</div>`:``}</div><div class="flex gap-8 flex-wrap"><button class="btn btn-primary btn-sm" onclick="prepareGroupInput(${jsArg(gid)})">添加或导入</button>${tools}</div></div>`;
    if(tools){
      byId("group-alias").onclick=()=>editGroupOption(gid,true);
      byId("group-switch").onclick=()=>editGroupOption(gid,false);
    }
  }
  async function renderDetail(gid){
    renderDetailHeader(gid);
    const ps=detailPlayers.rows(groups[gid]||[]), d=detailBody;
    if(!ps.length){
      d.innerHTML='<div class="empty-state"><span class="mdi mdi-account-off"></span><p>暂无玩家</p></div>';
      return;
    }
    let h='<table class="table"><thead><tr><th></th><th>玩家</th><th style="width:140px">绑定账号</th><th>备注</th><th>状态</th><th>操作</th></tr></thead><tbody>';
    ps.forEach(p=>{const bg=p.gameid?'<span class="badge badge-playing">游戏中</span>':p.personastate>0?'<span class="badge badge-online">在线</span>':'<span class="badge badge-offline">离线</span>';const b=binds[p.sid];const qqCell=b?`<span class="monospace" onclick="editBindNick(${jsArg(p.sid)},${jsArg(b.qq)},${jsArg(b.nickname)})" style="cursor:pointer" title="点击修改备注">${escapeHtml(b.qq)}</span><button class="btn btn-danger btn-sm" style="padding:0 5px;margin-left:6px;font-size:10px" onclick="event.stopPropagation();unbindQQ(${jsArg(p.sid)},${jsArg(b.qq)})" title="解绑">✕</button>`:`<button class="btn btn-sm" onclick="showBindModal(${jsArg(p.sid)})" title="绑定QQ">绑定</button>`;const nickCell=b?`<span onclick="editBindNick(${jsArg(p.sid)},${jsArg(b.qq)},${jsArg(b.nickname)})" style="cursor:pointer;color:var(--accent)" title="点击修改备注">${escapeHtml(b.nickname&&b.nickname!=="*"?b.nickname:"-")}</span>`:"-";h+=`<tr><td><div data-avatar-sid="${escapeAttr(p.sid)}" style="width:28px;height:28px;border-radius:6px;background:var(--bg-tertiary);display:flex;align-items:center;justify-content:center"><span class="mdi mdi-loading mdi-spin" style="font-size:14px;color:var(--text-muted)"></span></div></td><td>${escapeHtml(p.name)}</td><td>${qqCell}</td><td>${nickCell}</td><td>${bg}</td><td><button class="btn btn-danger btn-sm" onclick="stageGroupRemoval(${jsArg(gid)},${jsArg(p.sid)})">暂存移除</button></td></tr>`});
    h+='</tbody></table>';d.innerHTML=h;
    for(const p of ps){
      const el=document.querySelector(`[data-avatar-sid="${CSS.escape(String(p.sid))}"]`);
      loadAvatar(p.sid).then(av=>{
        if(el?.isConnected&&av)el.innerHTML=`<img src="${safeImageUrl(av)}" style="width:28px;height:28px;border-radius:6px;background:var(--bg-tertiary)">`;
      });
    }
  }
  const search=document.getElementById("group-search");
  const picker=document.getElementById("joined-groups");
  const manual=document.getElementById("quick-group");
  const inputMode=document.getElementById("quick-mode");
  const inputIds=document.getElementById("quick-ids");
  const restoredInput=groupBatch?.input||pendingInput;
  inputMode.value=restoredInput?.mode||"ids";
  if(restoredInput){
    inputIds.value=restoredInput.ids;
    manual.value=restoredInput.manual;
    document.getElementById("quick-input").open=true;
    document.getElementById("manual-target").open=!!manual.value;
    pendingInput=null;
  }
  const status=document.getElementById("joined-status");
  let directory=[],notice="";
  const selected=new Map();
  const platformCounts=new Map();
  const checked=new Set();
  const panel=document.getElementById("monitored-panel");
  const playerList=document.getElementById("monitor-players");
  const playerSearch=document.getElementById("monitor-search");
  const roleFilter=document.getElementById("monitor-role");
  const coverageFilter=document.getElementById("monitor-coverage");
  const byId=id=>document.getElementById(id);
  // Local navigation only. Opening a section must never stage a change.
  for(const [link,target] of Object.entries({
    players:"monitored-panel",bind:"bind-title",notify:"notify-panel",
    maintain:"group-maintenance",import:"advanced-import",draft:"draft-panel",
  })){
    byId("jump-"+link).onclick=()=>{
      const area=byId(target);
      if(area.inert){
        toast("请先处理待提交的内容，再编辑其他项目。","error");
        return;
      }
      if(area.tagName==="DETAILS")area.open=true;
      const heading=area.tagName==="DETAILS"?area.querySelector("summary"):area;
      if(heading===area)heading.tabIndex=-1;
      heading.focus({preventScroll:true});
      area.scrollIntoView({block:"start"});
    };
  }
  const detailGroups=listWindow(byId,"detail-groups",list,renderList);
  const detailPlayers=listWindow(byId,"detail-players",detailBody,()=>renderDetail(sel),24);
  const routeSearch=byId("route-search"), routeList=byId("route-list");
  const keepOld=byId("keep-old");
  roleFilter.value=filters.role||"all";
  coverageFilter.value=filters.coverage||"any";
  playerSearch.value=filters.query||"";
  let scopeKey="", focusSid="", matching=[], pending=new Map();
  let scopedPlayers=[], playerRows=new Map();
  let editKey="", policyOverride;

  function groupLabel(id){
    const name=groupNames[id]||selected.get(id)?.name;
    return name && name!==id ? name+" ("+id+")" : id;
  }

  function playerLabel(p){
    const nick=binds[p.sid]?.nickname;
    const alias=nick && nick!=="*" ? nick : p.name;
    const note=alias && alias!==p.sid && alias!==p.steam ? " · 备注 "+alias : "";
    return (p.steam||"昵称待同步")+" · "+p.sid+note;
  }

  function element(tag,text,className){
    const el=document.createElement(tag);
    if(text)el.textContent=text;
    if(className)el.className=className;
    return el;
  }

  const notifyPanel=byId("notify-panel"),notifyTarget=byId("notify-target"),notifyLoad=byId("notify-load");
  const notifyScope=byId("notify-scope"),notifyStatus=byId("notify-status"),quietMode=byId("notify-quiet");
  const startHour=byId("notify-start-hour"),endHour=byId("notify-end-hour");
  const notificationBatch=()=>groupBatch?.kind==="notifications"?groupBatch:null;
  let notifyBase=null,notifyLoading=false;
  function options(select,rows,value){
    select.replaceChildren(...rows.map(([id,text])=>{
      const option=element("option",text);
      option.value=id;
      return option;
    }));
    select.value=value;
  }
  function notifyPlayer(sid){
    return players.has(sid)?playerLabel(players.get(sid)):sid;
  }
  function showPreferences(view,sid=""){
    notifyBase=view;
    notifyPanel.open=true;
    notifyTarget.value=view.group_id;
    options(notifyScope,[["","群默认"],...view.players.map(id=>[id,notifyPlayer(id)])],
      view.players.includes(sid)?sid:"");
    if(!startHour.children.length){
      const hours=Array.from({length:24},(_,h)=>[String(h),String(h).padStart(2,"0")+":00"]);
      options(startHour,hours,"23");
      options(endHour,hours,"8");
    }
    notifyStatus.textContent=groupLabel(view.group_id)+" · "+view.players.length+" 位玩家 · "+
      (view.rank_subscribed?"已订阅榜单":"未订阅榜单")+
      (view.readonly?" · 只读，请检查通知配置文件和权限后重载。":"");
    paintPreferences();
  }
  function lockPreferences(){
    const batch=notificationBatch();
    const locked=groupCommit.busy||notifyLoading||!!groupCommit.readRequired||
      !!batch?.stale||(hasDraft()&&!batch);
    notifyTarget.disabled=notifyLoad.disabled=locked||!!batch;
    byId("notify-editor").hidden=!notifyBase;
    byId("notify-editor").inert=locked||!!notifyBase?.readonly;
  }
  function paintPreferences(){
    lockPreferences();
    if(!notifyBase)return;
    const batch=notificationBatch();
    const settings=batch&&!batch.stale?batch.request.payload.settings:notifyBase.settings;
    const sid=notifyScope.value,layer=sid?settings.players?.[sid]||{}:settings;
    const parent=sid?settings:{},defaults=notifyBase.defaults;
    const inherited=parent.notify_quiet_hours??defaults.notify_quiet_hours;
    const quiet=layer.notify_quiet_hours;
    const [start,end]=(quiet||inherited||"23,8").split(",");
    const custom=quiet!==undefined&&start!==end;
    options(quietMode,[["","继承 · "+prefs.quietLabel(inherited)],["off","不静默"],["window","指定时段"]],
      quiet===undefined?"":custom?"window":"off");
    startHour.value=start;
    endHour.value=end;
    startHour.disabled=endHour.disabled=!custom;
    byId("notify-effective").textContent="当前："+prefs.quietLabel(quiet??inherited)+
      "。按服务器本地时间，结束整点恢复播报，起止相同表示不静默。";
    for(const kind of Object.keys(prefs.kinds)){
      const hidden=kind==="rank"&&!!sid;
      byId("notify-row-"+kind).hidden=hidden;
      if(hidden)continue;
      const enabled=parent.types?.[kind]??defaults.types[kind];
      options(byId("notify-kind-"+kind),[["","继承 · "+(enabled?"开启":"关闭")],["on","开启"],["off","关闭"]],
        layer.types?.[kind]===undefined?"":layer.types[kind]?"on":"off");
    }
    byId("notify-reset").disabled=!layer.types&&quiet===undefined;
  }
  function editPreference(field,value){
    const previous=notificationBatch(),sid=notifyScope.value;
    if(!panel.isConnected||!notifyBase||byId("notify-editor").inert||pageDialogResolve||
       (sid&&!notifyBase.players.includes(sid))||(sid&&field==="rank"))return;
    const current=previous?.request.payload.settings||notifyBase.settings;
    const settings=prefs.edit(current,sid,field,value);
    if(!prefs.diff(current,settings).length)return paintPreferences();
    const gid=notifyBase.group_id;
    const lines=prefs.diff(notifyBase.settings,settings).map(row=>
      (row.sid?notifyPlayer(row.sid):"群默认")+" · "+row.text);
    groupBatch=lines.length?{
      kind:"notifications",label:"通知偏好 · "+groupLabel(gid),lines:[lines.join("\n")],previous,base:notifyBase,sid,
      request:{path:prefs.path,payload:{group_id:gid,revision:notifyBase.revision,settings}},
    }:null;
    groupCommit.message=lines.length?"通知偏好已暂存，可继续调整本群其他玩家。":"";
    groupCommit.result="";
    byId("draft-review").open=!!lines.length;
    paintPreferences();
    renderDraft();
  }
  notifyScope.onchange=paintPreferences;
  for(const kind of Object.keys(prefs.kinds)){
    const field=byId("notify-kind-"+kind);
    field.onchange=()=>editPreference(kind,field.value===""?undefined:field.value==="on");
  }
  quietMode.onchange=()=>editPreference("quiet",quietMode.value===""?undefined:quietMode.value==="off"?"0,0":
    startHour.value===endHour.value?"23,8":startHour.value+","+endHour.value);
  startHour.onchange=endHour.onchange=()=>editPreference("quiet",startHour.value+","+endHour.value);
  byId("notify-reset").onclick=()=>editPreference("reset");
  notifyPanel.ontoggle=()=>{
    if(notifyPanel.open&&!notifyTarget.value)notifyTarget.value=selected.size===1?[...selected.keys()][0]:sel||"";
  };
  notifyTarget.oninput=()=>{
    if(notifyTarget.disabled)return;
    notifyBase=null;
    notifyStatus.textContent="";
    lockPreferences();
  };
  async function fetchPreferences(gid){
    return prefs.view(await API.get(prefs.path+"?group_id="+encodeURIComponent(gid)),gid);
  }
  notifyLoad.onclick=async()=>{
    if(!panel.isConnected||notifyLoad.disabled||pageDialogResolve)return;
    const gid=notifyTarget.value.trim();
    if(!gid){notifyStatus.textContent="请先指定接收群。";return}
    notifyLoading=true;
    notifyBase=null;
    lockPreferences();
    notifyStatus.textContent="正在读取通知偏好…";
    try{
      const view=await fetchPreferences(gid);
      if(panel.isConnected)showPreferences(view);
    }catch{
      notifyStatus.textContent="读取失败，请检查登录状态、接收群和通知配置后重试。";
    }finally{
      notifyLoading=false;
      if(panel.isConnected)lockPreferences();
    }
  };
  const restoredPrefs=notificationBatch()||groupCommit.notificationCheck;
  if(restoredPrefs)showPreferences(restoredPrefs.base,restoredPrefs.sid);

  function discardPreferences(batch,undo){
    if(groupCommit.notificationCheck===batch&&groupCommit.readRequired==="conflict"){
      // A removed group can no longer be read. Discard the rejected draft and its stale baseline together.
      groupCommit.notificationCheck=null;
      groupCommit.readRequired="";
      notifyBase=null;
      notifyStatus.textContent="已撤销过期草稿，请重新选择接收群并读取偏好。";
      groupCommit.message="";
    }
    groupBatch=undo&&notifyBase&&!groupCommit.notificationCheck?batch.previous:null;
    if(undo&&notifyBase)notifyScope.value=notifyBase.players.includes(batch.sid)?batch.sid:"";
    paintPreferences();
  }

  async function readPreferencesBack(batch){
    const reason=groupCommit.readRequired;
    try{
      const {group_id,settings}=batch.request.payload;
      const fresh=await fetchPreferences(group_id);
      if(!panel.isConnected||groupCommit.notificationCheck!==batch)return;
      const matched=!prefs.diff(settings,fresh.settings).length;
      groupCommit.notificationCheck=null;
      groupCommit.readRequired="";
      if(groupBatch===batch){
        groupBatch=matched?null:{...batch,base:fresh,stale:true,previous:null};
      }
      groupCommit.message=matched?(reason==="saved"?"通知偏好已保存并回读。":"当前偏好与草稿一致，请勿重复提交。"):
        groupBatch?"通知偏好已变化，保留原草稿供核对。请撤销后按最新偏好重新编辑。":
          "当前通知偏好与提交内容不同，请核对回读结果，勿重复提交。";
      showPreferences(fresh,batch.sid);
    }catch{
      groupCommit.message="通知偏好回读失败，请重新读取核对，勿重复提交。";
    }
  }

  const healthButton=byId("health-check"),healthStatus=byId("health-status");
  const healthReport=byId("health-report"),healthItems=byId("health-items");
  let healthVersion=0;

  function clearHealth(message){
    healthItems.replaceChildren();
    healthReport.hidden=true;
    healthStatus.textContent=message;
  }

  function invalidateHealth(){
    if(!healthVersion)return;
    healthVersion++;
    clearHealth("监控关系可能已变化，请重新检查。");
  }

  function healthRow(issue){
    const row=element("li");
    const {code,group_id:gid,steamid:sid,size,limit}=issue;
    const labels=[];
    if(gid)labels.push("群 "+groupLabel(gid));
    if(code==="successor"&&issue.target)labels.push("建议主群 "+groupLabel(issue.target));
    if(sid){
      const steam=players.get(sid)?.steam;
      labels.push("玩家 "+(steam?steam+" ("+sid+")":sid));
    }
    if(code==="capacity_full"||code==="capacity_exceeded")labels.push("主监控 "+size+" / "+limit);
    row.append(element("strong",healthLabels.get(code)||"未识别的检查项"));
    if(labels.length)row.append(element("span",labels.join(" · ")));
    if(code==="successor"&&sid&&players.get(sid)?.routes.has(issue.target)){
      const suggest=element("button","暂存切主","btn btn-sm");
      suggest.onclick=()=>stage([{sid,type:"promote",group:issue.target,keepOld:true}]);
      row.append(suggest);
    }
    if(sid&&players.has(sid)){
      const locate=element("button","定位玩家","btn btn-sm");
      locate.onclick=()=>{
        if(groupCommit.busy)return;
        selected.clear();
        playerSearch.value=sid;
        renderGroupScope();
        setEditFocus(sid);
        playerList.scrollIntoView({block:"nearest"});
      };
      row.append(locate);
    }else if(gid&&gids.includes(gid)){
      const detail=element("button","查看群详情","btn btn-sm");
      detail.onclick=()=>{window.selG(gid);detailHeader.scrollIntoView({block:"nearest"})};
      row.append(detail);
    }
    return row;
  }

  healthButton.onclick=async()=>{
    if(healthButton.disabled||groupCommit.busy||!panel.isConnected)return;
    const current=++healthVersion;
    healthButton.disabled=true;
    clearHealth("正在检查全部已保存的监控关系，不含草稿…");
    try{
      const result=await API.get("/api/groups/health?suggest=1");
      if(!panel.isConnected||current!==healthVersion)return;
      const count=n=>Number.isSafeInteger(n)&&n>=0;
      if(!result||result.error||result.ok===false||result.status==="error"||
         !count(result.group_count)||!count(result.player_count)||!Array.isArray(result.issues)){
        throw new Error("invalid health report");
      }
      const issues=result.issues;
      const scope="全部已保存的监控（不含草稿） · "+result.group_count+" 个群 · "+result.player_count+" 位玩家";
      healthStatus.textContent=scope+" · "+(issues.length?issues.length+" 项需要关注":
        result.group_count?"未发现异常":"暂无监控关系");
      if(issues.length){
        for(const issue of [...issues,...(result.suggestions||[])])healthItems.append(healthRow(issue));
        healthReport.hidden=false;
        healthReport.open=true;
        healthItems.scrollTop=0;
      }
    }catch(error){
      if(!panel.isConnected||current!==healthVersion)return;
      const status=Number(error?.response?.status??error?.statusCode??error?.status);
      clearHealth([401,403].includes(status)?"请登录有权限的管理账号后重新检查。":
        "健康检查失败，请检查管理后台连接后重试。");
    }finally{
      healthButton.disabled=false;
    }
  };

  const backupPanel=byId("backup-panel"),backupItems=byId("backup-items");
  const backupCreate=byId("backup-create"),backupRefresh=byId("backup-refresh");
  const backupStatus=byId("backup-status"),backupGuard=byId("backup-guard");
  const backupPath="/api/groups/backups";
  const previewButtons=new Set();
  let backupLoading=false,backupReady=false;

  function syncBackupControls(){
    const busy=groupCommit.busy||backupLoading;
    const reason=groupBatch?.kind==="restore"?"请先取消当前恢复预览。":
      groupCommit.readRequired?"请先重新读取监控关系并核对结果。":
      hasDraft()?"请先提交或撤销现有草稿。":
      mappingEdit||quickInput()?"请先处理未提交的导入或映射输入。":"";
    backupGuard.textContent=reason;
    backupRefresh.disabled=busy||groupBatch?.kind==="restore"||!!groupCommit.restoreCheck;
    backupCreate.disabled=busy||!backupReady||!!reason;
    for(const button of previewButtons)button.disabled=backupCreate.disabled;
  }

  function backupSummary(item){
    if(typeof item?.id!=="string"||!/^[0-9a-f]{32}$/.test(item.id))throw new Error();
    const {id,valid,version,created_at,group_count,player_count}=item;
    if(valid===false)return {id,valid,reason:item.reason==="capacity"?"capacity":"invalid"};
    const count=n=>Number.isSafeInteger(n)&&n>=0;
    if(valid!==true||version!==1||!count(group_count)||!count(player_count)||
       typeof created_at!=="string"||!/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/.test(created_at)||
       new Date(created_at).toISOString()!==created_at.replace("Z",".000Z"))throw new Error();
    const summary={id,valid,version,created_at,group_count,player_count};
    Object.defineProperty(summary,"source",{value:item.source});
    return summary;
  }

  function backupRow(item){
    const shortId="#"+item.id.slice(0,8);
    if(!item.valid)return element("li",shortId+(item.reason==="capacity"?" · 超出当前群容量，调高后再恢复":" · 校验失败，不可用"),"draft-warning");
    const row=element("li");
    row.append(element("strong",new Date(item.created_at).toLocaleString("zh-CN",{hour12:false})),
      element("span",item.group_count+" 个群 · "+item.player_count+" 位玩家"),
      element("span","v"+item.version+" · "+shortId+" · "+(({manual:"手动",automatic:"自动",protection:"恢复前",imported:"导入"})[item.source]||"旧版")));
    const button=element("button","预览恢复","btn btn-sm");
    button.setAttribute("aria-label","预览恢复备份 "+shortId);
    button.onclick=()=>previewRestore(item,button);
    previewButtons.add(button);
    const download=element("button","下载","btn btn-sm");
    download.onclick=()=>downloadFile({kind:"download",id:item.id},"monitor-"+item.id);
    row.append(download,button);
    return row;
  }

  const {downloadFile,inspectPlayer}=bindMaintenance({
    byId,panel,queueBatch,renderDraft,playerLabel,groupLabel,prefs
  });

  async function readBackupList(){
    const result=await API.get(backupPath+"?details=1");
    if(result?.error||result?.status==="error"||result?.ok===false||!Array.isArray(result?.backups))throw result;
    const items=result.backups.map(backupSummary);
    if(new Set(items.map(item=>item.id)).size!==items.length)throw new Error();
    return items;
  }

  function showBackupList(items,created=null){
    previewButtons.clear();
    backupItems.replaceChildren();
    for(const item of items)backupItems.append(backupRow(item));
    backupItems.scrollTop=0;
    backupStatus.textContent=(created?"已创建备份 #"+created.id.slice(0,8)+"。":"")+
      (items.length?"共 "+items.length+" 份备份 · 时间按本地时区显示":"暂无监控备份。");
    backupReady=true;
  }

  async function loadBackups(create=false){
    if(!panel.isConnected||backupLoading||groupCommit.busy||pageDialogResolve||
       groupBatch?.kind==="restore"||groupCommit.restoreCheck)return;
    syncBackupControls();
    if(create&&backupCreate.disabled)return;
    backupLoading=true;
    backupReady=false;
    previewButtons.clear();
    backupItems.replaceChildren();
    backupStatus.textContent=create?"正在备份已提交的监控关系…":"正在读取备份列表…";
    let created=null;
    try{
      if(create){
        groupCommit.busy=true;
        renderDraft();
        const result=await API.post(backupPath,{});
        if(!panel.isConnected)return;
        if(result?.ok!==true||result.error||result.status==="error"||result.backup?.valid!==true)throw result;
        created=backupSummary(result.backup);
        backupStatus.textContent="备份已创建，正在核对列表…";
      }else syncBackupControls();
      const items=await readBackupList();
      if(!panel.isConnected)return;
      if(created&&!items.some(item=>sameRows(item,created)))throw new Error();
      showBackupList(items,created);
    }catch(error){
      if(!panel.isConnected)return;
      const status=Number(error?.response?.status??error?.statusCode??error?.status);
      const denied=[401,403].includes(status);
      if(create&&!created){
        backupStatus.textContent=denied?"请登录有权限的管理账号后刷新列表。":
          status===409?"创建被拒绝，请检查监控健康状态并核对已保存的数据后刷新列表。":
          "创建结果未知，请先刷新备份列表核对，勿重复创建。";
      }else{
        backupStatus.textContent=(created?"备份已创建，列表核对失败，勿重复创建。":"读取备份列表失败。")+
          (denied?"请登录有权限的管理账号后刷新列表。":"请检查后台连接和备份目录权限，再刷新备份列表。");
      }
    }finally{
      backupLoading=false;
      if(create){
        groupCommit.busy=false;
        byId("monitored-panel")?.repaintDraft?.();
      }else if(panel.isConnected)syncBackupControls();
    }
  }
  backupPanel.ontoggle=()=>{if(backupPanel.open)return loadBackups()};
  backupRefresh.onclick=()=>loadBackups();
  backupCreate.onclick=()=>loadBackups(true);
  inputIds.oninput=()=>{syncBackupControls();updateQuickGuide()};

  // Display only the public schema. A malformed diff is not an empty restore.
  function restoreDetails(report){
    const requireValid=ok=>{if(!ok)throw new Error("invalid restore preview")};
    const count=n=>Number.isSafeInteger(n)&&n>=0;
    const sid=s=>typeof s==="string"&&/^\d{17}$/.test(s);
    const gid=g=>typeof g==="string"&&/^(?:\d+|[A-Za-z0-9_-]{8,128})$/.test(g);
    const list=(values,valid)=>Array.isArray(values)&&values.every(valid);
    const {changed,players:changes,groups:affected,issues,high_impact:h}=report;
    requireValid(Array.isArray(changes)&&Array.isArray(affected)&&Array.isArray(issues)&&
      changed===!!(changes.length||affected.length));
    const impact=[["removed_groups","移除群"],["stopped","停止监控"],["switched","切主"],
      ["removed_routes","移除分发"],["removed_bindings","移除绑定"],["changed_sessions","投递会话变化"]];
    requireValid(impact.every(([key])=>count(h[key])));
    const warning=impact.filter(([key])=>h[key]).map(([key,label])=>label+" "+h[key]).join(" · ");
    const lines=["按备份替换已保存的监控关系，不回退游戏进度。以下包含筛选范围外的变化。"];
    function relation({primary,routes}){
      requireValid((primary===null||gid(primary))&&(routes===null||list(routes,gid)));
      return relationLabel({primary,routes:routes||[]})+(routes?.length===0?"（显式空列表）":"");
    }
    for(const {steamid,before,after,bindings:b} of changes){
      requireValid(sid(steamid)&&[b.added,b.removed,b.renamed].every(count));
      const bindings=b.added||b.removed||b.renamed?
        "｜绑定新增 "+b.added+"、移除 "+b.removed+"、备注变更 "+b.renamed:"";
      lines.push("玩家 "+steamid+"｜"+relation(before)+" → "+relation(after)+bindings);
    }
    function groupView(view){
      if(view===null)return "不存在";
      const {registered,primary,push,session,monitor,achievement}=view;
      requireValid(list(primary,sid)&&list(push,sid)&&typeof registered==="boolean"&&typeof session==="boolean"&&
        [monitor,achievement].every(value=>value===null||typeof value==="boolean"));
      const flag=value=>value===null?"默认":value?"开":"关";
      return (registered?"已登记":"仅分发")+"，主监控 "+(primary.join("、")||"无")+"，分发 "+(push.join("、")||"无")+
        "，投递会话"+(session?"已配置":"缺失")+"，监控 "+flag(monitor)+"，成就 "+flag(achievement);
    }
    for(const {group_id:id,before,after,session_changed} of affected){
      requireValid(gid(id)&&typeof session_changed==="boolean");
      lines.push("群 "+groupLabel(id)+"｜"+groupView(before)+" → "+groupView(after)+
        (session_changed?"（投递会话变化）":""));
    }
    for(const {code,group_id:id,steamid} of issues){
      requireValid(healthLabels.has(code)&&(id===undefined||gid(id))&&(steamid===undefined||sid(steamid)));
      lines.push("恢复后需关注："+healthLabels.get(code)+(id?" · 群 "+groupLabel(id):"")+(steamid?" · 玩家 "+steamid:""));
    }
    return {lines,warning};
  }

  async function previewRestore(item,button){
    if(!panel.isConnected||!previewButtons.has(button)||pageDialogResolve)return;
    syncBackupControls();
    if(button.disabled)return;
    groupCommit.busy=true;
    const started=Date.now();
    try{
      renderDraft();
      backupStatus.textContent="正在核对备份与已保存的监控关系…";
      const result=await API.post(backupPath+"/preview",{backup_id:item.id});
      if(!panel.isConnected)return;
      if(result?.ok!==true||result.error||result.status==="error")throw result;
      const {preview,token,expires_in:ttl}=result;
      const details=restoreDetails(preview);
      if(!preview.changed){
        if(token!==null||ttl!==0)throw new Error();
        backupStatus.textContent="监控关系与备份一致，无需恢复。";
        return;
      }
      if(typeof token!=="string"||!/^[a-f0-9]{64}$/.test(token)||
         !Number.isSafeInteger(ttl)||ttl<=0||ttl>180)throw new Error();
      const expiresAt=started+ttl*1000;
      if(Date.now()>=expiresAt){
        backupStatus.textContent="恢复预览已过期，请重新预览。";
        return;
      }
      if(hasDraft()||quickInput()||mappingEdit||groupCommit.readRequired){
        backupStatus.textContent="编辑状态已变化，请先处理现有内容再重新预览。";
        return;
      }
      const batch={kind:"restore",label:"恢复预览 #"+item.id.slice(0,8),...details};
      attachRestoreTicket(batch,item,preview,token,expiresAt);
      backupStatus.textContent="已在草稿区展示恢复预览，尚未写入。";
      queueBatch(batch,"请核对差异后确认恢复，或取消预览。凭据将于 "+new Date(expiresAt).toLocaleTimeString("zh-CN")+" 失效。");
    }catch(error){
      if(!panel.isConnected)return;
      const status=Number(error?.response?.status??error?.statusCode??error?.status);
      backupStatus.textContent=[401,403].includes(status)?"请登录有权限的管理账号后重新预览。":
        status===409?"备份或监控关系存在冲突，请核对群归属并刷新列表后重新预览。":
        "恢复预览失败，请检查备份与后台连接后重新预览。";
    }finally{
      groupCommit.busy=false;
      byId("monitored-panel")?.repaintDraft?.();
    }
  }

  async function cancelRestore(batch){
    const ticket=restoreTickets.get(batch);
    if(!ticket||Date.now()>=ticket.expiresAt){
      dismissRestore(batch,"恢复预览已过期，未提交。请重新预览。");
      return;
    }
    clearTimeout(ticket.timer);
    groupCommit.busy=true;
    let message="本页已关闭预览，服务端取消结果未核实。凭据到期失效，未提交恢复。";
    try{
      renderDraft();
      const result=await API.post(backupPath+"/cancel",{backup_id:ticket.id,token:ticket.token});
      if(result?.ok===true&&!result.error&&result.status!=="error")message="已取消恢复预览，未提交恢复。";
    }catch(error){
      if(Number(error?.response?.status??error?.statusCode??error?.status)===409)
        message="恢复预览已过期或失效，未提交恢复。";
    }finally{
      groupCommit.busy=false;
      dismissRestore(batch,message);
    }
  }

  async function confirmRestore(batch){
    const ticket=restoreTickets.get(batch);
    const expired=()=>dismissRestore(batch,"恢复预览已过期，未提交。请重新预览。");
    if(!ticket||Date.now()>=ticket.expiresAt)return expired();
    const question=["确认按备份 #"+ticket.id.slice(0,8)+" 整批替换监控关系？",
      "将先保存恢复前备份。确认后会写入全部变更，不仅是当前筛选范围。",
      batch.warning&&"高影响："+batch.warning,...batch.lines].filter(Boolean).join("\n\n");
    if(!await pageConfirm(question))return;
    if(!panel.isConnected||batch!==groupBatch||restoreTickets.get(batch)!==ticket)return;
    if(Date.now()>=ticket.expiresAt)return expired();
    if(groupCommit.readRequired||groupDraft.rows.size||quickInput()||mappingEdit){
      groupCommit.message="编辑状态已变化，未提交。请取消预览并核对输入。";
      return;
    }

    // Retire the only local credential before the first write. A lost reply
    // must never leave a batch that can be submitted again.
    clearTimeout(ticket.timer);
    restoreTickets.delete(batch);
    groupBatch=null;
    groupDraft=GroupDraft.create();
    const check={target:ticket.target,proof:ticket.proof,protection:null};
    groupCommit.restoreCheck=check;
    groupCommit.readRequired="unknown";
    groupCommit.message=backupStatus.textContent="正在恢复监控关系，请勿重复提交…";
    invalidateHealth();
    renderDraft();
    try{
      const result=await API.post(backupPath+"/confirm",{backup_id:ticket.id,token:ticket.token,confirmed:true});
      if(result?.ok!==true||result.error||result.status==="error")throw result;
      const saved=backupSummary(result.before_backup);
      if(!saved.valid||saved.id===ticket.id||restoreProof(result.preview)!==ticket.proof)throw new Error();
      check.protection=saved;
    }catch(error){
      const status=Number(error?.response?.status??error?.statusCode??error?.status);
      if([400,401,403,409,422].includes(status)){
        groupCommit.readRequired="conflict";
        groupCommit.message=[401,403].includes(status)?"恢复被拒绝，请登录有权限的账号，重新读取关系并预览。":
          "恢复被拒绝，预览已失效或数据冲突。请重新读取关系并预览。";
      }else{
        groupCommit.message="恢复结果未知。请重新读取关系和备份核对，勿重复提交。";
      }
      if(panel.isConnected)backupStatus.textContent=groupCommit.message;
      return;
    }
    groupCommit.readRequired="saved";
    groupCommit.message="恢复已提交，正在回读监控关系与保护副本…";
    if(panel.isConnected)await readBack();
  }

  // The server verifies the full projection (including private bindings,
  // switches and sessions) against disk. Check the independently readable
  // group membership and player roles here, not the current filtered view.
  function matchesRestore(snapshot,check){
    const {players:changes,groups:affected}=JSON.parse(check.proof);
    if(snapshot.gids.length!==check.target.group_count||snapshot.players.size!==check.target.player_count)return false;
    for(const {group_id:id,after} of affected){
      const rows=snapshot.groups[id];
      if(after===null){
        if(Object.hasOwn(snapshot.groups,id))return false;
      }else if(!Array.isArray(rows)||
        !sameRows(rows.filter(row=>!row.is_push_group).map(row=>row.sid),after.primary)||
        !sameRows(rows.filter(row=>row.is_push_group).map(row=>row.sid).sort(),after.push))return false;
    }
    for(const {steamid,after} of changes){
      const player=snapshot.players.get(steamid);
      if(after.primary===null){
        if(player)return false;
      }else if(player?.primary!==after.primary||
        !sameRows([...player.routes].sort(),(after.routes||[]).slice().sort()))return false;
    }
    return true;
  }

  function stage(actions){
    if(groupCommit.busy||!panel.isConnected||groupCommit.readRequired==="saved"||
       groupCommit.restoreCheck||groupCommit.notificationCheck)return;
    if(groupBatch){toast("请先提交或撤销当前独立批次。","error");return}
    try{
      const next=GroupDraft.apply(groupDraft,players,actions);
      if(next===groupDraft)return;
      if(!hasDraft())draftRevision=revision;
      groupDraft=next;
      if(!groupCommit.readRequired)groupCommit.message=groupCommit.result="";
      policyOverride=undefined;
    }catch(error){
      toast(error.message,"error");
    }
    // GroupDraft only clones touched entries; retain unaffected visible nodes.
    for(const {sid} of actions)playerRows.delete(sid);
    pending=new Map(GroupDraft.details(groupDraft).map(item=>[item.sid,item]));
    filterPlayers();
    renderDraft();
    renderEditor();
  }

  function summary(item){
    const changes=[];
    const extra=item.added.filter(g=>g.id!==item.preferred);
    const removed=item.removed.filter(id=>id!==item.primary);
    if(extra.length)changes.push("新增分发 "+extra.map(g=>groupLabel(g.id)+" · "+g.platform).join("、"));
    if(removed.length)changes.push("移除分发 "+removed.map(groupLabel).join("、"));
    if(item.effect==="stop")changes.push("停止监控并清理绑定");
    if(item.keepOld!==null){
      const platform=item.preferredSession?.split(":")[0];
      changes.push(item.preferred?"切主至 "+groupLabel(item.preferred)+(platform?" · "+platform:"")+
        (item.autoAdded?"（自动补齐）":""):"自动晋升剩余分发群");
      changes.push(item.keepOld?"原主群转分发":
        "移除原主群 "+groupLabel(item.primary)+"，该群不再接收此玩家的通知");
    }
    return changes.join(" · ");
  }

  function playerRow(p){
    const row=element("div","","monitor-player");
    row.dataset.sid=p.sid;
    const label=element("label");
    const box=element("input");
    box.type="checkbox";
    box.value=p.sid;
    box.checked=checked.has(p.sid);
    row.selectionBox=box;
    box.onchange=()=>{
      if(box.checked)checked.add(p.sid);else checked.delete(p.sid);
      selectionChanged();
    };
    const body=element("span");
    const primary=element("span"), routes=element("span");
    const more=p.routes.size>3?element("button","","route-expand"):null;
    let expanded=false;
    row.refreshNames=()=>{
      primary.textContent="主群："+(p.primary?groupLabel(p.primary):"未知");
      const collapsed=more&&!expanded;
      if(more){
        more.textContent=collapsed?"查看全部 "+p.routes.size+" 个分发群":"收起分发群";
        more.setAttribute("aria-expanded",String(expanded));
      }
      const visible=collapsed?[...p.routes].slice(0,2):p.routes;
      routes.textContent="分发："+(Array.from(visible,groupLabel).join("、")||"无")+(collapsed?" 等 "+p.routes.size+" 个群":"");
    };
    // Keep the expander outside the checkbox label so reading the list never selects a player.
    if(more){
      more.onclick=()=>{
        expanded=!expanded;
        row.refreshNames();
      };
    }
    row.refreshNames();
    body.append(element("strong",playerLabel(p)),primary,routes);
    if(selected.size>1){
      const missing=[...selected.keys()].filter(id=>id!==p.primary&&!p.routes.has(id));
      body.append(element("span","已覆盖 "+(selected.size-missing.length)+"/"+selected.size+
        (missing.length?" · 缺少 "+missing.map(groupLabel).join("、"):"")));
    }
    if(pending.has(p.sid))body.append(element("span","待提交："+summary(pending.get(p.sid)),"pending-change"));
    label.append(box,body);
    const edit=element("button","","btn btn-sm");
    row.refreshFocus=()=>{
      const active=focusSid===p.sid;
      edit.textContent=active?"编辑中":"单独编辑";
      edit.setAttribute("aria-pressed",String(active));
    };
    row.refreshFocus();
    edit.onclick=()=>{
      setEditFocus(focusSid===p.sid?"":p.sid);
      if(focusSid)byId("relation-editor").scrollIntoView({block:"nearest"});
    };
    const inspect=element("button","诊断","btn btn-sm");
    inspect.onclick=()=>inspectPlayer(p,inspect);
    row.append(label,edit,inspect);
    if(more)row.append(more);
    return row;
  }

  function setEditFocus(sid){
    const previous=focusSid;
    focusSid=sid;
    if(previous!==sid){
      playerRows.get(previous)?.refreshFocus();
      playerRows.get(sid)?.refreshFocus();
    }
    // 即使没有单独编辑，勾选变化也要重新绑定候选操作的玩家范围。
    renderEditor();
  }

  function selectionChanged(){
    renderPlayerCount();
    setEditFocus("");
  }

  const allScope=byId("all-scope");
  allScope.onchange=renderPlayers;
  function renderPlayers(){
    const scope=allScope.checked?new Map():selected;
    roleFilter.disabled=!scope.size;
    coverageFilter.disabled=scope.size<2;
    if(roleFilter.disabled)roleFilter.value="all";
    if(coverageFilter.disabled)coverageFilter.value="any";
    const role=roleFilter.value, coverage=coverageFilter.value;
    const key=JSON.stringify([role,coverage,!!allScope.checked,...targets().sort()]);
    if(scopeKey!==key){
      playerWindow.reset();
      checked.clear();
      focusSid="";
      scopeKey=key;
    }
    byId("role-help").textContent=allScope.checked?"仅取消列表过滤，不改变增删目标。取消勾选后可按所选群比较。":(scope.size>1?
      "主群和分发均计入覆盖范围，任一所选群符合角色即可。":
      scope.size?"再选一个群，可查看共同监控或仅部分群监控的玩家。":
      "先在上方选群才能按角色筛选，选两个以上的群才能比较覆盖范围。")+"切换范围会清空玩家勾选，草稿仍保留。";
    byId("monitor-scope").textContent=scope.size?"所选 "+scope.size+" 个群的玩家":"全部监控玩家";
    scopedPlayers=orderedPlayers.filter(p=>{
      if(!scope.size)return true;
      const {primary,push,count}=monitorCoverage(p,scope);
      if(!count || (coverage==="common"&&count!==scope.size) ||
          (coverage==="partial"&&count===scope.size))return false;
      return role==="all"||(role==="primary"?primary:push);
    });
    if(restorePlayers.length){
      const previous=new Set(restorePlayers);
      for(const p of scopedPlayers)if(previous.has(p.sid))checked.add(p.sid);
      restorePlayers=[];
    }
    pending=new Map(GroupDraft.details(groupDraft).map(item=>[item.sid,item]));
    // 范围或草稿变化时重建行内明细；仅变更勾选和编辑对象时原地更新。
    playerRows.clear();
    filterPlayers();
    renderDraft();
    renderEditor();
  }

  const playerWindow=listWindow(byId,"monitor",playerList,filterPlayers);
  const groupWindow=listWindow(byId,"joined",picker,filterGroups);
  let showRoutes=()=>{};
  const routeWindow=listWindow(byId,"routes",routeList,()=>showRoutes());
  function filterPlayers(){
    matching=searchMatches(scopedPlayers,playerSearch.value,p=>[p.sid,p.name,p.steam,binds[p.sid]?.nickname]);
    const nextRows=new Map();
    for(const p of playerWindow.rows(matching)){
      nextRows.set(p.sid,playerRows.get(p.sid)||playerRow(p));
    }
    const scroll=playerList.scrollTop;
    playerRows=nextRows;
    renderPlayerCount();
    playerList.replaceChildren(...playerRows.values());
    if(!matching.length)playerList.textContent=scopedPlayers.length?"没有匹配的玩家":
      players.size?"当前筛选范围暂无玩家，可调整范围或查看全部。":"还没有监控玩家，在上方添加监控后会显示在这里。";
    playerList.scrollTop=scroll;
  }

  function renderPlayerCount(){
    let hidden=0;
    if(matching.length!==scopedPlayers.length){
      const filtered=new Set(matching.map(p=>p.sid));
      for(const sid of checked)if(!filtered.has(sid))hidden++;
    }
    byId("hidden-selection").hidden=!hidden;
    byId("player-count").textContent="匹配 "+matching.length+" / "+scopedPlayers.length+" · 已选 "+checked.size+
      (hidden?"（搜索隐藏 "+hidden+"）":"");
  }

  function routeRow(group,ids,fallback,item){
    const {id}=group;
    const row=element("div","","relation-row");
    const label=element("label");
    const box=element("input");
    box.type="checkbox";
    box.value=group.session||id;
    const locked=item?.locked.size||0;
    const eligible=ids.length-locked;
    const active=group.blocked?0:item?.active.size||0;
    box.checked=active>0&&active===eligible;
    box.indeterminate=active>0&&active<eligible;
    box.disabled=fallback||!eligible||group.blocked||(group.offline&&!active);
    box.onchange=()=>{
      const add=box.checked&&!group.offline;
      const affected=ids.filter(sid=>add?
        !item?.locked.has(sid)&&!item?.active.has(sid):item?.active.has(sid));
      stage(affected.map(sid=>({sid,type:add?"add":"unshare",group})));
    };
    const body=element("span");
    const state=group.blocked?"同号群已绑定或选用其他平台":
      !eligible?"主群不参与分发勾选":ids.length===1?(active?"已勾选分发":"未勾选分发"):
      "分发 "+active+"/"+eligible+(locked?" · 主群保护 "+locked+" 人":"");
    body.append(element("strong",[group.name||"未命名群",id,group.platform].filter(Boolean).join(" · ")),
      element("span",state+(group.offline?" · 不在群列表中，仅可调整已有关系":"")));
    label.append(box,body);
    row.append(label);
    if(!fallback&&!group.blocked&&item?.edited.size){
      const restore=element("button","恢复","btn btn-sm");
      restore.onclick=()=>stage(ids.filter(sid=>item.edited.has(sid))
        .map(sid=>({sid,type:"restore",group:id})));
      row.append(restore);
    }
    const canPromote=!group.offline||item?.existing===ids.length;
    const original=ids.length===1&&players.get(ids[0]).primary===id;
    const removing=original&&pending.get(ids[0])?.removed.includes(id);
    if(original&&!pending.get(ids[0])?.preferred){
      if(fallback||group.blocked)return row;
      const remove=element("button",removing?"恢复主群":"移除主群","btn btn-sm");
      remove.onclick=()=>stage([{sid:ids[0],type:removing?"restore":"remove",group:id}]);
      row.append(remove);
    }else if(canPromote){
      const promote=element("button",original?"恢复主群":"设为主群","btn btn-sm");
      promote.disabled=group.blocked;
      promote.onclick=()=>stage(ids.map(sid=>({
        sid,type:"promote",group:group.offline?id:group,keepOld:policyOverride,
      })));
      row.append(promote);
    }
    return row;
  }

  function renderEditor(){
    // Freeze each action's exact scope. Searching never narrows checked players.
    const fallback=!focusSid&&!checked.size;
    const ids=focusSid?[focusSid]:checked.size?[...checked]:
      [...pending.values()].filter(item=>players.has(item.sid)&&(item.added.length||item.removed.length))
        .map(item=>item.sid);
    const key=JSON.stringify([focusSid,fallback,...ids]);
    if(key!==editKey){
      editKey=key;
      policyOverride=undefined;
      routeWindow.reset();
      routeSearch.value="";
      routeList.scrollTop=0;
    }
    byId("edit-selection").hidden=!focusSid;
    byId("edit-scope").textContent=focusSid?"单独编辑 · "+playerLabel(players.get(focusSid)):
      !ids.length?"编辑关系":(fallback?"待增删玩家":"已勾选玩家")+" · "+ids.length+" 人";
    byId("route-panel").hidden=!ids.length;
    byId("edit-hint").textContent=!ids.length?"勾选多位玩家一起修改，或点「单独编辑」只改一人。点「诊断」可查看最近查询和通知是否开启。":
      fallback?"当前未勾选玩家。设为主群会应用于所有待增删玩家。":
      "勾选群来分发通知，取消勾选移除分发。半选表示只有部分玩家已添加。修改会进入草稿，提交后生效。";
    if(!ids.length){showRoutes=()=>{};return}
    const policies=ids.map(sid=>pending.get(sid)?.keepOld??!pending.get(sid)?.removed.includes(players.get(sid).primary));
    keepOld.checked=policyOverride??policies.every(Boolean);
    keepOld.indeterminate=policyOverride===undefined&&policies.some(Boolean)&&!policies.every(Boolean);
    keepOld.onchange=()=>{
      const value=keepOld.checked;
      const actions=ids.filter(sid=>pending.get(sid)?.keepOld!=null)
        .map(sid=>({sid,type:"keep",keepOld:value}));
      if(actions.length)stage(actions);
      policyOverride=value;
      renderEditor();
    };
    const automatic=byId("automatic");
    const specified=ids.filter(sid=>pending.get(sid)?.preferred);
    automatic.hidden=!specified.length;
    automatic.onclick=()=>stage(specified.map(sid=>({sid,type:"automatic"})));

    const remove=byId("remove-players");
    const role=roleFilter.value;
    remove.hidden=fallback;
    byId("stop-impact").hidden=fallback||!!selected.size;
    remove.textContent=!selected.size?"暂存停止监控（全部群）":
      {primary:"移除所选主群",push:"移除所选分发",all:"从所选群移除"}[role];
    remove.onclick=()=>{
      if(!selected.size)return stage(ids.map(sid=>({sid,type:"stop"})));
      const actions=[];
      for(const sid of ids){
        const p=players.get(sid);
        for(const id of selected.keys()){
          if((role!=="push"&&p.primary===id)||(role!=="primary"&&p.routes.has(id)))
            actions.push({sid,type:"remove",group:id});
        }
      }
      stage(actions);
    };

    const available=directory.filter(g=>!g.conflict);
    const listed=new Set(available.map(g=>g.id));
    const pinned=new Map();
    for(const item of pending.values()){
      for(const g of item.added)pinned.set(g.id,g.session);
      if(item.preferredSession)pinned.set(item.preferred,item.preferredSession);
    }
    const groups=available.map(g=>({...g,blocked:
      (selected.has(g.id)&&selected.get(g.id).session!==g.session)||
      (pinned.has(g.id)&&pinned.get(g.id)!==g.session)}));
    const index=indexCandidates(ids,groups,players,pending);
    for(const [id,item] of index){
      if(item.existing&&!listed.has(id))groups.push({id,name:groupNames[id],offline:true});
    }
    // Pin groups already in scope, but do not jump after toggling a draft checkbox.
    const priority=g=>selected.has(g.id)?0:index.get(g.id)?.existing?1:2;
    groups.sort((a,b)=>priority(a)-priority(b));
    const fill=(button,targets)=>{
      const incomplete=[];
      let count=0;
      for(const group of targets){
        if(pinned.has(group.id)&&pinned.get(group.id)!==group.session)continue;
        const missing=ids.length-(index.get(group.id)?.covered.size||0);
        if(!missing)continue;
        incomplete.push(group);
        count+=missing;
      }
      button.hidden=fallback;
      button.disabled=!count;
      // 只在点击时展开缺失配对，保持原有的群、玩家顺序和一次撤销边界。
      button.onclick=()=>{
        const actions=[];
        for(const group of incomplete){
          const covered=index.get(group.id)?.covered;
          for(const sid of ids)if(!covered?.has(sid))actions.push({sid,type:"fill",group});
        }
        stage(actions);
      };
      return count;
    };
    const fillSelected=byId("fill-missing");
    const count=fill(fillSelected,selected.values());
    fillSelected.hidden=fallback||!selected.size;
    fillSelected.textContent="补齐所选群 ("+count+")";
    showRoutes=()=>{
      const matches=searchMatches(groups,routeSearch.value,g=>[g.id,g.name]);
      const missing=fill(byId("fill-matches"),matches.filter(g=>!g.offline&&!g.blocked&&
        (platformCounts.get(g.id)===1||selected.has(g.id))));
      byId("route-impact").textContent=fallback||!matches.length?"":
        missing?(routeSearch.value.trim()?"范围：全部匹配页":"未输入搜索词，范围是全部可选群")+"。点「补齐匹配群」将暂存 "+missing+" 条新分发关系。":
        "当前结果没有可补齐的分发关系。";
      const scroll=routeList.scrollTop;
      routeList.replaceChildren(...routeWindow.rows(matches).map(group=>routeRow(group,ids,fallback,index.get(group.id))));
      if(!matches.length)routeList.textContent=groups.length?"没有匹配的群聊，请检查搜索词。":"请先刷新群列表，确认机器人已入群。";
      routeList.scrollTop=scroll;
    };
    showRoutes();
  }

  function relationLabel({primary,routes}){
    return (primary?"主群 "+groupLabel(primary):"无监控")+"，"+
      (routes.length?"分发 "+routes.map(groupLabel).join("、"):"无分发");
  }

  function reviewLine(item,visible){
    const player=players.get(item.sid);
    const name=player?playerLabel(player):item.sid+"（已不在当前监控中）";
    const stale=player&&(player.primary!==item.primary||player.routes.size!==item.routes.length||
      item.routes.some(id=>!player.routes.has(id)));
    const current=stale?"（关系已变化：当前"+relationLabel({primary:player.primary,routes:[...player.routes]})+"）":"";
    const {after}=item;
    const result=item.effect==="auto"?
      "主群由服务端判定（候选："+after.candidates.map(groupLabel).join("、")+
      (after.candidates.length>1?"；其余候选仍作分发":"")+"；无合格候选则整批拒绝）"+
      (after.routes.length?"，保留分发 "+after.routes.map(groupLabel).join("、"):""):
      relationLabel(after);
    return (visible?"":"[筛选外] ")+name+"｜原"+relationLabel(item)+" → "+result+
      "｜"+summary(item)+current;
  }

  // The panel and confirmation use the same scope and count each player once.
  function reviewDraft(entries){
    const visible=new Set(matching.map(p=>p.sid));
    const rows=[];
    let hidden=0,stops=0,switches=0,dropped=0;
    for(const item of entries){
      const shown=visible.has(item.sid);
      if(!shown)hidden++;
      if(item.effect==="stop")stops++;
      if(item.keepOld!==null)switches++;
      if(item.keepOld===false)dropped++;
      rows.push({item,line:reviewLine(item,shown)});
    }
    const scope=hidden?"（含筛选外 "+hidden+" 位）":"";
    const impact="切主 "+switches+" 人"+(dropped?"（其中 "+dropped+" 人移除原主群）":"")+
      " · 停止监控 "+stops+" 人"+(stops?"（同时清理绑定）":"");
    return {rows,scope,impact};
  }

  function reviewRow({item,line}){
    const {sid}=item;
    const row=element("div","","draft-item");
    row.dataset.sid=sid;
    row.append(element("div",line,item.effect==="stop"||item.keepOld===false?"draft-warning":""));
    const tools=element("div","","relation-tools");
    function undoChoice(label,type,group){
      const button=element("button",label,"btn btn-sm");
      button.disabled=groupCommit.busy;
      button.onclick=()=>stage([{sid,type,group}]);
      tools.append(button);
    }
    for(const g of item.added){
      if(g.id!==item.autoAdded)undoChoice("撤销新增 "+groupLabel(g.id),"restore",g.id);
    }
    for(const id of item.removed)undoChoice("撤销移除 "+groupLabel(id),"restore",id);
    if(item.preferred)undoChoice("取消指定主群","automatic");
    undoChoice("撤销该玩家全部变更","reset");
    row.append(tools);
    return row;
  }

  function renderDraft(){
    const {busy,readRequired,message}=groupCommit;
    const restoring=groupBatch?.kind==="restore";
    const notifying=notificationBatch();
    lockPreferences();
    syncBackupControls();
    healthButton.inert=busy;
    if(groupBatch){
      byId("draft-count").textContent=groupBatch.label+(restoring?" · 未写入":" · 1 批待提交");
      byId("draft-summary").textContent=restoring?"查看恢复差异 · 整批预览，不可拆分":
        notifying?"查看通知偏好变更 · "+(notifying.stale?"草稿已过期":"仅本接收群"):"查看独立批次明细 · 目标已固定，修改前请撤销";
      const item=element("div",groupBatch.lines.join("\n"),"draft-item");
      item.style.whiteSpace="pre-wrap";
      const warning=restoring&&groupBatch.warning;
      byId("draft-items").replaceChildren(...(warning?[element("div","高影响："+warning,"draft-warning")]:[]),item);
    }else{
      const {rows,scope,impact}=reviewDraft(pending.values());
      byId("draft-count").textContent=rows.length+" 位玩家待提交"+scope;
      byId("draft-summary").textContent="查看变更明细 · "+impact;
      byId("draft-items").replaceChildren(...rows.map(reviewRow));
    }
    const fixed=!!groupBatch?.input;
    updateQuickGuide();
    byId("jump-draft").hidden=!hasDraft()&&!readRequired;
    byId("jump-draft").textContent=readRequired?"核对保存结果":"查看待提交";
    // Keep the single review panel next to the form that owns this batch.
    const review=byId("draft-panel");
    const anchor=fixed?byId("group-filters"):notifying?notifyPanel:
      groupBatch?.kind==="mapping"?byId("advanced-import"):
      restoring||groupBatch?.kind==="maintenance"?byId("group-maintenance"):panel;
    if((fixed||hasDraft())&&review.previousElementSibling!==anchor)anchor.after?.(review);
    review.hidden=!hasDraft()&&!groupDraft.history.length&&!message&&!groupCommit.result&&!readRequired&&!busy;
    byId("draft-review").hidden=!hasDraft();
    byId("draft-notice").hidden=!hasDraft()||!!readRequired;
    byId("draft-notice").textContent=fixed?"第 3 步 · 核对目标群和玩家，再提交。返回修改会保留原输入。":
      "尚未生效。请核对明细后提交，刷新或关闭页面会丢失草稿。";
    byId("draft-undo").textContent=restoring?"取消恢复预览":fixed?"返回修改":"撤销上次操作";
    byId("draft-undo").disabled=busy||(!groupBatch&&!groupDraft.history.length);
    byId("draft-clear").hidden=restoring||fixed;
    byId("draft-clear").disabled=busy||!hasDraft();
    byId("draft-submit").textContent=restoring?"核对并恢复":"核对并提交";
    byId("draft-submit").disabled=busy||!!readRequired||!hasDraft()||!!notifying?.stale;
    byId("draft-read").hidden=!readRequired;
    byId("draft-read").disabled=busy;
    byId("draft-status").textContent=message;
    byId("quick-result").textContent=groupCommit.result;
    const restorePending=restoring||!!groupCommit.restoreCheck;
    panel.inert=busy||!!groupBatch||readRequired==="saved"||restorePending||!!groupCommit.notificationCheck;
    byId("quick-input").inert=byId("group-filters").inert=busy||restorePending||fixed;
    byId("advanced-import").inert=busy||restorePending||groupBatch?.kind==="mapping"||groupCommit.mappingCheck!==null;
    byId("draft-read").textContent=groupCommit.notificationCheck?"重新读取通知偏好":groupCommit.restoreCheck?"重新读取关系和备份":
      groupCommit.mappingCheck!==null?"重新读取映射和关系":"重新读取关系";
    byId("bind-modal").inert=busy;
  }

  // Keep the old view intact until both reads succeed. Never turn a failed
  // refresh into a second write or revive a batch the server already accepted.
  async function readBack(){
    if(groupCommit.notificationCheck)return readPreferencesBack(groupCommit.notificationCheck);
    invalidateHealth();
    const reason=groupCommit.readRequired;
    const check=groupCommit.restoreCheck;
    try{
      const [snapshot,mapping,backups,verified]=await Promise.all([
        readGroupSnapshot(),groupCommit.mappingCheck!==null?readMapping():null,
        check?readBackupList():null,
        groupCommit.maintenanceCheck?verifyMaintenance(groupCommit.maintenanceCheck):null,
      ]);
      if(!panel.isConnected)return;
      if(check){
        showBackupList(backups);
        if(check.protection&&(!backups.some(item=>sameRows(item,check.protection))||
           !backups.some(item=>sameRows(item,check.target))||!matchesRestore(snapshot,check))){
          groupCommit.message=backupStatus.textContent="恢复已提交，但回读的监控关系或备份与预期不一致。请核对后重新读取，勿重复提交。";
          return;
        }
      }
      const membershipChanged=gids.length!==snapshot.gids.length||snapshot.gids.some(id=>!Object.hasOwn(groups,id));
      ({groups,binds,gids,players,orderedPlayers,revision}=snapshot);
      pickerRows.clear();
      updateGroupOrder();
      byId("monitor-group-count").textContent=gids.length+"个监控群";
      restorePlayers=[...checked];
      scopeKey="";
      if(!gids.includes(sel))sel=gids[0]||null;
      detailPlayers.reset();
      byId("detail-players-pager").hidden=true;
      renderList();
      if(sel)await renderDetail(sel);
      else{
        detailHeader.replaceChildren();
        detailBody.textContent="暂无监控群";
      }
      byId("monitor-targets").replaceChildren(...gids.map(id=>{
        const option=element("option");
        option.value=id;
        option.label=groupNames[id]||id;
        return option;
      }));
      if(check){
        await loadNames(false);
        if(!panel.isConnected)return;
        groupCommit.restoreCheck=null;
        groupCommit.readRequired="";
        if(check.protection){
          groupCommit.message="恢复完成，已核对监控关系和恢复前备份 #"+check.protection.id.slice(0,8)+"。";
        }else if(reason==="conflict"){
          groupCommit.message="已重新读取关系和备份。原预览已失效，请重新预览。";
        }else{
          const match=matchesRestore(snapshot,check)?"一致":"不一致";
          groupCommit.message="当前可见关系与恢复目标"+match+"，原提交结果和保护副本仍需人工核对，勿重复提交。";
        }
        backupStatus.textContent=groupCommit.message;
        return;
      }
      if(membershipChanged){
        await loadNames(false);
        if(!panel.isConnected)return;
      }
      groupCommit.readRequired="";
      groupCommit.message=reason==="saved"?"已保存，监控关系已刷新。":"已重新读取关系，请核对当前状态与草稿。";
      if(verified!==null){
        groupCommit.maintenanceCheck=null;
        if(verified&&groupBatch?.kind==="maintenance")groupBatch=null;
        groupCommit.message=verified?"已回读，当前状态与维护目标一致。":"回读与维护目标不一致，请核对当前状态后重新预览，勿重复提交。";
      }
      if(mapping!==null){
        const matched=sameRows(mapping,groupCommit.mappingCheck);
        groupCommit.mappingCheck=null;
        if(reason==="saved"||matched){
          if(groupBatch?.kind==="mapping")groupBatch=null;
          showMapping(mapping);
          groupCommit.message=matched?"映射清单与提交内容一致，已刷新监控关系。":"已保存，但当前映射与提交内容不同，请核对回读清单。";
        }else{
          groupCommit.message="当前映射与提交内容不同，已保留输入，请核对后再操作。";
        }
      }
    }catch(error){
      if(check){
        const state=check.protection?"恢复已提交":reason==="conflict"?"恢复被拒绝":"恢复结果未知";
        groupCommit.message=state+"，回读失败。请重新读取关系和备份，勿重复提交。";
        if(panel.isConnected)backupStatus.textContent=groupCommit.message;
        return;
      }
      const prefix=reason==="saved"?"已保存，待刷新":"回读失败，草稿仍保留";
      groupCommit.message=prefix+"："+error.message;
    }
  }

  function rejected(error,status=error?.statusCode??error?.status){
    const message=error?.error||error?.message||"提交失败";
    if(Number(status)===409||/已变化|冲突|刷新后/.test(message))groupCommit.readRequired="conflict";
    groupCommit.message=message+"。已保留草稿，请核对后再提交。";
  }

  function checkBatch(batch){
    for(const target of batch.targets||[]){
      if(!directory.some(g=>!g.conflict&&g.id===target.id&&g.session===target.session))
        throw new Error("目标群会话已变化，请撤销后重新选择");
    }
    if(batch.kind==="group"){
      const {group_id,snapshot}=batch.request.payload;
      if(!gids.includes(group_id)||JSON.stringify(snapshot)!==JSON.stringify(groupSnapshot(group_id)))
        throw new Error("待删除群的监控关系已变化，请撤销后重新核对");
    }
    return batch.request;
  }

  async function submitDraft(snapshot,batch){
    const confirmedDirectory=directory;
    const build=()=>batch?checkBatch(batch):GroupDraft.request(snapshot,players,directory);
    const request=build();
    if(!request)return;
    let title,lines;
    if(batch){
      title="确认提交此独立批次："+batch.label+"？";
      lines=batch.lines;
    }else{
      const {rows,scope,impact}=reviewDraft(GroupDraft.details(snapshot));
      title="确认提交以下 "+rows.length+" 位玩家"+scope+"的全部变更？\n"+impact;
      lines=rows.map(row=>row.line);
    }
    if(!await pageConfirm([title,...lines].join("\n\n")))return;
    if(!panel.isConnected||snapshot!==groupDraft||batch!==groupBatch)return;
    // A directory refresh may have completed while the confirmation was open.
    if(confirmedDirectory!==directory)build();
    if(batch?.kind==="mapping"){
      // The settings endpoint replaces this list. Do not send a stale editor
      // snapshot over changes made in another view while the dialog was open.
      const current=await readMapping();
      if(!panel.isConnected||batch!==groupBatch)return;
      if(!sameRows(current,batch.base)){
        groupCommit.message="服务器上的映射清单已变化，本批未提交。请先复制要保留的内容，撤销后重新读取映射。";
        return;
      }
    }
    if(draftRevision&&(!batch||["group","remove","import"].includes(batch.kind))){
      request.payload={...request.payload,graph_revision:draftRevision};
    }
    const notifying=batch?.kind==="notifications";
    groupCommit.message=notifying?"正在提交通知偏好…":"正在提交监控关系…";
    renderDraft();
    const response=await postGroupChange(request,rejected);
    if(notifying){
      if(response){
        groupBatch=null;
        groupCommit.readRequired="saved";
        groupCommit.message="通知偏好已保存，正在回读…";
      }else if(groupCommit.readRequired==="unknown"){
        groupCommit.message="通知偏好提交结果未知，草稿已保留。请重新读取核对，勿重复提交。";
      }else if(groupCommit.readRequired==="conflict"){
        groupCommit.message="接收范围或通知偏好已变化，草稿已保留。请重新读取核对。";
      }else{
        groupCommit.message="通知偏好提交失败，已保留草稿。请检查登录状态、配置和存储权限。";
      }
      if(groupCommit.readRequired)groupCommit.notificationCheck=batch;
      if(response&&panel.isConnected)await readBack();
      return;
    }
    if(batch?.kind==="maintenance"&&(response||groupCommit.readRequired==="unknown")){
      const {kind,raw}=request.payload;
      groupCommit.maintenanceCheck={kind,raw,expected:batch.expected};
    }
    if(batch?.kind==="mapping"&&(response||groupCommit.readRequired==="unknown")){
      groupCommit.mappingCheck=request.payload.steam_group_mapping;
      if(response)mappingEdit=null;
    }
    if(!response)return;
    if(batch?.kind==="import"&&!response.imported&&response.errors?.length){
      groupCommit.result=batchResult(batch,response);
      groupCommit.message="本批未新增监控，已保留草稿。请撤销后修正输入。";
      return;
    }
    groupDraft=GroupDraft.create();
    groupBatch=null;
    groupCommit.readRequired="saved";
    groupCommit.message="已保存，待刷新。";
    groupCommit.result=batch?batchResult(batch,response):"";
    if(batch?.input){
      // This also clears a replacement view created while the write was in flight.
      const current=byId("quick-ids");
      if(current&&current.value===batch.input.ids){
        current.value="";
        byId("quick-group").value="";
      }
    }
    if(panel.isConnected)await readBack();
  }

  async function draftAction(action){
    if(groupCommit.busy||pageDialogResolve||!panel.isConnected)return;
    const snapshot=groupDraft,batch=groupBatch;
    if(batch?.kind==="restore"){
      if(action==="clear")return cancelRestore(batch);
      if(action!=="submit")return;
    }
    if(action==="submit"&&(!hasDraft()||groupCommit.readRequired||batch?.stale))return;
    groupCommit.busy=true;
    try{
      renderDraft();
      if(batch?.kind==="restore"){
        await confirmRestore(batch);
      }else if(action==="read"){
        await readBack();
      }else if(action==="clear"){
        const question=batch?.kind==="notifications"?"清空本群的全部通知偏好草稿？已保存的设置不变。":
          batch?"撤销待提交的"+batch.label+"？保留输入内容。":"清空全部待提交变更？包含筛选外的玩家，清空后不可撤销。";
        if(hasDraft()&&await pageConfirm(question)
            &&panel.isConnected&&snapshot===groupDraft&&batch===groupBatch){
          groupDraft=GroupDraft.create();
          if(batch?.kind==="notifications")discardPreferences(batch,false);
          else groupBatch=null;
          policyOverride=undefined;
          if(!groupCommit.readRequired)groupCommit.message="草稿已清空。";
        }
      }else{
        await submitDraft(snapshot,batch);
      }
    }catch(error){
      if(batch?.kind==="restore"||groupCommit.restoreCheck){
        groupCommit.message="恢复操作异常，请核对当前关系和备份，勿重复提交。";
      }else rejected(error);
    }finally{
      groupCommit.busy=false;
      byId("monitored-panel")?.repaintDraft?.();
    }
  }

  panel.repaintDraft=renderPlayers;
  panel.readBack=readBack;
  panel.invalidateHealth=invalidateHealth;
  byId("draft-submit").onclick=()=>draftAction("submit");
  byId("draft-clear").onclick=()=>draftAction("clear");
  byId("draft-read").onclick=()=>draftAction("read");

  byId("draft-undo").onclick=()=>{
    if(groupCommit.busy||!panel.isConnected)return;
    if(groupBatch?.kind==="restore")return draftAction("clear");
    const resumeInput=!!groupBatch?.input;
    if(!groupCommit.readRequired)groupCommit.message="";
    if(notificationBatch()){
      discardPreferences(groupBatch,true);
      renderDraft();
      return;
    }else if(groupBatch)groupBatch=null;
    else groupDraft=GroupDraft.undo(groupDraft);
    policyOverride=undefined;
    renderPlayers();
    if(resumeInput){
      byId("draft-review").open=false;
      byId("quick-input").open=true;
      inputIds.focus();
    }
  };
  byId("edit-selection").onclick=()=>setEditFocus("");
  byId("check-players").onclick=()=>{
    for(const {sid} of matching){
      checked.add(sid);
      const row=playerRows.get(sid);
      if(row)row.selectionBox.checked=true;
    }
    selectionChanged();
  };
  byId("clear-players").onclick=()=>{
    for(const sid of checked){
      const row=playerRows.get(sid);
      if(row)row.selectionBox.checked=false;
    }
    checked.clear();
    selectionChanged();
  };
  routeSearch.oninput=()=>{routeWindow.reset();showRoutes()};
  playerSearch.oninput=()=>{
    playerWindow.reset();
    playerList.scrollTop=0;
    if(!scopeKey)return renderPlayers();
    filterPlayers();
    // 搜索只改变可见范围和草稿的“筛选外”标记，不改变候选编辑对象。
    if(pending.size&&!groupBatch)renderDraft();
  };
  roleFilter.onchange=coverageFilter.onchange=renderPlayers;
  const chips=document.getElementById("selected-groups");
  function choose(g,checked){
    if(!checked){selected.delete(g.id);return}
    if(!groupBatch?.input){
      manual.value="";
      document.getElementById("manual-target").open=false;
    }
    selected.set(g.id,g);
  }
  function groupOption(g){
    const row=document.createElement("label");
    row.className="group-choice";
    const box=document.createElement("input");
    box.type="checkbox";
    box.value=g.session;
    box.checked=selected.get(g.id)?.session===g.session;
    box.disabled=g.conflict||(selected.has(g.id)&&!box.checked);
    box.onchange=()=>{
      const focused=document.activeElement===box;
      choose(g,box.checked);
      renderGroupScope();
      if(focused)pickerRows.get(g)?.querySelector("input")?.focus({preventScroll:true});
    };
    const count=platformCounts.get(g.id)===1?groups[g.id]?.length||0:0;
    const badge=box.disabled?"其他平台已绑定或已选":platformCounts.get(g.id)>1?"请核对平台":count?"已监控 "+count+" 人":"未监控";
    row.append(box,element("span",[g.name&&g.name!==g.id?g.name:"",g.id,g.platform].filter(Boolean).join(" · ")),
      element("span",badge,count&&!box.disabled?"group-total active":"group-total"));
    return row;
  }
  // 搜索只改变群列表，不改变监控范围。按目录项而非群号复用可见行，区分同号平台。
  let pickerRows=new Map(), orderedGroups=[];
  const sortGroups=byId("group-sort");
  function updateGroupOrder(){
    orderedGroups=orderedDirectory(directory,groups,sortGroups.value||"active");
    groupWindow.reset();
    filterGroups();
  }
  sortGroups.onchange=updateGroupOrder;
  function filterGroups(){
    const matches=searchMatches(orderedGroups,search.value,g=>[g.id,g.name]);
    const scroll=picker.scrollTop;
    const nextRows=new Map();
    for(const g of groupWindow.rows(matches))nextRows.set(g,pickerRows.get(g)||groupOption(g));
    pickerRows=nextRows;
    picker.replaceChildren(...pickerRows.values());
    picker.scrollTop=scroll;
    status.textContent=directory.length?"已选 "+selected.size+" 个群 · 匹配 "+matches.length+" / "+directory.length+notice:
      notice||"未发现已加入的群，可刷新或手动指定目标。";
    if(matches.some(g=>platformCounts.get(g.id)>1))status.textContent+=" · 同号群请核对机器人平台后单独勾选";
    if(!matches.length&&directory.length)picker.textContent="没有匹配的群，请检查群名或群号。";
    byId("select-matches").disabled=!matches.some(g=>!g.conflict&&!selected.has(g.id)&&platformCounts.get(g.id)===1);
    byId("clear-groups").disabled=!selected.size;
    document.getElementById("select-matches").onclick=()=>{
      for(const g of matches)if(!g.conflict&&!selected.has(g.id)&&platformCounts.get(g.id)===1)choose(g,true);
      renderGroupScope();
    };
  }
  function renderGroupScope(){
    // 勾选或目录变化会影响同号平台的禁用状态和编辑范围。
    pickerRows.clear();
    filterGroups();
    chips.replaceChildren(...Array.from(selected.values(),g=>{
      const chip=document.createElement("button");
      chip.type="button";chip.className="btn btn-sm";
      chip.textContent=(g.name||"群")+" · "+g.id+" ×";
      chip.setAttribute("aria-label","取消选择 "+(g.name||"群")+" "+g.id+"，不删除监控");
      chip.onclick=()=>{choose(g,false);renderGroupScope()};
      return chip;
    }));
    renderPlayers();
  }
  document.getElementById("clear-groups").onclick=()=>{selected.clear();renderGroupScope()};
  document.getElementById("all-monitors").onclick=()=>{
    selected.clear();
    playerSearch.value="";
    renderGroupScope();
    panel.scrollIntoView({block:"start"});
    playerSearch.focus({preventScroll:true});
  };
  search.oninput=()=>{groupWindow.reset();filterGroups()};
  manual.oninput=()=>{selected.clear();renderGroupScope()};
  const targets=()=>Array.from(selected.values(),g=>g.session);
  function revealDraft(){
    byId("draft-review").open=true;
    byId("draft-panel").scrollIntoView({block:"nearest"});
  }

  function queueBatch(batch,message="请核对明细后提交，或撤销此批次继续编辑。"){
    draftRevision=revision;
    groupBatch=batch;
    groupCommit.result="";
    groupCommit.message=message;
    renderPlayers();
    revealDraft();
  }

  // Loading settings is optional: a failed settings read must not disable
  // ordinary relationship edits or create a writable empty mapping list.
  const advanced=byId("advanced-import"),mappingField=byId("cfg-mapping");
  const mappingStatus=byId("mapping-status"),reloadMapping=byId("mapping-reload");
  const stageMapping=byId("mapping-stage");
  let mappingBase=null,loadingMapping=false;

  function showMapping(base,text=base.join("\n")){
    mappingBase=base;
    watchConfig("mapping",base,async clean=>{
      const rows=await readMapping();
      if(clean())showMapping(rows);
    },()=>!!(loadingMapping||mappingEdit||groupBatch||groupCommit.readRequired));
    mappingField.value=text;
    mappingField.disabled=false;
    stageMapping.disabled=false;
    mappingField.oninput();
  }
  mappingField.oninput=()=>{
    if(mappingBase===null)return;
    const text=mappingField.value;
    mappingEdit=text===mappingBase.join("\n")?null:{base:mappingBase,text};
    syncBackupControls();
    mappingStatus.textContent=mappingEdit?"有未保存的映射输入。":"已读取 "+mappingBase.length+" 行配置。";
  };

  async function loadMapping(){
    if(!panel.isConnected||loadingMapping||groupCommit.busy||pageDialogResolve||
       groupBatch?.kind==="mapping"||groupCommit.mappingCheck!==null)return;
    if(mappingEdit&&!await pageConfirm("重新读取将替换尚未暂存的映射输入，继续吗？"))return;
    if(!panel.isConnected)return;
    loadingMapping=true;
    mappingField.disabled=stageMapping.disabled=reloadMapping.disabled=true;
    mappingStatus.textContent="正在读取监控映射…";
    try{
      const rows=await readMapping();
      if(panel.isConnected)showMapping(rows);
    }catch(error){
      mappingStatus.textContent="读取失败："+error.message+"。请重试，已有内容已保留。";
    }finally{
      loadingMapping=false;
      reloadMapping.disabled=false;
      mappingField.disabled=stageMapping.disabled=mappingBase===null;
    }
  }
  reloadMapping.onclick=loadMapping;
  advanced.ontoggle=()=>{
    if(advanced.open&&mappingBase===null)return loadMapping();
  };
  if(mappingEdit){
    showMapping(mappingEdit.base,mappingEdit.text);
    advanced.open=true;
  }

  stageMapping.onclick=()=>{
    if(!panel.isConnected||loadingMapping||mappingBase===null||!allowIndependentAction())return;
    // Import progress is keyed by the exact saved string. Preserve existing
    // rows verbatim so editing a different row cannot re-import old players.
    const previous=new Set(mappingBase);
    const rows=[...new Set(mappingField.value.split(/\r?\n/).map(line=>
      previous.has(line)?line:line.trim()).filter(line=>line.trim()))];
    if(sameRows(rows,mappingBase)){
      mappingStatus.textContent="映射清单没有变更。";
      return;
    }
    mappingField.oninput();
    const next=new Set(rows);
    const added=rows.filter(row=>!previous.has(row));
    const removed=mappingBase.filter(row=>!next.has(row));
    const lines=["清单 "+mappingBase.length+" → "+rows.length+" 行。仅增量导入，移出清单不会停止监控。"];
    if(added.length)lines.push("新增 "+added.length+" 行：\n"+added.join("\n"));
    if(removed.length)lines.push("移出清单 "+removed.length+" 行：\n"+removed.join("\n"));
    if(!added.length&&!removed.length)lines.push("调整顺序或去重后的清单：\n"+rows.join("\n"));
    queueBatch({kind:"mapping",label:"高级导入 · 监控映射",base:mappingBase,lines,
      request:{path:"/api/settings/update",payload:versioned(mappingBase.config_revision,{steam_group_mapping:rows})}});
  };

  function inputEntries(){
    return inputMode.value==="lines"?inputIds.value.split(/\r?\n/).filter(s=>s.trim()&&!s.trimStart().startsWith("#")):
      [...new Set(inputIds.value.split(/[\s,，;；]+/).filter(Boolean))];
  }

  function updateQuickGuide(){
    const note=byId("quick-target");
    if(groupCommit.readRequired){
      note.textContent="上次操作的结果待核对。请先重新读取，不要重复提交。";
      return;
    }
    if(hasDraft()){
      note.textContent=groupBatch?.input?"已暂存，目标已锁定。需要调整请点「返回修改」。":
        "已有草稿，请先查看待提交内容，提交或撤销后再添加。";
      return;
    }
    const manualId=manual.value.trim();
    const first=selected.values().next().value;
    const count=inputEntries().length;
    const target=manualId?"手动目标："+manualId:first?"目标："+(first.name&&first.name!==first.id?
      first.name+" ("+first.id+")":first.id)+(selected.size>1?" 等 "+selected.size+" 个群":""):"";
    const amount=count+" "+(inputMode.value==="lines"?"行待导入":"项输入");
    note.textContent=!target?(count?amount+"，还差目标群。请勾选群聊或手动指定。":"先勾选目标群，也可以手动指定。"):
      !count?target+" · "+(inputIds.value.trim()?"没有可用的玩家输入。":"接下来请填写玩家。"):
      target+" · "+amount+"。点「暂存添加」预览，已监控的关系会跳过。";
  }

  function updateInputHelp(){
    byId("quick-help").textContent=inputMode.value==="lines"?
      "每行一位玩家，可用空格追加 QQ 或 OpenID 和备注。# 开头的行忽略，重复玩家以首行为准。":
      "多位玩家用空格、逗号、分号或换行分隔。要同时绑定账号，请选逐行导入。";
    inputIds.placeholder=inputMode.value==="lines"?"示例：76561198000000001 123456789 小明":"粘贴 SteamID、好友码或 Steam 主页链接";
    byId("delete-monitors").hidden=inputMode.value==="lines";
    updateQuickGuide();
  }
  inputMode.onchange=updateInputHelp;
  updateInputHelp();

  function stageInput(remove){
    if(!panel.isConnected||!allowIndependentAction())return;
    const input=quickInput();
    const rows=inputMode.value==="lines";
    if(rows&&remove)return;
    const selectedTargets=Array.from(selected.values(),g=>({id:g.id,session:g.session}));
    const group_ids=selectedTargets.map(g=>g.session);
    if(manual.value.trim()){
      if(group_ids.length){toast("手动目标和已选群同时存在，请重新确定目标。","error");return}
      group_ids.push(manual.value.trim());
    }
    // Keep original row positions for the API's line-numbered error messages.
    const ids=inputEntries();
    if(!group_ids.length){
      if(!directory.length)byId("manual-target").open=true;
      (directory.length?search:manual).focus();
      toast("请选择目标群，或手动输入群号。","error");
      return;
    }
    if(!ids.length){inputIds.focus();toast("请填写 SteamID、好友码或主页链接。","error");return}
    const text=rows?inputIds.value:ids.join("\n");
    const label=remove?"按输入移除":rows?"逐行导入":"添加监控";
    const names=Array.from(selected.values(),g=>g.name?g.name+"（"+g.session+"）":g.session);
    const lines=["目标群（按顺序）："+(names.length?names:group_ids).join("、"),
      remove?"删除主监控后由剩余分发群接管；无剩余群时停止监控并清理对应绑定。":
        "按容量和现有监控分配主群与分发，已有关系跳过。"+(rows?"请核对每行的绑定账号与备注。":""),
      (rows?"有效输入行":"玩家")+" "+ids.length+"：\n"+text];
    const request=remove?{path:"/api/groups/delete-batch",payload:{group_ids,steamids:ids}}:
      {path:"/api/groups/import-batch",payload:{group_ids,text}};
    queueBatch({kind:remove?"remove":"import",label,input,targets:selectedTargets,lines,request},"");
  }
  byId("add-monitors").onclick=()=>stageInput(false);
  byId("delete-monitors").onclick=()=>stageInput(true);

  window.prepareGroupInput=async gid=>{
    if(!panel.isConnected||!allowIndependentAction())return;
    if(quickInput()&&manual.value.trim()!==gid){
      if(!await pageConfirm("将输入目标切换为群 "+gid+"？已填写的玩家会保留。")||
         !panel.isConnected||!allowIndependentAction())return;
    }
    manual.value=gid;
    manual.oninput();
    byId("quick-input").open=byId("manual-target").open=true;
    byId("quick-input").scrollIntoView({block:"nearest"});
    inputIds.focus();
  };

  window.stageGroupRemoval=(gid,sid)=>{
    if(!panel.isConnected||!groups[gid]?.some(p=>String(p.sid)===sid))return;
    stage([{sid,type:"remove",group:gid}]);
    if(!groupBatch&&groupDraft.rows.has(sid))revealDraft();
  };

  function groupSnapshot(gid){
    return Object.fromEntries(groups[gid].map(row=>String(row.sid)).sort().map(sid=>{
      const p=players.get(sid);
      return [sid,{primary:p.primary,routes:[...p.routes].sort()}];
    }));
  }
  window.delGroup=gid=>{
    if(!panel.isConnected||!allowIndependentAction()||!gids.includes(gid))return;
    const snapshot=groupSnapshot(gid);
    const lines=["整群删除 "+groupLabel(gid)+"，清理该群的会话、监控及分发设置，保留其他群订阅。",
      "影响 "+Object.keys(snapshot).length+" 位玩家；有分发但无可用接替群时整批取消。"];
    for(const [sid,{primary,routes}] of Object.entries(snapshot)){
      const effect=primary!==gid?"移除此群分发":routes.length?"自动晋升，候选："+routes.join("、"):"停止监控";
      lines.push(playerLabel(players.get(sid))+" → "+effect);
    }
    queueBatch({kind:"group",label:"整群删除",lines,
      request:{path:"/api/groups/delete-group",payload:{group_id:gid,snapshot}}});
  };
  let version=0;
  async function loadNames(refresh){
    const current=++version;
    try{
      const r=await API.get(refresh?"/api/groups/names?refresh=1":"/api/groups/names");
      if(!list.isConnected||version!==current)return;
      groupEnabled=Object.assign(Object.create(null),r.group_enabled);
      groupAliases=Object.assign(Object.create(null),r.group_aliases);
      const previousNames=groupNames;
      const namesOnly=scopeKey&&!restored.length&&!selected.size&&!pending.size&&!groupBatch;
      directory=orderedDirectory(r.joined_groups||[],groups,"name");
      groupNames=Object.assign(Object.create(null),r.group_names||{});
      for(const session of restored){
        const g=directory.find(x=>x.session===session&&!x.conflict);
        if(g)selected.set(g.id,g);
      }
      restored=[];
      platformCounts.clear();
      for(const g of directory)if(!g.conflict)platformCounts.set(g.id,(platformCounts.get(g.id)||0)+1);
      for(const [id,g] of selected){
        const current=directory.find(x=>!x.conflict&&x.session===g.session);
        if(current)selected.set(id,current);else selected.delete(id);
      }
      notice=!r.available_count?"未能获取群列表，请检查机器人连接和平台支持，或手动指定目标。":
        r.available_count<r.platform_count?"，部分平台未返回群列表。":"";
      // 目录不会改变已读取的群成员和头像。只更新群名，保留当前详情表。
      for(const [gid,{label}] of groupRows){
        if(previousNames[gid]!==groupNames[gid])label.innerHTML=listLabel(gid);
      }
      if(sel)renderDetailHeader(sel);
      orderedGroups=orderedDirectory(directory,groups,sortGroups.value||"active");
      if(namesOnly){
        pickerRows.clear();
        filterGroups();
        if(Object.keys(previousNames).length||Object.keys(groupNames).length){
          for(const row of playerRows.values())row.refreshNames();
        }
        if(checked.size||focusSid)renderEditor();
      }else renderGroupScope();
      const targets=document.getElementById("monitor-targets");
      for(const option of targets.options)option.label=groupNames[option.value]||option.value;
      if(refresh)toast(status.textContent,r.available_count?"success":"error");
      return true;
    }catch(e){
      if(!list.isConnected||version!==current)return;
      status.textContent="群列表加载失败，请刷新或手动指定目标。";
      if(refresh)toast("刷新失败: "+e.message,"error");
    }
  }
  window.refreshGroupNames=()=>loadNames(true);
  // All players are already in the local monitor index; don't wait for the bot directory.
  if(!restored.length)renderPlayers();
  renderList();if(sel)await renderDetail(sel);
  void loadNames(false);
}

function batchResult(batch,r){
  if(batch.kind==="maintenance")return batch.label+"：已提交 "+r.count+" 项。"+
    (/^\.before-repair-[0-9a-f]{32}\.json$/.test(r.protection)?" 修复前原始副本："+r.protection:"");
  if(batch.kind==="mapping")return r.warning||"已保存增量导入清单，移出清单的行不会删除现有监控。";
  const lines=[];
  if(batch.kind==="import"){
    lines.push("目标群 "+batch.request.payload.group_ids.length+" 个 · 新增主监控 "+r.primary+
      " 条 · 新增分发 "+r.push+" 条 · 已有跳过 "+r.skipped+" 条");
    for(const [gid,c] of Object.entries(r.groups||{}))
      lines.push("群 "+gid+"：主监控 +"+c.primary+"，分发 +"+c.push+"，跳过 "+c.skipped);
    if(r.inactive?.length)lines.push("主监控未启动，请确认 API Key 或在群内执行 /steam on："+r.inactive.join("、"));
    if(r.errors?.length){
      if(r.imported)lines.push("部分成功。请只修正并重新输入失败项，不要重放整批。");
      lines.push(...r.errors);
    }
  }else if(batch.kind==="remove"){
    lines.push("删除 "+r.removed+" 条 · 跳过 "+r.skipped+" 条");
    for(const [gid,c] of Object.entries(r.groups||{}))
      lines.push("群 "+gid+"：删除 "+c.removed+"，跳过 "+c.skipped);
  }else{
    lines.push("已清理群 "+batch.request.payload.group_id);
  }
  for(const [sid,gid] of Object.entries(r.promoted||{}))lines.push(sid+" → 新主监控群 "+gid);
  return lines.join("\n");
}

// Reserve the same lock as the draft from the first prompt through read-back.
// A dialog opened before a draft was staged is checked again on its submit path.
async function independentGroupAction(prepare,onSaved){
  const panel=document.getElementById("monitored-panel");
  if(!panel||!allowIndependentAction())return;
  groupCommit.busy=true;
  try{
    panel.repaintDraft();
    const request=await prepare();
    if(!request||!panel.isConnected)return;
    const response=await postGroupChange(request,(error,status)=>{
      if(Number(status??error?.status)===409)groupCommit.readRequired="conflict";
      groupCommit.message=error?.error||error?.message||"操作失败";
      toast(groupCommit.message,"error");
    });
    if(!response){
      if(groupCommit.readRequired==="unknown")toast(groupCommit.message,"error");
      return;
    }
    groupCommit.readRequired="saved";
    groupCommit.message="已保存，待刷新。";
    if(!panel.isConnected)return;
    onSaved(response);
    await panel.readBack();
  }catch(error){
    toast(error.message,"error");
  }finally{
    groupCommit.busy=false;
    document.getElementById("monitored-panel")?.repaintDraft?.();
  }
}

window.addGroup=()=>independentGroupAction(async()=>{
  const group_id=await pagePrompt("添加群聊","群号或官方群 OpenID");
  if(group_id)return {path:"/api/groups/add-group",payload:{group_id}};
},()=>toast("已添加"));

window.showBindModal=sid=>{
  if(!allowIndependentAction())return;
  const modal=document.getElementById("bind-modal");
  const qq=document.getElementById("bind-qq"),nick=document.getElementById("bind-nick");
  qq.value=nick.value="";
  document.getElementById("bind-confirm").onclick=()=>independentGroupAction(()=>{
    if(!modal.isConnected)return;
    if(!qq.value){toast("请输入QQ号或用户 OpenID","error");return}
    return {path:"/api/bindings/add",payload:{qq:qq.value,steamid:sid,nickname:nick.value}};
  },()=>{toast("绑定成功");modal.classList.remove("show")});
  modal.classList.add("show");
};
window.unbindQQ=(sid,qq)=>independentGroupAction(async()=>{
  if(await pageConfirm(`解除 ${qq} 的绑定？`))
    return {path:"/api/bindings/delete",payload:{qq}};
},()=>toast("已解绑"));
window.editBindNick=(sid,qq,oldNick)=>independentGroupAction(async()=>{
  const nickname=await pagePrompt("修改备注",oldNick||"");
  if(nickname!==null)return {path:"/api/bindings/update",payload:{qq,nickname}};
},()=>toast("已更新"));

// ====== Push & Settings ======
// ====== Command Permissions ======
async function loadPermissionSettings(){
  const body=document.getElementById("permission-settings-body");if(!body)return;
  body.innerHTML='<div class="page-loading permission-loading"><span class="mdi mdi-loading mdi-spin"></span><p>正在读取 AstrBot 指令权限...</p></div>';
  try{
    const data=await API.get("/api/permissions");if(!body.isConnected)return;
    const commands=data.commands||[];
    if(!commands.length){body.innerHTML='<div class="empty-state">未发现本插件指令</div>';return}
    body.innerHTML=`<p class="permission-help">这里直接读取和修改 AstrBot 框架的实际权限。member 表示所有成员可用，admin 表示仅管理员可用。</p>
      <div class="permission-table-wrap"><table class="table"><thead><tr><th>有效指令</th><th>描述</th><th>权限</th><th>状态</th></tr></thead><tbody id="permission-tbody"></tbody></table></div>`;
    const tbody=document.getElementById("permission-tbody");
    tbody.innerHTML=commands.map((command,index)=>`<tr><td class="monospace">${escapeHtml(command.effective_command||command.original_command||command.handler_name||"-")}</td><td>${escapeHtml(command.description||"-")}</td><td><select class="form-input permission-select" data-permission-index="${index}"><option value="admin" ${command.permission==="admin"?"selected":""}>admin</option><option value="member" ${command.permission==="member"?"selected":""}>member</option></select></td><td><span class="badge ${command.enabled?"badge-online":"badge-offline"}">${command.enabled?"已启用":"已停用"}</span></td></tr>`).join("");
    document.querySelectorAll("[data-permission-index]").forEach(select=>select.addEventListener("change",async()=>{
      const command=commands[Number(select.dataset.permissionIndex)];const previous=command.permission;select.disabled=true;
      try{const result=await API.post("/api/permissions/update",{handler_full_name:command.handler_full_name,permission:select.value});command.permission=result.command.permission;select.value=command.permission;toast("指令权限已同步")}
      catch(error){select.value=previous;toast(error.message,"error")}
      finally{select.disabled=false}
    }));
  }catch(error){body.innerHTML=`<div class="empty-state"><span class="mdi mdi-alert-circle"></span><p>权限加载失败：${escapeHtml(error.message)}</p><button class="btn btn-primary mt-8" onclick="loadPermissionSettings()">重试</button></div>`}
}
function escapeHtml(value){const div=document.createElement("div");div.textContent=String(value??"");return div.innerHTML}
function escapeAttr(value){return escapeHtml(value).replace(/"/g,"&quot;").replace(/'/g,"&#39;").replace(/`/g,"&#96;")}
function jsArg(value){return escapeAttr(JSON.stringify(String(value??"")))}
function safeImageUrl(value){
  const url=String(value||"").trim();
  if(/^data:image\/[a-z0-9.+-]+;base64,/i.test(url))return escapeAttr(url);
  try{
    const parsed=new URL(url);
    if(parsed.protocol==="https:"||parsed.protocol==="http:")return escapeAttr(url)
  }catch(_){}
  return""
}

const SL={
  rank_push_enabled:"自动推送昨日排行榜",
  poll_alert_session:"连续轮询失败提醒（管理员私聊）",
  image_render_style:"全局图片渲染主题",
  superpower_wordlist:"超能力词条来源",
  superpower_custom_words:"自定义超能力词条",
  enable_presence_image:"上下线通知发送图片",
  itad_api_key:"IsThereAnyDeal API Key",
  itad_api_base:"ITAD API 地址",
  price_currency:"价格主货币",
  price_region:"价格对比区1",
  price_compare_regions:"价格对比区2",
  font_download_enabled:"启动后自动下载 CJK 字体包",
  font_pack_url:"自定义字体包下载地址",
  font_download_timeout_sec:"字体包下载超时（秒）",
  ssl_ca_file:"自定义 CA 证书文件",
  cache_cover_vertical_hours:"SGDB竖版封面缓存时间（小时）-修改后重启AstrBot生效",
  cache_cover_horizontal_hours:"横版封面缓存时间（小时）-修改后重启AstrBot生效",
  owned_games_poll_interval:"游戏库轮询间隔（秒）-修改后重启AstrBot生效",
  owned_games_include_free:"游戏库包含免费游戏",
  owned_games_daily_budget:"游戏库每日API预算",
  owned_games_grace_days:"游戏库抖动抑制窗口（天）",
enable_failure_blacklist:"成就连续失败自动拉黑",steam_api_key:"Steam Web API 密钥（多个逗号分隔，留空保留）",sgdb_api_key:"SteamGridDB API密钥",steam_api_base:"Steam Web API代理地址",steam_store_base:"Steam商店代理地址",sgdb_api_base:"SteamGridDB代理地址",fixed_poll_interval:"固定轮询间隔(秒)",smart_poll_intervals:"智能轮询间隔(分)",retry_times:"API重试次数",max_group_size:"单群最大监控人数",daily_monitor_backups:"每日自动快照保留份数（0 关闭，最多 30）",detailed_poll_log:"详细轮询日志",enable_achievement_poll:"成就轮询推送",enable_steam_style:"列表经典模式新版风格",enable_game_start_notify:"游戏开始通知",enable_game_end_notify:"游戏结束通知",enable_network_fluctuation_notify:"网络波动通知",enable_user_online_notify:"用户上线通知",enable_user_offline_notify:"用户下线通知",notify_send_image:"通知发送图片",notify_send_text:"通知发送文本",notify_quiet_hours:"静默时段(起始,结束)",game_filter_mode:"游戏过滤模式",game_filter_ids:"游戏过滤游戏ID",enable_proxy:"启用网络代理",proxy_url:"代理链接",cache_avatar_hours:"头像缓存时间(小时)",cache_avatar_frame_hours:"头像框缓存时间(小时)",enable_owned_games_notify:"游戏库新入库播报",owned_games_notify_style:"新入库播报样式",owned_games_auto_compact_threshold:"自动切换合并图的款数阈值",owned_games_compact_page_size:"简洁图片每页游戏数",owned_games_compact_max_pages:"简洁模式单轮最多页数",owned_games_compact_cover_concurrency:"简洁图片封面并发数",owned_games_max_per_notify:"单轮最多渲染卡片数(详细模式)",owned_games_ignore_appids:"游戏库忽略的AppID"};
const settingSections=[
  ["连接与密钥", "先填写 Steam Key。封面和比价密钥按需填写，留空保留现值。", ["steam_api_key", "sgdb_api_key", "itad_api_key"]],
  ["监控与轮询", "固定间隔为 0 时启用智能轮询，否则所有玩家使用相同秒数。", ["fixed_poll_interval", "smart_poll_intervals", "retry_times", "max_group_size", "poll_alert_session"]],
  ["每日排行榜", "按服务器本地时间推送给已订阅群。关闭后保留时间和订阅，仍可手动查看。", ["rank_push_enabled"]],
  ["通知与免打扰", "设置全局默认值。群聊管理可按群或玩家覆盖。静默仅影响通知，不补发。", ["notify_send_text", "notify_send_image", "notify_quiet_hours", "enable_game_start_notify", "enable_game_end_notify", "enable_user_online_notify", "enable_user_offline_notify", "enable_network_fluctuation_notify", "enable_achievement_poll", "enable_failure_blacklist", "game_filter_mode", "game_filter_ids"]],
  ["入库播报", "启用后配置游戏库检查频率、范围和图片样式。", ["enable_owned_games_notify", "owned_games_poll_interval", "owned_games_daily_budget", "owned_games_include_free", "owned_games_grace_days", "owned_games_ignore_appids", "owned_games_notify_style", "owned_games_auto_compact_threshold", "owned_games_compact_page_size", "owned_games_compact_max_pages", "owned_games_compact_cover_concurrency", "owned_games_max_per_notify"]],
  ["游戏比价", "用于查询和跨区对比。", ["price_currency", "price_region", "price_compare_regions"]],
  ["网络与接口地址", "一般保持默认，仅在自建转发或网络异常时调整。", ["enable_proxy", "proxy_url", "steam_api_base", "steam_store_base", "sgdb_api_base", "itad_api_base", "ssl_ca_file"]],
  ["图片、字体与缓存", "调整图片显示、字体获取与本地缓存。", ["enable_steam_style", "font_download_enabled", "font_pack_url", "font_download_timeout_sec", "cache_avatar_hours", "cache_avatar_frame_hours", "cache_cover_vertical_hours", "cache_cover_horizontal_hours"]],
  ["超能力词条", "配置游戏开始卡片「今天的超能力」显示的词条。默认使用全年龄词条；旧版词条不随插件发布，可在下方按需下载。", ["superpower_wordlist", "superpower_custom_words"]],
  ["备份与排障", "恢复与导出请到群聊管理的维护与备份。排查结束建议关闭详细日志。", ["daily_monitor_backups", "detailed_poll_log"]],
].map(([title,hint,keys])=>({title,hint,keys}));
const SO=settingSections.flatMap(section=>section.keys);
const BK=["rank_push_enabled","enable_proxy","font_download_enabled","owned_games_include_free","enable_failure_blacklist","detailed_poll_log","enable_achievement_poll","enable_steam_style","enable_game_start_notify","enable_game_end_notify","enable_network_fluctuation_notify","enable_user_online_notify","enable_user_offline_notify","notify_send_image","notify_send_text","enable_owned_games_notify"];
const SELV={
  image_render_style:[
    {v:"classic",t:"经典原版（默认）"},
    {v:"glass",t:"毛玻璃极光"}
  ],
  superpower_wordlist:[
    {v:"all_ages",t:"全年龄（默认）"},
    {v:"legacy",t:"旧版词条（需下载）"},
    {v:"custom",t:"自定义（在下方填写）"}
  ],
  price_currency:["CNY", "JPY", "USD", "EUR", "GBP", "KRW", "RUB", "UAH", "TRY", "PLN", "BRL", "INR", "HKD", "TWD"].map(v=>({v,t:v})),
  price_region:["CN", "US", "JP", "KR", "RU", "UA", "TR", "HK", "TW"].map(v=>({v,t:v})),
  price_compare_regions:["NONE", "UA", "US", "JP", "KR", "RU", "CN", "TR", "HK", "TW"].map(v=>({v,t:v})),

  game_filter_mode:[{v:"全部游戏",t:"全部游戏"},{v:"白名单",t:"白名单"},{v:"黑名单",t:"黑名单"}],
  owned_games_notify_style:[
    {v:"auto",t:"自动（按数量决定）"},
    {v:"detailed",t:"详细卡片（每款一张）"},
    {v:"compact",t:"合并图片（多款一张）"}
  ]
};

function clearField(key,configured){
  return configured?`<label class="filter-switch"><input type="checkbox" data-clear="${escapeAttr(key)}"> 保存时清空此项</label>`:"";
}
function clearedFields(){
  return Array.from(document.querySelectorAll("#content [data-clear]:checked"),input=>input.dataset.clear);
}
async function renderQQOfficial(clean){
  const visit=viewVersion;
  const data=await API.get("/api/qq-official/settings");
  if(visit!==viewVersion||(clean&&!clean()))return;
  const c=document.getElementById("content");
  c.innerHTML=`<div class="flex-between"><h2 class="page-title">QQ 官方机器人</h2>
    <button class="btn" onclick="navigateTo('qqofficial')">重新读取</button></div>${configStatus()}
    <p class="form-help mb-12">仅使用普通 QQ 群机器人时可跳过。官方机器人请先配置接入，再按需启用指令面板。</p>
    <div class="card qq-config-card mb-12">
      <div class="flex-between mb-20"><div><div class="card-title">基础接入配置</div><p class="form-help">配置仅保存在当前插件中；密钥读取时自动脱敏。修改后建议重载插件。</p></div><label class="toggle"><input type="checkbox" id="qq-official-enabled" aria-label="启用官方机器人接入" ${data.qq_official_enabled?"checked":""}><span class="slider"></span></label></div>
      <div class="settings-grid">
        <div class="form-group"><label class="form-label" for="qq-appid">机器人 AppID</label><input id="qq-appid" class="form-input" inputmode="numeric" maxlength="20" value="${escapeAttr(data.qq_official_appid||"")}" placeholder="QQ 开放平台 AppID"><p class="form-help">5 至 20 位数字。</p></div>
        <div class="form-group"><label class="form-label" for="qq-secret">机器人密钥</label><div class="secret-input"><input id="qq-secret" class="form-input" type="password" maxlength="256" autocomplete="new-password" placeholder="${data.qq_official_secret?"已配置，留空保留":"QQ 开放平台机器人密钥"}"><button class="btn btn-sm" type="button" onclick="toggleQQSecret()">显示/隐藏</button></div><p class="form-help">${clearField("qq_official_secret",data.qq_official_secret)} 仅输入新密钥时替换。</p></div>
        <div class="form-group settings-span"><label class="form-label" for="qq-callback">回调地址</label><input id="qq-callback" class="form-input" type="password" autocomplete="new-password" placeholder="${data.qq_official_callback_url?"已配置，留空保留":"https://example.com/qq/webhook"}"><p class="form-help">${clearField("qq_official_callback_url",data.qq_official_callback_url)} 仅 Webhook 接入需要完整 HTTP/HTTPS 地址。</p></div>
        <div class="form-group"><label class="form-label" for="qq-format">消息格式</label><select id="qq-format" class="form-input"><option value="plain" ${data.qq_official_message_format==="plain"?"selected":""}>纯文本（plain）</option><option value="markdown" ${data.qq_official_message_format==="markdown"?"selected":""}>Markdown</option></select></div>
      </div>
    </div>
    <div class="card qq-config-card">
      <div class="card-title mb-20">指令面板</div>
      <div class="settings-grid">
        <div class="form-group"><span class="form-label">QQ 指令面板 ID（自动同步）</span>
          <output id="qq-panel-id">${escapeHtml(data.qq_menu_panel_id||"尚未同步")}</output>
          <p class="form-help">执行 /steam qq菜单同步 后自动记录，无需手填。</p></div>
        <div class="form-group"><label class="flex gap-8 qq-toggle-row"><label class="toggle"><input type="checkbox" id="qq-menu-enabled" ${data.qq_menu_enabled?"checked":""}><span class="slider"></span></label><span>启用 QQ 指令面板</span></label></div>
        <div class="form-group"><label class="form-label" for="qq-menu-scope">使用场景</label><select id="qq-menu-scope" class="form-input"><option value="group" ${data.qq_menu_scope==="group"?"selected":""}>群聊（group）</option><option value="c2c" ${data.qq_menu_scope==="c2c"?"selected":""}>单聊（c2c）</option></select></div>
        <div class="form-group settings-span"><label class="form-label" for="qq-openids">目标群 OpenID</label><textarea id="qq-openids" class="form-input" rows="4" placeholder="每行一个群 OpenID，也可使用逗号分隔">${escapeHtml((data.qq_menu_group_openids||[]).join("\n"))}</textarea><p class="form-help">普通 QQ 群号无效；也可留空后在目标官方群中执行 /steam qq菜单同步 自动获取。</p></div>
        <div class="form-group settings-span"><div class="flex-between mb-8"><label class="form-label">群指令菜单项</label><button class="btn btn-sm" type="button" onclick="addQQMenuCommand()">添加指令</button></div><div id="qq-menu-commands" class="qq-menu-commands">${(data.qq_menu_commands||[]).map((item,index)=>qqMenuCommandRow(item,index)).join("")}</div><p class="form-help">仅控制菜单显示内容，不会自动实现新指令。可用上下按钮调整顺序，保存后执行 /steam qq菜单同步。</p></div>
      </div>
      <div class="settings-actions save-strip"><button class="btn btn-primary" type="button" onclick="saveQQOfficial()">保存配置</button><button class="btn btn-danger" type="button" onclick="resetQQOfficial()">恢复默认</button></div>
    </div>`;
  const menu=document.getElementById("qq-menu-enabled"),scope=document.getElementById("qq-menu-scope");
  function syncMenu(){
    scope.closest(".form-group").hidden=!menu.checked;
    document.getElementById("qq-menu-commands").closest(".form-group").hidden=!menu.checked;
    document.getElementById("qq-openids").closest(".form-group").hidden=!menu.checked||scope.value!=="group";
  }
  menu.onchange=scope.onchange=syncMenu;
  syncMenu();
  watchForm(".qq-config-card input,.qq-config-card textarea,.qq-config-card select");
  watchConfig("qqofficial",data,renderQQOfficial);
}
function qqMenuCommandRow(item,index){return `<div class="qq-menu-command" data-index="${index}"><input class="form-input qq-menu-command-name" maxlength="100" value="${escapeAttr(item.command||"")}" placeholder="/steam help"><input class="form-input qq-menu-command-desc" maxlength="100" value="${escapeAttr(item.description||"")}" placeholder="菜单中显示的说明"><div class="qq-menu-command-actions"><button class="btn btn-sm" type="button" title="上移" onclick="moveQQMenuCommand(this,-1)">↑</button><button class="btn btn-sm" type="button" title="下移" onclick="moveQQMenuCommand(this,1)">↓</button><button class="btn btn-sm btn-danger" type="button" onclick="removeQQMenuCommand(this)">删除</button></div></div>`}
window.addQQMenuCommand=()=>{const list=document.getElementById("qq-menu-commands");if(list.children.length>=20){toast("菜单指令最多 20 项","error");return}list.insertAdjacentHTML("beforeend",qqMenuCommandRow({},list.children.length))};
window.removeQQMenuCommand=button=>button.closest(".qq-menu-command").remove();
window.moveQQMenuCommand=(button,direction)=>{const row=button.closest(".qq-menu-command");const target=direction<0?row.previousElementSibling:row.nextElementSibling;if(target)row.parentNode.insertBefore(direction<0?row:target,direction<0?target:row)};
function collectQQMenuCommands(){return [...document.querySelectorAll(".qq-menu-command")].map(row=>({command:row.querySelector(".qq-menu-command-name").value.trim(),description:row.querySelector(".qq-menu-command-desc").value.trim()})).filter(item=>item.command||item.description)}
window.toggleQQSecret=()=>{const input=document.getElementById("qq-secret");input.type=input.type==="password"?"text":"password"};
window.saveQQOfficial=()=>saveForm(async()=>{
  const appid=document.getElementById("qq-appid").value.trim();
  const callback=document.getElementById("qq-callback").value.trim();
  const secret=document.getElementById("qq-secret").value.trim();
  if(appid&&!/^\d{5,20}$/.test(appid)){toast("AppID 必须为 5 至 20 位数字","error");return}
  if(callback&&!/^https?:\/\//i.test(callback)){toast("回调地址必须以 http:// 或 https:// 开头","error");return}
  const menuCommands=collectQQMenuCommands();
  if(menuCommands.some(item=>!item.command.startsWith("/")||!item.description)){toast("每个菜单项都需要以 / 开头的指令和说明","error");return}
  const clear=clearedFields();
  if(clear.includes("qq_official_secret")&&secret){toast("不能同时清空并填写新值","error");return}
  if(clear.includes("qq_official_callback_url")&&callback){toast("不能同时清空并填写新值","error");return}
  const payload={qq_official_enabled:document.getElementById("qq-official-enabled").checked,qq_official_appid:appid,qq_official_message_format:document.getElementById("qq-format").value,qq_menu_enabled:document.getElementById("qq-menu-enabled").checked,qq_menu_scope:document.getElementById("qq-menu-scope").value,qq_menu_group_openids:document.getElementById("qq-openids").value,qq_menu_commands:menuCommands};
  if(secret)payload.qq_official_secret=secret;
  if(callback)payload.qq_official_callback_url=callback;
  if(clear.length)payload.clear_fields=clear;
  try{const result=await API.post("/api/qq-official/settings",versioned(configWatch?.source.config_revision,payload));if(result.ok){toast("QQ 官方机器人配置已保存");await renderQQOfficial()}else toast(result.error||"保存失败","error")}catch(error){toast(error.message||"保存失败","error")}
});
window.resetQQOfficial=async()=>{if(!await pageConfirm("确认恢复 QQ 官方机器人默认配置？AppID、密钥和面板 ID 将被清空，当前编辑也将丢失。"))return;return saveForm(async()=>{const result=await API.post("/api/qq-official/settings/reset",versioned(configWatch?.source.config_revision,{}));if(result.ok){toast("已恢复默认配置");await renderQQOfficial()}else toast(result.error||"重置失败","error")})};
const IK=["daily_monitor_backups","font_download_timeout_sec","cache_cover_vertical_hours","cache_cover_horizontal_hours","owned_games_poll_interval","owned_games_daily_budget","owned_games_grace_days","fixed_poll_interval","retry_times","max_group_size","cache_avatar_hours","cache_avatar_frame_hours","owned_games_auto_compact_threshold","owned_games_compact_page_size","owned_games_compact_max_pages","owned_games_compact_cover_concurrency","owned_games_max_per_notify"];

function bindSettingFields(){
  const field=k=>document.getElementById("cfg-"+k);
  const search=document.getElementById("setting-search");
  function relevant(key){
    if(key==="smart_poll_intervals")return Number(field("fixed_poll_interval").value)===0;
    if(key==="game_filter_ids")return field("game_filter_mode").value!=="全部游戏";
    if(key==="proxy_url")return field("enable_proxy").checked;
    if(key==="enable_failure_blacklist")return field("enable_achievement_poll").checked;
    if(key==="enable_steam_style"&&SO.includes("image_render_style"))return field("image_render_style").value==="classic";
    if(key==="superpower_custom_words")return field("superpower_wordlist").value==="custom";
    if(key.startsWith("font_")&&key!=="font_download_enabled")return field("font_download_enabled").checked;
    if(key.startsWith("owned_games_"))return field("enable_owned_games_notify").checked;
    return true;
  }
  function update(){
    const q=search.value.trim().toLowerCase();
    let count=0;
    document.querySelectorAll(".setting-section").forEach((section,i)=>{
      let visible=0;
      for(const box of section.querySelectorAll("[data-setting]")){
        const key=box.dataset.setting;
        const match=`${settingSections[i].title} ${key} ${SL[key]} ${key==="rank_push_enabled"?"时间 小时 分钟 rank_push_hour rank_push_minute":""}`.toLowerCase().includes(q);
        const enabled=relevant(key);
        box.hidden=!match||(!q&&!enabled);
        box.classList.toggle("inactive-setting",!enabled);
        if(!box.hidden)visible++;
      }
      if(q&&!section.dataset.restore)section.dataset.restore=section.open?"open":"closed";
      if(q&&visible)section.open=true;
      if(!q&&section.dataset.restore){section.open=section.dataset.restore==="open";delete section.dataset.restore}
      section.hidden=!visible;
      count+=visible;
    });
    document.getElementById("setting-status").textContent=(q?"匹配 "+count+" 项 · ":"")+(formChanged()?"有未保存修改":"已同步");
  }
  for(const el of document.querySelectorAll(".setting-section")){
    el.addEventListener("input",update);
    el.addEventListener("change",update);
  }
  search.oninput=update;
  watchForm(".setting-section input,.setting-section select,.setting-section textarea");
  update();
}
function intervalEditor(key,value,labels,min,max){
  const values=String(value||"").split(",");
  if(values.length!==labels.length)return ""; // retain the original editor for legacy values
  return `<div class="interval-grid">${labels.map((label,i)=>`<label>${label}<input class="form-input" type="number" min="${min}" max="${max}" data-parts="${key}" value="${escapeAttr(values[i])}"></label>`).join("")}</div>`;
}
window.openMapping=async()=>{
  await navigateTo("groups");
  const box=document.getElementById("advanced-import");
  if(box){
    box.open=true;
    box.scrollIntoView({block:"start"});
  }
};
function rankClock(data){
  return [data.rank_push_hour??8,data.rank_push_minute??30].map(x=>String(x).padStart(2,"0")).join(":");
}
async function renderSettings(clean){
  const visit=viewVersion;
  const [data,report]=await Promise.all([API.get("/api/settings"),API.get("/api/test/steam/keys").catch(()=>null)]);
  if(visit!==viewVersion||(clean&&!clean()))return;
  const c=document.getElementById("content");
  const expanded=Array.from(document.querySelectorAll(".setting-section"),el=>el.open);
  const query=document.getElementById("setting-search")?.value||"";
  const scroll=c.scrollTop;
  // PR #73 主题/上下线图片字段：仅在后端返回对应字段时挂入设置页，旧后端保持原字段清单。
  if(["glass","classic"].includes(data.image_render_style)&&!SO.includes("image_render_style")){
    settingSections.find(section=>section.keys.includes("enable_steam_style")).keys.unshift("image_render_style");
    SO.push("image_render_style");
  }
  if(typeof data.enable_presence_image==="boolean"&&!SO.includes("enable_presence_image")){
    settingSections.find(section=>section.keys.includes("notify_send_image")).keys.push("enable_presence_image");
    SO.push("enable_presence_image");
    BK.push("enable_presence_image");
  }
  const privateFields=new Set(data.write_only_fields||["itad_api_key","steam_api_key","sgdb_api_key","proxy_url","ssl_ca_file","font_pack_url","itad_api_base","steam_api_base","steam_store_base","sgdb_api_base"]);
  privateFields.add("poll_alert_session");
  const configured=new Set(data.configured_fields||[]);
  let h=`<div class="flex-between mb-12"><h2 class="page-title">插件设置</h2>
    <button class="btn" onclick="navigateTo('settings')">重新读取插件配置</button></div>
    ${configStatus()}
    <p class="form-help mb-12">保存后同步到 AstrBot 插件配置。密钥检测在「运行诊断」。其他独立配置：</p>
    <div class="flex flex-wrap gap-8 mb-12">
      <button class="btn btn-sm" onclick="openMapping()">监控映射与导入</button>
      <button class="btn btn-sm" onclick="navigateTo('qqofficial')">QQ 官方机器人与指令面板</button>
    </div>
    <input type="search" class="form-input mb-12" id="setting-search" aria-label="搜索配置项" placeholder="搜索设置，如通知、轮询、代理…">`;
  for(const {title,hint,keys} of settingSections){
    h+=`<details class="card settings-collapsible setting-section mb-12" ${keys.includes("steam_api_key")?"open":""}><summary>${title}</summary>
      <div class="collapsible-body"><p class="form-help mb-12">${hint}</p><div class="settings-grid">`;
    for(const k of keys){
      let l=SL[k]||k;
      const steam=k==="steam_api_key",slots=steam&&report?.revision;
      if(slots)l="添加 Steam Key（多个用逗号分隔，不替换现有 Key）";
      const parts=k==="smart_poll_intervals"?intervalEditor(k,data[k],["游戏中","12 分钟内","3 小时内","24 小时内","48 小时内","更早"],1,999999):
        k==="notify_quiet_hours"?intervalEditor(k,data[k],["开始时","结束时"],0,23):"";
      h+=`<div data-setting="${k}" class="${steam||parts||k==="superpower_custom_words"?"settings-span":""}">`;
      if(slots)for(const row of report.keys){
        const n=Number(row.number);
        h+=`<div class="key-edit"><label>Key #${n} · ${escapeHtml(keyHealth[row.health]||"未检测")}
          <input type="password" autocomplete="new-password" class="form-input" id="replace-key-${n}" placeholder="替换此密钥，留空保留"></label>
          <label><input type="checkbox" id="remove-key-${n}"> 移除</label></div>`;
      }
      if(parts)h+=`<div class="form-group"><span class="form-label">${l}</span><input type="hidden" id="cfg-${k}" value="${escapeAttr(data[k])}">${parts}
        ${k==="notify_quiet_hours"?"<p class='form-help'>服务器整点，23 至 8 表示跨夜，起止相同表示关闭。</p>":""}</div>`;
      else if(BK.includes(k)){
        h+=`<div class="form-group"><label class="flex gap-8" style="align-items:center;cursor:pointer">
          <span class="toggle"><input type="checkbox" id="cfg-${k}" ${data[k]?"checked":""}><span class="slider"></span></span><span>${l}</span>
        </label></div>`;
      }else{
        h+=`<div class="form-group"><label class="form-label" for="cfg-${k}">${l}</label>`;
        if(SELV[k]){
          h+=`<select id="cfg-${k}" class="form-input">${SELV[k].map(o=>`<option value="${escapeAttr(o.v)}" ${String(data[k])===String(o.v)?"selected":""}>${escapeHtml(o.t)}</option>`).join("")}</select>`;
        }else if(privateFields.has(k)){
          const exists=configured.has(k)||!!data[k];
          h+=`<input id="cfg-${k}" class="form-input" autocomplete="new-password" type="password" placeholder="${exists?"已配置，留空保留":"未配置"}" ${steam&&!slots?"disabled":""}>${clearField(k,!steam&&exists)}`;
          if(steam&&!slots)h+='<p class="form-help">密钥状态读取失败，请重新读取配置后再编辑密钥。</p>';
        }else if(k==="superpower_custom_words"){
          h+=`<textarea id="cfg-${k}" class="form-input" rows="5" spellcheck="false" placeholder="每行一条，例如：\n超音速飞行\n会说所有动物语言">${escapeHtml(data[k]??"")}</textarea><p class="form-help">每行一条（也支持逗号/顿号分隔），最多 200 条、每条 30 字；仅在词条来源选择「自定义」时生效，留空回退全年龄词条。修改后立即生效。</p>`;
        }else{
          h+=`<input id="cfg-${k}" class="form-input" type="${IK.includes(k)?"number":"text"}" value="${escapeAttr(data[k]??"")}">`;
        }
        h+="</div>";
      }
      if(k==="poll_alert_session")h+='<p class="form-help">连续 3 轮失败或部分失败后提醒一次。填写 平台实例ID:FriendMessage:管理员ID；只接受宿主管理员，留空保留，清空后仅记日志。</p>';
      if(k==="rank_push_enabled")h+=`<div class="form-group">
        <label class="form-label" for="cfg-rank-time">每天推送时间（24 小时制）</label>
        <input type="time" class="form-input" id="cfg-rank-time" required step="60" value="${escapeAttr(rankClock(data))}">
        <button class="btn btn-sm" type="button" onclick="navigateTo('push')">管理接收群和榜单范围</button></div>`;
      h+="</div>";
    }
    if(keys.includes("superpower_wordlist")){
      const got=!!data.superpower_legacy_downloaded;
      h+=`<div class="form-group settings-span" id="superpower-legacy-box"><div class="flex gap-8" style="align-items:center;flex-wrap:wrap"><button class="btn btn-sm" type="button" onclick="downloadLegacyWordlist()">${got?"重新下载旧版词条":"下载旧版词条"}</button><span class="form-help" id="superpower-legacy-status" role="status">${got?"旧版词条已下载到本地。":"尚未下载旧版词条。"}</span></div><p class="form-help">旧版词条不随插件发布，仅在点击上方按钮后从本项目的 GitHub Release 下载到本地；未下载时选择「旧版词条」将使用全年龄词条。请在符合所在群组内容要求的前提下使用。</p></div>`;
    }
    h+="</div></div></details>";
  }
  if(SO.includes("image_render_style")&&SO.includes("enable_presence_image"))h+='<p class="form-help" id="presence-channel-summary" role="status"></p>';
  h+='<div class="save-strip"><span id="setting-status" role="status"></span><button class="btn btn-primary" onclick="saveSet()">保存设置</button></div>';
  h+=`<details class="card settings-collapsible" id="permission-settings"><summary><span><span class="mdi mdi-shield-account"></span> 指令权限</span><span class="summary-hint">单独生效 · 管理员或成员</span></summary><div id="permission-settings-body" class="collapsible-body"><p class="permission-help">展开后读取 AstrBot 当前权限配置。</p></div></details>`;
  c.innerHTML=h;
  const permissionDetails=document.getElementById("permission-settings");permissionDetails.addEventListener("toggle",()=>{if(permissionDetails.open&&!permissionDetails.dataset.loaded){permissionDetails.dataset.loaded="1";loadPermissionSettings()}});
  bindSettingFields();
  watchConfig("settings",data,renderSettings);
  if(expanded.length){
    document.querySelectorAll(".setting-section").forEach((el,i)=>{el.open=expanded[i]});
    const search=document.getElementById("setting-search");
    search.value=query;
    search.oninput();
    c.scrollTop=scroll;
  }
  const clock=document.getElementById("cfg-rank-time"),initialTime=clock?.value;
  const valueOf=key=>{
    const field=document.getElementById("cfg-"+key);
    return BK.includes(key)?field.checked:field.value;
  };
  const original=new Map(SO.map(key=>[key,valueOf(key)]));
  const presenceSummary=document.getElementById("presence-channel-summary");
  if(presenceSummary){
    const updatePresenceSummary=()=>{
      const glass=valueOf("image_render_style")==="glass";
      const image=glass&&valueOf("enable_presence_image")&&valueOf("notify_send_image");
      const text=valueOf("notify_send_text");
      const mode=image?(text?"图文":"仅图"):(text?"仅文":"不推送");
      presenceSummary.textContent=`上下线通知通道：${mode}。上线、下线开关另行控制；图片偏好只在 glass 且允许发图时生效。`;
    };
    for(const key of ["image_render_style","enable_presence_image","notify_send_image","notify_send_text"]){
      document.getElementById("cfg-"+key)?.addEventListener("change",updatePresenceSummary);
    }
    updatePresenceSummary();
  }
  window.saveSet=async()=>{
    if(formBusy||visit!==viewVersion)return;
    const patch={};
    if(clock&&clock.value!==initialTime){
      if(!clock.checkValidity()||!/^([01]\d|2[0-3]):[0-5]\d$/.test(clock.value)){
        toast("请填写有效的每日推送时间","error");return;
      }
      [patch.rank_push_hour,patch.rank_push_minute]=clock.value.split(":").map(Number);
    }
    for(const key of SO){
      const field=document.getElementById("cfg-"+key);
      const parts=Array.from(document.querySelectorAll(`[data-parts="${key}"]`));
      if(parts.length&&parts.some(input=>input.value!==input.defaultValue)){
        if(parts.some(input=>!input.value||!input.checkValidity())){toast(SL[key]+"数值不正确","error");return}
        field.value=parts.map(input=>input.value).join(",");
      }
      if(key==="steam_api_key"&&report?.revision){
        const slots={};
        for(const {number} of report.keys){
          const value=document.getElementById("replace-key-"+number).value.trim();
          const remove=document.getElementById("remove-key-"+number).checked;
          if(remove&&value){toast("请勿同时移除与替换同一密钥","error");return}
          if(remove||value)slots[number]=remove?null:value;
        }
        const add=field.value.trim();
        if(add||Object.keys(slots).length)patch.key_edits={slots,add,revision:report.revision};
        continue;
      }
      if(original.get(key)===valueOf(key))continue;
      if(privateFields.has(key)){
        if(!field.disabled&&field.value.trim())patch[key]=field.value.trim();
        continue;
      }
      if(IK.includes(key)&&(!field.value||!Number.isInteger(Number(field.value)))){
        toast((SL[key]||key)+"需要整数","error");return;
      }
      const value=BK.includes(key)?field.checked:IK.includes(key)?Number(field.value):field.value;
      if(value!==data[key])patch[key]=value;
    }
    const clear=clearedFields();
    if(clear.length)patch.clear_fields=clear;
    if(!Object.keys(patch).length){toast("没有改动");return}
    if((patch.clear_fields||Object.values(patch.key_edits?.slots||{}).includes(null))&&
       !await pageConfirm("确认清空勾选的配置或移除密钥，并保存其他修改？"))return;
    return saveForm(async()=>{
      const result=await API.post("/api/settings/update",versioned(data.config_revision,patch));
      if(!result.ok)throw new Error(result.error||result.message||"保存失败");
      toast(result.warning||"已同步插件配置，部分需重载生效");
      await renderSettings();
    });
  };
  window.downloadLegacyWordlist=async()=>{
    if(formBusy||visit!==viewVersion)return;
    if(formChanged()){toast("请先保存或放弃当前设置，再下载旧版词条。","error");return}
    if(!await pageConfirm("将从本项目的 GitHub Release 下载旧版词条到本地。请在符合所在群组内容要求的前提下使用，确认继续？"))return;
    return saveForm(async()=>{
      const result=await API.post("/api/superpower/legacy/download",{});
      if(!result.ok)throw new Error(result.error||result.message||"下载失败");
      toast("旧版词条已下载到本地");
      await renderSettings();
    });
  };
}

window.addEventListener("resize",()=>{
  if(typeof echarts==="undefined")return;
  document.querySelectorAll("#content [_echarts_instance_]").forEach(el=>echarts.getInstanceByDom(el)?.resize());
});

function applyBridgeContext(context) {
  document.documentElement.dataset.theme = context?.isDark ? "dark" : "light";
}

async function initPluginPage() {
  if (!bridge) {
    throw new Error("AstrBot Plugin Page bridge is unavailable");
  }
  const context = await bridge.ready();
  applyBridgeContext(context);
  bridge.onContext?.(applyBridgeContext);
  await navigateTo("dashboard");
}

initPluginPage().catch((error) => {
  const content = document.getElementById("content");
  if (content) {
    content.innerHTML = `<div class="empty-state"><span class="mdi mdi-alert-circle"></span><p>页面初始化失败: ${escapeHtml(error.message)}</p></div>`;
  }
});
