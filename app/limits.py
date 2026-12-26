"""Bounded per-process token bucket; no external service needed for one deployable."""
from collections import OrderedDict
from threading import Lock
import time
from .errors import APIError

class RateLimiter:
    def __init__(self,max_keys=20000):
        self.max_keys=max_keys
        self.buckets=OrderedDict()
        self.lock=Lock()

    def allow(self,actor_id,scope,per_minute):
        if per_minute<=0:
            return
        key=(actor_id,scope)
        now=time.monotonic()
        with self.lock:
            tokens,last=self.buckets.pop(key,(float(per_minute),now))
            tokens=min(float(per_minute),tokens+(now-last)*per_minute/60)
            if tokens<1:
                self.buckets[key]=(tokens,now)
                raise APIError(429,"RATE_LIMITED","Too many requests; try again shortly")
            self.buckets[key]=(tokens-1,now)
            if len(self.buckets)>self.max_keys:
                self.buckets.popitem(last=False)
