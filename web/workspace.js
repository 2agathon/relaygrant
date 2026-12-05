import {esc, button, field, methodChoice, rowStatus} from './views.js';

const task = (label, note, action, end = '查看 ›') =>
  '<button type="button" class="task" data-action="'+esc(action)+'"><span><strong>'+esc(label)+'</strong><small>'+esc(note)+'</small></span><span class="taskend">'+esc(end)+'</span></button>';
const rail = (label, action, current, note='') =>
  '<button type="button" class="railitem '+(current?'sel':'')+'" data-action="'+esc(action)+'"><b>'+esc(label)+'</b><small>'+esc(note)+'</small></button>';
const ticket = (code, heading, lead) =>
  '<header class="ticket"><div class="code">'+esc(code)+'</div><h1>'+esc(heading)+'</h1><p>'+esc(lead)+'</p></header>';
const heading = (name, lead='') => '<h1>'+esc(name)+'</h1>'+(lead?'<p class="lead">'+esc(lead)+'</p>':'');
const block = (name, content) => '<section class="block"><h2>'+esc(name)+'</h2>'+content+'</section>';
const actions = (...buttons) => '<div class="actions">'+buttons.join('')+'</div>';
const names = xs => xs.join('、') || '无';
const grantName = g => g.Note || (g.Kind==='personal'?'个人订阅':'独立分享');
const reach = n => !n.Seen?'尚无同步回执':Date.now()/1000-n.Seen>30?'同步失联':'同步正常';
const issues = g => (g.Nodes||[]).filter(n=>n.Execution!=='已确认');
const endSoon = g => g.State==='active' && g.TermMode!=='open' && g.End-Date.now()/1000<7*86400;
const active = g => g.Nodes.filter(n=>n.Granted).map(n=>n.ID);
const option = (n,checked,disabled,note) => '<label class="nodepick '+(checked?'checked':'')+'"><input type="checkbox" name="node" value="'+esc(n.ID)+'" '+(checked?'checked ':'')+(disabled?'disabled ':'')+'><span class="nodeinfo"><b>'+esc(n.Name)+'</b><small>'+esc(n.ID)+'</small></span><span class="nodehealth">'+esc(note)+'</span></label>';

