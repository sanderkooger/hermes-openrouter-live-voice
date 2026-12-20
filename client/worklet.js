// Mic capture processor: mono float32 at the AudioContext rate -> PCM16 @ 24 kHz chunks.
// Runs on the audio thread. Posts transferable ArrayBuffers (Int16, little endian).
const TARGET_RATE = 24000;
const CHUNK_SAMPLES = 960; // 40 ms

class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.out = new Int16Array(CHUNK_SAMPLES);
    this.outLen = 0;
    // Downsampling state (input rate >= 24 kHz): average all input samples that fall
    // into one output sample period. The averaging doubles as a cheap low-pass filter.
    this.phase = 0;
    this.acc = 0;
    this.count = 0;
    // Upsampling state (input rate < 24 kHz, rare): linear interpolation.
    this.prev = 0;
    this.pos = 0;
  }

  push(sample) {
    const s = Math.max(-1, Math.min(1, sample));
    this.out[this.outLen++] = s < 0 ? s * 0x8000 : s * 0x7fff;
    if (this.outLen === CHUNK_SAMPLES) {
      const buf = this.out.buffer;
      this.port.postMessage(buf, [buf]);
      this.out = new Int16Array(CHUNK_SAMPLES);
      this.outLen = 0;
    }
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0 || !input[0]) return true;
    const ch = input[0];
    const inRate = sampleRate; // AudioWorkletGlobalScope global

    if (inRate >= TARGET_RATE) {
      for (let i = 0; i < ch.length; i++) {
        this.acc += ch[i];
        this.count++;
        this.phase += TARGET_RATE;
        if (this.phase >= inRate) {
          this.phase -= inRate;
          this.push(this.acc / this.count);
          this.acc = 0;
          this.count = 0;
        }
      }
    } else {
      const step = inRate / TARGET_RATE; // input samples per output sample (< 1)
      for (let i = 0; i < ch.length; i++) {
        const cur = ch[i];
        while (this.pos < 1) {
          this.push(this.prev + (cur - this.prev) * this.pos);
          this.pos += step;
        }
        this.pos -= 1;
        this.prev = cur;
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCaptureProcessor);
