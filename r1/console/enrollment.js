'use strict'

// Shared by voiceprint enrollment and the browser's R1 simulator. No network
// upload here: each caller decides when a finished sample should leave the tab.
window.R1Mic=(()=>{
  async function wav(chunks,length,rate) {
    const output=new OfflineAudioContext(1,Math.round(length*16000/rate),16000)
    const source=output.createBufferSource()
    source.buffer=output.createBuffer(1,length,rate)
    let offset=0
    for(const chunk of chunks) {
      source.buffer.copyToChannel(chunk,0,offset)
      offset+=chunk.length
    }
    source.connect(output.destination)
    source.start()
    const samples=(await output.startRendering()).getChannelData(0)
    const view=new DataView(new ArrayBuffer(44+2*samples.length))
    const tag=(at,s)=>[...s].forEach((c,i)=>view.setUint8(at+i,c.charCodeAt(0)))
    tag(0,'RIFF')
    view.setUint32(4,view.byteLength-8,true)
    tag(8,'WAVEfmt ')
    view.setUint32(16,16,true)
    view.setUint16(20,1,true)
    view.setUint16(22,1,true)
    view.setUint32(24,16000,true)
    view.setUint32(28,32000,true)
    view.setUint16(32,2,true)
    view.setUint16(34,16,true)
    tag(36,'data')
    view.setUint32(40,samples.length*2,true)
    samples.forEach((v,i)=>view.setInt16(44+2*i,Math.max(-32768,Math.min(32767,Math.round(v*32768))),true))
    return new Blob([view.buffer],{type:'audio/wav'})
  }

  function create({maxSeconds=30,minSeconds=1.5,onTick=()=>{},onReady,onError}) {
    let current
    function release(s) {
      clearTimeout(s.timer)
      s.node?.port.close()
      s.node?.disconnect()
      s.stream?.getTracks().forEach(t=>t.stop())
      if(s.ctx && s.ctx.state!=='closed') s.ctx.close().catch(()=>{})
      window.removeEventListener('pagehide',cancel)
    }
    function cancel() {
      if(current) release(current)
      current=null
    }
    function fail(s,message) {
      if(current!==s) return
      cancel()
      onError(message)
    }
    async function finish(s) {
      if(current!==s||s.done) return
      s.done=true
      release(s)
      const seconds=s.length/s.ctx.sampleRate
      if(seconds<minSeconds) return fail(s,'录音太短，请至少录制 '+minSeconds+' 秒')
      try {
        const blob=await wav(s.chunks,s.length,s.ctx.sampleRate)
        if(current!==s) return
        current=null
        onReady(blob,seconds)
      } catch { fail(s,'录音处理失败，请重新录制') }
    }
    function stop() {
      const s=current
      if(!s?.node||s.stopping) return
      s.stopping=true
      clearTimeout(s.timer)
      s.timer=setTimeout(()=>finish(s),250) // suspended audio graph
      s.node.port.postMessage('flush')
    }
    async function start() {
      cancel()
      const s=current={chunks:[],length:0}
      if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia||!window.AudioWorkletNode||!window.OfflineAudioContext) {
        fail(s,'请用新版浏览器通过可信的 HTTPS 地址打开控制台，再使用麦克风')
        return false
      }
      window.addEventListener('pagehide',cancel)
      try {
        s.ctx=new AudioContext()
        const ready=Promise.all([s.ctx.resume(),s.ctx.audioWorklet.addModule('/console/mic-worklet.js')])
        ready.catch(()=>{}) // The permission dialog may take longer than module loading.
        s.stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true}})
        if(current!==s) { s.stream.getTracks().forEach(t=>t.stop());return false }
        s.stream.getAudioTracks()[0].onended=()=>fail(s,'麦克风已断开，请重新录音')
        s.timer=setTimeout(()=>fail(s,'麦克风启动超时，请检查连接后重试'),10000)
        await ready
        if(current!==s) return false
        clearTimeout(s.timer)
        s.node=new AudioWorkletNode(s.ctx,'r1-capture',{channelCount:1,channelCountMode:'explicit'})
        s.node.onprocessorerror=()=>fail(s,'麦克风采集失败，请重试')
        s.node.port.onmessage=({data})=>{
          if(current!==s||s.done) return
          if(data===null) return finish(s)
          const samples=data.subarray(0,Math.max(0,maxSeconds*s.ctx.sampleRate-s.length))
          s.chunks.push(samples)
          s.length+=samples.length
          const seconds=s.length/s.ctx.sampleRate
          onTick(seconds,samples)
          if(seconds>=maxSeconds) finish(s)
        }
        s.ctx.createMediaStreamSource(s.stream).connect(s.node).connect(s.ctx.destination)
        s.timer=setTimeout(stop,maxSeconds*1000)
        return true
      } catch(e) {
        fail(s,({NotAllowedError:'请在浏览器网站设置中允许麦克风，并确认已信任 网关 证书',NotFoundError:'没有找到麦克风',NotReadableError:'麦克风被占用或无法访问'})[e.name]||'无法启动麦克风，请检查浏览器权限和网络连接')
        return false
      }
    }
    return {start,stop,cancel}
  }
  function createLive({onFrame,onError}) {
    let s=null
    function stop() {
      if(!s) return
      const cur=s; s=null
      cur.node?.port.close()
      cur.node?.disconnect()
      cur.stream?.getTracks().forEach(t=>t.stop())
      if(cur.ctx && cur.ctx.state!=='closed') cur.ctx.close().catch(()=>{})
      window.removeEventListener('pagehide',stop)
    }
    async function start() {
      stop()
      if(!window.isSecureContext||!navigator.mediaDevices?.getUserMedia||!window.AudioWorkletNode) {
        onError('请通过 HTTPS 地址打开控制台，再启用实时麦克风')
        return false
      }
      const cur=s={carry:new Float32Array(0),outBuf:new Int16Array(640),outPos:0}
      window.addEventListener('pagehide',stop)
      try {
        cur.ctx=new AudioContext()
        const ready=Promise.all([cur.ctx.resume(),cur.ctx.audioWorklet.addModule('/console/mic-worklet.js')])
        ready.catch(()=>{})
        cur.stream=await navigator.mediaDevices.getUserMedia({
          audio:{channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true}
        })
        if(s!==cur) { cur.stream.getTracks().forEach(t=>t.stop()); return false }
        cur.stream.getAudioTracks()[0].onended=()=>{ if(s===cur){stop();onError('实时麦克风已断开')} }
        await ready
        if(s!==cur) return false
        const inRate=cur.ctx.sampleRate, step=inRate/16000
        let frac=0
        cur.node=new AudioWorkletNode(cur.ctx,'r1-capture',{channelCount:1,channelCountMode:'explicit'})
        cur.node.onprocessorerror=()=>{ if(s===cur){stop();onError('实时麦克风采集异常')} }
        cur.node.port.onmessage=({data})=>{
          if(s!==cur||!data||!data.length) return
          const prev=cur.carry, joined=new Float32Array(prev.length+data.length)
          joined.set(prev,0); joined.set(data,prev.length)
          let idx=frac
          while(idx+1<joined.length) {
            const i0=idx|0, t=idx-i0
            const sample=joined[i0]*(1-t)+joined[i0+1]*t
            cur.outBuf[cur.outPos++]=Math.max(-32768,Math.min(32767,Math.round(sample*32768)))
            if(cur.outPos===cur.outBuf.length) {
              const frame=new Uint8Array(4+cur.outBuf.byteLength)
              frame[0]=80;frame[1]=67;frame[2]=77;frame[3]=49 // "PCM1"
              frame.set(new Uint8Array(cur.outBuf.buffer),4)
              onFrame(frame,data)
              cur.outPos=0
            }
            idx+=step
          }
          const keep=Math.floor(idx)
          cur.carry=joined.subarray(keep)
          frac=idx-keep
        }
        cur.ctx.createMediaStreamSource(cur.stream).connect(cur.node).connect(cur.ctx.destination)
        return true
      } catch(e) {
        stop()
        onError(({NotAllowedError:'请在浏览器网站设置中允许麦克风权限',NotFoundError:'没有找到麦克风',NotReadableError:'麦克风被其他程序占用'})[e.name]||'无法启动实时麦克风')
        return false
      }
    }
    return {start,stop,get active(){return !!s}}
  }
  return {create,createLive}
})()