export function initWorkspace({app,state,when,change,deliver,invoke,onNavigate}) {
  let lastMarkup='';
  let page='home', node='', draft=null, returnPage='detail', message='';
  function selected(){return state.grants.find(g=>g.ID===state.selected);}
  function show(which){lastMarkup='';page=which;message='';state.delivery=null;onNavigate();render();app.querySelector('.content h1')?.focus({preventScroll:true});}
  function listItems(list){
    return list.map(g=>task(grantName(g),g.ID+' · '+names(g.Scope)+' · '+(g.TermMode==='open'?'长期有效 · ':'')+rowStatus(g),'open/'+g.ID)).join('');
  }
  function body(){
    const g=selected(), reg=state.registry||[], entries=state.grants;
    if(page==='home'){
      const todo=entries.flatMap(g=>[
        ...issues(g).map(n=>task(n.Node+' · '+n.Execution,g.ID+' · '+(n.Granted?'节点执行':'撤点决定'),'open/'+g.ID,'核对回执 ›')),
        ...(endSoon(g)?[task('订阅即将到期',g.ID+' · '+when(g.End),'open/'+g.ID,'查看期限 ›')]:[]),
        ...(!g.Complete&&!issues(g).length?[task('等待下载入口确认',g.ID,'open/'+g.ID)]:[])
      ]).join('');
      return ticket('管理工作台','待处理事项','已配置 '+reg.length+' 个代理节点 · 核对执行进度与到期事项。')+
        block('需要处理',todo||'<p class="lead">目前没有待处理事项。</p>')+
        actions(button('生成独立分享','new/share','primary'),button('查看维护影响','maintenance'));
    }
    if(page==='subscriptions'||page==='personal'){
      const personal=page==='personal', list=entries.filter(x=>personal?x.Kind==='personal':true).slice().reverse();
      return heading(personal?'个人订阅':'订阅列表')+(listItems(list)||'<p class="lead">还没有订阅。</p>')+
        (!personal?task('历史共用入口','独立记录','legacy-view'):'')+
        actions(button(personal?'生成个人订阅':'生成独立分享',personal?'new/personal':'new/share','primary'),...(!personal?[button('个人订阅','personal')]:[]),button('返回工作台','home'));
    }
    if(page==='pool'||page==='maintenance'){
      const n=reg.find(x=>x.ID===node)||reg[0];
      if(page==='pool'||!n)return heading('已配置的节点','下载入口角色和可授权的代理节点分别配置。')+
        reg.map(x=>task(x.Name,x.ID+' · '+reach(x)+(x.Role==='primary'?' · 主下载入口':x.Role==='backup'?' · 备用下载入口':''),'maint/'+x.ID,'维护影响 ›')).join('');
      const allowed=entries.filter(x=>x.State==='active'&&active(x).includes(n.ID));
      const pending=entries.filter(x=>x.Nodes.some(r=>r.ID===n.ID&&!r.Granted&&r.Execution!=='已确认'));
      return heading(n.Name+'维护影响','按当前授权范围预览。')+field('节点同步',reach(n))+field('最近核对',when(n.Seen))+field('启动记录',n.Event||'尚未核实')+
        (reach(n)==='同步失联'?'<p class="banner warning">管理通信中断。各订阅按原停止时刻执行，仍需等待节点回执。</p>':'')+
        ['维护期间没有其他线路','另有获准线路','尚欠执行确认'].map((title,i)=>{
          const list=[allowed.filter(x=>x.Scope.length===1),allowed.filter(x=>x.Scope.length>1),pending][i];
          return block(title+' · '+list.length+' 份',listItems(list)||'<p class="lead">无</p>');
        }).join('')+actions(button('查看节点池','pool'),...reg.filter(x=>x.ID!==n.ID).map(x=>button(x.Name+'维护影响','maint/'+x.ID)));
    }
    if(page==='account')return heading('管理账号')+actions(button('个人订阅','personal'),button('历史共享入口','legacy-view'),button('退出登录','logout'),button('返回工作台','home'));
    if(page==='choose'||page==='scope'||page==='rotate-select'){
      const create=page==='choose',rotate=page==='rotate-select';
      const chosen=draft.Scope||[], options=rotate?reg.filter(x=>active(g).includes(x.ID)):reg;
      return heading(create?(draft.Kind==='personal'?'生成个人订阅':'生成独立分享'):rotate?'选择要轮换的节点':'调整使用范围',
        create?'选择允许使用的线路，以及接收方取回配置的方式。':rotate?'目标线路的所有旧副本都需要更新。':'确认前可预览现有连接和下载入口的变化。')+
        '<form id="scope-form">'+block('使用线路 · 已选 '+chosen.length+' / '+options.length,
        options.map(x=>{const old=g?.Nodes.find(n=>n.ID===x.ID);const pending=!create&&!rotate&&old&&!old.Granted&&(!g.Isolated||old.Execution!=="已确认");
          return option(x,chosen.includes(x.ID),pending,pending?'撤点待确认':reach(x));}).join(''))+
        (create&&draft.Kind==='share'?block('领取方式',methodChoice('direct','直接导入','无需填写接收人',!draft.Verified)+
          methodChoice('verified','验证账号后领取','通过一次性邀请绑定领取账号',draft.Verified)):'')+
        (create&&draft.Kind==='share'&&state.longShares?block('使用期限',
          methodChoice('fixed','指定截止日期','到期自动停止',draft.TermMode!=='open','term')+
          methodChoice('open','长期有效','直到管理者收回',draft.TermMode==='open','term')):'')+
        (create&&draft.TermMode!=='open'?'<label for="scope-end">使用截止（本地时间）</label><input id="scope-end" name="end" type="datetime-local" required value="'+esc(draft.localEnd)+'">':'')+
        (message?'<p class="banner warning" role="alert">'+esc(message)+'</p>':'')+
        actions('<button class="btn primary" '+((create||rotate)&&!chosen.length?'disabled':'')+'>'+(create?'核对分享':'预览影响')+'</button>',button('取消',create?'home':'detail'))+'</form>';
    }
    if(page==='preview'){
      const preview=draft.mode, subset=reg.filter(n=>draft.Scope?.includes(n.ID)).map(n=>n.Name);
      const old=g?.Scope||[], added=subset.filter(n=>!old.includes(n)),removed=old.filter(n=>!subset.includes(n));
      const stop=preview==='revoke'||(preview==='scope'&&!subset.length);
      const title=stop?'永久停用整份订阅？':preview==='new'?'核对分享':preview==='rotate'?'确认轮换节点凭据':preview==='replace-link'?'作废'+(draft.Edge==='primary'?'主':'备用')+'下载地址？':'核对线路调整';
      return heading(title)+(!g||preview==='new'?'':field('订阅编号',g.ID))+
        (preview==='new'?field('可用线路',names(subset))+field('使用期限',draft.TermMode==='open'?'长期有效':when(draft.End))+field('领取方式',draft.Verified?'验证账号后领取':'直接导入'):
        stop?field('停止使用',names(old))+field('涉及范围','所有持有这份配置的人')+
           '<p class="banner warning">确认后等待各节点执行。再次分享时建立新授权。</p>':
        preview==='replace-link'?field('作废地址',draft.Edge==='primary'?'主订阅地址':'备用取回地址')+
          '<p class="banner warning">已有配置仍可连接，另一个有效地址可继续取回。替代地址需重新交付。</p>':
        preview==='rotate'?field('更换凭据',names(subset))+field('保留线路',names(old.filter(n=>!subset.includes(n))))+
          '<p class="banner warning">目标线路旧连接将断开，旧地址不能取得新凭据。</p>':
          field('当前授权',names(old))+field('调整后',names(subset))+field('新增',names(added))+field('撤掉',names(removed))+
          '<p class="banner">'+(added.length?'新线路经独立渠道交付，保留线路的现有连接继续使用。':'原有效地址可刷新为较窄范围；待匹配停用回执后确认撤点。')+'</p>')+
        actions(button(stop?'确认永久停用':preview==='new'?'确认生成':'确认执行','perform',stop?'danger':'primary'),button(preview==='new'?'返回选择':'取消',preview==='new'?'choose':returnPage));
    }
    if(!g)return heading('未找到订阅')+actions(button('返回订阅列表','subscriptions'));
    if(page==='incident')return heading('选择泄露处置方式')+ticket(g.ID,grantName(g),names(g.Scope))+
      task('只作废一个下载地址','阻止该地址再次下载。已有文件仍可用','address-select','选择地址 ›')+
      task('轮换节点凭据','断开目标节点的所有副本，保留其他线路','new-rotate','选择节点 ›')+
      task('永久停用整份订阅','关闭全部交付并停用所有相关凭据','new-stop','预览影响 ›');
    if(page==='address-select')return heading('选择要作废的下载地址')+
      task('主订阅地址','另一个有效入口继续使用','edge/primary')+task('备用取回地址','已下载文件仍能连接','edge/backup')+actions(button('取消','incident'));
    if(page==='activity'){
      return heading('使用记录',g.ID+' · 采样只归到这份凭据。')+g.Nodes.map(n=>block(n.Node,
        field('最近观测到真实连接',n.LastPositive?when(n.LastPositive):'尚无正样本')+
        field('当前采样',n.Online==null?'当前未知':n.Online+' 个客户端')+field('最近上报',when(n.LastSeen)))).join('')+actions(button('返回分享','detail'));
    }
    const effective=g.State==='active',pending=issues(g), removed=g.Nodes.filter(n=>!n.Granted);
    let result=effective?(g.Ready?'使用中':'等待就绪'):g.Contained?'已停止':'停用待确认';
    if(effective && pending.some(n=>!n.Granted))result='撤点待确认';
    const failed=pending.filter(n=>n.Execution==='执行失败');
    const opName={scope:'线路调整',rotate:'凭据轮换','replace-link':'地址作废',revoke:'整份停用',backup:'备用地址补发'}[g.LastOp];
    return ticket(g.ID,grantName(g),names(g.Scope)+' · '+result)+field('使用期限',g.TermMode==='open'?'长期有效':when(g.End))+
      (opName?'<p class="banner '+(failed.length?'warning':g.Complete?'good':'')+'" role="status">'+esc(opName+(failed.length?'执行失败 · '+names(failed.map(n=>n.Node))+'，节点恢复后自动重试。':g.Complete?'已完成':'待确认 · 等待对应节点或下载入口的回执。'))+'</p>':'')+
      block('节点执行',g.Nodes.map(n=>field(n.Node+(n.Granted?'':' · 已撤授权'),n.Execution+
        (n.Execution!=='已确认'&&n.StopAt?' · 原停止时刻 '+when(n.StopAt):''))).join(''))+
      field('下载入口',g.State==='active'?(g.PrimaryReady?'主已发布':'主待确认')+' · '+(g.BackupReady?'备用已发布':'备用待确认'):(g.Isolated?'旧入口已隔离':'等待隔离回执'))+
      (g.LastOp==='scope'&&g.Complete&&removed.length?'<p class="banner good">撤点已执行，保留线路可继续使用。</p>':'')+
      (g.LastOp==='rotate'||g.LastOp==='replace-link'?'<p class="banner">'+(g.Complete?'隔离已确认，可独立交付新版本。':'正在核对节点和旧下载入口。')+'</p>':'')+
      actions(...(effective?[button('查看与调整线路','new-scope','primary'),button('处理泄露','incident'),button('查看交付信息','delivery-view'),...(g.Kind==='personal'?[button('复制个人订阅地址','personal-copy')]:[])]:[button('重新分享','new/share','primary')]),
        button('使用记录','activity'),...(effective?[button('编辑备注','note'),...(g.TermMode==='open'?[]:[button('延长期限','extend')]),button('公共规则','rules')]:[]));
  }
  function render(){
    const reg=state.registry||[],g=selected();
    const group=['pool','maintenance'].includes(page)?'nodes':page==='home'?'home':'subscriptions';
    const nav=[['工作台','home'],['订阅','subscriptions'],['节点','pool']].map(([l,a])=>
      '<button class="tab '+((a==='pool'?'nodes':a)===group?'on':'')+'" data-action="'+a+'">'+l+'</button>').join('');
    const side=group==='nodes'?reg.map(n=>rail(n.Name,'maint/'+n.ID,page==='maintenance'&&node===n.ID,n.ID)).join('')+rail('节点池','pool',page==='pool'):
      group==='home'?rail('待处理事项','home',true)+rail('我分享的订阅','subscriptions',false)+rail('个人订阅','personal',false):
      rail('独立分享','subscriptions',page!=='personal',g?.Kind==='share'?g.ID:'')+rail('个人订阅','personal',page==='personal')+rail('历史共享入口','legacy-view',false,'单列');
    const markup='<div class="product window"><header class="appbar"><span class="brand"><i class="mark"></i>relaygrant</span><nav class="tabs" aria-label="管理导航">'+nav+'</nav><button class="who" data-action="account">管理账号</button></header><div class="layout"><aside class="sider"><span class="rail-title">'+({home:'管理工作台',nodes:'节点维护',subscriptions:'订阅管理'}[group])+'</span>'+side+'</aside><section class="content detail">'+body()+'</section></div></div>';
    if(lastMarkup===markup && app.querySelector('.product.window') && !app.querySelector('.crumb'))return;
    app.innerHTML=markup;
    lastMarkup=markup;
    app.querySelector('.content h1')?.setAttribute('tabindex','-1');
  }
  function editBox(form){
    draft.Scope=Array.from(form.querySelectorAll('input[name=node]:checked'),i=>i.value);
    if(form.elements.term)draft.TermMode=form.elements.term.value;
    if(form.elements.method)draft.Verified=form.elements.method.value==='verified';
    if(form.elements.end)draft.localEnd=form.elements.end.value;
  }
  async function action(a){
    const g=selected();
    if(a?.startsWith('new/')){
      const kind=a.slice(4),end=new Date(Date.now()+30*86400000);
      draft={mode:'new',Kind:kind,Scope:[],Verified:false,localEnd:new Date(+end-end.getTimezoneOffset()*60000).toISOString().slice(0,16),Request:crypto.randomUUID()};
      returnPage='choose';show('choose');
    }else if(a?.startsWith('open/')){state.selected=a.slice(5);show('detail');}
    else if(a?.startsWith('maint/')){node=a.slice(6);show('maintenance');}
    else if(a?.startsWith('edge/')){draft={mode:'replace-link',Edge:a.slice(5),Expected:g.Rev,ID:g.ID,Request:crypto.randomUUID()};returnPage='incident';show('preview');}
    else if(a==='new-scope'||a==='new-rotate'||a==='new-stop'){
      const mode={'new-scope':'scope','new-rotate':'rotate','new-stop':'revoke'}[a];
      draft={mode,Scope:mode==='scope'?active(g):[],Expected:g.Rev,ID:g.ID,Request:crypto.randomUUID()};
      returnPage=mode==='scope'?'scope':'incident';show(mode==='scope'?'scope':mode==='rotate'?'rotate-select':'preview');
    }else if(a==='perform'){
      const d=draft;if(!d)return true;
      let op=d.mode==='new'?'create':d.mode==='scope'&&!d.Scope.length?'revoke':d.mode;
      const data={Op:op,Request:d.Request,Expected:d.Expected||0,ID:d.ID||''};
      if(op==='create')Object.assign(data,{Scope:d.Scope,Verified:d.Verified,Kind:d.Kind,...(d.TermMode==='open'?{TermMode:'open'}:{TermMode:'fixed',End:d.End})});
      if(op==='scope')data.Scope=d.Scope;
      if(op==='rotate'){data.Scope=d.Scope;}
      if(op==='replace-link')data.Edge=d.Edge;
      page='detail';
      const confirm=app.querySelector('[data-action="perform"]');
      if(confirm){confirm.disabled=true;confirm.textContent=op==='create'?'正在生成分享…':'正在提交决定…';}
      try{await change(data);draft=null;}catch(e){page='preview';lastMarkup='';render();throw e;}
    }else if(a==='delivery-view'){await deliver();}else if(a==='legacy-view'){await invoke('legacy');}
    else if(['home','subscriptions','personal','account','maintenance','pool','choose','scope','detail','activity','incident','address-select'].includes(a)){show(a);}
    else{return false;}return true;
  }
  function submit(form){
    if(form.id!=='scope-form')return false;
    editBox(form);
    if(page==='choose'){
      draft.End=Math.floor(new Date(draft.localEnd).getTime()/1000);
      if(!draft.Scope.length||(draft.TermMode!=='open'&&(!Number.isFinite(draft.End)||draft.End<=Date.now()/1000))){message='请选择线路和未来的截止时间。';render();return true;}
    }else if(page==='scope' && JSON.stringify([...draft.Scope].sort())===JSON.stringify(active(selected()).sort())){
      message='线路范围尚未改变。';render();return true;
    }
    show('preview');return true;
  }
  function updateField(input){
    const form=input.closest('#scope-form');if(!form)return false;
    editBox(form);
    if(input.name==='term'){render();return true;}
    if(input.name==='node'){
      input.closest('label').classList.toggle('checked',input.checked);
      form.querySelector('h2').textContent='使用线路 · 已选 '+draft.Scope.length+' / '+form.querySelectorAll('input[name=node]').length;
      form.querySelector('button:not([type=button])').disabled=page!=='scope'&&!draft.Scope.length;
    }
    return true;
  }
  return {render,action,submit,updateField,stable:()=>['home','personal','subscriptions','detail','pool','maintenance','activity'].includes(page),home:()=>{page='home';}};
}
