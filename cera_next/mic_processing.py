import numpy as np

class MicrophoneConditioner:
    """Adaptive post-AEC conditioning; never gates or truncates utterances."""
    def __init__(self,target_rms=2400.0,max_gain=3.0):
        self.target_rms=float(target_rms)
        self.max_gain=float(max_gain)
        self.noise_floor=60.0
        self.gain=1.0
        self.input_rms=0.0
        self.output_rms=0.0
        self.peak=0.0
        self.frames=0
        self.samples=0
        self.speech_like=False

    def process(self,pcm):
        if not pcm or len(pcm)%2: return pcm
        x=np.frombuffer(pcm,dtype=np.int16).astype(np.float32)
        x-=float(x.mean())
        rms=float(np.sqrt(np.mean(x*x)))
        peak=float(np.max(np.abs(x)))
        self.input_rms=rms
        self.peak=peak
        threshold=max(100.0,self.noise_floor*2.8)
        crossings=float(np.count_nonzero(np.signbit(x[1:])!=np.signbit(x[:-1])))/max(1,len(x)-1)
        self.speech_like=rms>=threshold and 0.008<=crossings<=0.42
        if rms<threshold:
            self.noise_floor=max(10.0,0.98*self.noise_floor+0.02*rms)
        if self.speech_like:
            desired=min(self.max_gain,max(0.35,self.target_rms/max(rms,1.0)))
            alpha=0.3 if desired<self.gain else 0.06
            self.gain+=alpha*(desired-self.gain)
        else:
            self.gain+=0.03*(1.0-self.gain)
        # Do not boost quiet noise or erase pauses and soft consonants.
        gain=self.gain if self.speech_like else min(1.0,self.gain)
        if rms<self.noise_floor*1.3: gain*=0.75
        gain=min(gain,30000.0/max(peak,1.0))
        y=np.clip(x*gain,-32768,32767).astype(np.int16)
        self.output_rms=float(np.sqrt(np.mean(y.astype(np.float32)**2)))
        self.frames+=1
        self.samples+=len(y)
        return y.tobytes()

    def diagnostics(self):
        return dict(input_rms=round(self.input_rms,1),output_rms=round(self.output_rms,1),peak=round(self.peak,1),noise_floor=round(self.noise_floor,1),gain=round(self.gain,3),speech_like=self.speech_like,processed_frames=self.frames,processed_seconds=round(self.samples/16000.0,3))
