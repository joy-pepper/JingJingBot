// 使用实际浏览器处理器源码验证音频长度和波形，不启动麦克风。
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const path = require('path');
const source = fs.readFileSync(path.join(__dirname, '../world/web/voice-worklet.js'), 'utf8');
for (const rate of [16000, 44100, 48000, 96000]) {
  let PCM, frames = [];
  class Processor {
    constructor() { this.port = { postMessage: buffer => frames.push(new Int16Array(buffer)) }; }
  }
  vm.runInNewContext(source, {
    AudioWorkletProcessor: Processor, sampleRate: rate,
    registerProcessor: (_, type) => PCM = type, Int16Array, Math
  });
  const pcm = new PCM();
  pcm.process([[new Float32Array(0)]]);
  for (let start = 0; start < rate * 3; start += 128) {
    const block = new Float32Array(Math.min(128, rate * 3 - start));
    for (let i = 0; i < block.length; i++) block[i] = .5 * Math.sin(2 * Math.PI * 440 * (start + i) / rate);
    pcm.process([[block]]);
  }
  const count = frames.length * 320 + pcm.output.length;
  assert(Math.abs(count - 48000) <= 1, `rate ${rate}: ${count}`);
  assert(frames.every(frame => frame.length === 320));
  const output = frames.flatMap(frame => Array.from(frame));
  let maximumError = 0;
  for (let i = 0; i < output.length; i++) {
    const expected = .5 * 32767 * Math.sin(2 * Math.PI * 440 * i / 16000);
    maximumError = Math.max(maximumError, Math.abs(output[i] - expected));
  }
  // 线性插值允许小于 0.1% 峰值的误差；跨块错位则会产生远大于该值的偏差。
  assert(maximumError < 12, `rate ${rate}: waveform error ${maximumError}`);
}
console.log('Worklet resampling OK: 16k / 44.1k / 48k / 96k');

// 按住模式：未按下不产生输出，松开先交付尾部再确认 flush，取消不泄露残留采样。
let PCM, messages=[];
class Processor {constructor(){this.port={postMessage:value=>messages.push(value)};}}
vm.runInNewContext(source,{AudioWorkletProcessor:Processor,sampleRate:16000,registerProcessor:(_,type)=>PCM=type,Int16Array,Math});
const pcm=new PCM(),command=data=>pcm.port.onmessage({data});
command({type:'mode',mode:'push_to_talk'});
pcm.process([[new Float32Array(500).fill(.5)]]);
assert.equal(messages.length,0);
command({type:'begin',id:'one'});
pcm.process([[new Float32Array(500).fill(.5)]]);
command({type:'end',id:'one'});
assert.deepEqual(messages.map(row=>row.type),['audio','audio','flushed']);
assert(messages.slice(0,2).every(row=>row.id==='one'));
assert.equal(messages[0].pcm.byteLength,640);
assert.equal(messages[1].pcm.byteLength,358);
messages=[];
command({type:'begin',id:'cancelled'});
pcm.process([[new Float32Array(100).fill(.9)]]);
command({type:'cancel',id:'cancelled'});
command({type:'begin',id:'two'});
pcm.process([[new Float32Array(100).fill(.1)]]);
command({type:'end',id:'two'});
assert.deepEqual(messages.map(row=>row.type),['flushed','audio','flushed']);
assert.equal(messages[1].id,'two');
assert(new Int16Array(messages[1].pcm).every(value=>value<4000));
console.log('Worklet push-to-talk gating and final-frame order OK');
