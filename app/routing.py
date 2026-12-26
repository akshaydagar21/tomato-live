"""Small-batch route planning with pickup-before-delivery precedence."""
from itertools import permutations
from .geo import distance_km

def plan_route(lat,lng,orders):
    stops=[]
    pending_pickup=set()
    for o in orders:
        if o["status"]=="READY":
            pending_pickup.add(o["id"])
            stops.append({"order_id":o["id"],"action":"PICKUP","lat":o["pickup_lat"],"lng":o["pickup_lng"]})
        stops.append({"order_id":o["id"],"action":"DELIVER","lat":o["delivery_lat"],"lng":o["delivery_lng"]})
    def cost(route):
        total=0.0
        current=(lat,lng)
        seen=set()
        for stop in route:
            if stop["action"]=="DELIVER" and stop["order_id"] in pending_pickup and stop["order_id"] not in seen:
                return float("inf")
            if stop["action"]=="PICKUP":
                seen.add(stop["order_id"])
            target=(stop["lat"],stop["lng"])
            total+=distance_km(*current,*target)
            current=target
        return total
    if len(stops)<=4:
        # At capacity two, at most 24 permutations: exact best precedence-respecting path.
        best=list(min(permutations(stops),key=cost)) if stops else []
    else:
        best=[]
        remaining=stops[:]
        picked=set()
        current=(lat,lng)
        while remaining:
            legal=[s for s in remaining if s["action"]=="PICKUP" or s["order_id"] not in pending_pickup or s["order_id"] in picked]
            stop=min(legal,key=lambda s:distance_km(*current,s["lat"],s["lng"]))
            best.append(stop)
            remaining.remove(stop)
            if stop["action"]=="PICKUP":
                picked.add(stop["order_id"])
            current=(stop["lat"],stop["lng"])
    current=(lat,lng)
    cumulative=0
    for stop in best:
        km=distance_km(*current,stop["lat"],stop["lng"])
        # 1.3x distance approximation, 20 km/h, 2 minutes service time at pickup.
        cumulative+=km*1.3*180 + (120 if stop["action"]=="PICKUP" else 0)
        stop["eta_seconds"]=max(15,round(cumulative))
        current=(stop["lat"],stop["lng"])
    return {"stops":best,"estimated_distance_km":round(cost(best)*1.3,3)}

def route_for_rider(conn,rider):
    orders=conn.execute("SELECT * FROM orders WHERE rider_id=? AND status IN ('READY','PICKED_UP') ORDER BY created_at",(rider["id"],)).fetchall()
    return plan_route(rider["lat"],rider["lng"],orders)
