"""A real TCP/Uvicorn SSE integration test (not a buffered TestClient stream)."""
import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import httpx

def auth(a):
    return {"Authorization":"Bearer "+a["token"]}

def next_event(lines):
    event={}
    for line in lines:
        if not line:
            if "data" in event:
                event["data"]=json.loads(event["data"])
                return event
            continue
        key,sep,value=line.partition(":")
        if sep and key:
            event[key]=value.strip()
    raise AssertionError("Stream closed before event")

class LiveTrackingTest(unittest.TestCase):
    def test_sse_snapshot_location_eta_and_resume(self):
        with tempfile.TemporaryDirectory() as d:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1",0))
                port=sock.getsockname()[1]
            env={**os.environ,"DB_PATH":d+"/test.db","ENABLE_EVAL_ACTORS":"true","JWT_SECRET":"sse-tests-local-secret-123123123123",
                 "PAYMENT_WEBHOOK_SECRET":"whsec_aiopen_r2_test"}
            server=subprocess.Popen([sys.executable,"-m","uvicorn","app.main:app","--host","127.0.0.1","--port",str(port),"--log-level","warning"],
                                    env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{port}",timeout=5,trust_env=False) as c:
                    for _ in range(100):
                        try:
                            if c.get("/health").status_code==200:
                                break
                        except httpx.HTTPError:
                            time.sleep(.05)
                    else:
                        self.fail("Server failed to start")
                    a=c.post("/api/eval/actors",json={"riders":1,"restaurants":1,"customers":1,"near":{"lat":28.6,"lng":77.2}}).json()
                    rider,restaurant,customer=(a["riders"][0],a["restaurants"][0],a["customers"][0])
                    request=c.post("/api/orders",headers={**auth(customer),"Idempotency-Key":"sse-test"},
                                   json={"restaurant_id":restaurant["id"],"total":100,"delivery_location":{"lat":28.62,"lng":77.2}})
                    self.assertEqual(request.status_code,201)
                    oid=request.json()["id"]
                    raw=json.dumps({"id":"sse-payment","type":"payment.succeeded","data":{"order_id":oid,"amount":100}}).encode()
                    ts=int(time.time())
                    sig=hmac.new(b"whsec_aiopen_r2_test",str(ts).encode()+b"."+raw,hashlib.sha256).hexdigest()
                    self.assertEqual(c.post("/api/payments/webhook",content=raw,headers={"X-Signature":f"t={ts},v1={sig}"}).status_code,200)
                    for status in ("ACCEPTED","READY"):
                        self.assertEqual(c.post(f"/api/orders/{oid}/status",headers=auth(restaurant),json={"status":status}).status_code,200)
                    for _ in range(50):
                        offers=c.get(f"/api/riders/{rider['id']}/offers",headers=auth(rider)).json()["offers"]
                        if offers:
                            break
                        time.sleep(.05)
                    else:
                        self.fail("Dispatch offer not received")
                    self.assertEqual(c.post(f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept",headers=auth(rider)).status_code,200)
                    self.assertEqual(c.post(f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"PICKED_UP"}).status_code,200)
                    with c.stream("GET",f"/api/orders/{oid}/track",headers=auth(customer)) as stream:
                        self.assertEqual(stream.status_code,200)
                        lines=stream.iter_lines()
                        initial=next_event(lines)
                        self.assertEqual(initial["event"],"snapshot")
                        self.assertEqual(initial["data"]["status"],"PICKED_UP")
                        before=initial["data"]["eta_seconds"]
                        self.assertEqual(c.post(f"/api/riders/{rider['id']}/location",headers=auth(rider),json={"lat":28.619,"lng":77.2}).status_code,200)
                        event=next_event(lines)
                        self.assertEqual(event["event"],"location")
                        self.assertAlmostEqual(event["data"]["rider_location"]["lat"],28.619)
                        self.assertLess(event["data"]["eta_seconds"],before)
                        cursor=event["id"]
                    self.assertEqual(c.post(f"/api/orders/{oid}/status",headers=auth(rider),json={"status":"DELIVERED"}).status_code,200)
                    with c.stream("GET",f"/api/orders/{oid}/track",headers={**auth(customer),"Last-Event-ID":cursor}) as stream:
                        event=next_event(stream.iter_lines())
                        self.assertEqual(event["event"],"status")
                        self.assertEqual(event["data"]["status"],"DELIVERED")
                        self.assertEqual(event["data"]["eta_seconds"],0)
            finally:
                server.terminate()
                try:
                    server.wait(5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()

if __name__=="__main__":
    unittest.main()
