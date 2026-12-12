// The input mixes down to mono via the explicit channelCount on the node.
// Batch frames so the UI doesn't receive hundreds of messages per second.
class R1Capture extends AudioWorkletProcessor {
  constructor() {
    super()
    this.buffer=new Float32Array(2048)
    this.used=0
    this.port.onmessage=()=>{
      this.port.postMessage(this.buffer.slice(0,this.used))
      this.port.postMessage(null)
    }
  }
  process(inputs) {
    const samples=inputs[0]?.[0]
    if(!samples) return true
    let offset=0
    while(offset<samples.length) {
      const n=Math.min(this.buffer.length-this.used,samples.length-offset)
      this.buffer.set(samples.subarray(offset,offset+n),this.used)
      offset+=n
      this.used+=n
      if(this.used===this.buffer.length) {
        this.port.postMessage(this.buffer)
        this.used=0
      }
    }
    return true // Outputs stay silent; never monitor the mic through the speakers.
  }
}
registerProcessor('r1-capture',R1Capture)
