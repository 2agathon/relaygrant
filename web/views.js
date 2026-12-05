// 页面共用的排版组件；状态、权限与业务操作由 app.js 提供。
export const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
})[c]);

export const button = (caption, action, cls = '') =>
  '<button type="button" class="btn '+cls+'" data-action="'+action+'">'+esc(caption)+'</button>';

export const field = (label, value) =>
  '<div class="field"><span>'+esc(label)+'</span><strong>'+esc(value)+'</strong></div>';

const brand = '<span class="brand"><i class="mark" aria-hidden="true"></i><span>relaygrant</span></span>';

export function identityBar(publicFlow) {
  return '<header class="'+(publicFlow?'mobilehead':'authbar')+'">'+brand+
    '<small>'+(publicFlow?'订阅领取与取回':'管理工作台')+'</small></header>';
}

export function workspaceBar(tab, interactive = true, contextOnly = false) {
  const navItem = (caption, name, selected) => interactive
    ? button(caption,name,'tab'+(selected?' selected':''))
    : '<span class="tab'+(selected?' selected':'')+'">'+caption+'</span>';
  return '<header class="appbar">'+brand+'<nav class="tabs" aria-label="订阅类型">'+
    navItem('我分享的订阅','shares',tab==='share')+navItem('个人订阅','personal',tab==='personal')+
    '</nav>'+(interactive && !contextOnly?button('＋ 生成分享订阅','create-share','primary'):'<small>管理账号</small>')+
    '<small class="mobiletag">管理工作台</small></header>';
}

export function authLayout(content) {
  return '<div class="authlayout"><aside class="authleft"><h2>订阅与分享管理</h2>'+
    '<p>按需交付线路，掌握每份订阅的授权与使用情况。</p></aside>'+
    '<section class="authform">'+content+'</section></div>';
}

export function listPage(title, description, content = '', section='分享工作台') {
  return '<section class="listpage"><p class="crumb">'+esc(section)+'</p><h1>'+esc(title)+'</h1>'+
    '<p class="lead">'+esc(description)+'</p>'+content+'</section>';
}

export const loadingBars = '<div class="skeleton" aria-hidden="true"></div><div class="skeleton short" aria-hidden="true"></div>';
export const refnum = id => '<div class="refnum">'+esc(id)+'</div>';

export function methodChoice(value, caption, detail, checked, group='method') {
  return '<label class="pick"><input type="radio" name="'+esc(group)+'" value="'+value+'"'+(checked?' checked':'')+
    '><span>'+esc(caption)+'<small>'+esc(detail)+'</small></span></label>';
}

export function rowStatus(grant) {
  if (grant.Nodes.some(node => node.Execution === '执行失败')) return '执行失败';
  if (grant.State !== 'active') {
    if (!grant.Contained) return '待确认';
    return grant.State === 'expired' ? '已到期' : '已收回';
  }
  if (!grant.Ready) return grant.LastOp === 'rotate' ? '换密中' : '待确认';
  if (grant.Verified && !grant.Bound) return '待领取';
  return grant.LastOp === 'rotate' ? '待交付' : '有效';
}

export function nodeLines(nodes, execution, when, explainIsolation = false) {
  return [...nodes].reverse().map(node => {
    const text = execution
      ? (explainIsolation && node.Execution === '已确认' ? '旧凭据已拒绝 · 旧会话已断开' : node.Execution)
      : (node.Online == null ? '当前未知' : node.Online+' 个客户端');
    const style = execution ? (node.Execution==='已确认'?'ok':node.Execution==='执行失败'?'failed':'wait') : (node.Online==null?'unknown':'ok');
    return '<div class="line"><strong>'+esc(node.Node)+'</strong><span class="state '+style+'">'+esc(text)+
      '</span><time>'+esc(node.LastSeen ? when(node.LastSeen)+(node.Online==null && !execution?' · 最后确认':'') : '尚无回执')+'</time></div>';
  }).join('');
}
