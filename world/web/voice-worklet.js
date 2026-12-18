// 连续重采样到 16k PCM16，20ms 一帧；不把麦克风音频回放到扬声器。
class VoicePCM extends AudioWorkletProcessor {
  constructor(){
    super();this.source=[];this.offset=0;this.output=[];this.mode='auto';this.id=null;
    this.port.onmessage=event=>{
      const command=event.data;
      if(command.type==='mode'){this.mode=command.mode;this.reset();this.id=null;}
      if(command.type==='begin'){this.reset();this.id=command.id;}
      if((command.type==='end'||command.type==='cancel')&&command.id===this.id){
        if(command.type==='end'&&this.output.length)this.emit();
        this.port.postMessage({type:'flushed',id:this.id});this.id=null;this.reset();
      }
    };
  }
  reset(){this.source=[];this.offset=0;this.output=[];}
  emit(){const pcm=new Int16Array(this.output);this.port.postMessage(this.mode==='auto'?pcm.buffer:{type:'audio',id:this.id,pcm:pcm.buffer},[pcm.buffer]);this.output=[];}
  process(inputs){
    if(this.mode==='push_to_talk'&&!this.id)return true;
    const input=inputs[0]?.[0];if(!input?.length)return true;
    for(const value of input)this.source.push(value);
    const step=sampleRate/16000;
    while(this.offset+1<this.source.length){
      const at=Math.floor(this.offset),part=this.offset-at;
      const value=this.source[at]*(1-part)+this.source[at+1]*part;
      this.output.push(Math.round(Math.max(-1,Math.min(1,value))*32767));this.offset+=step;
      if(this.output.length===320)this.emit();
    }
    // 跨块的插值可能越过末尾；只移除实际存在的样本，保留时间偏移以免 44.1k 漂移。
    const used=Math.min(Math.floor(this.offset),this.source.length-1);this.source.splice(0,used);this.offset-=used;return true;
  }
}
registerProcessor('voice-pcm',VoicePCM);
