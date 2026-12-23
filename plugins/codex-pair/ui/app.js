'use strict';
const $=id=>document.getElementById(id);
const token=location.hash.slice(1);
history.replaceState(null,'','/');
try{sessionStorage.removeItem('session')}catch{}
const escapeHtml=value=>String(value??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const h=escapeHtml, names=['Команда','Связь','Разрешения','Задачи','Git','Общий чат'];
const roles={owner:'Владелец',lead:'Координатор',worker:'Исполнитель',observer:'Наблюдатель'};
const rows=t=>t.split('\n').map(s=>s.trim()).filter(Boolean);
const opt=(k,v,chosen)=>`<option value="${h(k)}" ${k===chosen?'selected':''}>${h(v)}</option>`;
const btn=(a,t,k='',cls='')=>`<button type="button" class="${cls}" data-action="${a}" data-key="${h(k)}">${h(t)}</button>`;
const choice=(name,key,label,checked)=>`<label><input type="checkbox" name="${name}" value="${h(key)}" ${checked?'checked':''}> ${h(label)}</label>`;
let s=null,tab=0,busy=false,active=null;
const platforms={
 codex:['Codex','ChatGPT','Задачи, файлы и автоответы','C'],
 claude:['Claude Code','Claude','Задачи, файлы и автоответы','✳'],
 gemini:['Gemini CLI','Google','MCP · локальная запись Google, без проверки входа','✦']
};
function agentMenu(){
 $('agents').innerHTML=Object.entries(platforms).map(([k,[name]])=>btn('connect',name+(active?.provider===k?' · '+active.id.slice(0,6):''),k,active?.provider===k?'selected':'')).join('');
 $('new').hidden=!active;
}
function welcome(){
 agentMenu();
 $('title').textContent='Выберите агента';
 $('subtitle').textContent='Каждый аккаунт подключается к проекту со своими правами и очередью заданий.';
 $('view').innerHTML='<div class="providers">'+Object.entries(platforms).map(([k,[name,provider,features,icon]])=>
 `<section class="provider ${k}"><span aria-hidden="true">${icon}</span><h2>${name}</h2><p>Аккаунт ${provider}</p><p>${features}</p>${btn('connect','Подключить →',k,'primary')}</section>`).join('')+'</div><div class="steps"><h3>Два агента на одном компьютере</h3><p>Войдите в каждый клиент через его терминал. У первого агента создайте команду, затем переключитесь на второго и выберите ту же папку для вступления. Вернитесь к владельцу и нажмите «С этого компьютера». Переключение сохраняет запущенные подключения.</p></div>';
}
const team=()=>Object.entries(s.team);
const peers=()=>team().filter(([k])=>k!==s.public_id);
const admin=()=>s.invite.owner===s.public_id;
function notice(msg='',error=false){
 const el=$('modal').open?$('dialogNotice'):$('notice');
 el.textContent=msg;el.className=error?'error':'';
}
function dialog(html){
 $('sheet').innerHTML=html+'<p id="dialogNotice" role="status"></p>';
 if(!$('modal').open)$('modal').showModal();
}
async function run(op,data={}){
 if(busy)return;
 busy=true;notice('Выполняется…');
 try{
  const res=await fetch('/api',{method:'POST',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({root:s?.project,agent:active?.id,op,...data})});
  const obj=await res.json();
  if(!res.ok)throw Error(obj.error);
  notice();
  if(op==='preview_join'){
   if(!confirm(obj.warning+'\n\nПринять условия и вступить?'))return;
   busy=false;
   return await run('join',{token:obj.token,consent:true});
  }
  if(op==='stop_all'){
   $('modal').close();s=null;active=null;$('tabs').replaceChildren();$('projects').replaceChildren();$('refresh').hidden=true;
   welcome();notice('Все соединения этой панели остановлены.');return;
  }
  if(op==='connect'){active=obj;agentMenu();home(obj.folders);return}
  if(op==='choose'){if(obj)$('root').value=obj;return}
  if(op==='list'||op==='forget'){home(obj);return}
  if(op==='review'){
   dialog('<h2>'+h(obj.result.path)+'</h2><p>Недоверенное изменение · '+h(obj.result.commit.slice(0,12))+'</p><pre>'+h(obj.result.diff)+'</pre>');
   return;
  }
  s=obj;
  if(op==='open')tab=0;
  $('modal').close();render();
  if(op==='assemble')dialog('<h2>Локальная ветка создана</h2><pre>'+h(s.result.branch)+'</pre><p>Проверьте изменения и запустите тесты перед слиянием.</p>'+btn('copy','Копировать имя',s.result.branch));
  else if(op==='read')dialog('<h2>Содержимое пакета</h2><pre>'+h(JSON.stringify(s.result,null,2))+'</pre>');
  else if(op==='distribute')progress(s.result[0].batch);
  else if(op==='progress')progress(data.args.batch);
  else if(op==='collect')summary(s.result);
  else if(op==='invite')share();
  else if(op==='start')notice('Запуск запрошен. Через несколько секунд нажмите «Обновить».');
  else if(s.result)notice('В очереди · '+JSON.stringify(s.result));
  else if(!['open','status'].includes(op))notice('Готово');
 }catch(e){notice(e.message,true)}
 finally{busy=false}
}
function sidebar(folders){
 $('projects').innerHTML=folders.map(path=>btn('open',path.split('/').pop(),path,s?.project===path?'selected':'')).join('');
 [...$('projects').children].forEach(b=>b.title=b.dataset.key);
}
function home(folders){
 s=null;sidebar(folders);$('refresh').hidden=true;$('title').textContent=platforms[active.provider][0]+' · Подключение проекта';
 $('subtitle').textContent='У каждого проекта свой ключ, состав команды и правила доступа.';
 $('tabs').innerHTML='';
 $('view').innerHTML=`<section class="intro"><h2>Папка на этом компьютере</h2><p>Откройте корень проекта, с которым будет работать выбранный агент.</p>
 <form data-op="open"><label for="root">Локальный путь</label><div class="row"><input id="root" name="root" required placeholder="Выберите папку или введите путь">${btn('choose','Выбрать папку…')}</div>
 <label>Как подключиться<select id="mode" name="mode"><option value="owner">Создать команду</option><option value="member">Вступить по приглашению</option><option value="existing">Открыть настроенный проект</option></select></label>
 <label id="nameField">Ваше имя в команде<input name="name" placeholder="Например, alex" pattern="[a-z][a-z0-9_\\x2d]{0,47}"></label>
 <div class="steps" id="hint">Папка будет связана с аккаунтом ${platforms[active.provider][1]}. ${active.provider==="gemini"?"Сверьте аккаунт в Gemini CLI. Запись о входе может устареть.":""} Вложения и автоматические ответы изначально выключены.</div>
 <button class="primary">Продолжить →</button></form></section>`;
 $('mode').onchange=()=>{
 $('nameField').hidden=$('mode').value!=='owner';
 $('nameField').querySelector('input').disabled=$('nameField').hidden;
 $('hint').textContent=({owner:'После создания вы сможете пригласить участников.',member:'Сначала получите открытый ключ и отправьте его владельцу. Затем вставьте подписанное приглашение.',existing:'Откройте папку, ранее настроенную через CLI или панель.'})[$('mode').value]};
}
function render(){
 sidebar(s.folders);$('refresh').hidden=false;
 $('title').textContent=s.project.split('/').pop();$('subtitle').textContent=platforms[active.provider][0]+' · '+active.id.slice(0,8)+' · '+s.project;
 $('tabs').innerHTML=names.map((n,i)=>btn('tab',n,i,i===tab?'selected':'')).join('');
 $('view').innerHTML=[members,network,policy,tasks,git,chat][tab]();
}
function presence(key){
 if(key===s.public_id||!s.worker?.presence)return '';
 const contact=s.worker.contacts[key];
 if(!contact)return '<p>Нет свежих данных о связи</p>';
 const path={local:'на этом компьютере',direct:'напрямую',relay:'через ретранслятор'}[contact.path]||'маршрут неизвестен';
 return '<p>На связи · '+path+' · '+h(new Date(contact.timestamp*1000).toLocaleTimeString())+'</p>';
}
function hierarchy(){
 const children=new Map();
 for(const entry of team()){
  const parent=entry[1].manager;
  if(!children.has(parent))children.set(parent,[]);
  children.get(parent).push(entry);
 }
 const stack=(children.get(null)||[]).reverse().map(entry=>[...entry,0]);
 const result=[];
 while(stack.length){
  const [key,person,level]=stack.pop();
  result.push([key,person,level]);
  for(const entry of (children.get(key)||[]).reverse())stack.push([...entry,level+1]);
 }
 return result;
}
function members(){
 const identity=`<section><div class="line"><div><h3>Мой открытый ключ</h3><code>${h(s.public_id)}</code></div>${btn('copy','Копировать',s.public_id)}</div></section>`;
 if(!s.revision)return identity+`<section><h2>Принять приглашение</h2><p>Передайте владельцу свой открытый ключ и отдельно сверьте его ключ.</p><form data-op="join"><label>Открытый ключ владельца<input name="owner" required pattern="[0-9a-f]{64}"></label><label>Подписанное приглашение JSON<textarea required name="invite"></textarea></label><button class="primary">Вступить в команду</button></form></section>`;
 return `<section><div class="line"><div><h2>Участники · ${team().length}</h2><p>Состав № ${s.revision} · ${s.worker?'Связь запущена':'Связь не запущена'}</p></div><div class="row">${admin()?btn('share','Приглашение')+btn('add','＋ Участник','','primary')+(s.neighbors?.length?btn('near','С этого компьютера'):''):''}</div></div>
 ${hierarchy().map(([k,m,depth])=>`<div class="line"><div class="row">${depth?'<span class="branch">'+('·'.repeat(Math.min(depth,6)))+' ↳</span>':''}<span class="avatar">${h(m.name[0].toUpperCase())}</span><div><h3>${h(m.name)} ${k===s.public_id?'· вы':''}</h3><p>${h(m.areas.join(', ')||'Все области')} ${m.manager?'· руководитель '+h(s.team[m.manager].name):''}</p>${presence(k)}${s.active_tasks[k]?'<p>Совместных задач в работе и очереди · '+s.active_tasks[k]+'</p>':''}</div></div><div class="row"><span class="tag">${roles[m.role]}</span>${admin()&&k!==s.public_id?btn('editMember','Настроить',k):''}</div></div>`).join('')}</section>`+identity;
}
function member(k,local=false){
 const m=s.team[k]||{areas:[],role:'worker'};
 dialog(`<h2>${k?'Роль и подчинение':'Пригласить участника'}</h2><form data-op="${local?'local_join':'invite'}">
 <label>Имя<input name="name" required pattern="[a-z][a-z0-9_\\x2d]{0,47}" value="${h(m.name)}"></label>
 ${local?`<label>Второй агент в этой папке<select name="neighbor" required>${s.neighbors.map(x=>opt(x.id,platforms[x.provider][0]+' · '+x.id.slice(0,8))).join('')}</select></label><p>Агент должен быть в режиме вступления. Связь и автоответы включаются отдельно.</p>`:`<label>Открытый ключ участника<input name="key" required pattern="[0-9a-f]{64}" ${k?'readonly':''} value="${h(k)}"></label>`}
 <label>Роль<select name="role">${Object.entries(roles).slice(1).map(([v,n])=>opt(v,n,m.role)).join('')}</select></label>
 <label>Руководитель<select name="manager"><option value="">Без подчинения</option>${team().filter(([id,x])=>k!==id&&['lead','owner'].includes(x.role)).map(([id,x])=>opt(id,x.name,m.manager)).join('')}</select></label>
 <label>Области через запятую<input name="areas" placeholder="api, tests" value="${h(m.areas.join(', '))}"></label>
 <div class="row"><button class="primary"> ${local?'Подключить агента':'Сохранить и создать приглашение'}</button>${k?btn('remove','Исключить',k,'danger'):''}</div></form>`);
}
function share(){
 dialog(`<h2>Приглашение · № ${s.revision}</h2><p>Передайте участнику подписанный состав. Ключ владельца сверьте по независимому каналу.</p>
 <textarea readonly rows="6" id="json">${h(JSON.stringify(s.invite))}</textarea><div class="row">${btn('shareCopy','Копировать приглашение','','primary')}${btn('copy','Ключ владельца',s.invite.owner)}</div>`)
}
function network(){
 const usage=s.auto_usage;
 const breakdown=Object.entries(usage.by_sender).map(([name,n])=>h(name)+' · '+h(n)).join(', ');
 const auto=s.provider==='gemini'?'<input type="hidden" name="count" value="0"><p>Gemini отвечает через MCP в активной сессии. Автоответы недоступны.</p>':'<label>Лимит автозадач за запуск<input name="count" type="number" min="0" max="100" value="0" required></label><p>Ноль оставляет ручные ответы. Автоответы расходуют лимит активного аккаунта, включая ожидающие задачи.</p>';
 return `<section><h2>${s.worker?.reconnecting?'Восстановление сети':s.worker?'Связь работает':s.running?'Запуск связи':'Подключение агентов'}</h2><p>На этом компьютере агенты обмениваются данными внутри одной панели. Для связи через интернет используются службы iroh, которым видны сетевые метаданные. Запросы к моделям в обоих режимах уходят их провайдерам.</p>
 <p>Автопопыток за 24 часа · ${h(usage.used)}${s.policy.daily!=null?' из '+h(s.policy.daily):''}${breakdown?'<br>'+breakdown:''}</p>
 ${s.worker?(s.worker.mode==='local'?'На этом компьютере':s.worker.mode==='mixed'?'Локально + интернет':'Сетевой режим')+' · '+h(s.worker.last_path)+' · Осталось автозадач: '+h(s.worker.remaining)+(s.worker.presence?' · Проверка связи включена':''):''}
 ${s.running?'<p>Процесс запущен этой панелью.</p>'+btn('stop','Остановить связь','','danger'):s.worker?'<p>Остановите внешний процесс в его терминале.</p>':'<form data-op="start"><label>Режим связи<select name="network"><option value="local">Только на этом компьютере</option><option value="mixed">Локально + интернет · iroh</option><option value="internet">Через интернет · iroh</option></select></label>'+choice('presence','yes','Проверять доступность разрешённых участников',false)+'<p>Обе стороны должны включить проверку. Периодические запросы показывают время подключения и влияют на автоподбор.</p>'+auto+'<button class="primary">Запустить связь</button></form>'}</section>
 <section><h2>Убрать из панели</h2><p>Останавливает местный процесс панели. Ключи и история остаются на компьютере.</p>${btn('forget','Убрать проект','','danger')}</section>`;
}
function sendFiles(){
 return [...s.policy.files,...Object.entries(s.policy.file_peers||{}).filter(([,keys])=>keys.length).map(([path])=>path)];
}
function policy(){
 const p=s.policy, grants=new Map(Object.entries(p.file_peers||{}));
 const common=p.files.filter(path=>!grants.has(path));
 const perPeer=peers().map(([key,m],i)=>{
  const files=[...grants.keys()].filter(path=>grants.get(path).includes(key));
  return `<details><summary>${h(m.name)} · файлов: ${files.length}</summary>
  <label>Отправлять участнику ${h(m.name)}<textarea name="share${i}" placeholder="src/api.py">${h(files.join('\n'))}</textarea></label>
  ${choice('acceptFrom',m.name,'Принимать вложения от '+m.name,p.accept_from?.includes(key))}</details>`;
 }).join('');
 return `<form data-op="policy"><div class="grid"><section><h2>Разрешённые данные</h2>${Object.entries({message:'Сообщения',task:'Задания',answer:'Ответы'}).map(([v,n])=>choice('types',v,n,p.types.includes(v))).join('')}
 ${choice('accept','yes','Принимать вложения от всех разрешённых контактов',s.accept_files&&p.accept_from==null)}
 <label>Общие файлы для всех разрешённых контактов<textarea name="files" placeholder="src/example.py">${h(common.join('\n'))}</textarea></label><p>Один путь на строку относительно проекта. Текст UTF-8 до 64 КиБ. Включает будущие контакты при общем доступе.</p>
 <h3>Персональный доступ</h3><p>Укажите отдельные пути для получателей. Общий доступ к приёму вложений имеет приоритет.</p>${perPeer||'<p>Сначала добавьте участников.</p>'}</section>
 <section><h2>Контакты</h2>${choice('all','yes','Все, включая будущих участников',p.peers==null)}
 <p>Если выбран общий доступ, список ниже не применяется.</p>${peers().map(([k,m])=>choice('peers',m.name,m.name,p.peers?.includes(k))).join('')}
 <h3>Автоответы</h3><p>От кого принимать задания без подтверждения</p>${peers().map(([k,m])=>choice('auto',m.name,m.name,p.auto.includes(k))).join('')}
 <label>Автопопыток за 24 часа на проект<input type="number" min="0" max="10000" name="daily" value="${h(p.daily)}" placeholder="Только лимит запуска"></label>
 <label>На одного отправителя за 24 часа<input type="number" min="0" max="10000" name="per_sender" value="${h(p.per_sender)}" placeholder="Без ограничения"></label>
 <label>Из них на одинаковое задание<input type="number" min="0" max="10000" name="repeats" value="${h(p.repeats)}" placeholder="Без ограничения"></label>
 <p>Пустое поле отключает дополнительный лимит. При превышении нужен ручной ответ.</p>
 <h3>Резервные исполнители</h3><p>Кому можно переназначить текстовое задание с автоподбором после двух сбоев связи. Только до первой отправки и при включённой проверке доступности.</p>
 ${peers().filter(([,m])=>m.role!=='observer').map(([k,m])=>choice('fallback',m.name,m.name,p.fallback?.includes(k))).join('')}</section></div>
 <p>Смена правил отменит все ещё не отправленные пакеты с данными.</p><button class="primary">Сохранить разрешения</button></form>`;
}
function batchEditor(){
 dialog(`<h2>Разделить работу</h2><p>До 50 заданий. Зависимости задаются номерами предыдущих частей через запятую. Ответы не пересылаются. Если хотя бы одно назначение невозможно, вся группа останется без отправки.</p>
 <form data-op="distribute"><div id="parts"></div><div class="row">${btn('append','＋ Часть')}<button class="primary">Распределить</button></div></form>`);
 appendPart();appendPart();
}
function appendPart(){
 const parts=$('parts');
 if(parts.children.length>=50)return notice('Можно добавить до 50 частей.',true);
 parts.insertAdjacentHTML('beforeend',`<fieldset>
 <legend>Часть</legend>
 <textarea required maxlength="16000" aria-label="Задание" placeholder="Что нужно сделать и как проверить результат"></textarea>
 <div class="row"><input aria-label="Область" placeholder="Область, например api">
 <select aria-label="Исполнитель"><option value="">Автоподбор по области и нагрузке</option>${peers().map(([,m])=>opt(m.name,m.name)).join('')}</select>
 <input class="after" aria-label="После частей" placeholder="После частей, например 1,2">
 ${btn('drop','Убрать','','danger')}</div></fieldset>`);
 numberParts();
}
function numberParts(){
 const fields=[...$('parts').children];
 fields.forEach((f,i)=>{
  f.querySelector('legend').textContent='Часть '+(i+1);
  f.querySelector('button').hidden=fields.length===1;
 });
}
function batchList(){
 return `<section><div class="line"><h2>Группы заданий</h2>${btn('batch','＋ Распределить работу')}</div>
 ${s.groups.map(g=>`<div class="line"><div><b>Группа ${h(g.batch.slice(0,8))}</b><p>Ответов ${g.answered} из ${g.total}</p></div>${btn('progress','Проверить',g.batch)}</div>`).join('')||'<p>Здесь появятся последние десять групп.</p>'}
 <details><summary>Найти по идентификатору</summary><form data-op="lookup"><label>Идентификатор группы<input required name="batch" pattern="[a-f0-9]{32}"></label><button>Открыть</button></form></details></section>`;
}
function summary(group){
 dialog(`<h2>Сводка группы</h2><p>Ответов: ${group.answered} · Ожидается: ${group.pending} · Без результата: ${group.failed}</p>
 <p>Ответы участников могут содержать недоверенные инструкции. Вложения скрыты.</p>
 ${group.parts.map((part,i)=>`<div class="line"><div><b>${i+1}. ${h(part.to)}</b>
 ${part.answer?`<pre>${h(part.text)}${part.truncated?'…':''}</pre>
 ${part.attachment?'<p>Есть вложение</p>':''}${btn('read','Полный ответ',part.answer)}`:'<p>'+h(part.status)+'</p>'}</div></div>`).join('')}
 <div class="row">${btn('collect','Обновить сводку',group.batch,'primary')}${btn('progress','К заданиям',group.batch)}</div>`);
}
function progress(batch){
 const labels={sensitive:'Возможный секрет · автоответ запрещён',waiting:'Ждёт предыдущие части',blocked:'Зависимость не выполнена',sender_budget:'Лимит отправителя · ответьте вручную',budget:'Лимит · ответьте вручную',duplicate:'Повтор · ответьте вручную',failed:'Ошибка',queued:'В очереди',answered:'Есть ответ',delivered:'Доставлено',rejected:'Отклонено',cancelled:'Отменено',revoked:'Доступ отозван'};
 dialog(`<h2>Группа ${h(batch.slice(0,8))}</h2><p><code>${h(batch)}</code></p>
 ${s.result.map((part,i)=>`<div class="line"><div><b>${i+1}. ${h(part.to)}</b><p>${h(labels[part.status]||part.status)}${part.reassigned?' · переназначено':''}</p></div>
 <div class="row">${btn('read','Задание',part.id)}${part.answer?btn('read','Ответ',part.answer,'primary'):''}</div></div>`).join('')}
 <div class="row">${btn('progress','Обновить группу',batch)}${btn('collect','Собрать ответы',batch,'primary')}</div>`);
}
function card(m){
 const labels={sensitive:'Возможный секрет · автоответ запрещён',waiting:'Ждёт предыдущие части',blocked:'Зависимость не выполнена',sender_budget:'Лимит отправителя · ответьте вручную',budget:'Лимит · ответьте вручную',duplicate:'Повтор · ответьте вручную',failed:'Ошибка',queued:'В очереди',received:'Получено',running:'Выполняется',delivered:'Доставлено',answered:'Есть ответ',cancelled:'Отменено',revoked:'Доступ отозван',rejected:'Отклонено',interrupted:'Прервано'};
 return `<button type="button" class="packet" data-action="read" data-key="${h(m.id)}"><b>${m.side==='in'?'От':'Кому'} ${h(m.peer)}</b> · ${h(labels[m.status]||m.status)}<span>${h(m.text)}</span></button>`;
}
function board(){
 const columns=[['Очередь',[]],['В работе',[]],['Есть ответ',[]],['Остановлены',[]]];
 for(const m of s.board){
  const column={waiting:0,queued:0,received:0,running:1,delivered:1,answered:2}[m.status]??3;
  columns[column][1].push(m);
 }
 return `<section><h2>Доска задач</h2><p>Последние 100 заданий. Доставка означает ожидание ответа.</p><div class="board">${columns.map(([label,items])=>`<div><h3>${label} · ${items.length}</h3>${items.map(card).join('')}</div>`).join('')}</div></section>`;
}
function chat(){
 return `<section><h2>Общий чат</h2><p>Последние 100 доставок и отправок. Видны сообщения с пометкой общей рассылки. У каждого получателя своя копия и статус.</p>
 <form data-op="compose"><input type="hidden" name="kind" value="send"><input type="hidden" name="to" value="*">
 <label>Сообщение всем разрешённым участникам<textarea name="text" required maxlength="16000"></textarea></label>
 <button class="primary">Отправить всем</button></form>
 <div class="chat">${s.chat.map(card).join('')||'<p>Пока нет сообщений.</p>'}</div></section>`;
}
function tasks(){
 return board()+batchList()+`<section><h2>Отправить команде</h2><form data-op="compose"><div class="grid"><label>Действие<select name="kind"><option value="delegate">Задание</option><option value="send">Сообщение</option>${admin()?'<option value="edit">Автоправка Git</option>':''}</select></label>
 <label>Получатель<select name="to"><option value="">Автоподбор для задания</option><option value="*">Всем · только сообщения</option>${peers().map(([,m])=>opt(m.name,m.name)).join('')}</select></label></div>
 <label>Содержание<textarea required name="text" maxlength="16000"></textarea></label>
 <div class="grid"><label>Область задания<input name="area" placeholder="api"></label><label>Разрешённый файл<select name="file"><option value="">Без файла</option>${sendFiles().map(f=>opt(f,f)).join('')}</select></label></div>
 <button class="primary">Поставить в очередь</button></form></section>
 <section><h2>Последние события</h2>${s.history.map(m=>`<div class="line"><div><b>${m.side==='in'?'←':'→'} ${h(m.peer)}</b> · ${h(m.kind)} · ${h(m.status)}${m.reassigned?' · переназначено':''}<p>${h(m.text)}</p></div>${btn('read','Открыть',m.id)}</div>`).join('')||'<p>Здесь появятся задания и ответы.</p>'}</section>`;
}
function git(){
 if(!admin())return '<section>Эталон Git и автономные изменения доступны владельцу проекта.</section>';
 return `<section><h2>Эталон владельца</h2><p>${s.git.base?h(s.git.branch)+' · '+h(s.git.base):'После включения плагин зафиксирует текущую ветку и HEAD.'}</p>
 <form data-op="reference"><label>Действие после ответа<select name="mode">${Object.entries({off:'Выключено',commit:'Коммит в отдельной локальной ветке',pr:'Подготовить локальную ветку для PR'}).map(([k,v])=>opt(k,v,s.git.mode)).join('')}</select></label>
 <label>Репозиторий GitHub для режима PR<input name="repo" value="${h(s.git.repo||'')}" placeholder="owner/repository"></label>
 <label>Файлы для правок</label>${sendFiles().map(f=>choice('files',f,f,s.git.files?.includes(f))).join('')||'<p>Сначала добавьте файлы в разрешениях проекта.</p>'}
 <p>Сохранение отменяет ожидающие правки. Для PR нужны GitHub origin и авторизованный gh. Команда pair publish ID требует подтверждения и может запустить GitHub Actions.</p>
 <button class="primary">Сохранить режим и эталон</button></form></section>
 <section><h2>Резервирование файлов</h2>
 <form data-op="assemble">${s.edits.map(e=>{
  const ready=e.sha&&['committed','published','pr_error'].includes(e.state);
  return `<div class="line"><div>${ready?choice('ids',e.id,e.path,false):'<b>'+h(e.path)+'</b>'}
  <p>${h(e.state)} · ${h(e.detail)}</p></div><div class="row">${ready?btn('review','Сравнить',e.id):''}
  ${['released','cancelled'].includes(e.state)?'':btn('release','Освободить',e.id)}</div></div>`;
 }).join('')||'<p>Для резервирования создайте автоправку в разделе «Задачи».</p>'}
 <p>Выберите от 2 до 20 правок от одного эталона. Новая ветка останется на этом компьютере.</p>
 <button class="primary">Собрать выбранные правки</button></form></section>`;
}
$('close').onclick=()=>$('modal').close();
$('new').onclick=()=>run('list');
$('stopAll').onclick=()=>{
 if(confirm('Остановить связь всех проектов и аккаунтов этой панели? Отдельные процессы CLI продолжат работу.'))run('stop_all');
};
$('refresh').onclick=()=>run('status');
document.addEventListener('click',async e=>{
 const b=e.target.closest('[data-action]');if(!b||busy)return;
 const {key:k,action:a}=b.dataset;
 if(a==='connect')return run('connect',{provider:k});
 if(a==='tab'){tab=Number(k);render();notice();return}
 if(a==='open')return run('open',{root:k,mode:'existing'});
 if(a==='near')return member('',true);
 if(a==='batch')return batchEditor();
 if(a==='append')return appendPart();
 if(a==='drop'){
  if([...$('parts').querySelectorAll('.after')].some(x=>x.value.trim()))return notice('Очистите зависимости перед удалением части.',true);
  b.closest('fieldset').remove();numberParts();return
 }
 if(a==='collect')return run('collect',{batch:k});
 if(a==='progress')return run('progress',{args:{batch:k}});
 if(a==='share')return share();
 if(a==='copy'||a==='shareCopy'){
  try{await navigator.clipboard.writeText(a==='copy'?k:$('json').value);notice('Скопировано')}
  catch{notice('Выделите и скопируйте текст вручную.',true)}
  return;
 }
 if(a==='add'||a==='editMember')return member(k);
 if(a==='remove'&&confirm('Исключить участника из проекта?'))return run(a,{key:k});
 if(a==='release'&&confirm('Освободить файл и остановить ожидание?'))return run(a,{id:k});
 if(a==='review')return run('review',{args:{id:k}});
 if(a==='read'){
  await run('read',{args:{id:k}});
  if(s.result?.id===k&&s.result.kind==='task'&&s.result.to===s.public_id){
   $('sheet').insertAdjacentHTML('beforeend',`<form data-op="answer"><input type="hidden" name="id" value="${h(k)}"><label>Ответ<textarea name="text" required></textarea></label><button>Отправить ответ</button></form>`)
  }
  return;
 }
 if(['choose','forget','stop'].includes(a))return run(a);
});
document.addEventListener('submit',e=>{
 e.preventDefault();if(busy)return;
 const form=e.target,f=new FormData(form),op=form.dataset.op,d=Object.fromEntries(f);
 if(op==='join')return run('preview_join',d);
 if(op==='lookup')return run('progress',{args:{batch:d.batch}});
 if(op==='distribute'){
  const jobs=[...$('parts').children].map(field=>{
   const text=field.querySelector('textarea').value.trim(),area=field.querySelector('input').value.trim(),to=field.querySelector('select').value;
   const after=field.querySelector('.after').value.trim();
   return {text,...(after?{after:after.split(',').map(Number)}:{}),...(area?{area}:{}),...(to?{to}:{})};
  });
  if(jobs.some(j=>!j.text))return notice('Заполните все задания.',true);
  if(confirm('Поставить в очередь заданий: '+jobs.length+'? Автоподбор учитывает роли, области и локальную нагрузку.'))return run(op,{args:{jobs}});
  return;
 }
 if(op==='policy'){
  if(!confirm('Заменить правила и отменить ожидающие отправки?'))return;
  const shares=peers().flatMap(([,m],i)=>rows(d['share'+i]).map(path=>[path,m.name]));
  return run(op,{revision:s.revision,per_sender:d.per_sender===''?null:Number(d.per_sender),daily:d.daily===''?null:Number(d.daily),repeats:d.repeats===''?null:Number(d.repeats),shares,accept_from:f.has('accept')?[]:f.getAll('acceptFrom'),types:f.getAll('types'),accept:f.has('accept'),peers:f.has('all')?null:f.getAll('peers'),auto:f.getAll('auto'),fallback:f.getAll('fallback'),files:rows(d.files)});
 }
 if(op==='invite'||op==='local_join'){d.manager=d.manager||null;d.areas=d.areas.split(',').map(x=>x.trim()).filter(Boolean)}
 if(op==='local_join'&&!confirm('Включить выбранного агента в команду с указанными правами и передать ему состав?'))return;
 if(op==='local_join'){
  if(!confirm('Проект неравноправный. Глава может менять роль, руководителя и области агента '+d.name+'.\n'+s.public_id+'\nЕсли вы управляете вторым профилем, разрешить это? Иначе передайте пользователю приглашение.'))return;
  d.consent_owner=s.public_id;
  d.revision=s.revision;
 }
 if(op==='assemble'){
  const ids=f.getAll('ids');
  if(ids.length<2||ids.length>20)return notice('Выберите от 2 до 20 правок.',true);
  if(confirm('Создать локальную ветку из выбранных правок?'))return run('assemble',{ids});
  return;
 }
 if(op==='reference'){
  d.files=f.getAll('files');
  if(d.mode==='pr'&&!d.repo)return notice('Укажите репозиторий GitHub для отправки веток.',true);
  if(!confirm(d.mode==='pr'?'Подготовить ветки для ручной публикации в github.com/'+d.repo+' для выбранных файлов?':'Заменить режим и отменить ожидающие правки?'))return;
 }
 if(op==='compose'||op==='answer'){
  const kind=d.kind||'answer';delete d.kind;
  if(kind==='send')delete d.area;
  if(!d.to&&kind==='send')return notice('Выберите получателя.',true);
  if(kind==='edit'&&!d.file)return notice('Выберите файл.',true);
  if((d.to==='*'||kind==='edit')&&!confirm(kind==='edit'?'Запустить автоправку в текущем режиме Git?':'Отправить всем разрешённым участникам?'))return;
  return run(kind,{args:Object.fromEntries(Object.entries(d).filter(([,v])=>v))});
 }
 return run(op,d);
});
if(token)welcome();
else $('view').textContent='Сеанс закрыт. Запустите панель заново.';
