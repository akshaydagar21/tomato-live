import concurrent.futures
import hashlib
import hmac
import json
import tempfile
import time
import unittest
import uuid
from fastapi.testclient import TestClient
from app.main import build_app
from app.config import Settings
from app.service import dispatch_one

def headers(actor,**extra):
    return {"Authorization":"Bearer "+actor["token"],**extra}

class BackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.settings=Settings(db_path=self.tmp.name+"/db.sqlite",jwt_secret="test-secret"*4,
            eval_enabled=True,offer_ttl=.6,worker_poll=.025,retry_delay=.05,offline_after=60)
        self.app=build_app(self.settings)
        self.client=TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.client.__exit__,None,None,None)
        seed=self.client.post("/api/eval/actors",json={"riders":3,"restaurants":1,"customers":2,
                    "near":{"lat":28.6,"lng":77.2},"rider_capacity":1})
        self.assertEqual(seed.status_code,200,seed.text)
        self.actors=seed.json()
        self.customer,self.other=self.actors["customers"]
        self.restaurant=self.actors["restaurants"][0]
        self.riders=self.actors["riders"]
        for i,rider in enumerate(self.riders):
            self.ping(rider,28.6+i*.001,77.2)

    def ping(self,rider,lat,lng):
        return self.client.post(f"/api/riders/{rider['id']}/location",headers=headers(rider),json={"lat":lat,"lng":lng})
    def create(self,key=None,total=120):
        return self.client.post("/api/orders",headers=headers(self.customer,**{"Idempotency-Key":key or str(uuid.uuid4())}),
                  json={"restaurant_id":self.restaurant["id"],"total":total,"delivery_location":{"lat":28.615,"lng":77.21}})
    def status(self,order,actor,status):
        return self.client.post(f"/api/orders/{order}/status",headers=headers(actor),json={"status":status})
    def signed(self,order,amount=120,event_id=None,signature=None,timestamp=None):
        raw=json.dumps({"id":event_id or str(uuid.uuid4()),"type":"payment.succeeded","data":{"order_id":order,"amount":amount}},separators=(",",":")).encode()
        ts=int(time.time()) if timestamp is None else timestamp
        sig=hmac.new(self.settings.webhook_secret.encode(),str(ts).encode()+b"."+raw,hashlib.sha256).hexdigest()
        return self.client.post("/api/payments/webhook",content=raw,headers={"X-Signature":signature or f"t={ts},v1={sig}","Content-Type":"application/json"})
    def ready(self):
        order=self.create().json()["id"]
        self.assertEqual(self.signed(order).status_code,200)
        self.assertEqual(self.status(order,self.restaurant,"ACCEPTED").status_code,200)
        self.assertEqual(self.status(order,self.restaurant,"READY").status_code,200)
        return order
    def offers(self,rider):
        return self.client.get(f"/api/riders/{rider['id']}/offers",headers=headers(rider)).json()["offers"]
    def wait_offer(self,rider,order,timeout=2):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            for item in self.offers(rider):
                if item["order_id"]==order:
                    return item
            time.sleep(.025)
        self.fail("Offer not received")
    def accept(self,rider,offer):
        return self.client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept",headers=headers(rider))
    def get(self,order,actor=None):
        return self.client.get(f"/api/orders/{order}",headers=headers(actor or self.customer))

    def test_auth_validation_and_docs(self):
        self.assertEqual(self.client.get("/docs").status_code,200)
        self.assertEqual(self.client.get("/api/orders/unknown").status_code,401)
        self.assertEqual(self.ping(self.riders[0],99,77).status_code,422)
        order=self.create().json()["id"]
        self.assertEqual(self.get(order,self.other).status_code,403)
        self.assertEqual(self.status(order,self.customer,"ACCEPTED").status_code,403)
        self.assertEqual(self.client.get(f"/api/riders/{self.riders[0]['id']}/offers",headers=headers(self.other)).status_code,403)

    def test_concurrent_idempotency(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results=list(pool.map(lambda _:self.create("same"),range(24)))
        self.assertEqual({r.status_code for r in results},{200,201})
        self.assertEqual(len({r.json()["id"] for r in results}),1)
        self.assertEqual(sum(r.status_code==201 for r in results),1)
        self.assertEqual(self.create("same",121).status_code,409)

    def test_state_machine_payment_and_cancellation(self):
        order=self.create().json()["id"]
        self.assertEqual(self.status(order,self.restaurant,"READY").status_code,409)
        self.assertEqual(self.status(order,self.restaurant,"ACCEPTED").status_code,409)
        self.assertEqual(self.signed(order).status_code,200)
        self.assertEqual(self.status(order,self.restaurant,"ACCEPTED").status_code,200)
        self.assertEqual(self.status(order,self.restaurant,"DELIVERED").status_code,409)
        self.assertEqual(self.status(order,self.customer,"CANCELLED").status_code,200)
        self.assertEqual(self.status(order,self.restaurant,"READY").status_code,409)

    def test_payment_signature_and_replay(self):
        order=self.create().json()["id"]
        self.assertEqual(self.signed(order,signature="t=1,v1=bad").status_code,401)
        self.assertEqual(self.signed(order,timestamp=int(time.time())-301).status_code,401)
        self.assertEqual(self.signed(order,amount=119).status_code,409)
        self.assertFalse(self.get(order).json()["paid"])
        event="event-123"
        self.assertEqual(self.signed(order,event_id=event).json(),{"received":True,"duplicate":False})
        self.assertEqual(self.signed(order,event_id=event).json(),{"received":True,"duplicate":True})
        self.assertEqual(self.signed(order,event_id=event,amount=121).status_code,409)
        self.assertTrue(self.get(order).json()["paid"])

    def test_nearest_timeout_and_late_accept(self):
        order=self.ready()
        first=self.wait_offer(self.riders[0],order)
        second=self.wait_offer(self.riders[1],order)
        self.assertEqual(self.accept(self.riders[0],first).status_code,409)
        result=self.accept(self.riders[1],second)
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(self.get(order).json()["rider_id"],self.riders[1]["id"])

    def test_parallel_dispatch_and_accepts_capacity(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            orders=list(pool.map(lambda _:self.ready(),range(6)))
        # Multiple independent consumers race the already-running worker.
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(lambda oid:dispatch_one(self.app.state.db,self.settings,oid),orders*3))
        deadline=time.monotonic()+1
        while time.monotonic()<deadline:
            pending=[(r,offer) for r in self.riders for offer in self.offers(r)]
            if len(pending)==3:
                break
            time.sleep(.02)
        self.assertEqual(len(pending),3)
        self.assertEqual(len({r["id"] for r,o in pending}),3)
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            outputs=list(pool.map(lambda pair:self.accept(*pair),pending*4))
        self.assertTrue(all(r.status_code==200 for r in outputs),[(r.status_code,r.text) for r in outputs])
        with self.app.state.db.read() as conn:
            duplicate=conn.execute("SELECT order_id,count(*) FROM offers WHERE status='ACCEPTED' GROUP BY order_id HAVING count(*)>1").fetchall()
            overload=conn.execute("SELECT rider_id,count(*) FROM orders WHERE rider_id IS NOT NULL AND status IN ('READY','PICKED_UP') GROUP BY rider_id HAVING count(*)>1").fetchall()
            assigned=conn.execute("SELECT count(*) FROM orders WHERE rider_id IS NOT NULL").fetchone()[0]
        self.assertEqual(duplicate,[])
        self.assertEqual(overload,[])
        self.assertEqual(assigned,3)

    def test_offline_exclusion(self):
        with self.app.state.db.write() as conn:
            conn.execute("UPDATE actors SET last_seen=? WHERE id=?",(time.time()-61,self.riders[0]["id"]))
        order=self.ready()
        self.assertFalse(self.offers(self.riders[0]))
        offer=self.wait_offer(self.riders[1],order)
        self.assertEqual(self.accept(self.riders[1],offer).status_code,200)

    def test_pickup_delivery_capacity_release_and_eta(self):
        order=self.ready()
        rider=self.riders[0]
        self.assertEqual(self.accept(rider,self.wait_offer(rider,order)).status_code,200)
        self.assertEqual(self.status(order,self.riders[1],"PICKED_UP").status_code,403)
        self.assertEqual(self.status(order,rider,"PICKED_UP").status_code,200)
        before=self.get(order).json()["eta_seconds"]
        self.assertEqual(self.ping(rider,28.614,77.21).status_code,200)
        after=self.get(order).json()["eta_seconds"]
        self.assertLess(after,before)
        self.assertEqual(self.status(order,rider,"DELIVERED").status_code,200)
        self.assertEqual(self.get(order).json()["eta_seconds"],0)
        next_order=self.ready()
        self.ping(rider,28.6,77.2)
        # The second order can use a free rider; original rider is no longer at capacity.
        self.assertEqual(self.client.get(f"/api/riders/{rider['id']}",headers=headers(rider)).json()["active_orders"],0)

    def test_support_grounded_access(self):
        order=self.create().json()["id"]
        response=self.client.post("/api/support/ask",headers=headers(self.customer),json={"question":"why is it late?","order_id":order})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json()["reason_code"],"PAYMENT_PENDING")
        self.assertEqual(response.json()["status"],"PLACED")
        self.assertEqual(response.json()["tool_calls"][0]["name"],"classify_order_delay")
        self.assertEqual(self.client.post("/api/support/ask",headers=headers(self.other),json={"question":"where is my order?","order_id":order}).status_code,403)

    def test_eval_hook_disabled(self):
        with tempfile.TemporaryDirectory() as temp, TestClient(build_app(Settings(db_path=temp+"/db",eval_enabled=False))) as client:
            self.assertEqual(client.post("/api/eval/actors",json={"near":{"lat":0,"lng":0}}).status_code,404)

if __name__=="__main__":
    unittest.main()
