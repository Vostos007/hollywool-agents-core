/* hw-board-send:begin v2 */
(function(){
/* decision-board-send v2: локальная доска сохраняет ответ перед уведомлением; Artifact использует comments, затем publish. */
var SELF=document.currentScript?document.currentScript.outerHTML:'';
function start(){
var mainEl=document.querySelector('main');if(!mainEl)return;
var K='board-'+(mainEl.dataset.board||'board'),DATE=mainEl.dataset.date||'',st={},saved={};
var localTag=document.querySelector('meta[name="hw:local-board"]'),loc=window.location;
var cap=localTag&&loc?loc.hash.slice(1):'';
var local=cap&&loc.protocol==='http:'&&loc.hostname==='127.0.0.1'&&loc.pathname==='/'
 && /^[A-Za-z0-9_-]{43}$/.test(cap) && /^([a-f0-9-]{36}):([a-f0-9]{64})$/.exec(localTag.content);
var receipt={},attempt;
if(local){
 K='board-local-'+localTag.content;
 try{receipt=JSON.parse(document.getElementById('hw-local-answers').textContent)}catch(e){}
 try{attempt=JSON.parse(localStorage.getItem(K+'-attempt'))}catch(e){}
 if(!attempt&&receipt.id)attempt=receipt;
}
var styleEl=mainEl.previousElementSibling;
var SRC={main:mainEl.innerHTML,style:styleEl&&styleEl.tagName==='STYLE'?styleEl.outerHTML:'',title:document.title};
var MK='hw:decision'+'-board',BMETA='<meta name="'+MK+'" content="v2">\n';
var _w=document.createElement('div');_w.appendChild(mainEl.cloneNode(false));var OPEN=_w.innerHTML.replace(/<\/main>\s*$/,'');
var hs=document.head.querySelector('style');var RESET=hs?hs.textContent:'';
try{saved=JSON.parse(document.getElementById('ans').textContent||'{}')}catch(e){}
if(receipt.answers)saved.st=receipt.answers;
try{st=JSON.parse(localStorage.getItem(K)||'{}')||{}}catch(e){}
for(var k in (saved.st||{}))if(!(k in st))st[k]=saved.st[k];
var qs=[].slice.call(document.querySelectorAll('section[data-q]'));
var btn=document.getElementById('send'),out=document.getElementById('out'),m=document.getElementById('msg');
var pt=document.getElementById('pt'),pf=document.getElementById('pf');
var C=null,A=null,can='off';
function save(){try{localStorage.setItem(K,JSON.stringify(st))}catch(e){}}
function upd(){var n=0;qs.forEach(function(s){if(st['q'+s.dataset.q])n++});
 if(pt)pt.textContent='Отвечено: '+n+' из '+qs.length;
 if(pf)pf.style.width=(100*n/qs.length)+'%'}
qs.forEach(function(s){var q=s.dataset.q,ta=s.querySelector('textarea');
 if(st['q'+q]){[].forEach.call(s.querySelectorAll('input[type=radio]'),function(r){if(r.value===st['q'+q])r.checked=true})}
 if(ta){if(st['c'+q])ta.value=st['c'+q];
  ta.addEventListener('input',function(){st['c'+q]=ta.value;save()});}
 s.addEventListener('change',function(e){if(e.target.type==='radio'){st['q'+q]=e.target.value;save();upd()}});});
upd();
function bytes(t){try{return new TextEncoder().encode(t).length}catch(e){return t.length*2}}
function cutBytes(t,max){try{var e=new TextEncoder().encode(t);if(e.length<=max)return t;
 var d=new TextDecoder().decode(e.subarray(0,max));
 while(d&&(bytes(d)>max||d.charCodeAt(d.length-1)===0xFFFD))d=d.slice(0,-1);return d}catch(e){return t.slice(0,max)}}
function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;')}
function text(lim){var t='Ответы с доски решений'+(DATE?' от '+DATE:'')+':\n';
 qs.forEach(function(s){var q=s.dataset.q;if(!st['q'+q]&&!st['c'+q])return;
  t+='\n'+q+'. '+s.dataset.title+': '+(st['q'+q]||'(без выбора)');
  var c=st['c'+q];if(c){if(lim&&c.length>lim)c=c.slice(0,lim)+'… (целиком на странице)';t+='\n   Комментарий: '+c}});
 return t}
function shortText(){var l=[0,600,300,120,40];for(var i=0;i<l.length;i++){var t=text(l[i]);if(bytes(t)<=3900)return t}return cutBytes(text(40),3900)}
function label(){btn.textContent=can==='available'?'Отправить Claude':'Скопировать ответ';
 if(can==='no_session')m.textContent='Сессия Claude сейчас не слушает доску. Кнопка скопирует ответ: вставьте его в чат.';
 else if(can==='available')m.textContent='Кнопка сразу отправит ответы Claude. В чат ничего вставлять не нужно.'}
function copy(why){var t=text(0);out.textContent=t;out.hidden=false;
 function ok(){m.textContent=why+' Ответ скопирован: вставьте его в чат.'}
 function fb(){var r=document.createRange();r.selectNodeContents(out);var x=getSelection();x.removeAllRanges();x.addRange(r);try{document.execCommand('copy');ok()}catch(e){m.textContent=why+' Выделите текст ниже и вставьте его в чат.'}}
 if(navigator.clipboard&&navigator.clipboard.writeText){navigator.clipboard.writeText(t).then(ok,fb)}else fb()}
function doc(){var data=JSON.stringify({st:st,sentAt:new Date().toISOString()}).replace(/</g,'\\u003c');
 var body=SRC.main.replace(/(<script type="application\/json" id="ans">)[\s\S]*?(<\/script>)/,function(_,a,b){return a+data+b});
 return '<!doc'+'type html><html><head><meta charset=utf8><meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover"><style>'+RESET+'</style></head><bo'+'dy>'
  +'<title>'+esc(SRC.title)+'</title>\n<meta name="claude:viewport-fit-sides" content="cover">\n'+BMETA+SELF+'\n'+SRC.style+OPEN+body+'</main></body></html>'}
function keep(){if(!A)return Promise.resolve();try{sessionStorage.setItem(K+'-sent','1')}catch(e){}
 return A.publish(doc()).catch(function(e){try{sessionStorage.removeItem(K+'-sent')}catch(_){}
  m.textContent='Ответы отправлены Claude. Сохранить их на странице не вышло ('+(e&&e.code||'ошибка')+'), это не мешает.'})}
function localStatus(state){
 m.textContent=state==='stored'?'Ответ сохранён. Есть квитанция Orca; прочтение не подтверждено.'
  :state==='uncertain'?'Ответ сохранён. Квитанция Orca пока не подтверждена.'
  :'Ответ сохранён. Ждёт доставки проверенному получателю.';
}
function snapshot(answers){var ordered={};Object.keys(answers).sort().forEach(function(k){ordered[k]=answers[k]});return JSON.stringify(ordered)}
if(local){
 btn.textContent='Сохранить ответ';
 if(receipt.id)localStatus(receipt.state);
 btn.onclick=async function(){
  if(!Object.keys(st).length){m.textContent='Сначала выберите вариант или напишите комментарий.';return}
  btn.disabled=true;m.textContent='Сохраняю…';
  try{
   var payload=snapshot(st);
   if(!attempt||snapshot(attempt.answers)!==payload)attempt={id:crypto.randomUUID(),answers:JSON.parse(payload)};
   localStorage.setItem(K+'-attempt',JSON.stringify(attempt));
   var response=await fetch('/answers',{method:'POST',redirect:'error',headers:{
    'Content-Type':'application/json','Authorization':'Bearer '+cap},
    body:JSON.stringify({board:local[1],revision:local[2],id:attempt.id,answers:attempt.answers})});
   if(response.status===413){m.textContent='Ответ слишком длинный. Сократите комментарии.';return}
   if(response.status===409){m.textContent='Версия доски или ответа изменилась. Откройте свежую доску.';return}
   if(!response.ok)throw Error();
   var result=await response.json();if(result.id!==attempt.id)throw Error();
   localStatus(result.state);
  }catch(e){m.textContent='Сохранение не подтверждено. Повторите отправку без изменений.'}
  finally{btn.disabled=false}
 };
 return;
}
btn.onclick=function(){
 if(!C||can!=='available'){copy(can==='no_session'?'Сессия Claude не слушает доску.':'Отправить отсюда нельзя.');return}
 btn.disabled=true;m.textContent='Отправляю…';
 C.anchorFor(btn).then(function(a){return C.sendToClaude({anchor:a,text:shortText()})}).then(function(){
  m.textContent='Отправлено Claude. Сохраняю ответы на странице…';return keep()}).then(function(){btn.disabled=false},function(e){
  btn.disabled=false;var c=e&&e.code||'ошибка';
  copy(c==='consent_required'?'Нужно разрешить странице писать комментарии, тогда отправка заработает.':'Отправить не вышло ('+c+').')})};
try{if(sessionStorage.getItem(K+'-sent')){sessionStorage.removeItem(K+'-sent');m.textContent='Отправлено Claude и сохранено на странице.'}}catch(e){}
if(saved.sentAt&&m.textContent.indexOf('Отправлено')<0)m.textContent='Последняя отправка: '+saved.sentAt.replace('T',' ').slice(0,16)+' UTC. Можно поменять выбор и отправить снова.';
if(window.claude&&claude.use){claude.use('comments').then(function(c){C=c;if(!c)return;return c.canSendToClaude().then(function(v){can=v;label()},function(){can='off';label()})});
 claude.use('artifact').then(function(a){A=a})}
btn.addEventListener('pointerdown',function(){if(C)C.canSendToClaude().then(function(v){can=v},function(){})});
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',start);else start();
})();
/* hw-board-send:end */
