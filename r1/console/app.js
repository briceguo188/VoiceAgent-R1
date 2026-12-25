'use strict'
const $ = (s, node=document) => node.querySelector(s)
const all = s => [...document.querySelectorAll(s)]
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[c]))
const icon = id => `<svg class="icon" aria-hidden="true"><use href="/console/icons.svg#${id}"/></svg>`
const ib = (id,label,act,extra='') => `<button type="button" class="ib" title="${label}" aria-label="${label}" data-do="${act}" ${extra}>${icon(id)}</button>`
const badge = (ok,yes='在线',no='离线') => `<span class="status ${ok?'ok':''}"><i></i>${ok?yes:no}</span>`
const tile = (id,color='purple') => `<span class="tile ${color}">${icon(id)}</span>`
const heading = (text,to='') => `<div class="heading"><h2>${text}</h2>${to?ib('chevron-right','查看'+text,to):''}</div>`
const line = (label,value) => `<div class="line"><span>${label}</span><span>${value}</span></div>`
const blank = label => `<div class="empty">${esc(label)}</div>`
const routes={overview:['总览','layout-dashboard'],simulator:['模拟器','mic'],voice:['语音与声纹','audio-lines']}
const themes = [['sun','浅色'],['moon','深色'],['monitor','跟随系统']]
const pref = matchMedia('(prefers-color-scheme: dark)')
const main = $('#main'), dialog = $('dialog')
let requestNo=0, snapshot, page, stamp, busy=false, epoch=0
let toastTimer, audio, audioURL, loadingAudio=false, saving=0
const sampleText='你好，我是你的语音助手。今天有什么想聊的？'
let previewText=sampleText, previewId=0, overviewSpeaker

function setTheme(mode) {
  const i = themes.findIndex(t => t[0]===mode)
  if (i<0) return setTheme('monitor')
  document.documentElement.dataset.theme = mode==='monitor' ? (pref.matches?'moon':'sun') : mode
  localStorage.setItem('r1-theme',mode)
  $('.themes').style.setProperty('--tab',i)
  all('.themes button').forEach((b,j)=>b.setAttribute('aria-pressed',j===i))
}
$('.themes').innerHTML=themes.map(([id,text])=>ib(id,text,'theme',`data-mode="${id}"`)).join('')
setTheme(localStorage.getItem('r1-theme')||'monitor')
pref.onchange=()=>setTheme(localStorage.getItem('r1-theme'))
$('nav').innerHTML=Object.entries(routes).map(([k,[text,id]])=>`<a href="#${k}">${icon(id)}<span>${text}</span></a>`).join('')
$('#exit').innerHTML=ib('log-out','退出登录','logout')

