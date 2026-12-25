const token=new URLSearchParams(location.search).get('token')||'';
const $=id=>document.getElementById(id);
const url=p=>p+(p.includes('?')?'&':'?')+'token='+encodeURIComponent(token);
const wsUrl=p=>(location.protocol==='https:'?'wss://':'ws://')+location.host+url(p);
$('avatar').href=url('/avatar');
let loaded=false,current=null,micStream=null,audioContext=null,inputSocket=null,micNode=null;
let mute=false,localError='',lastPlayback='',pendingCount=0,captureGeneration=0,nativeBoundCall='';
let binding=false,hotkey='F8',held=null,finishing=false,flushWaiter=null;
const phase={listening:'等待讲话',receiving:'正在收音和识别',recognizing:'正在识别',responding:'角色正在回应',closed:'通话已结束'};
const labels={completed:'播放完成',interrupted:'已打断',failed:'播放失败'};
const displayKey=value=>value.replace(/Key|Digit/g,'').replace('Space','空格').replace('Meta','Win');
function options(select,rows,selected){select.textContent='';for(const row of rows){const o=document.createElement('option');o.value=row.id;o.textContent=row.name;select.appendChild(o)}select.value=String(selected??'');}
function updateChoices(){
 const browser=$('input').value==='browser';
 $('scope').querySelector('[value="global"]').disabled=browser;
 if(browser&&$('scope').value==='global')$('scope').value='page';
 $('bind').textContent=binding?'请按下快捷键（Esc 取消）':displayKey(hotkey)+' · 点击绑定';
 $('capture-help').textContent=$('mode').value==='auto'?'自动检测讲话和静音断句。':
   ($('scope').value==='global'?'本机全局快捷键可在游戏中使用，只在通话期间生效；按键仍会传给游戏。':'页面快捷键只在本页获得焦点时有效；切走页面会取消未提交讲话。');
}
function active(){return current&&!current.closed;}
function ready(){return active()&&!mute&&current.mode==='push_to_talk'&&inputSocket?.readyState===WebSocket.OPEN;}
function controls(){
 const busy=pendingCount>0||!loaded, ongoing=active();
 for(const id of ['person','input','mic','output','speaker','provider','mode','scope','bind','save','start','test'])$(id).disabled=!!ongoing||busy;
 $('stop').disabled=!ongoing&&pendingCount===0;$('mute').disabled=!ongoing;
 $('ptt').hidden=(ongoing?current.mode:$('mode').value)!=='push_to_talk';
 $('ptt').disabled=!ready()||finishing;
 $('ptt').classList.toggle('recording',!!held||!!current?.ptt_pressed);
 $('ptt').textContent=held||current?.ptt_pressed?'正在收音 · 松开提交':finishing?'正在提交…':'按住说话 · '+displayKey(ongoing?current.hotkey:hotkey);
 $('mute').textContent=mute?'恢复麦克风':'静音麦克风';
}
async function refresh(){
 const response=await fetch(url('/api/voice/status'));if(!response.ok)throw Error('无法读取语音状态，请检查登录或 Token');
 const data=await response.json();current=data.call;
 if(!loaded){const cfg=data.config;
   options($('person'),data.people.map(p=>({id:p.user_id,name:p.label||p.name})),data.default_user);
   options($('mic'),[{id:'',name:'系统默认输入'},...data.devices.filter(d=>d.inputs>0).map(d=>({id:d.id,name:d.name}))],cfg.input.device);
   options($('speaker'),[{id:'',name:'系统默认输出'},...data.devices.filter(d=>d.outputs>0).map(d=>({id:d.id,name:d.name}))],cfg.playback.device);
   $('input').value=cfg.input.backend;$('output').value=cfg.playback.backend;$('provider').value=cfg.asr.provider;
   $('mode').value=cfg.input.mode;$('scope').value=cfg.input.hotkey_scope;hotkey=cfg.input.hotkey;loaded=true;updateChoices();
 }
 mute=!!current?.muted;
 const waiting=active()&&current.mode==='push_to_talk'&&current.phase==='listening'?'等待按键':phase[current?.phase];
 $('status').textContent=(active()?waiting||current.phase:'未在通话')+' · '+(data.speech.backend==='avatar'?'avatar '+(data.speech.avatar_ready?'可播放':data.speech.avatar_connected?'已连接，等待播放就绪':'未连接'):'本机输出设备'+(data.speech.output_available?'可用':'不可用'))+' · '+((active()?current.provider:data.config.asr.provider)==='vosk'?'本地 Vosk':'火山识别');
 $('error').textContent=[localError,current?.error||'',!data.devices.length&&data.device_error?'本机设备：'+data.device_error:''].filter(Boolean).join('\n');
 $('playback-result').textContent=lastPlayback;
 $('partial').textContent=active()&&current.partial?'识别中：'+current.partial:'';
 $('interrupt').disabled=!active()&&!data.speech.current;
 $('history').textContent='';for(const event of current?.history||[]){
   if(!['recognized','asr_error','capture_error','dialogue_error','speech_result','closed'].includes(event.kind))continue;
   const row=document.createElement('div');row.className='event';const at=document.createElement('div');at.className='at';at.textContent=event.at;row.appendChild(at);
   const spoken=event.kind==='speech_result'?'角色：'+(event.played_text||'（没有确认播放的文字）')+' · '+(labels[event.status]||event.status)+'，'+event.playback_seconds.toFixed(2)+' 秒':null;
   row.appendChild(document.createTextNode(spoken||event.text||event.message||event.reason||event.kind));$('history').appendChild(row);
 }
 if(!active()&&(micStream||inputSocket))await stopInput();
 if(active()&&current.input==='native'&&!inputSocket&&nativeBoundCall!==current.id){nativeBoundCall=current.id;connectInput(current).catch(reportError);}
 controls();
}
function reportError(error){localError=error.message||String(error);$('error').textContent=localError;}
async function action(op,extra={}){
 const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),45000);
 try{const r=await fetch(url('/api/voice/action'),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({op,...extra}),signal:controller.signal});
   const data=await r.json();if(!r.ok)throw Error(data.error||'操作失败');return data;
 }finally{clearTimeout(timer);}
}
function device(id){return $(id).value===''?null:Number($(id).value);}
async function configure(){await action('configure',{user_id:$('person').value,input:$('input').value,input_device:device('mic'),playback:$('output').value,output_device:device('speaker'),provider:$('provider').value,mode:$('mode').value,hotkey,hotkey_scope:$('scope').value});}
async function connectInput(call){
 const socket=new WebSocket(wsUrl('/api/voice/microphone?call='+encodeURIComponent(call.id)));inputSocket=socket;
 await new Promise((resolve,reject)=>{const timer=setTimeout(()=>{socket.close();reject(Error('收音控制连接超时'));},10000);const fail=()=>{clearTimeout(timer);reject(Error('收音控制连接失败，可能已有其他页面正在连接'));};socket.onopen=()=>{clearTimeout(timer);resolve();};socket.onerror=fail;socket.onclose=fail;});
 socket.onmessage=event=>{let message;try{message=JSON.parse(event.data)}catch{return;}
   if(message.type==='ptt'&&!message.accepted&&held?.id===message.utterance_id){endPTT(true).catch(reportError);reportError(Error('本次收音未获接受，请检查静音或其他收音操作'));}
 };
 socket.onclose=()=>{if(inputSocket!==socket)return;inputSocket=null;endPTT(true).catch(reportError);reportError(Error('收音控制连接断开，请结束后重新开始通话'));stopInput();};
 controls();return socket;
}
async function startBrowser(call){
 const generation=++captureGeneration;
 await connectInput(call);
 const context=new AudioContext();audioContext=context;await context.audioWorklet.addModule(url('/api/voice/worklet'));
 if(generation!==captureGeneration)throw Error('本次收音已经取消');
 const capture=navigator.mediaDevices.getUserMedia({audio:{echoCancellation:true,noiseSuppression:true,autoGainControl:true}});
 let expired=false,timer,captured;
 try{captured=await Promise.race([capture,new Promise((_,reject)=>{timer=setTimeout(()=>{expired=true;reject(Error('等待麦克风授权超时'));},30000);})]);}
 finally{clearTimeout(timer);capture.then(stream=>{if(expired)stream.getTracks().forEach(track=>track.stop());}).catch(()=>{});}
 if(generation!==captureGeneration){captured.getTracks().forEach(track=>track.stop());throw Error('本次收音已经取消');}
 micStream=captured;
 const source=context.createMediaStreamSource(captured),node=new AudioWorkletNode(context,'voice-pcm');micNode=node;
 node.port.postMessage({type:'mode',mode:call.mode});
 node.port.onmessage=event=>{
   if(generation!==captureGeneration)return;
   const message=event.data;
   if(message?.type==='flushed'){if(flushWaiter?.id===message.id)flushWaiter.resolve();return;}
   if(inputSocket?.readyState!==WebSocket.OPEN||mute)return;
   if(call.mode==='auto'){inputSocket.send(message);return;}
   // 只接受当前按住段，旧 worklet 回调不能把前一句尾部送入下一句。
   if(message?.type==='audio'&&message.id===held?.id)inputSocket.send(message.pcm);
 };
 const silent=context.createGain();silent.gain.value=0;source.connect(node);node.connect(silent);silent.connect(context.destination);
 await context.resume();
}
function beginPTT(origin,code=''){
 if(!ready()||held||finishing)return;
 if(current.input==='browser'&&!micNode)return;
 const id=crypto.randomUUID();held={id,origin,code};
 inputSocket.send(JSON.stringify({type:'ptt',action:'begin',utterance_id:id}));
 micNode?.port.postMessage({type:'begin',id});controls();
}
async function endPTT(cancel=false){
 if(!held)return;
 if(finishing){if(cancel){inputSocket?.readyState===WebSocket.OPEN&&inputSocket.send(JSON.stringify({type:'ptt',action:'cancel',utterance_id:held.id}));micNode?.port.postMessage({type:'cancel',id:held.id});held=null;flushWaiter?.resolve();}return;}
 const item=held;finishing=true;controls();
 try{
   if(current?.input==='browser'&&micNode&&!cancel){
     let timer;
     try{await new Promise((resolve,reject)=>{flushWaiter={id:item.id,resolve};timer=setTimeout(()=>reject(Error('音频尾部提交超时，本段已取消')),1000);micNode.port.postMessage({type:'end',id:item.id});});}
     catch(error){cancel=true;reportError(error);}finally{clearTimeout(timer);flushWaiter=null;}
   }else micNode?.port.postMessage({type:'cancel',id:item.id});
   if(inputSocket?.readyState===WebSocket.OPEN)inputSocket.send(JSON.stringify({type:'ptt',action:cancel||!held?'cancel':'end',utterance_id:item.id}));
 }finally{if(held?.id===item.id)held=null;finishing=false;controls();}
}
async function stopInput(){
 await endPTT(true);captureGeneration++;
 const socket=inputSocket;inputSocket=null;socket?.close();
 micStream?.getTracks().forEach(track=>track.stop());micStream=null;micNode?.disconnect();micNode=null;
 const context=audioContext;audioContext=null;if(context)await context.close();
}
async function run(fn){pendingCount++;binding=false;localError='';controls();try{await fn();}catch(error){reportError(error);}finally{pendingCount--;await refresh().catch(reportError);}}
$('save').onclick=()=>run(configure);
$('start').onclick=()=>run(async()=>{
 await configure();const result=await action('start',{user_id:$('person').value,input:$('input').value,device:device('mic')});current=result.call;
 try{if(current.input==='browser')await startBrowser(current);else{nativeBoundCall=current.id;await connectInput(current);}}
 catch(error){await action('stop',{call_id:result.call.id});await stopInput();throw error;}
});
$('stop').onclick=()=>run(async()=>{await stopInput();await action('stop');});
$('mute').onclick=()=>run(async()=>{await endPTT(true);await action('mute',{muted:!mute});});
$('interrupt').onclick=()=>run(()=>action('interrupt'));
$('test').onclick=()=>run(async()=>{lastPlayback='正在测试播放…';$('playback-result').textContent=lastPlayback;await configure();const result=await action('test');lastPlayback='测试结果：'+(labels[result.status]||result.status)+'，播放 '+result.playback_seconds.toFixed(2)+' 秒';if(result.status!=='completed')throw Error(result.reason||result.status);});
$('bind').onclick=()=>{binding=!binding;updateChoices();};
for(const id of ['input','mode','scope'])$(id).onchange=()=>{updateChoices();controls();};
function keyBinding(event){const modifiers=[];if(event.ctrlKey)modifiers.push('Ctrl');if(event.altKey)modifiers.push('Alt');if(event.shiftKey)modifiers.push('Shift');if(event.metaKey)modifiers.push('Meta');return [...modifiers,event.code].join('+');}
document.addEventListener('keydown',event=>{
 if(event.isComposing||event.repeat)return;
 if(binding){event.preventDefault();if(event.code==='Escape')binding=false;else if(/^(Key[A-Z]|Digit[0-9]|F([1-9]|1[0-9]|2[0-4])|Space)$/.test(event.code)){hotkey=keyBinding(event);binding=false;}updateChoices();return;}
 if(!active()||current.hotkey_scope!=='page'||/^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)||event.target.isContentEditable)return;
 if(keyBinding(event)===current.hotkey){event.preventDefault();beginPTT('key',event.code);}
});
document.addEventListener('keyup',event=>{if(held?.origin==='key'&&event.code===held.code){event.preventDefault();endPTT().catch(reportError);}});
$('ptt').addEventListener('pointerdown',event=>{if(event.button!==0)return;event.preventDefault();$('ptt').setPointerCapture(event.pointerId);beginPTT('pointer');});
$('ptt').addEventListener('pointerup',()=>{if(held?.origin==='pointer')endPTT().catch(reportError);});
for(const type of ['pointercancel','lostpointercapture'])$('ptt').addEventListener(type,()=>{if(held?.origin==='pointer'&&!finishing)endPTT(true).catch(reportError);});
window.addEventListener('blur',()=>endPTT(true).catch(reportError));
document.addEventListener('visibilitychange',()=>{if(document.hidden)endPTT(true).catch(reportError);});
window.addEventListener('beforeunload',()=>{if(held&&inputSocket?.readyState===WebSocket.OPEN)inputSocket.send(JSON.stringify({type:'ptt',action:'cancel',utterance_id:held.id}));micStream?.getTracks().forEach(track=>track.stop());inputSocket?.close();});
updateChoices();controls();$('interrupt').disabled=true;refresh().catch(reportError);setInterval(()=>refresh().catch(reportError),1500);
