class Capture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.active = true;
    this.port.onmessage = () => {
      this.active = false;
      this.port.postMessage(null);
    };
  }
  process(inputs) {
    const channel = inputs[0]?.[0];
    if (this.active && channel?.length) this.port.postMessage(channel.slice());
    return this.active;
  }
}
registerProcessor('arena-pcm', Capture);
