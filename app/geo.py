import math

def distance_km(lat1, lng1, lat2, lng2):
    a,b = math.radians(lat1),math.radians(lat2)
    x = math.sin((b-a)/2)**2 + math.cos(a)*math.cos(b)*math.sin(math.radians(lng2-lng1)/2)**2
    return 6371.0088*2*math.asin(math.sqrt(min(1,max(0,x))))

def bounding_box(lat,lng,radius):
    dlat=radius/110.574
    dlng=min(180,radius/(111.32*max(.00001,abs(math.cos(math.radians(lat))))))
    return max(-90,lat-dlat),min(90,lat+dlat),lng-dlng,lng+dlng

def put_location(conn, seq, lat,lng):
    conn.execute("INSERT OR REPLACE INTO rider_geo VALUES (?,?,?,?,?)",(seq,lat,lat,lng,lng))

def nearby(conn,lat,lng,radius,online_after,now):
    lo,hi,left,right=bounding_box(lat,lng,radius)
    if left < -180 or right > 180:
        # Longitude wraps at the international date line.
        longitude="(g.max_lng>=? OR g.min_lng<=?)"
        lng_args=(left if right>180 else left+360,right-360 if right>180 else right)
    else:
        longitude="g.max_lng>=? AND g.min_lng<=?"
        lng_args=(left,right)
    rows=conn.execute(f"""
      SELECT a.*,
        (SELECT count(*) FROM orders o WHERE o.rider_id=a.id AND o.status IN ('READY','PICKED_UP')) AS active_load,
        (SELECT count(*) FROM offers f WHERE f.rider_id=a.id AND f.status='PENDING' AND f.expires_at>?) AS reserved_load
      FROM rider_geo g JOIN actors a ON a.seq=g.seq
      WHERE g.max_lat>=? AND g.min_lat<=? AND {longitude}
        AND a.last_seen>? AND a.role='rider'
    """,(now,lo,hi,*lng_args,online_after)).fetchall()
    result=[]
    for r in rows:
        d=distance_km(lat,lng,r["lat"],r["lng"])
        if d<=radius and r["active_load"]+r["reserved_load"]<r["capacity"]:
            result.append((d,r))
    return sorted(result,key=lambda x:(x[0],x[1]["id"]))
