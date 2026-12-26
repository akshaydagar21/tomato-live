"""Order lifecycle, location ingestion, offer acceptance and event snapshots."""
import hashlib
import json
import time
import uuid
from .auth import issue_token, password_hash
from .errors import APIError
from .geo import distance_km, put_location, nearby
from .routing import route_for_rider

ACTIVE = ("READY","PICKED_UP")
TERMINAL = ("DELIVERED","CANCELLED")
def uid():
    return str(uuid.uuid4())

def canonical(data):
    return json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False)

def get_order(conn, order_id):
    row=conn.execute("SELECT * FROM orders WHERE id=?",(order_id,)).fetchone()
    if not row:
        raise APIError(404,"ORDER_NOT_FOUND","Order not found")
    return row

def get_actor(conn, actor_id, role=None):
    row=conn.execute("SELECT * FROM actors WHERE id=?",(actor_id,)).fetchone()
    if not row or (role and row["role"]!=role):
        raise APIError(404,"ACTOR_NOT_FOUND",f"{role or 'Actor'} not found")
    return row

def authorize_order(row, actor):
    if actor["role"]=="admin":
        return
    column={"customer":"customer_id","restaurant":"restaurant_id","rider":"rider_id"}.get(actor["role"])
    if not column or row[column]!=actor["sub"]:
        raise APIError(403,"FORBIDDEN","You cannot access this order")

def rider_authorize(actor, rider_id):
    if actor["role"]!="admin" and (actor["role"]!="rider" or actor["sub"]!=rider_id):
        raise APIError(403,"FORBIDDEN","You cannot act as this rider")

def eta_seconds(row, rider, now, settings):
    if row["status"]=="DELIVERED":
        return 0
    if row["status"]=="CANCELLED":
        return None
    if not rider or rider["last_seen"] is None or now-rider["last_seen"]>=settings.offline_after:
        return None
    # Road-distance approximation (1.3x straight-line), urban speed 20 km/h.
    if row["status"]=="READY":
        km=distance_km(rider["lat"],rider["lng"],row["pickup_lat"],row["pickup_lng"])
        km+=distance_km(row["pickup_lat"],row["pickup_lng"],row["delivery_lat"],row["delivery_lng"])
        return max(60, round(km*1.3*180+120))
    if row["status"]=="PICKED_UP":
        km=distance_km(rider["lat"],rider["lng"],row["delivery_lat"],row["delivery_lng"])
        return max(15,round(km*1.3*180))
    return None

def order_json(conn,row,settings,now=None):
    now=time.time() if now is None else now
    rider=conn.execute("SELECT * FROM actors WHERE id=?",(row["rider_id"],)).fetchone() if row["rider_id"] else None
    if rider and rider["lat"] is not None:
        location={"lat":rider["lat"],"lng":rider["lng"],"timestamp":rider["last_seen"],
                  "online":rider["last_seen"] is not None and now-rider["last_seen"]<settings.offline_after}
    else:
        location=None
    eta=eta_seconds(row,rider,now,settings)
    if eta is not None and eta>0 and rider and row["status"] in ACTIVE:
        for stop in route_for_rider(conn,rider)["stops"]:
            if stop["order_id"]==row["id"] and stop["action"]=="DELIVER":
                eta=stop["eta_seconds"]
                break
    return {"id":row["id"],"order_id":row["id"],"customer_id":row["customer_id"],"restaurant_id":row["restaurant_id"],
            "status":row["status"],"total":row["total_cents"]/100,"paid":bool(row["paid"]),
            "payment_status":"SUCCEEDED" if row["paid"] else "PENDING",
            "items":json.loads(row["items"]),"rider_id":row["rider_id"],"assigned_rider_id":row["rider_id"],
            "pickup_location":{"lat":row["pickup_lat"],"lng":row["pickup_lng"]},
            "delivery_location":{"lat":row["delivery_lat"],"lng":row["delivery_lng"]},
            "rider_location":location,"location":location,"eta":eta,"eta_seconds":eta,
            "eta_minutes":round(eta/60,1) if eta is not None else None,
            "created_at":row["created_at"],"updated_at":row["updated_at"],
            "ready_at":row["ready_at"],"assigned_at":row["assigned_at"],
            "picked_up_at":row["picked_up_at"],"delivered_at":row["delivered_at"]}

