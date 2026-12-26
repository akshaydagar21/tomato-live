#!/usr/bin/env python3
"""Real HTTP load simulator: create/pay/prepare orders, move riders, accept and deliver."""
import argparse
import asyncio
import collections
import hashlib
import hmac
import json
import math
import random
import time
import uuid
import httpx

def auth(actor,**extra):
    return {"Authorization":"Bearer "+actor["token"],**extra}

async def run(args):
    start=time.monotonic()
    rng=random.Random(2026)
    stats=collections.Counter()
    assigned={}
    delivered=set()
    lat,lng=28.6139,77.2090
    limits=httpx.Limits(max_connections=40,max_keepalive_connections=40,keepalive_expiry=2)
    async with httpx.AsyncClient(base_url=args.url,timeout=25,limits=limits,trust_env=False) as client:
        async def transport(method,path,**kwargs):
            # All simulator calls are reads or idempotent state operations; retry the
            # same exact idempotency key/event/offer after transient disconnects.
            for attempt in range(4):
                try:
                    return await client.request(method,path,**kwargs)
                except httpx.TransportError:
                    if attempt==3:
                        raise
                    await asyncio.sleep(.15*(attempt+1))

        async def request(method,path,actor=None,**kwargs):
            if actor:
                kwargs["headers"]={**auth(actor),**kwargs.get("headers",{})}
            response=await transport(method,path,**kwargs)
            if not response.is_success:
                raise RuntimeError(f"{method} {path}: {response.status_code} {response.text}")
            return response.json()
        actors=await request("POST","/api/eval/actors",json={"riders":args.riders,"restaurants":10,
                 "customers":min(args.orders,100),"near":{"lat":lat,"lng":lng},"rider_capacity":2})
        customers,restaurants,riders=actors["customers"],actors["restaurants"],actors["riders"]
        semaphore=asyncio.Semaphore(20)
        stop=asyncio.Event()
        active=collections.defaultdict(set)
        first_offered=[]
        ready_times={}
        async def prepare(i):
            async with semaphore:
                customer=customers[i%len(customers)]
                restaurant=restaurants[i%len(restaurants)]
                placed=await request("POST","/api/orders",customer,headers={"Idempotency-Key":str(uuid.uuid4())},
                          json={"restaurant_id":restaurant["id"],"total":250,"items":[{"name":"Meal","quantity":1,"price":250}],
                                "delivery_location":{"lat":lat+rng.uniform(-.012,.012),"lng":lng+rng.uniform(-.012,.012)}})
                oid=placed["id"]
                raw=json.dumps({"id":str(uuid.uuid4()),"type":"payment.succeeded","data":{"order_id":oid,"amount":250}},separators=(",",":")).encode()
                ts=int(time.time())
                sig=hmac.new(args.secret.encode(),str(ts).encode()+b"."+raw,hashlib.sha256).hexdigest()
                await request("POST","/api/payments/webhook",headers={"X-Signature":f"t={ts},v1={sig}","Content-Type":"application/json"},content=raw)
                await request("POST",f"/api/orders/{oid}/status",restaurant,json={"status":"ACCEPTED"})
                ready_times[oid]=time.monotonic()
                await request("POST",f"/api/orders/{oid}/status",restaurant,json={"status":"READY"})
                stats["ready"]+=1
        async def rider_loop(rider,i):
            rid=rider["id"]
            last_ping=0
            pending_deliveries={}
            iteration=0
            while not stop.is_set():
                now=time.monotonic()
                if now-last_ping>=5:
                    await request("POST",f"/api/riders/{rid}/location",rider,json={"lat":lat+math.sin(i+iteration/10)*.006,
                        "lng":lng+math.cos(i+iteration/10)*.006})
                    last_ping=now
                    stats["location_pings"]+=1
                offers=await request("GET",f"/api/riders/{rid}/offers",rider)
                for offer in offers["offers"]:
                    oid=offer["order_id"]
                    response=await transport("POST",f"/api/riders/{rid}/offers/{offer['offer_id']}/accept",headers=auth(rider))
                    if response.status_code==409:
                        continue
                    response.raise_for_status()
                    if oid in assigned:
                        if assigned[oid]!=rid:
                            stats["double_assignments"]+=1
                        continue
                    assigned[oid]=rid
                    first_offered.append(time.monotonic()-ready_times.get(oid,time.monotonic()))
                    active[rid].add(oid)
                    stats["max_rider_load"]=max(stats["max_rider_load"],len(active[rid]))
                    if len(active[rid])>rider["capacity"]:
                        stats["capacity_violations"]+=1
                    await request("POST",f"/api/orders/{oid}/status",rider,json={"status":"PICKED_UP"})
                    pending_deliveries[oid]=time.monotonic()+args.delivery_seconds
                for oid,when in list(pending_deliveries.items()):
                    if time.monotonic()>=when:
                        await request("POST",f"/api/orders/{oid}/status",rider,json={"status":"DELIVERED"})
                        active[rid].remove(oid); delivered.add(oid); del pending_deliveries[oid]
                iteration+=1
                await asyncio.sleep(.3+(i%10)*.01)
        rider_tasks=[asyncio.create_task(rider_loop(r,i)) for i,r in enumerate(riders)]
        async def scenario():
            await asyncio.gather(*(prepare(i) for i in range(args.orders)))
            while len(delivered)<args.orders:
                for task in rider_tasks:
                    if task.done():
                        task.result()
                await asyncio.sleep(.2)
        try:
            await asyncio.wait_for(scenario(),timeout=args.timeout)
        finally:
            stop.set()
            await asyncio.gather(*rider_tasks,return_exceptions=True)
        total=time.monotonic()-start
        result={"orders":args.orders,"riders":args.riders,"ready":stats["ready"],"assigned":len(assigned),"delivered":len(delivered),
                "double_assignments":stats["double_assignments"],"capacity_violations":stats["capacity_violations"],
                "max_rider_load":stats["max_rider_load"],"location_pings":stats["location_pings"],
                "elapsed_seconds":round(total,3),"median_ready_to_accept_seconds":round(sorted(first_offered)[len(first_offered)//2],3),
                "p95_ready_to_accept_seconds":round(sorted(first_offered)[min(len(first_offered)-1,int(len(first_offered)*.95))],3)}
        print(json.dumps(result,indent=2))
        assert result["double_assignments"]==0 and result["capacity_violations"]==0 and len(delivered)==args.orders
        return result

if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--url",default="http://127.0.0.1:8000")
    parser.add_argument("--orders",type=int,default=200)
    parser.add_argument("--riders",type=int,default=100)
    parser.add_argument("--secret",default="whsec_aiopen_r2_test")
    parser.add_argument("--timeout",type=float,default=120)
    parser.add_argument("--delivery-seconds",type=float,default=2.0)
    asyncio.run(run(parser.parse_args()))
