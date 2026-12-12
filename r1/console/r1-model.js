
/* R1 · procedural lathe, knitted grille and touch surface. No network assets
 * or microphone permissions are needed by the renderer. */
;window.R1Model=(()=>{
  'use strict'
  const TAU=Math.PI*2, clamp=(x,min,max)=>Math.max(min,Math.min(max,x))
  const vertex=`
    attribute vec3 point, normal;
    attribute vec2 uv;
    attribute float surface;
    uniform vec4 camera; // sin/cos yaw and elevation
    uniform vec3 viewport;
    uniform float push;
    varying vec3 n, pos;
    varying vec2 st;
    varying float part;
    vec3 orbit(vec3 p){
      vec2 a=camera.xy, b=camera.zw;
      float z=p.z*a.y-p.x*a.x;
      return vec3(p.x*a.y+p.z*a.x,p.y*b.y-z*b.x,p.y*b.x+z*b.y);
    }
    void main(){
      part=surface;pos=point;st=uv;
      n=orbit(normal);
      vec3 p=orbit(point-vec3(0.,surface==7.?push*.018:0.,0.));
      gl_Position=vec4(p.x*viewport.x,(p.y-viewport.z)*viewport.y,-p.z*.29,1.);
    }`
  const fragment=`
    precision highp float;
    varying vec3 n,pos;
    varying vec2 st;
    varying float part;
    uniform sampler2D weave,marks,face;
    uniform float t,vol,boost,hover,push,activity,level,night;
    uniform vec3 a,b;
    const float pi=3.14159265;
    vec3 lightAt(float u){
      float wave=.50+.45*sin(6.283185*(u*1.3-t*.14))+.05*cos(t);
      float spot=pow(max(0.,cos(6.283185*(u-t*.24))),5.);
      return mix(a,b,wave)*(.73+.13*sin(t*2.3)+.14*level)+vec3(.16*spot*activity);
    }
    void main(){
      vec3 N=normalize(n);
      vec3 l=normalize(vec3(-.6,.77,.78));
      float d=.5+.5*dot(N,l), f=1.-abs(N.z);
      float gloss=pow(max(0.,dot(N,normalize(l+vec3(0.,0.,1.)))),12.);
      float edge=pow(f,3.);
      vec3 cool=vec3(.66,.72,.90);
      vec3 base=mix(vec3(.43,.46,.55),vec3(1.,.999,.986),d);
      vec3 color=base+gloss*.08+edge*.12*cool;
      float group=floor(part+.5);
      if(group==0.){
        // A second, coarser thread pass keeps the knit legible when minified.
        float fine=texture2D(weave,vec2(st.x*12.,st.y*10.)).r;
        float detail=texture2D(weave,vec2(st.x*6.,st.y*5.)).r;
        float knit=clamp(.52+1.22*(fine-.5)+.48*(detail-.5),0.,1.);
        vec3 cloth=mix(vec3(.335,.371,.443),vec3(.963,.963,.963),knit);
        color=cloth*(.46+.65*d+.11*gloss)+edge*cool*.15;
        color+=vec3(.044,.046,.055)*pow(max(0.,N.x),3.);
        color*=.96+.04*smoothstep(0.,.027,min(st.y,1.-st.y));
        vec2 badge=vec2((st.x-.5)*5.9+.5,(pos.y>.0?1.785:-1.18)-pos.y);
        badge.y=badge.y*1.86+(pos.y>.0?.26:.76);
        if(badge.x>=.0&&badge.x<=1.&&abs(badge.y-(pos.y>.0?.26:.76))<.218){
          vec4 decal=texture2D(marks,badge);
          color=mix(color,decal.rgb*(.69+.35*d),decal.a);
        }
      } else if(group==1.){
        color=base*.97+.08*gloss+.07*edge;
      } else if(group==2.){
        color=vec3(.24,.255,.31)+.6*base*base+gloss*.18+edge*.07;
      } else if(group==3.){
        color=vec3(.079,.088,.144)*(.7+.6*d)+.04*gloss;
      } else if(group==4.||group==5.){
        vec3 led=lightAt(st.x);
        float r=length(pos.xz);
        float str=group==4.?smoothstep(.19,1.,r):1.;
        color=group==4.?mix(vec3(.078,.099,.17),led,.12+.85*str)+gloss*.07:led*1.36+vec3(.17);
        color+=.16*led*pow(str,4.);if(activity<.01)color*=.49;
      } else if(group==6.||group==7.){
        // Ceramic lid, four recessed pickups and a spring-loaded key.
        vec2 m=pos.xz/.786;
        vec4 dial=texture2D(face,m*.5+.5);
        float r=length(m);
        color=vec3(.96,.962,.982)*(.935+.05*d)+.025*N.y+.024*pos.z-.049*pos.x;
        color=mix(color,dial.rgb,dial.a);
        float angle=atan(-m.x,m.y)/6.283185;
        angle=fract(angle+1.);
        if(group==7.){
          color+=vec3(-.055,-.043,.011)*(hover+push);
          color-=vec3(.10,.11,.065)*push;
          color+=.075*smoothstep(.1,.2,r);
        } else if(r>.495&&r<.704&&angle>.046&&angle<.954){
          float lit=(1.-smoothstep(.016,.037,abs(r-.604)))*step(angle,.047+.906*vol);
          color=mix(color,mix(vec3(.303,.298,.94),vec3(.067,.761,.862),angle),lit*(.54+.45*boost));
        }
      } else if(group==8.){
        color=vec3(.24,.255,.31)+gloss*.07;
      }
      gl_FragColor=vec4(color,1.);
    }`
  function textureCanvas(w,h,draw){
    const c=document.createElement('canvas');c.width=w;c.height=h
    draw(c.getContext('2d'))
    return c
  }
  function makeWeave(){
    return textureCanvas(512,512,c=>{
      c.fillStyle='#171717';c.fillRect(0,0,512,512)
      c.lineCap=c.lineJoin='round'
      for(let y=-32;y<=512;y+=32)for(let x=-32;x<=512;x+=32){
        for(const [dy,w,col] of [[5,16,'#303030'],[3,13,'#919191'],[0,10,'#e8e8e8'],[-2,3,'#fbfbfb']]){
          c.beginPath();c.moveTo(x-16,y+dy);c.quadraticCurveTo(x,y+33+dy,x+16,y+dy)
          c.lineWidth=w;c.strokeStyle=col;c.stroke()
        }
      }
    })
  }
  function makeMarks(){
    return textureCanvas(1024,512,c=>{
      c.textAlign='center';c.textBaseline='middle';c.lineJoin='round'
      function word(s,font,y,outline){
        c.font=font+' Arial, sans-serif';c.lineWidth=outline
        c.strokeStyle='#232632';c.fillStyle='#f5f6fe'
        c.strokeText(s,512,y);c.fillText(s,512,y)
      }
      word('∞ Infinity','500 103px',104,21)
      word('H A R M A N','600 40px',185,18)
      word('PHICOMM','bold 109px',389,27)
    })
  }
  function makeFace(){
    return textureCanvas(1024,1024,c=>{
      c.translate(512,512)
      for(let i=0;i<4;i++){
        c.rotate(Math.PI/2)
        c.fillStyle='#fafaff';c.beginPath();c.arc(291,293,11,0,TAU);c.fill()
        c.fillStyle='#27293a';c.beginPath();c.arc(291,291,9,0,TAU);c.fill()
      }
      c.strokeStyle='#95929b';c.lineCap='round'
      for(let i=0;i<5;i++){
        c.lineWidth=6+i*3.3;c.beginPath()
        c.arc(0,0,309,TAU*(.297+i*.181),TAU*(.467+i*.181));c.stroke()
      }
      c.lineWidth=5
      for(const [x,y,dx,dy] of [[-69,304,26,0],[43,304,26,0],[56,291,0,26]]){
        c.beginPath();c.moveTo(x,y);c.lineTo(x+dx,y+dy);c.stroke()
      }
      c.beginPath();c.moveTo(-19,297);c.lineTo(-9,297);c.lineTo(7,287);c.lineTo(7,321);c.lineTo(-9,311);c.lineTo(-19,311);c.closePath();c.stroke()
    })
  }
  // Each profile is [radius, height, angular height modulation]. The lower edge
  // of the fabric rises towards the listener over the tilted light cavity.
  function geometry(){
    const data=[],idx=[],steps=144
    function band(part,p,q,s=0,e=1){
      const base=data.length/9
      for(let i=0;i<=steps;i++){
        const u=i/steps, a=(u-.5)*TAU, x=Math.sin(a),z=Math.cos(a)
        const dr=q[0]-p[0], dh=q[1]-p[1]+((q[2]||0)-(p[2]||0))*z
        for(const v of [p,q]){
          const slope=-(v[2]||0)*x/Math.max(v[0],.001)
          data.push(v[0]*x,v[1]+(v[2]||0)*z,v[0]*z,dh*x+dr*slope*z,-dr,dh*z-dr*slope*x,u,v===p?s:e,part)
        }
        const j=base+i*2
        if(i<steps)idx.push(j,j+2,j+1,j+1,j+2,j+3)
      }
    }
    function profile(part,...pts){for(let i=1;i<pts.length;i++)band(part,pts[i-1],pts[i])}
    // Lower rubber foot, brushed plinth, luminous diffuser and throat.
    profile(3,[0,-2.196],[.68,-2.196],[.705,-2.205])
    profile(8,[.705,-2.205],[.917,-2.208],[.94,-2.194],[.941,-2.17])
    profile(2,[.928,-2.17],[.988,-2.166],[1,-2.151],[1,-2.079],[.995,-2.068],[.982,-2.06])
    profile(5,[.982,-2.06],[.973,-2.03])
    profile(4,[.973,-2.03],[.76,-2.021],[.60,-1.996],[.46,-1.948])
    profile(3,[.46,-1.948],[.36,-1.882],[.33,-1.741])
    profile(4,[.34,-1.86],[.785,-1.831,.154],[.966,-1.821,.169])
    profile(5,[.966,-1.821,.169],[.983,-1.806,.169])
    profile(2,[.983,-1.806,.169],[.993,-1.794,.169],[.993,-1.771,.169])
    // A sloped bevel at each end of the seamless knitted shell.
    profile(1,[.993,-1.771,.169],[.998,-1.752,.169])
    for(let i=0;i<16;i++){
      const point=r=>[.998-.210*r,-1.752+3.916*r,.169*(1-r)]
      band(0,point(i/16),point((i+1)/16),i/16,(i+1)/16)
    }
    profile(2,[.788,2.164],[.789,2.171],[.787,2.18],[.784,2.2],[.776,2.209],[.76,2.214])
    profile(6,[.76,2.214],[.159,2.214])
    profile(8,[.159,2.214],[.150,2.213],[.147,2.191],[0,2.191])
    profile(7,[.149,2.192],[.149,2.212],[.142,2.22],[0,2.22])
    return [new Float32Array(data),new Uint16Array(idx)]
  }
  function engine(canvas){
    const gl=canvas.getContext('webgl',{alpha:true,antialias:true,premultipliedAlpha:true,powerPreference:'low-power'})
    if(!gl)return null
    const program=gl.createProgram(),buffers=[],textures=[]
    function attach(type,src){
      const shader=gl.createShader(type);gl.shaderSource(shader,src);gl.compileShader(shader)
      if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS))throw new Error(gl.getShaderInfoLog(shader))
      gl.attachShader(program,shader);gl.deleteShader(shader)
    }
    attach(gl.VERTEX_SHADER,vertex);attach(gl.FRAGMENT_SHADER,fragment)
    gl.linkProgram(program)
    if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw new Error(gl.getProgramInfoLog(program))
    gl.useProgram(program);gl.enable(gl.DEPTH_TEST);gl.depthFunc(gl.LEQUAL)
    const [points,triangles]=geometry()
    function buffer(type,data){
      const buf=gl.createBuffer();buffers.push(buf);gl.bindBuffer(type,buf)
      gl.bufferData(type,data,gl.STATIC_DRAW)
    }
    buffer(gl.ARRAY_BUFFER,points);buffer(gl.ELEMENT_ARRAY_BUFFER,triangles)
    for(const [name,n,start] of [['point',3,0],['normal',3,3],['uv',2,6],['surface',1,8]]){
      const i=gl.getAttribLocation(program,name)
      gl.enableVertexAttribArray(i);gl.vertexAttribPointer(i,n,gl.FLOAT,false,36,start*4)
    }
    const loc={}
    for(const name of ['camera','viewport','a','b','t','vol','boost','hover','push','activity','level','night']){
      loc[name]=gl.getUniformLocation(program,name)
    }
    for(const [i,name,make] of [[0,'weave',makeWeave],[1,'marks',makeMarks],[2,'face',makeFace]]){
      const tex=gl.createTexture();textures.push(tex);gl.activeTexture(gl.TEXTURE0+i)
      gl.bindTexture(gl.TEXTURE_2D,tex)
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,make())
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR)
      gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.generateMipmap(gl.TEXTURE_2D)
      gl.uniform1i(gl.getUniformLocation(program,name),i)
    }
    return {
      draw({yaw,pitch,scale,w,h,offset,palette,values}){
        gl.viewport(0,0,canvas.width,canvas.height)
        gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT)
        gl.uniform4f(loc.camera,Math.sin(yaw),Math.cos(yaw),Math.sin(pitch),Math.cos(pitch))
        gl.uniform3f(loc.viewport,2*scale/w,2*scale/h,offset)
        gl.uniform3fv(loc.a,palette[0]);gl.uniform3fv(loc.b,palette[1])
        for(const [key,v] of Object.entries(values))gl.uniform1f(loc[key],v)
        gl.drawElements(gl.TRIANGLES,triangles.length,gl.UNSIGNED_SHORT,0)
      },
      dispose(){
        for(const tex of textures)gl.deleteTexture(tex)
        for(const buf of buffers)gl.deleteBuffer(buf)
        gl.deleteProgram(program)
      }
    }
  }


  const palettes={
    idle:[[.26,.19,1],[.09,.84,1]],
    offline:[[.25,.38,.68],[.61,.51,.93]],
    muted:[[.94,.19,.17],[1,.42,.18]],
    wake:[[.22,.38,1],[.05,1,.89]],
    listening:[[.08,.5,1],[.04,.94,.72]],
    thinking:[[.48,.23,.99],[1,.24,.69]],
    speaking:[[.16,.32,1],[.18,.87,1]],
    loading:[[.38,.29,.96],[.92,.42,.86]]
  }
  function mount(container,{onAction=()=>{},mode='simulator'}={}){
    const node=document.createElement('div')
    node.className='r1-orbit'
    const canvas=document.createElement('canvas'), ground=document.createElement('div'), hud=document.createElement('div')
    ground.className='r1-ground';hud.className='r1-hud';hud.setAttribute('aria-hidden','true')
    canvas.tabIndex=0;canvas.setAttribute('role','group')
    canvas.setAttribute('aria-label','R1 三维音箱。方向键旋转，Home 复位，加减键调音量，回车'+(mode==='overview'?'进入模拟器。':'操作中心键。'))
    node.append(ground,canvas,hud);container.append(node)
    let gl
    try {gl=engine(canvas)} catch(e){console.warn('R1 renderer unavailable:',e.message)}
    if(!gl){
      if(container.parentElement?.querySelector('.r1-angles'))container.parentElement.querySelector('.r1-angles').hidden=true
      node.innerHTML='<div class="r1-fallback"><img src="/console/speaker.svg" alt="此浏览器不支持三维预览"><div><button title="减小音量">−</button><button>中心键</button><button title="增大音量">＋</button></div></div>'
      node.querySelectorAll('button').forEach((b,i)=>{b.type='button';b.onclick=()=>onAction(['volume-down','action','volume-up'][i])})
      return {reset(){},top(){},dispose(){node.remove()},update(){}}
    }
    const motion=matchMedia('(prefers-reduced-motion: reduce)')
    const startYaw=-.16, startPitch=.44
    let w=1,h=1,offset=0,scale=1,yaw=startYaw,pitch=startPitch,goalYaw=yaw,goalPitch=pitch
    let drag=null,hover='',state='idle',muted=false,volume=null,level=0,live=true,show=true,lost=false
    let raf=0,last=0,actionAt=-1000,volAt=-3000,hudTimer=0,fly=0,prevPitch=-2
    const help=()=>mode==='overview'?'进入模拟器':container.getAttribute('aria-label')?.match(/中心键([^。]+)/)?.[1]||'中心键'
    function say(str){
      hud.textContent=str;hud.classList.add('r1-show')
      clearTimeout(hudTimer);hudTimer=setTimeout(()=>hud.classList.remove('r1-show'),1050)
    }
    function invalidate(){
      if(live&&show&&!lost&&!raf&&!document.hidden)raf=requestAnimationFrame(frame)
    }
    function layout(){
      const s=Math.abs(Math.sin(pitch)),c=Math.cos(pitch)
      const up=2.22*c+.79*s,down=2.21*c+s
      scale=Math.min(w*.435,h*.886/(up+down))
      offset=(up-down)*.5+.034
      ground.style.cssText='top:'+(h*.5+(2.20*c+offset)*scale)+'px;left:50%;width:'+3.03*scale+'px;height:'+Math.max(.41,2.92*s)*scale+'px;opacity:'+(clamp((pitch+.09)*5,0,1)*clamp((1.25-pitch)*2.1,0,1))
      prevPitch=pitch
    }
    function frame(now){
      raf=0
      if(!show||!live||lost||document.hidden)return
      const dt=Math.min(95,now-last),ease=motion.matches||drag?1:1-Math.exp(-dt/78)
      const spin=!!drag||Math.abs(yaw-goalYaw)+Math.abs(pitch-goalPitch)>.0006||Math.abs(fly)>.0001
      const pulse=now-actionAt<280||now-volAt<1400
      const animate=!motion.matches&&state!=='offline'
      if(!spin&&!pulse&&animate&&last>0&&now-last<(state==='idle'?80:32)){invalidate();return}
      last=now
      if(!drag&&Math.abs(fly)>.0001){
        goalYaw+=fly*dt;fly*=Math.exp(-dt/130)
      }
      yaw+=(goalYaw-yaw)*ease;pitch+=(goalPitch-pitch)*ease
      if(Math.abs(pitch-prevPitch)>.00001) layout()
      const kind=muted&&state!=='listening'&&state!=='wake'?'muted':state
      gl.draw({yaw,pitch,w,h,scale,offset,palette:palettes[kind]||palettes.idle,
        values:{t:motion.matches?2:now*.001,level,vol:(volume||0)*.01,
          activity:kind==='offline'?0:kind==='idle'?.43:1,boost:hover==='ring'?1:clamp(1-(now-volAt)/1270,0,1),
          hover:hover==='action'?1:0,push:drag?.hit==='action'&&!drag.moved?1:clamp(1-(now-actionAt)/220,0,1)}})
      if(spin||pulse||animate)invalidate()
    }
    function size(){
      w=Math.max(1,node.clientWidth);h=Math.max(1,node.clientHeight)
      const factor=clamp(Math.max(1.5,devicePixelRatio||1),1,2)
      canvas.width=Math.round(w*factor);canvas.height=Math.round(h*factor)
      layout();last=0;invalidate()
    }
    function pose(y,p){
      fly=0;goalYaw=y;goalPitch=clamp(p,-1.555,1.559)
      if(motion.matches){yaw=goalYaw;pitch=goalPitch;layout()}
      invalidate()
    }
    function reset(){pose(Math.round(yaw/TAU)*TAU+startYaw,startPitch)}
    function top(){pose(Math.round(yaw/TAU)*TAU,1.542)}
    function pick(e){
      const box=canvas.getBoundingClientRect()
      const x=((e.clientX-box.left)*w/box.width-w*.5)/scale
      const y=((e.clientY-box.top)*h/box.height-h*.5)/scale
      const sin=Math.sin(pitch)
      if(sin<.13)return {hit:'body'}
      const z=(y+2.214*Math.cos(pitch)-offset)/sin
      const r=Math.hypot(x,z)
      const angle=Math.atan2(-x,z)+yaw
      if(r<.287)return {hit:'action',angle}
      if(r<.655)return {hit:'ring',angle,x}
      return {hit:'body'}
    }
    function emit(action){
      if(action==='action')actionAt=performance.now()
      else volAt=performance.now()
      onAction(action)
      if(action!=='action'&&volume!=null)say('音量 '+volume+'%')
      invalidate()
    }
    function pointer(e){
      const hit=pick(e).hit
      if(hover===hit)return
      hover=hit
      canvas.style.cursor=hover==='body'?'grab':'pointer'
      canvas.title=hover==='body'?'拖动旋转 · 双击复位':hover==='ring'?'滑动顶环或点按左右两侧调节音量':help()
      invalidate()
    }
    canvas.addEventListener('pointerdown',e=>{
      if(drag||e.button!==0||e.isPrimary===false)return
      const hit=pick(e)
      canvas.setPointerCapture(e.pointerId)
      fly=0;goalYaw=yaw;goalPitch=pitch
      drag={...hit,id:e.pointerId,x0:e.clientX,y0:e.clientY,lastX:e.clientX,time:e.timeStamp,startY:yaw,startP:pitch,remainder:0,v:0}
      canvas.style.cursor=hit.hit==='body'?'grabbing':'pointer';invalidate()
    })
    canvas.addEventListener('pointermove',e=>{
      if(!drag)return pointer(e)
      if(drag.id!==e.pointerId)return
      const dx=e.clientX-drag.x0,dy=e.clientY-drag.y0
      if(!drag.moved&&Math.hypot(dx,dy)<4)return
      drag.moved=true
      if(drag.hit==='ring'){
        const {angle}=pick(e)
        if(angle===undefined)return
        const delta=angle-drag.angle
        drag.remainder+=Math.atan2(Math.sin(delta),Math.cos(delta))
        drag.angle=angle
        const step=TAU/20
        while(Math.abs(drag.remainder)>=step){
          const dir=Math.sign(drag.remainder)
          emit(dir>0?'volume-up':'volume-down')
          drag.remainder-=dir*step
        }
      }else{
        const factor=1.96/scale
        const v=(e.clientX-drag.lastX)*factor/Math.max(10,e.timeStamp-drag.time)
        drag.v=clamp(.5*drag.v+.5*v,-.008,.008)
        drag.lastX=e.clientX;drag.time=e.timeStamp
        pose(drag.startY+dx*factor,drag.startP+dy*1.16/scale)
        hover='body';canvas.style.cursor='grabbing'
      }
    })
    function end(e){
      if(!drag||e.pointerId!==drag.id)return
      const d=drag;drag=null
      if(e.type==='pointerup'){
        if(!d.moved){
          if(d.hit==='action')emit('action')
          else if(d.hit==='ring')emit(d.x>=0?'volume-up':'volume-down')
        }else if(d.hit!=='ring'&&!motion.matches&&e.timeStamp-d.time<65)fly=d.v
      }
      if(canvas.hasPointerCapture(e.pointerId))canvas.releasePointerCapture(e.pointerId)
      hover=''
      if(e.pointerType==='mouse')pointer(e)
      invalidate()
    }
    for(const event of ['pointerup','pointercancel','lostpointercapture'])canvas.addEventListener(event,end)
    canvas.addEventListener('pointerleave',()=>{hover='';invalidate()})
    canvas.addEventListener('dblclick',e=>{if(pick(e).hit==='body')reset()})
    canvas.addEventListener('keydown',e=>{
      if(e.metaKey||e.ctrlKey||e.altKey)return
      switch(e.key){
        case 'Home':reset();break
        case 'ArrowLeft':pose(goalYaw-.24,goalPitch);break
        case 'ArrowRight':pose(goalYaw+.24,goalPitch);break
        case 'ArrowUp':pose(goalYaw,goalPitch+.15);break
        case 'ArrowDown':pose(goalYaw,goalPitch-.15);break
        case '+':case '=':emit('volume-up');break
        case '-':case '_':emit('volume-down');break
        case 'Enter':case ' ':if(!e.repeat)emit('action');break
        default:return
      }
      e.preventDefault();e.stopPropagation()
    })
    canvas.addEventListener('webglcontextlost',e=>{e.preventDefault();lost=true})
    canvas.addEventListener('webglcontextrestored',()=>{if(live){gl=engine(canvas);lost=false;size()}})
    const ro=new ResizeObserver(size);ro.observe(node)
    const io=new IntersectionObserver(([s])=>{show=s.isIntersecting;invalidate()});io.observe(node)
    document.addEventListener('visibilitychange',invalidate);motion.addEventListener?.('change',invalidate)
    size()
    return {reset,top,
      update(v={}){
        if(v.state)state=v.state
        if(Number.isFinite(v.level))level=clamp(v.level,0,1)
        if(typeof v.muted==='boolean')muted=v.muted
        if(Number.isFinite(v.volume)&&volume!==v.volume){
          if(volume!=null)volAt=performance.now()
          volume=clamp(Math.round(v.volume),0,100)
        }
        invalidate()
      },
      dispose(){
        live=false;cancelAnimationFrame(raf);clearTimeout(hudTimer);ro.disconnect();io.disconnect()
        document.removeEventListener('visibilitychange',invalidate)
        motion.removeEventListener?.('change',invalidate)
        gl?.dispose();node.remove()
      }
    }
  }
  return {mount}
})()

