'use strict'

// One local mix for the virtual speaker and TTS preview, never the hardware.
window.R1Studio=(()=>{
  let volume=70, lastVolume=70
  const step=5
  function controls(label) {
    return `<div class="r1-volume" role="group" aria-label="${label}">
      <div><button class="r1-mute" type="button" aria-label="静音" aria-pressed="false">${icon('volume-2')}<span>${label}</span></button>
        <output aria-live="polite">${volume}%</output></div>
      <div class="r1-track">
        <button type="button" data-step="-1" aria-label="音量减小" title="音量减小">−</button>
        <input type="range" min="0" max="100" value="${volume}" data-unit="%" aria-label="${label}">
        <button type="button" data-step="1" aria-label="音量增大" title="音量增大">+</button>
      </div>
    </div>`
  }
  function stage(description) {
    return `<div class="r1-stage">
      <div class="r1-object" role="group" aria-label="${description}"></div>
      <div class="r1-angles">
        <button type="button" data-angle="top" title="从上方查看触控环">${icon('disc-3')}俯视</button>
        <button type="button" data-angle="reset" title="恢复默认视角">${icon('refresh-cw')}复位</button>
      </div>
    </div>`
  }
  function mount(root,mode,onPress,onVolume) {
    const el=$('.r1-object',root), input=$('.r1-track input',root), mute=$('.r1-mute',root)
    const output=$('.r1-volume output',root)
    let model, currentState='idle', level=0
    function update(state=currentState,power=0) {
      currentState=state
      level=power
      model?.update({state,level,volume,muted:!volume})
      if(el.dataset.state!==state) el.dataset.state=state
    }
    function apply() {
      volume=+input.value
      if(volume) lastVolume=volume
      mute.setAttribute('aria-pressed',String(!volume))
      mute.title=volume?'将浏览器静音':'恢复浏览器音量'
      mute.setAttribute('aria-label',mute.title)
      output.value=volume+'%'
      input.setAttribute('aria-valuetext',volume+'%')
      onVolume(volume)
      update(currentState,level)
    }
    function change(value) {
      input.value=String(value)
      input.dispatchEvent(new Event('input',{bubbles:true}))
    }
    input.oninput=apply
    mute.onclick=()=>change(volume?0:lastVolume)
    for(const b of root.querySelectorAll('[data-step]')) b.onclick=()=>change(volume+step*Number(b.dataset.step))
    function onAction(action) {
      if(action==='volume-up'||action==='volume-down') change(volume+(action==='volume-up'?step:-step))
      else if(action==='action') onPress()
    }
    try {
      model=window.R1Model.mount(el,{mode,onAction})
      if(!el.querySelector('canvas')) $('.r1-angles',root).hidden=true
      for(const b of root.querySelectorAll('[data-angle]')) b.onclick=()=>model[b.dataset.angle]()
    } catch {
      el.innerHTML='<img class="r1-static" alt="斐讯 R1" src="/console/speaker.svg">'
      $('.r1-angles',root).hidden=true
    }
    apply()
    return {update,dispose:()=>model?.dispose()}
  }
  function level(samples) {
    let sum=0
    for(let i=0;i<samples.length;i++) sum+=samples[i]*samples[i]
    return Math.min(1,4*Math.sqrt(sum/(samples.length||1)))
  }
  return {controls,stage,mount,level,get volume(){return volume}}
})()

