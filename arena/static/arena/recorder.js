function wav(chunks, rate) {
  const count = chunks.reduce((n, c) => n + c.length, 0),
    pcm = new Float32Array(count);
  let offset = 0;
  for (const chunk of chunks) {
    pcm.set(chunk, offset);
    offset += chunk.length;
  }
  const outputRate = Math.min(rate, 16000),
    samples = Math.floor((count * outputRate) / rate);
  const bytes = new ArrayBuffer(44 + samples * 2),
    v = new DataView(bytes);
  const letters = (off, s) => [...s].forEach((c, i) => v.setUint8(off + i, c.charCodeAt(0)));
  letters(0, 'RIFF');
  v.setUint32(4, 36 + samples * 2, true);
  letters(8, 'WAVE');
  letters(12, 'fmt ');
  v.setUint32(16, 16, true);
  v.setUint16(20, 1, true);
  v.setUint16(22, 1, true);
  v.setUint32(24, outputRate, true);
  v.setUint32(28, outputRate * 2, true);
  v.setUint16(32, 2, true);
  v.setUint16(34, 16, true);
  letters(36, 'data');
  v.setUint32(40, samples * 2, true);
  for (let i = 0; i < samples; i++) {
    const begin = Math.floor((i * rate) / outputRate),
      end = Math.floor(((i + 1) * rate) / outputRate);
    let sum = 0;
    for (let j = begin; j < end; j++) sum += pcm[j];
    v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, sum / (end - begin))) * 32767, true);
  }
  return new Blob([bytes], { type: 'audio/wav' });
}
export class Recorder {
  constructor() {
    this.recording = false;
    this.disposed = false;
  }
  async prepare() {
    if (this.stream?.active) return;
    if (!navigator.mediaDevices?.getUserMedia)
      throw Error('Microphone access requires HTTPS or localhost.');
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true }
      });
      if (this.disposed) {
        stream.getTracks().forEach((t) => t.stop());
        throw Error('Recording closed.');
      }
      this.stream = stream;
    } catch (err) {
      throw Error(
        err.name === 'NotAllowedError'
          ? 'Allow microphone access in your browser, then try again.'
          : err.name === 'Error'
            ? err.message
            : 'Microphone unavailable. Check your device and try again.'
      );
    }
  }
  async start() {
    if (this.disposed) return;
    if (!navigator.mediaDevices?.getUserMedia)
      throw Error('Microphone access requires HTTPS or localhost.');
    this.ctx ??= new AudioContext();
    // Resume within the Speak gesture so mobile autoplay policies allow capture.
    await Promise.all([this.ctx.resume(), this.prepare()]);
    if (this.disposed) return;
    if (!this.workletLoaded) {
      await this.ctx.audioWorklet.addModule('/static/arena/pcm.js');
      if (this.disposed) return;
      this.workletLoaded = true;
    }
    if (!this.source || this.sourceStream !== this.stream) {
      this.source?.disconnect();
      this.source = this.ctx.createMediaStreamSource(this.stream);
      this.sourceStream = this.stream;
    }
    this.node = new AudioWorkletNode(this.ctx, 'arena-pcm');
    this.chunks = [];
    this.node.port.onmessage = (e) => {
      if (e.data) this.chunks.push(e.data);
      else this.flushed?.();
    };
    this.source.connect(this.node);
    this.node.connect(this.ctx.destination);
    this.recording = true;
  }
  async stop() {
    if (!this.recording) throw Error('No recording is active.');
    this.recording = false;
    const node = this.node;
    this.node = null;
    await new Promise((resolve) => {
      this.flushed = resolve;
      node.port.postMessage('stop');
      setTimeout(resolve, 250);
    });
    this.flushed = null;
    node.port.onmessage = null;
    node.disconnect();
    this.source?.disconnect();
    const audio = wav(this.chunks, this.ctx.sampleRate);
    this.chunks = [];
    return audio;
  }
  cancel() {
    if (!this.recording) return;
    this.recording = false;
    this.flushed = null;
    const node = this.node;
    this.node = null;
    if (node) {
      node.port.onmessage = null;
      node.port.postMessage('stop');
      node.disconnect();
    }
    this.source?.disconnect();
    this.chunks = [];
  }
  release() {
    this.disposed = true;
    this.cancel();
    this.node?.disconnect();
    this.node = null;
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
    this.source?.disconnect();
    this.source = null;
    this.sourceStream = null;
    if (this.ctx && this.ctx.state !== 'closed') this.ctx.close().catch(() => {});
  }
}