function openEnrollment() {
  stopAudio()
  modal('添加声纹',`<form id="enroll">
    <label class="field">成员姓名<input required name="name" maxlength="24" autocomplete="off" placeholder="输入成员姓名"></label>
    <div class="tabs" role="group" aria-label="录入方式">
      <button type="button" class="primary" aria-pressed="true" id="record-tab">${icon('mic')}直接录音</button>
      <button type="button" class="soft" aria-pressed="false" id="file-tab">上传文件</button>
    </div>
    <div id="capture">
      <small>请在安静的地方自然说话 3 到 6 秒，最长 30 秒。</small>
      <div class="actions"><button type="button" class="soft" id="record">开始录音</button><span id="duration" role="status"></span></div>
      <audio controls hidden aria-label="试听录音"></audio>
    </div>
    <label hidden class="field" id="wav-file">16 kHz 单声道 PCM16 WAV · 1–30 秒<input type="file" accept=".wav,audio/wav" name="audio"></label>
    <small>请先征得本人同意。仅在提交时上传录音；声纹特征只存在内存中，重启服务后清除。</small>
    <button type="submit" class="primary" disabled>录入声纹</button>
  </form>`)
  const form=$('#enroll'), record=$('#record'), duration=$('#duration'), feedback=$('#feedback')
  const local=$('#record-tab'), upload=$('#file-tab'), file=form.elements.audio
  const player=$('audio',form), submit=$('[type=submit]',form)
  let sample, url, recording=false, posting=false
  function discard() {
    sample=null
    player.pause()
    player.hidden=true
    player.removeAttribute('src')
    player.load()
    if(url) URL.revokeObjectURL(url)
    url=null
    submit.disabled=true
  }
  function reset() {
    mic.cancel()
    discard()
    recording=false
    record.disabled=false
    record.textContent='开始录音'
    duration.textContent=feedback.textContent=file.value=''
  }
  const mic=R1Mic.create({
    onTick:seconds=>{duration.textContent=seconds.toFixed(1)+' / 30 秒'},
    onError:message=>{reset();feedback.textContent=message},
    onReady:(blob,seconds)=>{
      recording=false
      sample=blob
      player.src=url=URL.createObjectURL(blob)
      player.hidden=false
      duration.textContent='已录制 '+seconds.toFixed(1)+' 秒'
      record.textContent='重新录音'
      record.disabled=submit.disabled=false
    }
  })
  function mode(useFile) {
    reset()
    $('#capture').hidden=useFile
    $('#wav-file').hidden=!useFile
    file.required=useFile
    for(const b of [local,upload]) {
      const active=(b===upload)===useFile
      b.className=active?'primary':'soft'
      b.setAttribute('aria-pressed',active)
    }
  }
  local.onclick=()=>{if(file.required) mode(false)}
  upload.onclick=()=>{if(!file.required) mode(true)}
  file.onchange=()=>{submit.disabled=!file.files.length;feedback.textContent=''}
  record.onclick=async()=>{
    record.disabled=true
    if(recording) {mic.stop();return}
    discard()
    feedback.textContent=''
    duration.textContent='正在请求麦克风…'
    if(await mic.start()) {
      recording=true
      record.disabled=false
      record.textContent='停止录音'
    }
  }
  function cleanup() {
    reset()
    dialog.removeEventListener('close',cleanup)
    window.removeEventListener('pagehide',cleanup)
    if(form.isConnected) {
      dialog.close()
      form.remove()
    }
  }
  dialog.addEventListener('close',cleanup)
  window.addEventListener('pagehide',cleanup)
  form.onsubmit=async e=>{
    e.preventDefault()
    e.stopPropagation()
    if(posting||submit.disabled) return
    const name=form.elements.name.value.trim()
    if(!name) {feedback.textContent='请输入成员姓名';return}
    const clip=file.required?file.files[0]:sample
    if(!clip?.size||clip.size>4194304||(file.required&&!clip.name.toLowerCase().endsWith('.wav'))) {
      feedback.textContent='请使用 4 MB 以内的 WAV 文件'
      return
    }
    posting=true
    player.pause()
    for(const input of form.elements) input.disabled=true
    submit.textContent='正在录入…'
    try {
      await api('enroll',clip,name)
      if(dialog.open && form.isConnected) dialog.close()
      if(!dialog.open) notice('声纹已录入')
      await refresh(true)
    } catch(e) { feedback.textContent=e.message }
    finally {
      posting=false
      for(const input of form.elements) input.disabled=false
      submit.textContent='录入声纹'
    }
  }
}