def emit(conn, row, event_type, settings, now=None):
    now=time.time() if now is None else now
    payload=order_json(conn,row,settings,now)
    payload["type"]=event_type
    conn.execute("INSERT INTO tracking_events(order_id,event_type,payload,created_at) VALUES (?,?,?,?)",
                 (row["id"],event_type,canonical(payload),now))
    return payload

def enqueue(conn, order_id, due):
    conn.execute("INSERT INTO dispatch_jobs(order_id,due_at) VALUES (?,?) ON CONFLICT(order_id) DO UPDATE SET due_at=excluded.due_at",
                (order_id,due))

def create_actor(conn, settings, role, lat, lng, capacity=0, username=None, password=None, now=None, online=False):
    now=time.time() if now is None else now
    actor_id=uid()
    try:
        cursor=conn.execute("INSERT INTO actors(id,role,username,password_hash,lat,lng,capacity,last_seen) VALUES (?,?,?,?,?,?,?,?)",
            (actor_id,role,username,password_hash(password) if password else None,lat,lng,capacity,now if online else None))
    except Exception as exc:
        if "UNIQUE constraint failed: actors.username" in str(exc):
            raise APIError(409,"USERNAME_TAKEN","Username already exists") from exc
        raise
    if role=="rider" and online:
        put_location(conn,cursor.lastrowid,lat,lng)
    result={"id":actor_id,"token":issue_token(settings,actor_id,role)}
    if role=="rider":
        result["capacity"]=capacity
    return result

def create_order(db,settings,actor,body,key):
    if actor["role"]!="customer":
        raise APIError(403,"FORBIDDEN","Only customers can place orders")
    if body.customer_id and body.customer_id!=actor["sub"]:
        raise APIError(403,"FORBIDDEN","Cannot create orders for another customer")
    request_hash=hashlib.sha256(canonical(body.model_dump(mode="json")).encode()).hexdigest()
    now=time.time()
    with db.write() as conn:
        existing=conn.execute("SELECT * FROM orders WHERE customer_id=? AND idempotency_key=?",(actor["sub"],key)).fetchone()
        if existing:
            if existing["request_hash"]!=request_hash:
                raise APIError(409,"IDEMPOTENCY_CONFLICT","Idempotency key was used with a different request")
            return order_json(conn,existing,settings),False
        restaurant=get_actor(conn,body.restaurant_id,"restaurant")
        customer=get_actor(conn,actor["sub"],"customer")
        delivery=body.delivery_location
        pickup=body.pickup_location
        order_id=uid()
        conn.execute("""INSERT INTO orders(id,customer_id,restaurant_id,status,total_cents,items,
          delivery_lat,delivery_lng,pickup_lat,pickup_lng,created_at,updated_at,idempotency_key,request_hash)
          VALUES (?,?,?,'PLACED',?,?,?,?,?,?,?,?,?,?)""",
          (order_id,actor["sub"],restaurant["id"],int(body.total*100),
           canonical([i.model_dump(mode="json") for i in body.items]),
           delivery.lat if delivery else customer["lat"],delivery.lng if delivery else customer["lng"],
           pickup.lat if pickup else restaurant["lat"],pickup.lng if pickup else restaurant["lng"],
           now,now,key,request_hash))
        row=get_order(conn,order_id)
        emit(conn,row,"status",settings,now)
        return order_json(conn,row,settings,now),True

