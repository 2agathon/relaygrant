import {initWorkspace} from './workspace.js';
import {esc, button, field, identityBar, workspaceBar, authLayout, listPage, loadingBars, refnum, methodChoice, nodeLines, rowStatus} from './views.js';

const app = document.querySelector('#app');
const dialog = document.querySelector('#dialog');
const feedback = document.querySelector('#feedback');
const query = new URLSearchParams(location.search);
const invite = query.get('invite') || '';
const recovery = query.get('recover') || '';
let invitationID = "";
let createdForDelivery = '', replacedGrant = '', resumeCopy = '', copyOrigin = '';
const state = { grants: [], admin: false, selected: recovery, tab: 'share', mobileList: true, screen: 'loading', email: '', code: false, message: '', authReason: '', delivery: null };
let refreshTimer, feedbackTimer, activeRequest, refreshSequence=0, busy = false, inlinePanel = false, claimRequested=false;

const desk=initWorkspace({app,state,when,change:applyAction,deliver:showDelivery,invoke:act,onNavigate:()=>{inlinePanel=false;createdForDelivery='';}});
const scopeText = g => (g?.Scope||[]).join('、') || '无获准线路';
const displayTime=new Intl.DateTimeFormat('sv-SE',{year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
function termText(g){return g.TermMode==='open'?'长期有效':when(g.End);}
function when(seconds){
 if(!seconds)return '待确认';
 const date=new Date(seconds*1000), offset=-date.getTimezoneOffset();
 const minutes=Math.abs(offset)%60;
 return displayTime.format(date)+' UTC'+(offset<0?'−':'+')+Math.floor(Math.abs(offset)/60)+(minutes?':'+String(minutes).padStart(2,'0'):'');
}
const selected = () => state.grants.find(g => g.ID === state.selected);
const title = g => g.Kind === 'personal' ? '我的订阅' : '分享 '+String(Number(g.ID.split('-')[1])).padStart(2,'0');
const edition = g => 'V'+String(g.Version).padStart(2,'0');
const status = g => ({active:'有效',revoked:'已收回',expired:'已到期'}[g.State]);
function announce(message) {
  feedback.textContent=message; clearTimeout(feedbackTimer);
  feedbackTimer=setTimeout(()=>feedback.textContent='',4000);
}
async function api(path, data) {
  const r=await fetch('/api/'+path,{method:data===undefined?'GET':'POST',credentials:'same-origin',
    cache:'no-store',signal:AbortSignal.timeout(12000),headers:data===undefined?{}:{'Content-Type':'application/json'},body:data===undefined?undefined:JSON.stringify(data)});
  const v=await r.json();
  if(!r.ok){const e=new Error(v.Error || '服务暂不可用');e.status=r.status;e.grantID=v.ID;throw e;}
  return v;
}
function header(publicPage=false) {
  return publicPage ? identityBar(Boolean(invite || recovery)) : workspaceBar(state.tab);
}
function enterAuth(message='', reason='') {
  refreshSequence++;clearTimeout(refreshTimer);if(dialog.open)dialog.close();inlinePanel=false;state.delivery=null;state.screen='auth';state.code=false;state.message=message;state.authReason=reason;renderAuth();
}
function renderAuth() {
  const publicFlow=!!(invite||recovery), code=state.code;
  const personalRecovery=state.authReason==='delivery' && selected()?.Kind==='personal';
  const purpose=invite?'领取分享':recovery?'取回分享':personalRecovery?'取回个人订阅':state.authReason==='delivery'?'取回新交付信息':'';
  const heading=invite?'验证领取账号':recovery?'取回分享':state.authReason?'重新验证管理身份':state.message.startsWith('邮箱地址格式')?'登录未完成':'登录 Relaygrant';
  const intro=invite?'验证邮箱后领取这份分享。':recovery?'请验证原领取账号，再取回当前有效的配置。':state.authReason?'重新验证后回到此次操作。':'使用管理账号查看个人订阅、生成分享和处理泄露。';
  const form='<form id="auth" novalidate><h1>'+esc(code?(purpose || (state.message==='验证码已重新发送。'?'验证码已重新发送':'输入验证码')):heading)+'</h1><p>'+esc(code?'验证码已发送至 '+state.email.replace(/^(.).*(@.*)$/,'$1•••$2')+'，请检查收件箱。':intro)+'</p>'+
   (publicFlow && (recovery||invitationID)?refnum(recovery||invitationID):'')+(code && purpose?field('验证用途',purpose):'')+(state.message?'<p class="notice" role="status">'+esc(state.message)+'</p>':'')+
   (code?'<label for="code">验证码</label><input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" placeholder="—　—　—　—　—　—" maxlength="6" required>':
    '<label for="email">'+(recovery?'原领取账号邮箱':publicFlow?'领取账号邮箱':'管理账号邮箱')+'</label><input id="email" name="email" type="email" autocomplete="email" placeholder="请输入邮箱地址" value="'+esc(state.email)+'" required>')+
   '<div class="actions"><button class="primary">'+(code?'验证并继续':recovery?'发送取回验证码':publicFlow?'发送验证邮件':'发送登录验证码')+'</button>'+(code?button('重新发送','resend')+button('更换邮箱','email'):'')+'</div></form>';
app.innerHTML=header(true)+(publicFlow?'<section class="public">'+form+'</section>':authLayout(form));

}
async function sendCode(){
 await api('code',{Email:state.email,Invite:invite,ID:recovery||state.selected});
 state.code=true;state.message='';renderAuth();app.querySelector('#code').focus();
}
async function refresh(showLoading=false, afterLogin=false, background=false) {
 const seq=++refreshSequence;
 clearTimeout(refreshTimer);
 if(showLoading){
   const title=afterLogin?'登录成功':'正在读取分享列表';
   const lead=afterLogin?'邮箱已验证，正在读取账号权限与订阅。':'读取完成后显示记录和节点最近确认时间。';
   app.innerHTML=invite||recovery?header(true)+'<section class="public"><h1>正在读取分享</h1>'+loadingBars+'</section>':workspaceBar(state.tab,false)+listPage(title,lead,loadingBars);
 }
 try{
  const v=await api('list');if(seq!==refreshSequence)return;
  if(background && (!desk.stable() || inlinePanel || dialog.open || app.querySelector('.more-actions[open]') || busy || (state.admin===v.Admin && JSON.stringify(state.grants)===JSON.stringify(v.Grants) && JSON.stringify(state.registry)===JSON.stringify(v.Registry||[])))){schedule();return;}
  state.longShares=Boolean(v.LongShares);state.admin=v.Admin;state.grants=v.Grants;state.registry=v.Registry||[];sessionStorage.setItem('rg-had-session','1');
  if(invite && claimRequested && state.screen!=='workspace'){
   try{state.selected=await api('claim',{Invite:invite});state.mobileList=false;const claimed=await api('list');state.grants=claimed.Grants;}
   catch(e){
    state.screen='public-error';
    const gone=e.status===409 || e.status===404;
    app.innerHTML=header(true)+'<section class="public"><h1>'+esc(e.status===409?'此邀请已被领取':gone?'邀请已失效':'暂时无法完成领取')+'</h1>'+refnum(invitationID)+'<p>请用原领取账号重试，或联系管理者核对分享编号。</p>'+(gone?'':button('重新领取','retry','primary'))+button('切换领取账号','logout')+'</section>';return;
   }
  }
  if(recovery){state.selected=recovery;state.mobileList=false;}
  state.screen='workspace';render();schedule();
  if(createdForDelivery && createdForDelivery===state.selected && selected()?.Ready && !inlinePanel && !dialog.open){
   createdForDelivery='';await showDelivery('created');
  }
 } catch(e) {
  if(e.status===403){const expired=sessionStorage.getItem('rg-had-session')==='1';enterAuth(expired?'当前会话已到期，请重新验证。':'',expired?'session':'');return;}
  state.screen='error';app.innerHTML=invite||recovery?header(true)+'<section class="public"><h1>读取失败</h1>'+button('重试','retry')+'</section>':workspaceBar(state.tab,false)+listPage('分享列表读取失败','暂时无法取得最新状态。',button('重试','retry','primary'));
 }
}
function schedule(){
 clearTimeout(refreshTimer);
 refreshTimer=setTimeout(()=>{if(!dialog.open && !inlinePanel && state.screen==='workspace'&&!busy&&!state.delivery){refresh(false,false,true);}else if(state.screen==='workspace'){schedule();}},4000);
}

function actionsHelp(){return '<div class="actions">'+button('如何继续使用？','help')+'</div>';}
function render(){
 const g=selected();
 if(!state.admin&&!invite&&!recovery){app.innerHTML=header(true)+authLayout('<h1>此账号没有管理权限</h1><p class="lead">可从原领取入口取回自己的订阅。</p>'+button('退出账号','logout'));return;}
 if(!state.admin||invite||recovery){
  const allowed=g?.State==='active';
  const renewed=allowed && g.Ready && recovery && g.Version>1;
  const waiting=allowed && !g.Ready && !g.BackupReady;
  const heading=waiting?'等待节点确认':allowed?(renewed?'新订阅已可取回':(invite?'已领取':'取回')+title(g)):g?'这份分享已结束':'无权取回当前配置';
  const caption=waiting?'须等节点确认后才能取得当前配置。':allowed && !g.Ready?'主入口暂不可交付。可从已发布的备用入口取得同一份配置。':allowed?(renewed?'领取身份已确认。请在自己的设备上导入新地址。':'此账号可以取回自己的订阅。'):g?'这份授权已结束，原地址不能继续交付。':'请使用原领取账号或联系管理者核对编号。';
  app.innerHTML=header(true)+'<section class="public">'+(renewed?'<p class="crumb">订阅取回　/　'+esc(g.ID)+'</p>':'')+'<h1>'+esc(heading)+'</h1><p class="lead">'+caption+'</p>'+
   (g||recovery?refnum(g?.ID || recovery):'')+
   (allowed?field('使用期限',termText(g))+
    (g.LastOp==='backup'&&(g.Ready||g.BackupReady)?'<p class="notice">备用地址已更新</p>':'')+
    (waiting?(g.BackupExpired?button('取得新备用地址','backup','primary'):''): '<div class="actions">'+(g.PrimaryReady?button(renewed?'复制新订阅地址':'复制订阅地址','holder-copy','primary'):'')+button('查看备用入口','holder-backup',g.Ready?'':'primary')+'</div>'):'')+
   (g&&allowed?field('可用线路',scopeText(g))+actionsHelp():'')+
   '<div class="account-actions">'+button('退出账号','logout')+'</div></section>';return;

 }
 desk.render();
}
function modal(heading, body, actions=''){
 const isForm=body.includes('<form');
 dialog.innerHTML='<h2>'+esc(heading)+'</h2>'+body+(isForm?'':'<div class="actions">'+button('取消','close')+actions+'</div>');

 if(!dialog.open)dialog.showModal();
}
function panel(heading, body, actions=''){
 if(dialog.open)dialog.close();
 inlinePanel=true;state.mobileList=false;render();
 feedback.textContent='';clearTimeout(feedbackTimer);

 const target=app.querySelector('.public, .detail, .listpage');
 const crumb=state.admin&&!invite&&!recovery?(state.tab==='personal'?'个人订阅':'我分享的订阅')+'　/　'+(heading.includes('历史')?'历史共享凭据':selected()?title(selected()):heading):'订阅领取与取回';
 target.innerHTML='<p class="crumb">'+esc(crumb)+'</p><h1>'+esc(heading)+'</h1>'+body+'<div class="actions">'+actions+button('返回订阅','return')+'</div>';
}
function formDialog(op, forcedKind){
 const create=op==='create',note=op==='note';
 const g=forcedKind?null:selected();
 if(create)replacedGrant=g && g.State!=='active'?g.ID:'';
 const heading={create:'生成分享订阅',note:'编辑分享备注',extend:'延长使用期限'}[op];
 const kind=forcedKind || (create&&state.tab==='personal'?'personal':'share');
 const defaultEnd= new Date((create?Date.now():Math.max(Date.now(),g.End*1000))+30*86400000);
 const local=new Date(defaultEnd.getTime()-defaultEnd.getTimezoneOffset()*60000).toISOString().slice(0,16);
 activeRequest={Op:op,ID:create?'':g.ID,Expected:create?0:g.Rev,Request:crypto.randomUUID(),Kind:kind};
 modal(create&&g&&g.State!=='active'?'重新分享 · 确认新授权':kind==='personal'&&create?'生成个人订阅':heading,'<p>'+(create?(g&&g.State!=='active'?'建立新的订阅编号，原授权保持结束。':'这份订阅可单独停用，包含大阪和洛杉矶两个节点。'):(note?'备注仅在管理工作台显示。':'延长只改变这份订阅的使用期限。'))+'</p>'+(op==='extend'?field('原截止',when(g.End)):note?refnum(g.ID):'')+'<form id="edit">'+
 (note?'<label for="note">备注</label><input id="note" maxlength="150" value="'+esc(g.Note)+'">':'<label for="end">使用截止（本地时间 · '+esc(Intl.DateTimeFormat().resolvedOptions().timeZone)+'）</label><input id="end" type="datetime-local" value="'+local+'" required>')+
 (create&&kind==='share'?'<fieldset><legend>领取方式</legend>'+methodChoice('anonymous','直接导入','持有地址即可使用，可在 Clash 中反复刷新。',true)+methodChoice('verified','验证账号后领取','发送一次性邀请，由首个验证成功的账号领取。',false)+'</fieldset>':'')+
 '<div class="actions">'+button('取消','close')+'<button class="btn primary">'+(create?'生成订阅':note?'保存备注':'保存')+'</button></div></form>');

}
async function applyAction(action){
 let id;
 try{id=await api('change',action);}catch(e){
  if(!e.status && action.Op==='create'){
   activeRequest=action;modal('生成结果尚未确认','<p>请回列表核对，或用原请求重试。</p>',button('返回分享列表','return')+button('重试原请求','confirm'));return;
  }
  throw e;
 }
 createdForDelivery=action.Op==='create'?id:'';state.selected=id;state.mobileList=false;state.delivery=null;state.tab=action.Op==='create'?action.Kind:(selected()?.Kind || state.tab);
 dialog.close();inlinePanel=false;await refresh();announce(action.Op==='create'?'已建立授权，正在核对所选节点和下载入口。':'已保存');
}
async function getDelivery(g, intent=''){
 try{
   const data=await api('delivery?id='+encodeURIComponent(g.ID));
   if(state.selected!==g.ID || state.screen!=='workspace')return null;
   return data;
 }catch(e){
   if(e.status===403){resumeCopy=intent;enterAuth('请重新验证邮箱以取回新的交付信息。','delivery');return null;}
   panel(e.status===409?'等待节点确认':'交付信息不可用','<p>'+esc(e.message)+'</p>',
     (e.status===409&&g.BackupExpired?button('取得新备用地址','backup','primary'):'')+button('重新查看','deliver'));
   return null;
 }
}
async function showDelivery(source=''){
 const g=selected();if(!g)return;
 const d=await getDelivery(g);if(!d)return;
 const expired=!d.Backup&&!d.Invite&&g.BackupExpired;
 const holder=!state.admin || Boolean(invite || recovery);
 const method=g.Verified?'验证账号后领取':g.Kind==='personal'?'本人取回':'匿名分享';
 const showAddresses=(!d.Invite ? (d.Primary?field('主订阅地址',d.Primary):'')+(d.Backup?field('备用取回地址',d.Backup):''):'');
 if(holder){
   const heading=expired?'备用地址已过期':g.LastOp==='backup'?'备用地址已更新':'备用订阅地址';
   panel(heading,'<p class="lead">'+esc(title(g))+' · '+esc(scopeText(g))+'</p>'+refnum(d.ID)+
     field('备用取回地址',expired?'已到期':d.Backup?'已发布':'待发布')+field('地址到期',when(d.BackupEnd))+field('使用期限',termText(d))+
     '<p class="notice">'+(expired?'原领取账号已验证，可以取得新的备用下载地址。':g.Scope.length===1?'本订阅仅含一条获准线路。备用地址可下载同一配置，无法提供另一条代理线路。':'导入后，可在客户端选择配置中列出的获准线路。')+'</p>',
     expired?button('取得新备用地址','backup','primary'):d.Backup?button('复制备用地址','copy-backup','primary'):button('重新核对','holder-backup'));
 }else{
   const heading=d.Invite?'邀请已生成':expired?'备用地址已过期':g.LastOp==='backup'?'备用地址已更新':g.LastOp==='rotate'?'新交付信息已就绪':source==='created'?title(g)+'已生成':title(g)+'的交付信息';
   let actions;
   if(d.Invite){actions=button('复制领取邀请','copy-invite','primary');}
   else{actions=button('复制交付信息','copy-pack','primary')+(d.Primary?button('仅复制订阅地址','copy-primary'):'')+
     (expired?button('更新备用地址','backup'):d.Backup?button('复制备用地址','copy-backup'):'')+button('仅复制报失编号','copy-id');}
   panel(heading,'<p class="lead">'+(d.Invite?'接收方打开一次性领取邀请，验证账号后取得可刷新订阅。':'交付包包含报失编号、可导入 Clash 的订阅地址、备用地址及其有效期。')+'</p>'+refnum(d.ID)+(source==='created' && replacedGrant?field('原分享',replacedGrant+' · 已结束'):'')+field('可用线路',scopeText(g))+showAddresses+field('领取方式',method)+field('使用期限',termText(d))+
     (d.Invite?field('邀请到期',when(g.InviteEnd)):field('备用地址到期',(expired?'已到期 · ':'')+when(d.BackupEnd)))+
     (g.LastOp==='rotate'?field('凭据版本',edition(g)):'')+
     '<p class="notice">'+(d.Invite?'领取邀请和分享编号将一起复制。请发给预期领取者。':'地址和配置含访问凭据。报失时只需提供编号。')+'</p>',actions);
 }
 copyOrigin='delivery';state.delivery=d;
}
function confirmPersonalCopy(which){
 const delivery=state.delivery;
 modal('复制个人订阅地址','<p class="lead">这会交付你设备正在使用的同一组节点凭据。</p><p class="notice">如果转发，所有副本都记在你的个人订阅下。日后换密，你的设备也要重新导入。</p>',
   button('仍复制个人地址','confirm-personal-copy')+button('生成独立分享','create-share','primary'));
 dialog.dataset.copy=which;
 state.delivery=delivery;
}
async function directCopy(kind){
 const g=selected();if(!g)return;
 const d=await getDelivery(g,kind);if(!d)return;
 if(!d.Primary && !(kind==='personal' && d.Backup)){await showDelivery();return;}
 state.delivery=d;copyOrigin=kind;
 if(kind==='personal')confirmPersonalCopy(d.Primary?'primary':'backup');else await copy('primary');
}
async function copy(which){
 const d=state.delivery;if(!d)return;
 const guide=new URL('/',location.origin);guide.searchParams.set('guide',d.ID);guide.hash=new URLSearchParams(d.Scope.map(n=>['line',n])).toString();
 const pack=d.ID+'\n使用说明 '+guide.href+'\n可用线路 '+scopeText(d)+'\n订阅地址 '+(d.Primary||'待发布')+'\n备用地址 '+(d.Backup||(Date.now()/1000>=d.BackupEnd?'已到期':'待发布'))+'\n备用地址到期 '+when(d.BackupEnd)+'\n使用期限 '+termText(d);
 const value={pack,primary:d.Primary,backup:d.Backup,id:d.ID,invite:d.Invite?d.ID+'\n'+d.Invite:''}[which];
 const target=app.querySelector('.public, .detail, .listpage');
 if(!target || !value)return;
 target.querySelector('.inlinefeedback')?.remove();
 const feedbackBox=document.createElement('section');feedbackBox.className='inlinefeedback';feedbackBox.setAttribute('role','status');
 try{
  await navigator.clipboard.writeText(value);
  const caption=which==='primary' && copyOrigin==='personal'?(selected()?.Version>1?'新个人地址已复制':'个人订阅地址已复制'):which==='primary' && copyOrigin==='holder'&&recovery?'新订阅地址已复制':{pack:'交付信息已复制',primary:'订阅地址已复制',backup:'备用地址已复制',id:'报失编号已复制',invite:'领取邀请已复制'}[which];
  feedbackBox.innerHTML='<h3>'+esc(caption)+'</h3><p class="lead">'+(which==='id'?'可以用这个编号报失。':which==='pack'?'已复制编号、可用入口、获准线路和有效期，可以交给预期接收方。':'复制内容仅包含本次选择的信息。')+'</p>';
 }catch{
  feedbackBox.classList.add('blocked');
  feedbackBox.innerHTML='<h3>未能写入剪贴板</h3><p class="lead">可选中下方内容手动复制。</p><textarea readonly aria-label="手动复制内容"></textarea>';
 }
 feedbackBox.insertAdjacentHTML('beforeend',copyOrigin==='delivery'?button('返回交付信息','deliver'):button('返回订阅','return'));
 target.append(feedbackBox);
 const manual=feedbackBox.querySelector('textarea');
 if(manual){manual.value=value;manual.select();}
 if(copyOrigin!=='delivery'){state.delivery=null;inlinePanel=true;}
 feedbackBox.scrollIntoView({block:'nearest'});

}
async function act(action,el){
 const g=selected();
 if(state.admin && !invite && !recovery && await desk.action(action))return;
 if(el?.dataset.id){createdForDelivery='';inlinePanel=false;state.delivery=null;state.selected=el.dataset.id;state.mobileList=false;render();return;}
 if(action==='confirm-personal-copy'){
   const choice=dialog.dataset.copy;
   delete dialog.dataset.copy;
   dialog.close();
   await copy(choice);
   return;
 }
 if(action==='copy-report-id'){state.delivery={ID:g.ID,Scope:g.Scope};copyOrigin='holder';await copy('id');return;}
 if(action?.startsWith('copy-')){
   const which=action.slice(5);
   if(g?.Kind==='personal' && ['primary','backup','pack'].includes(which) && state.delivery){
     confirmPersonalCopy(which);
   }else{await copy(which);}
   return;
 }
 switch(action){
 case 'help': panel('如何继续使用？',field('获准线路',scopeText(g)),button('已导入配置','installed')+button('在新手机取回','handset')+button('凭编号报失','report'));return;
 case 'installed':panel(g.Scope.length>1?'使用原配置切换线路':'暂时没有可切换的线路',field('获准线路',scopeText(g))+'<p>在客户端的线路选择中查看当前授权。'+(g.Scope.length===1?'唯一线路离线时，请等待恢复或联系管理者。':'可逐一测试其他获准线路。')+'</p>',button('换机取回','handset'));return;
 case 'handset':panel('在新手机上取回配置',field('获准代理',scopeText(g))+field('备用截止',when(g.BackupEnd)),button('查看备用地址','holder-backup')+button('查看导入方法','import-guide'));return;
 case 'import-guide':panel('在客户端添加远程订阅','<p>打开客户端的订阅管理，添加远程订阅，粘贴有效地址并更新。</p>'+field('刷新后应看到',scopeText(g)));return;
 case 'report':panel('凭编号联系管理者','<p>只需提供订阅编号。</p>'+refnum(g.ID),button('复制编号','copy-report-id'));return;
 case 'retry-invite':await start();return;
 case 'claim-start':claimRequested=true;enterAuth('请验证用于领取的邮箱。');return;
 case 'close':dialog.close();if(copyOrigin==='personal')state.delivery=null;return;
 case 'return':if(dialog.open)dialog.close();inlinePanel=false;state.delivery=null;await refresh();return;
 case 'retry':await refresh(true);return;
 case 'email':state.code=false;state.message='';renderAuth();return;
 case 'resend':await sendCode();state.message='验证码已重新发送。';renderAuth();return;
 case 'logout':await api('logout',{});sessionStorage.removeItem('rg-had-session');state.admin=false;state.grants=[];state.registry=[];desk.home();state.selected='';enterAuth('已退出登录。');app.innerHTML=header(true)+(invite||recovery?'<section class="public"><h1>已退出账号</h1>'+button('返回登录','sign-in')+'</section>':authLayout('<h1>已退出管理账号</h1><p class="lead">再次管理订阅需要登录。已导入的有效节点配置继续可用。</p>'+button('返回登录','sign-in','primary')));return;
 case 'sign-in':enterAuth();return;
 case 'back':createdForDelivery='';state.delivery=null;inlinePanel=false;state.mobileList=true;render();return;
 case 'personal':case 'shares':createdForDelivery='';inlinePanel=false;state.delivery=null;state.tab=action==='personal'?'personal':'share';state.selected='';state.mobileList=true;render();return;
 case 'create-share':case 'create':dialog.close();await desk.action(action==='create'&&state.tab==='personal'?'new/personal':'new/share');return;
 case 'note':case 'extend':formDialog(action);return;
 case 'deliver':await showDelivery();return;
 case 'holder-copy':await directCopy('holder');return;
 case 'personal-copy':await directCopy('personal');return;
 case 'holder-backup':await showDelivery();return;
 case 'legacy':{const v=await api('legacy');panel(v.every(n=>n.Execution==='退出已确认')?'历史入口已退出':'历史共享凭据','<p>历史使用无法归到具体领取人。</p>'+v.map(n=>field(n.Node,n.Execution)).join(''));return;}
 case 'rules':{const v=await api('rules');panel('当前订阅内容','<p class="lead">主备入口提供相同的当前版本。</p>'+field('公共规则版本',v)+field('凭据版本',edition(g))+field('使用期限',termText(g)));return;}
 case 'leak':
  if(g.Kind==='personal'){await act('rotate');return;}
  modal('处理'+title(g)+'的泄露','<p class="lead">这次处置会影响 '+esc(g.ID)+' 的所有副本。合法使用者还需不需要访问？</p><form id="leak-choice">'+
   methodChoice('rotate','保留分享，更换凭据','使用截止日保持不变。合法接收方需要取得新配置。',false)+
   methodChoice('revoke','永久停用这份订阅','大阪和洛杉矶都会停止接受这份订阅。',false)+
   '<div class="actions">'+button('取消','close')+'<button class="btn primary" disabled>核对处置范围</button></div></form>');return;
 case 'rotate':case 'revoke':case 'backup':
  activeRequest={Op:action,ID:g.ID,Request:crypto.randomUUID(),Expected:g.Rev};
  modal({rotate:g.Kind==='personal'?'更换个人订阅的凭据？':'更换此订阅的凭据？',revoke:'永久停用此订阅？',backup:'更新备用地址？'}[action],field('目标订阅',g.ID)+field('使用期限',termText(g))+(action==='backup'?field('原备用地址到期',when(g.BackupEnd)):'')+(action==='revoke'?field('受影响',g.ID+' 的所有副本')+field('继续可用','其他独立订阅'):'')+(action==='rotate'?field('恢复方式',g.Kind==='personal'?'管理者重新验证':g.Verified?'原领取账号重新验证':'管理者重新交付'):'')+'<p>'+esc({rotate:'旧配置会失效。请先核对恢复渠道，再重新交付。',revoke:'所有持有这份配置的人都会失去访问。再次分享会建立新授权。',backup:'保留节点凭据和使用截止日，重新签发备用地址。'}[action])+'</p>',button(action==='rotate'?(g.Kind==='personal'?'确认个人换密':'确认更换凭据'):action==='revoke'?'永久停用此订阅':'签发新备用地址','confirm',action==='revoke'?'danger':'primary'));return;
 case 'confirm':await applyAction(activeRequest);return;
 }
}
async function run(fn){
 if(busy)return;busy=true;app.setAttribute('aria-busy','true');dialog?.setAttribute('aria-busy','true');
 try{await fn();}catch(e){if(state.screen==='auth'){state.message=e.status===403?'验证码无效或已过期。':e.message;renderAuth();}
 else if(e.status===403){enterAuth('请重新验证邮箱。','session');}else{announce(e.message);}}
 finally{busy=false;app.removeAttribute('aria-busy');dialog?.removeAttribute('aria-busy');}
}
document.addEventListener('click',e=>{const el=e.target.closest('button[data-action],button[data-id]');if(el)run(()=>act(el.dataset.action,el));});
document.addEventListener('change',e=>{
 if(desk.updateField(e.target))return;
 const edit=e.target.closest('#edit');
 if(edit && e.target.name==='method'){
   edit.querySelector('button:not([type=button])').textContent=edit.elements.method.value==='verified'?'生成领取邀请':'生成订阅';
 }
 const form=e.target.closest('#leak-choice');
 if(form){const next=form.querySelector('button:not([type=button])');next.disabled=false;next.textContent=form.elements.method.value==='rotate'?'核对换密范围':'核对停用范围';}
});
document.addEventListener('submit',e=>{
 if(app.hasAttribute('data-expiry'))return;
 e.preventDefault();const form=e.target;
 run(async()=>{
 if(desk.submit(form))return;
 if(form.id==='leak-choice'){const op=form.elements.method.value;if(op==='rotate'||op==='revoke')await act(op);return;}
 if(form.id==='auth'){
  if(!state.code){const input=form.elements.email;state.email=input.value.trim();if(!state.email||!input.validity.valid){state.message='邮箱地址格式不正确，请检查后重新填写。';renderAuth();return;}await sendCode();return;}
  const resume=state.authReason;await api('login',{Email:state.email,Code:form.elements.code.value});
  state.authReason='';await refresh(true,true);if(resume==='delivery'&&state.screen==='workspace'){const intent=resumeCopy;resumeCopy='';if(intent)await directCopy(intent);else await showDelivery();}return;
 }
 if(form.id==='edit'){
  const a={...activeRequest};
  if(form.elements.end){a.End=Math.floor(new Date(form.elements.end.value).getTime()/1000);if(!Number.isFinite(a.End)||a.End<=Date.now()/1000){let message=form.querySelector('.notice');if(!message){message=document.createElement('p');message.className='notice';message.setAttribute('role','alert');form.elements.end.after(message);}message.textContent='所选截止时刻已过去，请选择未来的截止时间。';form.elements.end.focus();return;}}
  if(form.elements.note)a.Note=form.elements.note.value;
  a.Verified=form.elements.method?.value==='verified';await applyAction(a);
 }
 });
});
dialog?.addEventListener('cancel',()=>{if(copyOrigin==='personal' && !inlinePanel)state.delivery=null;});
dialog?.addEventListener('close',()=>{if(!dialog.open)dialog.replaceChildren();});
async function start() {
 if (!invite) {await refresh(true);return;}
 try{
  const v=await api('invitation?token='+encodeURIComponent(invite));invitationID=v.ID;
  app.innerHTML=header(true)+'<section class="public"><h1>'+esc(v.Bound?'此邀请已被领取':'领取分享')+'</h1><p class="lead">'+esc(v.Bound?'只有原领取账号可以重新验证取回。':scopeText(v)+' · 验证后绑定领取账号。')+'</p>'+refnum(v.ID)+(v.Bound?'':field('邀请有效至',when(v.InviteEnd)))+field('使用期限',termText(v))+button(v.Bound?'验证原领取账号':'验证账号并领取','claim-start','primary')+'</section>';
 }catch(e){
  const gone=e.status===404 || e.status===410;
  app.innerHTML=header(true)+'<section class="public"><h1>'+esc(e.status===410?'领取邀请已过期':gone?'领取邀请已失效':'暂时无法读取邀请')+'</h1><p class="lead">'+esc(gone?'请联系分享者获取新邀请。':'请检查网络后重试。')+'</p>'+(e.grantID?refnum(e.grantID):'')+(gone?'':button('重新读取邀请','retry-invite','primary'))+'</section>';
 }
}
if(app.hasAttribute('data-expiry')){
 document.querySelector('#report-copy')?.addEventListener('click',async()=>{
   const id=app.querySelector('.refnum').textContent, result=document.querySelector('#copy-result');
   try{await navigator.clipboard.writeText(id);result.textContent='报失编号已复制 · '+id;}
   catch{result.textContent='未能写入剪贴板，可以手动复制报失编号。';const input=document.createElement('input');input.readOnly=true;input.value=id;input.setAttribute('aria-label','手动复制报失编号');result.append(input);input.select();}
   result.className='inlinefeedback';
 });
}else if(query.has('guide')){
 const id=query.get('guide'),lines=new URLSearchParams(location.hash.slice(1)).getAll('line').slice(0,40);
 const scope=lines.map(n=>n.slice(0,80)).join('、');
 const frame=(title,body)=>{app.innerHTML=identityBar(true)+'<section class="public"><h1>'+esc(title)+'</h1>'+body+'</section>';};
 const guideButton=(label,key)=>'<button class="btn" type="button" data-guide="'+key+'">'+label+'</button>';
 function guide(key){
  const back=guideButton('返回使用说明','start');
  if(!/^RG-[0-9]{4,8}$/.test(id)){frame('使用说明不可用','<p>请检查交付包中的说明地址。</p>');return;}
  if(key==='installed'){frame(lines.length===1?'暂时没有可切换的线路':'使用原配置切换线路',field('交付时的线路',scope)+'<p>在客户端刷新配置后查看当前获准线路。'+(lines.length===1?'唯一线路失联时，请等待恢复或联系管理者。':'可在「线路选择」中测试其他获准线路。')+'</p>'+back);return;}
  if(key==='new'){frame('在新手机上取回配置',field('交付时的线路',scope)+'<p>在客户端添加远程订阅，粘贴最近一次交付的有效主地址或备用地址。匿名分享的两个地址均失效时，请向管理者提供编号。</p>'+refnum(id)+guideButton('凭编号联系管理者','report')+back);return;}
  if(key==='report'){frame('凭编号联系管理者',refnum(id)+guideButton('复制编号','copy')+back);return;}
  frame('如何继续使用？',field('订阅编号',id)+field('交付时的线路',scope)+'<div class="actions">'+guideButton('已经导入 · 连接不上','installed')+guideButton('新手机 · 需要重新导入','new')+guideButton('联系管理者','report')+'</div>');
 }
 app.addEventListener('click',async ev=>{const key=ev.target.closest('[data-guide]')?.dataset.guide;if(!key)return;
  if(key==='copy'){let text='编号已复制';try{await navigator.clipboard.writeText(id);}catch{text='可手动复制 '+id;}feedback.textContent=text;}else{guide(key);}});
 guide('start');
}else{start();}
