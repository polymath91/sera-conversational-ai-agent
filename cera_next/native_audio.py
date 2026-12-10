import multiprocessing as mp
import threading,time,queue
import logging
import numpy as np
log=logging.getLogger(__name__)

def _worker(connection,factory,args,kwargs):
    try:
        processor=factory(*args,**kwargs)
        connection.send(('ready',None))
        while True:
            operation,sequence,payload=connection.recv()
            if operation=='close': break
            try:
                if operation=='reset':
                    processor.reset()
                    result=None
                elif operation=='delay':
                    processor.stream_delay_ms=int(payload)
                    result=None
                elif operation=='process':
                    near,far=payload
                    result=np.asarray(processor.process(np.frombuffer(near,dtype=np.int16).copy(),np.frombuffer(far,dtype=np.int16).copy()),dtype=np.int16).tobytes()
                else: raise ValueError('Invalid native audio operation')
                connection.send((sequence,result))
            except Exception as exc:
                connection.send(('error',type(exc).__name__))
                break
    except (EOFError,BrokenPipeError,OSError): pass
    except Exception as exc:
        try: connection.send(('error',type(exc).__name__))
        except Exception: pass
    finally: connection.close()

class IsolatedAudioProcessor:
    def __init__(self,factory,*args,startup_timeout=10.0,processing_timeout=0.08,**kwargs):
        self._lock=threading.Lock()
        self._sequence=0
        self._deadline=processing_timeout
        self._closed=False
        self._reset_pending=threading.Event()
        self._pending_delay=None
        self._settings_lock=threading.Lock()
        self._requests=queue.Queue(maxsize=1)
        self._broker=None
        self._cleanup_lock=threading.Lock()
        context=mp.get_context('spawn')
        self._connection,child=context.Pipe()
        self._process=context.Process(target=_worker,args=(child,factory,args,kwargs),name='cera-native-aec',daemon=True)
        try:
            self._process.start()
            child.close()
            if not self._connection.poll(startup_timeout): raise TimeoutError('Native audio initialization timed out')
            status,detail=self._connection.recv()
            if status!='ready': raise RuntimeError('Native audio initialization failed')
            self._broker=threading.Thread(target=self._broker_loop,name='cera-aec-ipc',daemon=True)
            self._broker.start()
        except BaseException:
            child.close()
            self.close()
            raise

    def _exchange(self,operation,payload):
        if self._closed or not self._process.is_alive(): raise RuntimeError('Native audio worker unavailable')
        self._sequence+=1
        sequence=self._sequence
        self._connection.send((operation,sequence,payload))
        if not self._connection.poll(self._deadline): raise TimeoutError('Native audio worker deadline exceeded')
        received,result=self._connection.recv()
        if received!=sequence: raise RuntimeError('Native audio worker response invalid')
        return result

    def _broker_loop(self):
        try:
            while not self._closed:
                try: job=self._requests.get(timeout=0.05)
                except queue.Empty: continue
                near,far,delay,reset,done,holder=job
                try:
                    if delay is not None: self._exchange('delay',delay)
                    if reset: self._exchange('reset',None)
                    holder.append(self._exchange('process',(near,far)))
                except Exception as exc:
                    holder.append(exc)
                    self._closed=True
                finally: done.set()
            return
        finally:
            if self._closed: self._reclaim_worker()

    def process(self,near,far):
        if self._closed: raise RuntimeError('Native audio worker unavailable')
        if not self._lock.acquire(blocking=False): raise RuntimeError('Concurrent native audio admission rejected')
        try:
            if near.nbytes>65536 or far.nbytes>65536: raise ValueError('Native audio frame exceeds IPC limit')
            with self._settings_lock:
                delay=self._pending_delay
                self._pending_delay=None
                reset=self._reset_pending.is_set()
                self._reset_pending.clear()
            done=threading.Event()
            holder=[]
            self._requests.put_nowait((near.tobytes(),far.tobytes(),delay,reset,done,holder))
            if not done.wait(self._deadline):
                self._closed=True
                threading.Thread(target=self._reclaim_worker,name='cera-aec-recovery',daemon=True).start()
                raise TimeoutError('Native audio worker deadline exceeded')
            result=holder[0]
            if isinstance(result,Exception): raise result
            if not isinstance(result,bytes) or len(result)!=near.nbytes: raise RuntimeError('Native audio frame length mismatch')
            return np.frombuffer(result,dtype=np.int16).copy()
        except Exception:
            self._closed=True
            raise
        finally: self._lock.release()

    @property
    def stream_delay_ms(self):
        with self._settings_lock: return self._pending_delay
    @stream_delay_ms.setter
    def stream_delay_ms(self,value):
        with self._settings_lock: self._pending_delay=int(value)

    def reset(self):
        with self._settings_lock: self._reset_pending.set()

    def _reclaim_worker(self):
        with self._cleanup_lock:
            self._closed=True
            if self._process.pid is not None:
                if self._process.is_alive(): self._process.terminate()
                self._process.join(timeout=1.0)
                if self._process.is_alive():
                    self._process.kill()
                    self._process.join(timeout=1.0)
            try: self._connection.close()
            except OSError: pass

    def close(self):
        self._closed=True
        self._reclaim_worker()
        if self._broker is not None and self._broker is not threading.current_thread():
            self._broker.join(timeout=0.5)