def change_status(db,settings,actor,order_id,target):
    now=time.time()
    with db.write() as conn:
        row=get_order(conn,order_id)
        authorize_order(row,actor)
        current=row["status"]
        role=actor["role"]
        if target==current:
            return order_json(conn,row,settings)
        required={("PLACED","ACCEPTED"):"restaurant",("ACCEPTED","READY"):"restaurant",
                  ("READY","PICKED_UP"):"rider",("PICKED_UP","DELIVERED"):"rider"}
        if target=="CANCELLED":
            # Customers may cancel before preparation completes; restaurant/admin may cancel pre-pickup.
            legal=current in ("PLACED","ACCEPTED") and role in ("customer","restaurant","admin")
            legal=legal or (current=="READY" and role in ("restaurant","admin"))
            if not legal:
                raise APIError(409,"INVALID_TRANSITION","Cannot cancel in this state or role")
        else:
            allowed=required.get((current,target))
            if not allowed:
                raise APIError(409,"INVALID_TRANSITION",f"Cannot transition {current} to {target}")
            if role not in (allowed,"admin"):
                raise APIError(403,"FORBIDDEN",f"Only {allowed} or admin can set {target}")
            if target=="ACCEPTED" and not row["paid"]:
                raise APIError(409,"PAYMENT_REQUIRED","Payment must succeed before acceptance")
            if target=="PICKED_UP" and not row["rider_id"]:
                raise APIError(409,"RIDER_REQUIRED","An assigned rider must accept first")
        column={"READY":"ready_at","PICKED_UP":"picked_up_at","DELIVERED":"delivered_at"}.get(target)
        if column:
            conn.execute(f"UPDATE orders SET status=?,updated_at=?,{column}=? WHERE id=?",(target,now,now,order_id))
        else:
            conn.execute("UPDATE orders SET status=?,updated_at=? WHERE id=?",(target,now,order_id))
        if target=="READY":
            enqueue(conn,order_id,now)
        if target=="CANCELLED":
            conn.execute("UPDATE offers SET status='CANCELLED' WHERE order_id=? AND status='PENDING'",(order_id,))
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(order_id,))
        updated=get_order(conn,order_id)
        emit(conn,updated,"status",settings,now)
        return order_json(conn,updated,settings,now)

def location_ping(db,settings,actor,rider_id,lat,lng):
    rider_authorize(actor,rider_id)
    now=time.time()
    with db.write() as conn:
        rider=get_actor(conn,rider_id,"rider")
        # Authoritative server receipt time; supplied client timestamps cannot fake online state.
        conn.execute("UPDATE actors SET lat=?,lng=?,last_seen=?,offline_notified=0 WHERE id=?",(lat,lng,now,rider_id))
        put_location(conn,rider["seq"],lat,lng)
        orders=conn.execute("SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider_id,)).fetchall()
        for row in orders:
            emit(conn,row,"location",settings,now)
    return {"id":rider_id,"lat":lat,"lng":lng,"online":True,"timestamp":now}

def list_offers(db,settings,actor,rider_id):
    rider_authorize(actor,rider_id)
    now=time.time()
    with db.read() as conn:
        get_actor(conn,rider_id,"rider")
        rows=conn.execute("SELECT id,order_id,expires_at FROM offers WHERE rider_id=? AND status='PENDING' AND expires_at>? ORDER BY created_at",
                          (rider_id,now)).fetchall()
        return {"offers":[{"offer_id":r["id"],"order_id":r["order_id"]} for r in rows]}

def accept_offer(db,settings,actor,rider_id,offer_id):
    rider_authorize(actor,rider_id)
    with db.write() as conn:
        # Evaluate expiration AFTER acquiring the write lock, not when the HTTP request started.
        now=time.time()
        rider=get_actor(conn,rider_id,"rider")
        offer=conn.execute("SELECT * FROM offers WHERE id=? AND rider_id=?",(offer_id,rider_id)).fetchone()
        if not offer:
            raise APIError(404,"OFFER_NOT_FOUND","Offer not found")
        row=get_order(conn,offer["order_id"])
        if offer["status"]=="ACCEPTED" and row["rider_id"]==rider_id:
            return order_json(conn,row,settings,now)
        if offer["status"]!="PENDING" or offer["expires_at"]<=now:
            raise APIError(409,"OFFER_EXPIRED","Offer is no longer available")
        if row["status"]!="READY" or row["rider_id"] is not None:
            raise APIError(409,"ORDER_UNAVAILABLE","Order is no longer available")
        if rider["last_seen"] is None or now-rider["last_seen"]>=settings.offline_after:
            raise APIError(409,"RIDER_OFFLINE","Send a location ping before accepting")
        active=conn.execute("SELECT count(*) FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP')",(rider_id,)).fetchone()[0]
        if active>=rider["capacity"]:
            raise APIError(409,"CAPACITY_EXCEEDED","Rider capacity reached")
        updated=conn.execute("UPDATE orders SET rider_id=?,assigned_at=?,updated_at=? WHERE id=? AND rider_id IS NULL AND status='READY'",
                             (rider_id,now,now,row["id"]))
        if updated.rowcount!=1:
            raise APIError(409,"ORDER_UNAVAILABLE","Order is already assigned")
        conn.execute("UPDATE offers SET status='ACCEPTED' WHERE id=?",(offer_id,))
        conn.execute("UPDATE offers SET status='CANCELLED' WHERE order_id=? AND status='PENDING'",(row["id"],))
        conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(row["id"],))
        updated_row=get_order(conn,row["id"])
        emit(conn,updated_row,"assignment",settings,now)
        return order_json(conn,updated_row,settings,now)

