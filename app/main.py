from contextlib import asynccontextmanager
import asyncio
import hmac
import json
import logging
import time
import random
from fastapi import FastAPI, Depends, Header, Request, Response, Query
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from starlette.exceptions import HTTPException as StarletteHTTPException
from .config import Settings
from .db import Database
from .errors import APIError
from .schemas import ActorSeed, ActorCreate, Registration, Login, OrderCreate, StatusChange, LocationPing, SupportAsk
from .auth import issue_token, decode_token, verify_password
from .service import (create_actor, create_order, change_status, location_ping, list_offers, accept_offer,
                      get_order, authorize_order, order_json, canonical, rider_authorize, get_actor)
from .dispatch import worker
from .payments import handle_payment
from .support import ask, delay_tool
from .routing import route_for_rider
from .limits import RateLimiter

log=logging.getLogger(__name__)
bearer=HTTPBearer(auto_error=False)

def build_app(settings=None):
    settings=settings or Settings()
    db=Database(settings.db_path)
    limits=RateLimiter()
    @asynccontextmanager
    async def lifespan(app):
        db.init()
        task=asyncio.create_task(worker(db,settings))
        try:
            yield
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    app=FastAPI(title="Tomato Live",version="1.0.0",description="Order lifecycle, race-safe asynchronous dispatch and live tracking.",lifespan=lifespan)
    app.state.db=db
    app.state.settings=settings

    def error(status,code,message,details=None):
        content={"error":{"code":code,"message":message}}
        if details is not None:
            content["error"]["details"]=details
        return JSONResponse(status_code=status,content=content)

    @app.exception_handler(APIError)
    async def service_error(request,exc):
        return error(exc.status,exc.code,exc.message,exc.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request,exc):
        details=[{"field":".".join(str(x) for x in e["loc"]),"message":e["msg"]} for e in exc.errors()]
        return error(422,"VALIDATION_ERROR","Invalid request",details)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request,exc):
        return error(exc.status_code,"HTTP_ERROR",str(exc.detail))

    @app.exception_handler(Exception)
    async def unexpected_error(request,exc):
        log.exception("Unhandled request error",exc_info=exc)
        return error(500,"INTERNAL_ERROR","Unexpected server error")

    def auth(credentials: HTTPAuthorizationCredentials | None=Depends(bearer)):
        if credentials is None:
            raise APIError(401,"UNAUTHENTICATED","Bearer token required")
        return validate_actor(credentials.credentials)

    def validate_actor(token):
        actor=decode_token(settings,token)
        with db.read() as conn:
            registered=conn.execute("SELECT role FROM actors WHERE id=?",(actor["sub"],)).fetchone()
            if not registered or registered["role"]!=actor["role"]:
                raise APIError(401,"UNAUTHENTICATED","Actor no longer exists")
        return actor

    @app.get("/")
    def root():
        return {"service":"Tomato Live","docs":"/docs","health":"/health"}

    @app.get("/health")
    def health():
        with db.read() as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status":"ok"}

    @app.post("/api/auth/register",status_code=201,tags=["Auth"])
    def register(body: Registration):
        with db.write() as conn:
            return create_actor(conn,settings,"customer",body.location.lat,body.location.lng,username=body.username,password=body.password)

    @app.post("/api/auth/login",tags=["Auth"])
    def login(body: Login):
        with db.read() as conn:
            row=conn.execute("SELECT * FROM actors WHERE username=?",(body.username,)).fetchone()
        if not row or not verify_password(body.password,row["password_hash"]):
            raise APIError(401,"INVALID_CREDENTIALS","Invalid credentials")
        return {"id":row["id"],"role":row["role"],"token":issue_token(settings,row["id"],row["role"])}

    @app.post("/api/auth/admin-token",tags=["Auth"])
    def admin_token(x_admin_key: str|None=Header(default=None)):
        if not settings.admin_key or not x_admin_key or not hmac.compare_digest(settings.admin_key,x_admin_key):
            raise APIError(403,"FORBIDDEN","Admin bootstrap disabled or invalid key")
        with db.write() as conn:
            row=conn.execute("SELECT id FROM actors WHERE role='admin' AND username IS NULL LIMIT 1").fetchone()
            if row:
                return {"id":row["id"],"token":issue_token(settings,row["id"],"admin")}
            return create_actor(conn,settings,"admin",0,0)

    @app.post("/api/admin/actors",status_code=201,tags=["Auth"])
    def provision(body: ActorCreate,actor=Depends(auth)):
        if actor["role"]!="admin":
            raise APIError(403,"FORBIDDEN","Admin required")
        with db.write() as conn:
            return create_actor(conn,settings,body.role,body.location.lat,body.location.lng,
                body.capacity if body.role=="rider" else 0,body.username,body.password)

    @app.post("/api/eval/actors",tags=["Evaluation"])
    def eval_actors(body: ActorSeed):
        if not settings.eval_enabled:
            raise APIError(404,"NOT_FOUND","Evaluation hook disabled")
        now=time.time()
        result={"riders":[],"restaurants":[],"customers":[]}
        # Deterministic clustered test actors around the requested center; explicit pings override these.
        rng=random.Random(42)
        with db.write() as conn:
            for plural,count,role in (("riders",body.riders,"rider"),("restaurants",body.restaurants,"restaurant"),("customers",body.customers,"customer")):
                for i in range(count):
                    lat=max(-90,min(90,body.near.lat+rng.uniform(-.003,.003))) if role=="rider" else body.near.lat
                    lng=(body.near.lng+rng.uniform(-.003,.003)+180)%360-180 if role=="rider" else body.near.lng
                    result[plural].append(create_actor(conn,settings,role,lat,lng,body.rider_capacity if role=="rider" else 0,
                                                       now=now,online=role=="rider"))
        return result

    @app.post("/api/orders",status_code=201,tags=["Orders"])
    def place_order(body: OrderCreate,response: Response,idempotency_key: str=Header(min_length=1,max_length=200,alias="Idempotency-Key"),actor=Depends(auth)):
        if not idempotency_key.strip():
            raise APIError(422,"VALIDATION_ERROR","Idempotency-Key cannot be blank")
        limits.allow(actor["sub"],"orders",settings.order_rate_limit)
        result,created=create_order(db,settings,actor,body,idempotency_key)
        response.status_code=201 if created else 200
        return result

    @app.get("/api/orders/{order_id}",tags=["Orders"])
    def get_order_endpoint(order_id: str,actor=Depends(auth)):
        with db.read() as conn:
            row=get_order(conn,order_id)
            authorize_order(row,actor)
            return order_json(conn,row,settings)

    @app.post("/api/orders/{order_id}/status",tags=["Orders"])
    def status_endpoint(order_id: str,body: StatusChange,actor=Depends(auth)):
        return change_status(db,settings,actor,order_id,body.status.value)

    @app.post("/api/riders/{rider_id}/location",tags=["Riders"])
    def ping(rider_id: str,body: LocationPing,actor=Depends(auth)):
        limits.allow(actor["sub"],"location",settings.location_rate_limit)
        return location_ping(db,settings,actor,rider_id,body.lat,body.lng)

    @app.get("/api/riders/{rider_id}/offers",tags=["Riders"])
    def offers(rider_id: str,actor=Depends(auth)):
        return list_offers(db,settings,actor,rider_id)

    @app.post("/api/riders/{rider_id}/offers/{offer_id}/accept",tags=["Riders"])
    def accept(rider_id: str,offer_id: str,actor=Depends(auth)):
        return accept_offer(db,settings,actor,rider_id,offer_id)

    @app.get("/api/riders/{rider_id}",tags=["Riders"])
    def rider_info(rider_id: str,actor=Depends(auth)):
        rider_authorize(actor,rider_id)
        with db.read() as conn:
            rider=get_actor(conn,rider_id,"rider")
            load=conn.execute("SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider_id,)).fetchone()[0]
            return {"id":rider_id,"online":rider["last_seen"] is not None and time.time()-rider["last_seen"]<settings.offline_after,
                "capacity":rider["capacity"],"active_orders":load,"lat":rider["lat"],"lng":rider["lng"]}

    @app.get("/api/riders/{rider_id}/route",tags=["Riders"])
    def rider_route(rider_id: str,actor=Depends(auth)):
        rider_authorize(actor,rider_id)
        with db.read() as conn:
            rider=get_actor(conn,rider_id,"rider")
            return {"rider_id":rider_id,**route_for_rider(conn,rider)}

    @app.post("/api/payments/webhook",tags=["Payments"],
        openapi_extra={"requestBody":{"required":True,"content":{"application/json":{"schema":{
          "type":"object","required":["id","type","data"],"properties":{"id":{"type":"string"},
          "type":{"type":"string","example":"payment.succeeded"},"data":{"type":"object","required":["order_id","amount"],
          "properties":{"order_id":{"type":"string"},"amount":{"type":"number","example":250}}}}}}}}})
    async def webhook(request: Request,x_signature: str|None=Header(default=None,alias="X-Signature")):
        raw=await request.body()
        if len(raw)>100_000:
            raise APIError(413,"BODY_TOO_LARGE","Webhook body too large")
        return await asyncio.to_thread(handle_payment,db,settings,raw,x_signature)

    @app.post("/api/support/ask",tags=["Support"])
    def support(body: SupportAsk,actor=Depends(auth)):
        limits.allow(actor["sub"],"support",settings.support_rate_limit)
        return ask(db,settings,actor,body)

    @app.get("/api/ops/orders/{order_id}/delay",tags=["Support"])
    def ops_delay(order_id: str,actor=Depends(auth)):
        if actor["role"]!="admin":
            raise APIError(403,"FORBIDDEN","Admin required")
        with db.read() as conn:
            return delay_tool(conn,get_order(conn,order_id),settings)

    @app.get("/api/orders/{order_id}/track",tags=["Tracking"],
             responses={200:{"content":{"text/event-stream":{}},"description":"SSE snapshots and live tracking events"}})
    async def track(order_id: str,request: Request,credentials: HTTPAuthorizationCredentials|None=Depends(bearer),
                    token: str|None=Query(default=None),last_event_id: str|None=Header(default=None,alias="Last-Event-ID")):
        if credentials is None and not token:
            raise APIError(401,"UNAUTHENTICATED","Bearer token required")
        actor=validate_actor(credentials.credentials if credentials else token)
        with db.read() as conn:
            row=get_order(conn,order_id)
            authorize_order(row,actor)
            # Capture cursor and snapshot in a read transaction to avoid skipping concurrent writes.
            conn.execute("BEGIN")
            cursor=conn.execute("SELECT coalesce(max(seq),0) FROM tracking_events WHERE order_id=?",(order_id,)).fetchone()[0]
            snapshot=order_json(conn,get_order(conn,order_id),settings)
            conn.commit()
        resume=None
        if last_event_id:
            try:
                resume=int(last_event_id)
                if resume<0 or resume>cursor:
                    raise ValueError()
            except ValueError:
                raise APIError(422,"INVALID_CURSOR","Invalid Last-Event-ID")
        def event_line(event,seq,payload):
            return f"id: {seq}\nevent: {event}\ndata: {payload}\n\n"
        def fetch_events(after):
            with db.read() as conn:
                return conn.execute("SELECT seq,event_type,payload FROM tracking_events WHERE order_id=? AND seq>? ORDER BY seq LIMIT 100",(order_id,after)).fetchall()
        async def generate():
            after=cursor if resume is None else resume
            if resume is None:
                yield event_line("snapshot",cursor,canonical({**snapshot,"type":"snapshot"}))
            heartbeat=time.monotonic()
            while not await request.is_disconnected():
                rows=await asyncio.to_thread(fetch_events,after)
                for item in rows:
                    after=item["seq"]
                    yield event_line(item["event_type"],after,item["payload"])
                if time.monotonic()-heartbeat>=10:
                    yield ": heartbeat\n\n"
                    heartbeat=time.monotonic()
                await asyncio.sleep(settings.sse_poll)
        return StreamingResponse(generate(),media_type="text/event-stream",headers={"Cache-Control":"no-cache, no-transform","X-Accel-Buffering":"no","Connection":"keep-alive"})
    return app

app=build_app()