function notice(text) {
  if(dialog.open) {
    $('#feedback').textContent=text
    return
  }
  clearTimeout(toastTimer)
  $('#toast').textContent=text
  $('#toast').classList.add('visible')
  toastTimer=setTimeout(()=>$('#toast').classList.remove('visible'),3200)
}
function modal(title,content) {
  dialog.innerHTML=`<div class="heading"><h2 id="modal-title">${esc(title)}</h2>${ib('x','关闭','close')}</div><div class="inside">${content}</div><div id="feedback" role="status"></div>`
  if(!dialog.open) dialog.showModal()
}
dialog.addEventListener('click',e=>{
  if(e.target===dialog) {
    const {left,right,top,bottom}=dialog.getBoundingClientRect()
    if(e.clientX<left||e.clientX>right||e.clientY<top||e.clientY>bottom) dialog.close()
  }
})
async function api(path, body, name) {
  const config={headers:{'X-R1-Console':'1'},cache:'no-store'}
  if(name) config.headers['X-R1-Alias']=encodeURIComponent(name)
  if(body!==undefined) {
    config.method='POST'
    if(body instanceof Blob) config.body=body
    else {
      config.headers['Content-Type']='application/json'
      config.body=JSON.stringify(body)
    }
  }
  const gen=epoch
  let r
  try { r=await fetch('/console/api/'+path,config) }
  catch { throw Error('无法连接 网关，请检查网络') }
  if(gen!==epoch) throw Error('会话已结束')
  if(r.status===401 && path!=='login') signInScreen()
  if(r.ok && path==='preview') return r.blob()
  const data=await r.json().catch(()=>null)
  if(!r.ok||!data||data.error) throw Error(data?.error||'请求未完成，请稍后再试')
  return data
}
function signInScreen(error='') {
  disposeOverview()
  R1Simulator.dispose()
  previewText=sampleText
  epoch++
  requestNo++
  stopAudio()
  snapshot=page=null
  $('nav').hidden=$('#exit').hidden=true
  dialog.close()
  dialog.innerHTML=''
  main.innerHTML=`<section class="login card"><div class="art">${art()}</div>
    <form id="login"><h1>登录控制台</h1><p>斐讯 R1 · ${esc(location.hostname)}</p>
    <input type="password" name="key" required placeholder="管理令牌" aria-label="管理令牌" autocomplete="current-password">
    <button class="primary">登录</button><small role="alert">${esc(error)}</small></form></section>`
}
async function signIn(key) {
  try {
    if(key) await api('login',{key})
    snapshot=await api('state')
    $('nav').hidden=$('#exit').hidden=false
    stamp=new Date()
    route()
  } catch(e) { signInScreen(e.message==='请重新登录'?'':e.message) }
}
function art() {
  let paths=''
  for(let n=0;n<24;n++) {
    paths+=`<path d="M-20 ${264+n*2.7} C174 ${310-n*3} 241 ${100+n*8} 462 ${175+n*2.6} S650 ${128+n*5} 790 ${102+n*3}" />`
  }
  return `<svg class="waves" viewBox="0 0 760 332" preserveAspectRatio="none" aria-hidden="true"><defs><linearGradient id="wave"><stop stop-color="white" stop-opacity=".1"/><stop offset=".45" stop-color="white" stop-opacity=".86"/><stop offset=".75" stop-color="#b09bff" stop-opacity=".48"/><stop offset="1" stop-color="white"/></linearGradient></defs><g fill="none" stroke="url(#wave)" stroke-width="1">${paths}</g></svg>
    <i class="shadow"></i><img class="speaker" alt="斐讯 R1 示意图" src="/console/speaker.svg">`
}
function voiceName() {
  return snapshot.voices.edge_voice.find(v=>v.id===snapshot.config.edge_voice)?.name || '未选择'
}
function ttsLabel() {
  const m=snapshot.services.tts_mode
  if(m==='openai') return 'OpenAI 兼容 TTS'
  if(m==='edge') return 'Edge TTS'
  return '已关闭'
}
function engineSwitcher() {
  const cur=snapshot.config.engine||'traditional'
  const ready=!!snapshot.services.moss
  return `<div class="engine-switch" role="group" aria-label="前台语音引擎">
    <button type="button" class="${cur==='traditional'?'primary':'soft'}" aria-pressed="${cur==='traditional'}" data-do="engine" data-engine="traditional">传统串联</button>
    <button type="button" class="${cur==='moss-live'?'primary':'soft'}" aria-pressed="${cur==='moss-live'}" data-do="engine" data-engine="moss-live" ${ready?'':'disabled title="请先配置 MOSS_API_KEY"'}>MOSS Live 全双工</button>
  </div>`
}
function serviceRows() {
  const s=snapshot.services
  const asrModel=esc(s.asr_model||'SenseVoice')
  const asrBadge=!s.asr
    ? badge(false,'已就绪','未配置')
    : s.asr_degraded
      ? badge(true,'已降级','未配置')
      : (s.desktop_streaming && s.asr_backend_active==='desktop-r2t2')
        ? badge(true,'流式在线','未配置')
        : badge(true,'已就绪','未配置')
  return [
    ['mic','blue','语音识别',asrModel,asrBadge],
    ['audio-lines','purple','语音合成',ttsLabel(),badge(s.tts,'已启用','已关闭')],
    ['sparkles','orange','全双工实时','MOSS Live 1.1',badge(s.moss,'已配置','未配置')],
    ['fingerprint','green','声纹识别','3D-Speaker',badge(s.speaker,'已配置','未配置')],
    ['brain-circuit','blue','对话接口','Chat SSE',badge(s.chat,'已配置','本地模式')]
  ].map(([id,color,title,value,status])=>`<div class="service">${tile(id,color)}<strong>${title}</strong><span>${value}</span>${status}</div>`).join('')
}
function previewBox() {
  const bars=Array.from({length:69},(_,i)=>{
    const h=5+Math.abs(Math.sin(i*.19)**2*Math.sin(i*2.2)*34)+Math.abs(Math.cos(i*.46)*8)
    return `<i style="height:${h.toFixed(1)}px;animation-delay:-${i*.113}s"></i>`
  }).join('')
  return `<div class="preview"><button class="round" data-do="preview" aria-label="试听音色"></button><div class="waveform">${bars}</div></div>`
}
function disposeOverview() {
  overviewSpeaker?.dispose()
  overviewSpeaker=null
}
function overviewLight() {
  if(!overviewSpeaker||!snapshot) return
  overviewSpeaker.update(audio||snapshot.speaking?'speaking':loadingAudio?'loading':snapshot.listening?'listening':'idle')
}
function overview() {
  const {attached,speaking,listening,config:c}=snapshot
  return `<div class="lead">
    <section class="hero art card hero-3d">
      ${R1Studio.stage('拖动旋转斐讯 R1，滑动顶环调节浏览器试听音量，按中心键进入模拟器。')}
      <div class="intro"><span class="chip">${icon(attached?'wifi':'wifi-off')}${attached?(speaking?'正在说话':listening?'正在聆听':'音箱已连接')+(snapshot.mic_mode?' · '+esc(snapshot.mic_mode):''):'音箱未连接'}</span>
      <h2>斐讯 R1</h2><p>${icon('mic')}你好小智<span>·</span>小智小智</p></div>
      ${R1Studio.controls('浏览器音量')}
      <div class="actions"><button class="primary" data-do="${attached?'volume':'guide'}">${icon(attached?'volume-2':'plug-zap')}${attached?'设置音量':'连接指南'}</button>
      <button class="soft" data-do="simulator">${icon('orbit')}模拟器</button>
      </div>
    </section>
    <section class="card services">${heading('服务状态','services')}<div id="services">${serviceRows()}</div></section>
  </div>
  <div class="trio">
    <section class="card">${heading('声音预览','voice')}<div class="voice-meta">${esc(voiceName())}<span>${ttsLabel()}</span></div>${previewBox()}</section>
    <section class="card">${heading('本地音乐')}
      <small>${snapshot.tracks} 首 WAV · 播放到实体音箱</small>
      <div class="actions">${[['start','从头播放'],['pause','暂停'],['play','继续'],['next','下一首'],['stop','停止']].map(([act,name])=>`<button class="soft" data-do="control" data-music="${act}" ${!attached||!snapshot.tracks?'disabled':''}>${name}</button>`).join('')}</div></section>
    <section class="card">${heading('前台语音引擎','simulator')}
      ${engineSwitcher()}
      <small>${snapshot.config.engine==='moss-live'?'全双工流式：支持原生抢话打断与端到端低延迟对话。':'传统串联：本地 VAD + ASR + 流式 SSE LLM + 分句 TTS。'}</small></section>
  </div>`
}
function choose(title,key,rows) {
  const options=Array.isArray(rows)?rows:Object.entries(rows).map(([id,name])=>({id,name}))
  return `<label class="field">${title}<select data-key="${key}">${options.map(o=>`<option value="${esc(o.id)}" ${o.id===snapshot.config[key]?'selected':''}>${esc(o.name)}</option>`).join('')}</select></label>`
}
const toggle = (title,key)=>`<label class="line">${title}<input type="checkbox" data-key="${key}" ${snapshot.config[key]?'checked':''}></label>`
function slider(title,key,min,max,step,unit='') {
  const val = snapshot.config[key]
  return `<label class="field"><span>${title}<output>${val}${unit}</output></span><input type="range" data-key="${key}" min="${min}" max="${max}" step="${step}" value="${val}" data-unit="${unit}"></label>`
}
function voice() {
  const k='edge_voice'
  const mossVoices=snapshot.voices.moss_voice_id||snapshot.moss?.voices||[]
  const scenarios=[{id:'eager',name:'灵敏（快速插话）'},{id:'normal',name:'平衡（默认）'},{id:'cautious',name:'谨慎（抗环境噪）'}]
  const asrBackends=[
    {id:'desktop-r2t2',name:'桌面 GPU 流式（Confucius4-R2T2，免 VAD）'},
    {id:'desktop-qwen3',name:'桌面 GPU 整句（Qwen3-ASR + VAD）'},
    {id:'x-asr-cpu',name:'本地 CPU 流式（X-ASR 480ms，免 VAD）'},
    {id:'sensevoice-cpu',name:'本地 CPU 整句（SenseVoice + VAD）'}
  ]
  return `<div class="grid">
    <section class="card">${heading('传统链路 · 语音合成')}
      ${choose('Edge 音色',k,snapshot.voices[k])}
      <label class="field" for="tts-text"><span>试听文本<output id="tts-count">${previewText.length} / 200</output></span>
        <textarea id="tts-text" rows="3" maxlength="200" placeholder="输入想听的内容…">${esc(previewText)}</textarea></label>
      <small>支持 Edge TTS（R1_EDGE_TTS=1）或自定义 OpenAI 兼容 TTS（R1_TTS_URL）。试听音频仅在本浏览器播放。</small>
      ${previewBox()}</section>
    <section class="card">${heading('MOSS Live 1.1 · 全双工设置')}
      ${line('引擎状态',badge(snapshot.services.moss,'已配置','未配置'))}
      ${choose('默认音色','moss_voice_id',mossVoices)}
      ${choose('接话灵敏度','moss_scenario_preset',scenarios)}
      <small>在服务端设置环境变量 MOSS_API_KEY 后，可在总览或 3D 模拟器中一键切换至 MOSS Live 全双工模式。</small></section>
    <section class="card">${heading('声纹识别')}
      ${toggle('识别说话人','speaker_enabled')+slider('匹配阈值','speaker_threshold',.1,.99,.01)}
      ${Object.entries(snapshot.members).map(([k,n])=>line(esc(k),esc(n)+' 条样本')).join('')||blank('还没有录入声纹')}
      <button class="soft" data-do="enroll">${icon('plus')}添加声纹</button><small>仅供模拟器显示匹配结果；特征保存在网关内存，重启清除。</small></section>
    <section class="card">${heading('说话检测与识别')+choose('语音识别引擎','asr_backend',asrBackends)+slider('语音阈值','vad_threshold',.1,.95,.01)+slider('停顿时长','vad_silence_s',.2,2.5,.05,' 秒')}</section>
    </div>`
}
function elapsed(s) {
  return (s>=86400?Math.floor(s/86400)+' 天 ':'')+(s>=3600?Math.floor(s%86400/3600)+' 小时 ':'')+(s>=60?Math.floor(s%3600/60)+' 分钟':s+' 秒')
}
function paint() {
  if(!snapshot) return
  if(page==='simulator' && $('#r1-sim')) return update()
  const retained=page==='overview'&&overviewSpeaker&&$('.hero-3d')
  if(!retained) disposeOverview()
  const content={overview,simulator:R1Simulator.view,voice}[page]()
  main.innerHTML=`<div class="pagehead"><h1>${page==='overview'?'控制台总览':routes[page][0]}</h1>
    <div class="sync"><span></span>${ib('refresh-cw','刷新状态','refresh')}</div></div>
    <div id="content">${content}</div><footer><span>${icon('server')} 网关 · ${esc(location.hostname)}</span><span id="uptime"></span></footer>`
  if(page==='simulator') R1Simulator.mount()
  if(page==='overview') {
    if(retained) {
      $('.hero-3d .r1-stage').replaceWith($('.r1-stage',retained))
      $('.hero-3d .r1-volume').replaceWith($('.r1-volume',retained))
    } else {
      const root=$('.hero-3d')
      overviewSpeaker=R1Studio.mount(root,'overview',()=>{location.hash='simulator'},value=>{
        if(audio) audio.volume=value/100
      })
    }
  }
  all('input[type=range]').forEach(paintSlider)
  update()
  updateAudio()
}
function update() {
  if(!snapshot) return
  $('.sync span').innerHTML=stamp ? badge(true,'网关 在线')+'<time>更新于 '+stamp.toLocaleTimeString('zh-CN',{hour12:false})+'</time>' : badge(false,'','连接中断')
  $('#uptime').textContent='服务已运行 '+elapsed(snapshot.uptime)
  if($('#attached')) $('#attached').innerHTML=badge(snapshot.attached,'已连接','音箱未连接')
  if($('#services')) $('#services').innerHTML=serviceRows()
  all('[data-speaker]').forEach(b=>b.disabled=!snapshot.attached)
}
function route() {
  if(!snapshot) return
  const k=location.hash.slice(1)
  if(page==='simulator' && k!=='simulator') R1Simulator.dispose()
  page=Object.hasOwn(routes,k)?k:'overview'
  dialog.close()
  stopAudio()
  for(const a of all('nav a')) {
    if(a.hash==='#'+page) a.setAttribute('aria-current','page')
    else a.removeAttribute('aria-current')
  }
  window.scrollTo(0,0)
  paint()
  main.animate([{opacity:.45,transform:'translateY(6px)'},{opacity:1,transform:'none'}],{duration:matchMedia('(prefers-reduced-motion: reduce)').matches?0:260,easing:'ease-out'})
}
async function refresh(force=false) {
  if(!snapshot||busy||saving) return
  busy=true
  if(force) $('.sync button').classList.add('spin')
  try {
    const before=snapshot
    const current=await api('state')
    if(saving||snapshot!==before) return
    snapshot=current
    stamp=new Date()
    const hasChanges=['attached','listening','speaking','config','services','members'].some(k=>JSON.stringify(before[k])!==JSON.stringify(snapshot[k]))
    if((force||hasChanges)&&!$('main :is(input,select,textarea):focus')) paint()
    else update()
  } catch(e) {
    if(snapshot) {
      stamp=null
      snapshot.attached=false
      if(page==='overview') paint()
      else update()
      if(force) notice(e.message)
    }
  } finally {
    busy=false
    $('.sync button')?.classList.remove('spin')
  }
}
function updateAudio() {
  overviewLight()
  const btn=$('[data-do="preview"]')
  if(!btn) return
  btn.disabled=!snapshot?.services.tts||loadingAudio||(!audio&&page==='voice'&&!previewText.trim())
  btn.classList.toggle('spin',loadingAudio)
  btn.closest('.preview').classList.toggle('playing',!!audio)
  btn.title=!snapshot?.services.tts?'需先开启 Edge TTS':loadingAudio?'正在合成…':audio?'停止试听':'试听音色'
  btn.setAttribute('aria-label',btn.title)
  btn.innerHTML=icon(loadingAudio?'loader-circle':audio?'square':'play')
}
function stopAudio() {
  previewId++
  loadingAudio=false
  if(audio) audio.pause()
  if(audioURL) URL.revokeObjectURL(audioURL)
  audio=audioURL=null
  updateAudio()
}
async function preview() {
  if(audio) return stopAudio()
  if(saving) return notice('请等语音设置保存后再试听')
  const id=++previewId
  const original=page, config=snapshot.config
  loadingAudio=true
  updateAudio()
  try {
    const blob=await api('preview',page==='voice'?{text:previewText.trim()}:{})
    if(id!==previewId||original!==page||config!==snapshot?.config && JSON.stringify(config)!==JSON.stringify(snapshot?.config)) return
    audioURL=URL.createObjectURL(blob)
    audio=new Audio(audioURL)
    if(page==='overview') audio.volume=R1Studio.volume/100
    audio.onended=()=>{if(id===previewId) stopAudio()}
    await audio.play()
  } catch(e) { if(id===previewId) {stopAudio();throw e} }
  finally { if(id===previewId) {loadingAudio=false; updateAudio()} }
}
const command = async data=>{
  await api('control',data)
  dialog.close()
  notice('指令已发送至音箱')
  refresh()
}
async function action(b) {
  const {do:act,index,value}=b.dataset
  if(Object.hasOwn(routes,act)) { location.hash=act;return }
  switch(act) {
    case 'theme': return setTheme(b.dataset.mode)
    case 'close': return dialog.close()
    case 'logout': await api('logout',{}); return signInScreen()
    case 'refresh': return refresh(true)
    case 'preview': return preview()
    case 'guide': return modal('连接斐讯 R1','<ol><li>按 README 在可信局域网配置网关、语音模型与证书。</li><li>在 Windows 上用 PowerShell 7.3+ 构建并安装本机配对的客户端。</li><li>确认音箱在线后，说「你好小智」。</li></ol>')
    case 'services': return modal('服务详情',serviceRows()+line('运行时间',elapsed(snapshot.uptime)))
    case 'volume': return modal('设置音量','<form id="volume" class="inline"><input aria-label="音量百分比" required type="number" name="value" min="0" max="100" placeholder="0 – 100 %"><button class="primary">设置</button></form>')
    case 'enroll': return openEnrollment()
    case 'control': return command({action:b.dataset.music})
    case 'engine': {
      const target=b.dataset.engine
      if(!target||target===snapshot.config.engine) return
      const config=await api('settings',{engine:target})
      snapshot={...snapshot,config:{...snapshot.config,...config}}
      notice(target==='moss-live'?'已切换至 MOSS Live 全双工':'已切换至传统串联引擎')
      return paint()
    }
  }
}
document.addEventListener('click',async e=>{
  const b=e.target.closest('button[data-do]')
  if(!b||b.disabled||b.getAttribute('aria-busy')==='true') return
  b.setAttribute('aria-busy','true')
  try { await action(b) } catch(e) { notice(e.message) }
  finally { b.removeAttribute('aria-busy') }
})
document.addEventListener('submit',async e=>{
  e.preventDefault()
  const form=e.target
  const b=$('button',form)
  if(b.disabled) return
  b.disabled=true
  const {key,value}=Object.fromEntries(new FormData(form))
  try {
    if(form.id==='login') await signIn(key.trim())
    if(form.id==='volume') await command({action:'volume',value:+value})
  } catch(e) { notice(e.message) } finally { b.disabled=false }
})
function paintSlider(t) {
  $('output',t.closest('.r1-volume')||t.parentNode).value=t.value+t.dataset.unit
  t.style.setProperty('--progress',(t.value-t.min)*100/(t.max-t.min)+'%')
}
document.addEventListener('input',({target:t})=>{
  if(t.id==='tts-text') {
    previewText=t.value
    $('#tts-count').value=previewText.length+' / 200'
    stopAudio()
  }
  if(t.type==='range') paintSlider(t)
})
document.addEventListener('change',async ({target:t})=>{
  const k=t.dataset.key
  if(!k||!snapshot) return
  const val=t.type==='checkbox'?t.checked:t.type==='range'?+t.value:t.value.trim()
  saving++
  t.disabled=true
  stopAudio()
  try {
    const config=await api('settings',{[k]:val})
    snapshot={...snapshot,config:{...snapshot.config,[k]:config[k]}}
    notice('已保存')
  
  } catch(e) { notice(e.message);paint() }
  finally { saving--;t.disabled=false }
})
window.addEventListener('pagehide',disposeOverview)
window.addEventListener('pageshow',e=>{if(e.persisted && snapshot) { if(page==='simulator') R1Simulator.mount(); else if(page==='overview') paint() }})
window.addEventListener('hashchange',route)
document.addEventListener('visibilitychange',()=>{if(!document.hidden) refresh()})
setInterval(()=>{if(!document.hidden) refresh()},10000)
signIn()
