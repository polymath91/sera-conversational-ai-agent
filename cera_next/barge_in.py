import math
import numpy as np

class BargeInDetector:
    """Detect sustained near-end speech in echo-cleaned 16-bit mono PCM."""
    def __init__(self,rate=16000,onset_ms=180,minimum_rms=180.0):
        self.rate=rate
        self.onset_ms=onset_ms
        self.minimum_rms=minimum_rms
        self.noise_floor=60.0
        self._speech_ms=0.0
        self._latched=False
        self.last_rms=0.0
        self.last_threshold=minimum_rms

    def reset(self):
        self._speech_ms=0.0
        self._latched=False

    def observe(self,pcm,*,playing,aec_ready):
        if not pcm or len(pcm)%2: return False
        samples=np.frombuffer(pcm,dtype=np.int16).astype(np.float32)
        samples-=float(samples.mean())
        rms=float(np.sqrt(np.mean(samples*samples)))
        self.last_rms=rms
        duration_ms=len(samples)*1000.0/self.rate
        threshold=max(self.minimum_rms,self.noise_floor*3.5)
        self.last_threshold=threshold
        if not playing:
            self.reset()
            if rms<threshold: self.noise_floor=max(15.0,0.97*self.noise_floor+0.03*rms)
            return False
        if not aec_ready:
            self.reset()
            return False
        if self._latched: return False
        crossings=float(np.count_nonzero(np.signbit(samples[1:])!=np.signbit(samples[:-1])))/max(1,len(samples)-1)
        speech_like=rms>=threshold and 0.008<=crossings<=0.42
        if speech_like:
            self._speech_ms+=duration_ms
        else:
            self._speech_ms=max(0.0,self._speech_ms-2.0*duration_ms)
        if self._speech_ms>=self.onset_ms:
            self._latched=True
            return True
        return False