// Manual wake only. Audio becomes an editable draft, never an automatic command.
window.R1Simulator=(()=>{
  let cleanup
  const dispose=()=>{cleanup?.();cleanup=null}
  function view() {
    return `<div id="r1-sim">
      <section class="card sim-device">
        <div class="sim-studio">
          <div class="sim-device-head"><h2>斐讯 R1</h2><span id="sim-state" role="status">待连接</span></div>
          ${R1Studio.stage('模拟音箱。拖动旋转，旋转顶环调节本机音量，点中心键连接模拟器。')}
          <div id="sim-center-hint">拖动旋转 · 顶部中心键连接模拟器</div>
        </div>
        <div class="sim-controls">
          ${R1Studio.controls('浏览器音量')}
          <div class="sim-links"><button class="primary" id="sim-connect">连接模拟器</button>
            <button id="sim-wake" class="soft" disabled>${icon('audio-lines')}测试唤醒词</button></div>
          <p id="sim-wake-tip">在浏览器中模拟，不占用实体音箱。可直接对话或单独测试唤醒词。</p>
        </div>
      </section>
      <section class="card sim-chat">
        <div class="heading"><h2>语音对话</h2><button class="soft" id="sim-stop" disabled>${icon('square')}打断</button></div>
        <div id="sim-log" role="log" aria-label="本次对话">
          <div class="sim-intro"><strong>试试这些问题</strong>
            ${['现在几点了？','请介绍一下你自己','帮我列一份明天的出行清单'].map(t=>`<button class="soft" data-example>${t}</button>`).join('')}
          </div>
        </div>
        <div id="sim-note" role="status">录音交给 网关 识别，可先修改文字。</div>
        <div class="sim-compose">
          <textarea rows="2" maxlength="500" aria-label="要发给语音助手的内容" placeholder="点击说话，或直接输入问题…"></textarea>
          <div class="actions"><button id="sim-mic" class="soft" disabled>${icon('mic')}点击说话</button>
          <button id="sim-discard" class="ib" aria-label="取消录音" title="取消录音" hidden>${icon('x')}</button>
          <button class="primary" id="sim-send" disabled>核对并发送</button></div>
        </div>
        <p>与音箱独立。启用模型或在线合成时，提问或回复文本将发送给所选服务。</p>
      </section>
    </div>`
  }
  function mount() {
    dispose()
    const root=$('#r1-sim'), field=$('textarea',root), log=$('#sim-log'), note=$('#sim-note')
    const bar=$('#sim-state'), connect=$('#sim-connect'), record=$('#sim-mic'), discard=$('#sim-discard')
    const stop=$('#sim-stop'), send=$('#sim-send'), vol=$('input[type=range]',root)
    const wake=$('#sim-wake'), wakeTip=$('#sim-wake-tip')
    const hint=$('#sim-center-hint'), motion=matchMedia('(prefers-reduced-motion: reduce)')
    let checkingWake=false, hasWake=false, wakeTimer, wakePulse=false, analyser, samples, meterFrame=0
    let socket, ctx, gain, playId, next=0, rate=24000, done=false
    let online=false, recording=false, asking=false, transcribing=false, running=false
    const sources=new Set(), replies=new Map(), jobs=new Map()
    const speaker=R1Studio.mount($('.sim-device',root),'simulator',()=>{
      if(!online) { if(!socket) connect.click();return }
      if(asking) return discard.click()
      if(recording) return (checkingWake?wake:record).click()
      if(running||playId) return stop.click()
      if(transcribing) return
      record.click()
    },v=>{
      if(gain) gain.gain.setTargetAtTime(v/100,ctx.currentTime,.015)
    })
    function syncLight(power=0) {
      const state=!online?(socket?'loading':'offline'):
        recording?(checkingWake?'wake':'listening'):
        asking?'loading':playId?'speaking':running||transcribing?'thinking':wakePulse?'wake':'idle'
      speaker.update(state,power)
    }
    function meter() {
      meterFrame=0
      if(!playId||!analyser||motion.matches||document.hidden) return
      analyser.getFloatTimeDomainData(samples)
      syncLight(R1Studio.level(samples))
      meterFrame=requestAnimationFrame(meter)
    }
    function status(text) {
      syncLight()
      const action=!online?(socket?'正在连接…':'连接模拟器'):asking?'取消授权请求':recording?(checkingWake?'结束检测':'结束并识别'):running||playId?'打断回答':transcribing?'正在识别…':'开始录音'
      hint.textContent='拖动旋转 · 滑动顶环调音量 · 中心键'+action
      $('.r1-object',root).setAttribute('aria-label','浏览器模拟音箱，中心键'+action+'。滑动顶环调整浏览器音量。')
      bar.textContent=text
      root.classList.toggle('sim-active',recording||!!playId)
      connect.textContent=online?'断开连接':socket?'正在连接…':'连接模拟器'
      connect.disabled=!!socket&&!online
      record.disabled=!online||transcribing||asking||running||!!playId
      wake.disabled=!hasWake||record.disabled||(recording&&!checkingWake)
      if(recording&&checkingWake) record.disabled=true
      wake.innerHTML=recording&&checkingWake?icon('square')+'结束检测':icon('audio-lines')+'测试唤醒词'
      record.innerHTML=recording&&!checkingWake?icon('square')+'结束并识别':icon('mic')+'点击说话'
      discard.hidden=!(recording||asking)
      field.disabled=transcribing||asking||recording
      send.disabled=!online||field.disabled||!field.value.trim()||running||!!playId
      stop.disabled=!online||!(running||playId)
    }
    function row(label,text) {
      $('.sim-intro',root)?.remove()
      const entry=document.createElement('div'), who=document.createElement('small'), copy=document.createElement('div')
      entry.className='sim-entry'+(label==='我'?' mine':'')
      who.textContent=label
      copy.textContent=text
      entry.append(who,copy)
      log.append(entry)
      if(log.childElementCount>120) log.firstElementChild.remove()
      log.scrollTop=log.scrollHeight
      return copy
    }
    function transmit(data) {
      if(socket?.readyState!==WebSocket.OPEN) return false
      socket.send(data instanceof Blob?data:JSON.stringify(data))
      return true
    }
    function clearAudio() {
      cancelAnimationFrame(meterFrame);meterFrame=0
      playId=null
      for(const src of sources) { src.onended=null;src.stop();src.disconnect() }
      sources.clear()
      next=0;done=false
    }
    function ended() {
      if(!playId||!done||sources.size) return
      transmit({type:'playback.ended',play_id:playId})
      clearAudio()
      running=false
      status('可以继续说话')
    }
    function play(data) {
      if(!playId||!ctx||ctx.state!=='running'||data.byteLength%2) return
      const pcm=new Int16Array(data), buffer=ctx.createBuffer(1,pcm.length,rate), dest=buffer.getChannelData(0)
      for(let i=0;i<pcm.length;i++) dest[i]=pcm[i]/32768
      const src=ctx.createBufferSource()
      src.buffer=buffer;src.connect(gain)
      sources.add(src)
      src.onended=()=>{sources.delete(src);src.disconnect();ended()}
      next=Math.max(ctx.currentTime+.035,next)
      src.start(next);next+=buffer.duration
    }
    function enableAudio() {
      try {
        if(!ctx) {
          ctx=new AudioContext()
          gain=ctx.createGain()
          analyser=ctx.createAnalyser();analyser.fftSize=512
          samples=new Float32Array(analyser.fftSize)
          gain.connect(analyser);analyser.connect(ctx.destination)
          gain.gain.value=+vol.value/100
        }
        ctx.resume().catch(()=>{note.textContent='浏览器无法播放，请查看文字回复'})
      } catch { note.textContent='此浏览器不支持播放，请查看文字回复' }
    }
    let mic
    const createMic=()=>R1Mic.create({
      maxSeconds:checkingWake?6:30,minSeconds:.4,
      onTick:(t,pcm)=>{
        if(!recording) return
        bar.textContent='录音中 · '+t.toFixed(1)+' 秒'
        if(!motion.matches && pcm) syncLight(R1Studio.level(pcm))
      },
      onError:msg=>{recording=asking=transcribing=false;note.textContent=msg;status('请重试')},
      onReady:blob=>{
        recording=asking=false
        transcribing=transmit(checkingWake?new Blob(['KWS1',blob]):blob)
        status(transcribing?(checkingWake?'正在检测…':'正在识别…'):'已断开')
      }
    })
    function cancelMic() {
      mic?.cancel()
      recording=asking=transcribing=false
    }
    function disconnect(message) {
      const old=socket
      clearTimeout(wakeTimer);wakePulse=false
      socket=null;online=running=false
      cancelMic();clearAudio()
      if(old) old.close()
      if(ctx) ctx.close().catch(()=>{})
      ctx=gain=analyser=samples=null
      replies.clear();jobs.clear()
      status('未连接')
      note.textContent=message
    }
    function receive(e) {
      if(e.data instanceof ArrayBuffer) return play(e.data)
      const p=JSON.parse(e.data)
      switch(p.type) {
        case 'session.ready':
          online=true;rate=p.rate;hasWake=p.kws
          wakeTip.textContent=hasWake?'用 网关 上的 R1 同款模型检测「你好小智」或「小智小智」。仅测录音，不代表真机拾音效果。对话免唤醒，不测试点歌。':'网关 未安装唤醒词模型，可直接点击说话。'
          note.textContent='录音只转为草稿，确认后才交给助手。'
          status('已连接 · 手动唤醒');break
        case 'wake.result':
          transcribing=false
          if(p.word) {
            clearTimeout(wakeTimer);wakePulse=true
            wakeTimer=setTimeout(()=>{wakePulse=false;syncLight()},1500)
          }
          if(p.retry) {note.textContent='请间隔两秒再试，每次录制不超过 6 秒。';status('请重试');break}
          note.textContent=p.unavailable?'网关 未安装唤醒词模型':p.word?'检测到「'+p.word+'」，可点击说话。':'未检测到唤醒词，请说「你好小智」或「小智小智」。'
          status(p.word?'唤醒词匹配':'未匹配');break
        case 'draft':
          transcribing=false
          field.value=p.text.slice(0,500)
          note.textContent=[p.speaker,p.asr_ms!=null?p.asr_ms+' ms':'',p.text.length>500?'已截取前 500 字，请核对':'请核对识别结果'].filter(Boolean).join(' · ')
          status('识别完成');field.focus();break
        case 'input.ignored':
          transcribing=false
          note.textContent='没有识别到有效对话，请重试或输入文字。'
          status('等待说话');break
        case 'input.finalized':
          row('我',p.text);status('正在思考…');break
        case 'assistant.delta': case 'assistant.done': {
          let item=replies.get(p.turn_id)
          if(!item) {item=row('语音助手','');replies.set(p.turn_id,item)}
          if(p.type==='assistant.done') {item.textContent=p.text;replies.delete(p.turn_id)}
          else item.textContent+=p.delta
          log.scrollTop=log.scrollHeight
          break
        }
        case 'speech.start':
          clearAudio();playId=p.play_id;status('正在回答…');meter()
          if(ctx?.state!=='running') note.textContent='播放受限，请查看文字回复。'
          break
        case 'speech.stream_done':
          if(playId===p.play_id) {done=true;ended()}
          break
        case 'speech.cancel': clearAudio();status(running?'正在处理…':'已打断');break
        case 'turn.idle': case 'voice.exit':
          running=false
          if(!playId&&!recording&&!transcribing) status('可以继续说话')
          break
        case 'volume':
          vol.value=(p.mode==='delta'?+vol.value:0)+p.value
          vol.dispatchEvent(new Event('input',{bubbles:true}))
          row('模拟音量',vol.value+'%');break
        case 'notice': row('提示',p.message);break
        case 'error':
          transcribing=running=false
          clearAudio();note.textContent=p.message;status('请重试');break
      }
    }
    connect.onclick=()=>{
      if(socket) return disconnect('连接已断开，再次连接将开启新对话。')
      enableAudio()
      const url=new URL('/console/api/simulator',location.href)
      url.protocol=location.protocol==='https:'?'wss:':'ws:'
      const ws=socket=new WebSocket(url,'r1.console.v1')
      ws.binaryType='arraybuffer'
      ws.onmessage=e=>{if(ws===socket) receive(e)}
      ws.onclose=e=>{if(ws===socket) disconnect(e.code===1008?'登录已失效，请重新登录。':'连接已断开，请检查 网关 或关闭其他模拟器后重试。')}
      if(log.querySelector('.sim-entry')) row('模拟器','新对话')
      status('正在连接…')
    }
    async function startCapture(testWake) {
      if(recording) {mic.stop();record.disabled=wake.disabled=true;return}
      checkingWake=testWake
      mic=createMic()
      enableAudio()
      asking=true;status('等待麦克风授权…')
      if(await mic.start()) {
        asking=false;recording=true;status('录音中…')
        note.textContent=testWake?'请说「你好小智」或「小智小智」，然后点结束检测。最长 6 秒，不会提交给助手。':'说完点击结束，最长 30 秒。识别结果将替换输入框内容。'
      }
    }
    record.onclick=()=>startCapture(false)
    wake.onclick=()=>startCapture(true)
    discard.onclick=()=>{cancelMic();note.textContent='已放弃录音';status('等待说话')}
    field.oninput=()=>status(bar.textContent)
    for(const b of root.querySelectorAll('[data-example]')) b.onclick=()=>{
      if(!field.disabled) {field.value=b.textContent;field.oninput();field.focus()}
    }
    send.onclick=()=>{
      const text=field.value.trim()
      if(!text||send.disabled||!confirm('确认发送给助手？启用在线服务时文本可能离开局域网。\n\n'+text)) return
      enableAudio()
      if(transmit({type:'submit',text,confirmed:true})) {
        field.value='';running=true
        note.textContent='已发送。打断将停止当前回复。'
        status('正在处理…')
      }
    }
    stop.onclick=()=>{
      clearAudio();running=false;transmit({type:'stop'})
      status('已打断')
    }
    function hidden() {
      if(document.hidden && (asking||recording)) discard.click()
      if(!document.hidden && playId && !meterFrame) meter()
    }
    status('待连接')
    document.addEventListener('visibilitychange',hidden)
    cleanup=()=>{
      document.removeEventListener('visibilitychange',hidden)
      disconnect('已离开模拟器')
      speaker.dispose()
    }
  }
  window.addEventListener('pagehide',dispose)
  return {view,mount,dispose}
})()