def dispatch_one(db,settings,order_id):
    """Process a due queue item transactionally; safe to run from multiple workers."""
    with db.write() as conn:
        now=time.time()
        job=conn.execute("SELECT * FROM dispatch_jobs WHERE order_id=? AND due_at<=?",(order_id,now)).fetchone()
        if not job:
            return
        row=get_order(conn,order_id)
        if row["status"]!="READY" or row["rider_id"]:
            conn.execute("DELETE FROM dispatch_jobs WHERE order_id=?",(order_id,))
            return
        conn.execute("UPDATE offers SET status='EXPIRED' WHERE order_id=? AND status='PENDING' AND expires_at<=?",(order_id,now))
        pending=conn.execute("SELECT * FROM offers WHERE order_id=? AND status='PENDING'",(order_id,)).fetchone()
        if pending:
            enqueue(conn,order_id,pending["expires_at"])
            return
        candidates=nearby(conn,row["pickup_lat"],row["pickup_lng"],settings.dispatch_radius_km,now-settings.offline_after,now)
        # Offer the next available rider rather than immediately repeating a timeout.
        history=conn.execute("SELECT rider_id,max(created_at) AS last FROM offers WHERE order_id=? GROUP BY rider_id",(order_id,)).fetchall()
        tried={r["rider_id"]:r["last"] for r in history}
        fresh=[(d,r) for d,r in candidates if r["id"] not in tried]
        if fresh:
            chosen=fresh[0][1]
        elif candidates:
            # After all available riders have been tried, retry the least recently offered.
            chosen=min(candidates,key=lambda x:(tried[x[1]["id"]],x[0]))[1]
        else:
            conn.execute("UPDATE dispatch_jobs SET due_at=?,attempts=attempts+1 WHERE order_id=?",(now+settings.retry_delay,order_id))
            return
        expires=now+settings.offer_ttl
        conn.execute("INSERT INTO offers(id,order_id,rider_id,status,created_at,expires_at) VALUES (?,?,?,'PENDING',?,?)",
                     (uid(),order_id,chosen["id"],now,expires))
        conn.execute("UPDATE dispatch_jobs SET due_at=?,attempts=attempts+1 WHERE order_id=?",(expires,order_id))
        emit(conn,row,"offer",settings,now)
