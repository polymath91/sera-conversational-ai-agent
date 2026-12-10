import threading,time
from collections import OrderedDict,deque

class ExecutionGuard:
    def __init__(self,capacity=8,media_interval=0.35,clock=time.monotonic):
        self.capacity=capacity
        self.media_interval=media_interval
        self.clock=clock
        self.lock=threading.Lock()
        self.active={}
        self.completed=OrderedDict()
        self.last_media=OrderedDict()
        self.generation=0
        self.stopped=False

    def admit(self,identity,fingerprint,media_key=None):
        with self.lock:
            if self.stopped: return None,'stopped'
            if identity is not None and identity in self.completed: return None,'duplicate'
            if identity is not None and any(row[0]==identity for row in self.active.values()): return None,'in_flight'
            if len(self.active)>=self.capacity: return None,'busy'
            now=self.clock()
            if media_key is not None:
                if any(row[4]==media_key for row in self.active.values()): return None,'media_busy'
                if now-self.last_media.get(media_key,float('-inf'))<self.media_interval: return None,'media_rate'
                self.last_media[media_key]=now
                while len(self.last_media)>128: self.last_media.popitem(last=False)
            ticket=object()
            self.active[ticket]=(identity,fingerprint,now,self.generation,media_key)
            return ticket,None

    def valid(self,ticket):
        with self.lock:
            row=self.active.get(ticket)
            return bool(row is not None and not self.stopped and row[3]==self.generation)

    def finish(self,ticket,remember=True):
        with self.lock:
            row=self.active.pop(ticket,None)
            if row is not None and remember and row[0] is not None:
                self.completed[row[0]]=row[1]
                while len(self.completed)>512: self.completed.popitem(last=False)

    def stop(self):
        with self.lock:
            self.stopped=True
            self.generation+=1

    def resume(self):
        with self.lock: self.stopped=False

    def snapshot(self):
        with self.lock:
            now=self.clock()
            return dict(active=len(self.active),capacity=self.capacity,stopped=self.stopped,oldest_s=round(max((now-row[2] for row in self.active.values()),default=0),3),completed=len(self.completed))
