"""Grounded tool-calling support. Model may choose a tool; it cannot invent the answer."""
import json
import re
import time
import httpx
from .errors import APIError
from .service import get_order, authorize_order, order_json

TOOLS=[
    {"type":"function","function":{"name":"get_order_tracking","description":"Get current verified order status, rider location and delivery ETA.","parameters":{"type":"object","properties":{},"additionalProperties":False}}},
    {"type":"function","function":{"name":"classify_order_delay","description":"Classify why an order is waiting or late using verified order, payment, dispatch and rider data.","parameters":{"type":"object","properties":{},"additionalProperties":False}}}
]

def select_tool(settings,question):
    if settings.ai_key:
        try:
            with httpx.Client(timeout=4,trust_env=False) as client:
                response=client.post(settings.ai_base_url.rstrip("/")+"/chat/completions",
                  headers={"Authorization":"Bearer "+settings.ai_key},
                  json={"model":settings.ai_model,"messages":[{"role":"system","content":"Choose ONE available tool for the question. Do not answer or invent information."},
                          {"role":"user","content":question}],"tools":TOOLS,"tool_choice":"required"})
                response.raise_for_status()
                name=response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["name"]
                if name in ("get_order_tracking","classify_order_delay"):
                    return name,"model"
        except (httpx.HTTPError,KeyError,IndexError,ValueError,TypeError):
            pass
    words=question.lower()
    delay=any(x in words for x in ("late","delay","why","waiting","stuck","slow","taking so long"))
    return ("classify_order_delay" if delay else "get_order_tracking"),"local"

def resolve_order(conn,actor,body):
    order_id=body.order_id
    if not order_id:
        match=re.search(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",body.question,re.I)
        if match:
            order_id=match.group()
    if not order_id and actor["role"]=="customer":
        row=conn.execute("SELECT id FROM orders WHERE customer_id=? ORDER BY created_at DESC LIMIT 1",(actor["sub"],)).fetchone()
        order_id=row["id"] if row else None
    if not order_id:
        raise APIError(422,"ORDER_ID_REQUIRED","Provide an order_id")
    row=get_order(conn,order_id)
    authorize_order(row,actor)
    return row

def tracking_tool(conn,row,settings):
    return order_json(conn,row,settings)

def delay_tool(conn,row,settings):
    snap=tracking_tool(conn,row,settings)
    status=snap["status"]
    if status=="CANCELLED":
        code,description="CANCELLED","The order was cancelled."
    elif status=="DELIVERED":
        code,description="DELIVERED","The order has been delivered."
    elif not snap["paid"]:
        code,description="PAYMENT_PENDING","Payment has not been confirmed."
    elif status=="PLACED":
        code,description="AWAITING_RESTAURANT","Payment succeeded; the restaurant has not accepted the order yet."
    elif status=="ACCEPTED":
        code,description="FOOD_PREPARATION","The restaurant is preparing the food."
    elif not snap["rider_id"]:
        offer=conn.execute("SELECT id FROM offers WHERE order_id=? AND status='PENDING' AND expires_at>?",(row["id"],time.time())).fetchone()
        if offer:
            code,description="AWAITING_RIDER_ACCEPTANCE","The order is ready and a rider offer is awaiting acceptance."
        else:
            code,description="AWAITING_DISPATCH","The order is ready and is waiting for an available rider to be assigned."
    elif not snap["rider_location"] or not snap["rider_location"]["online"]:
        code,description="RIDER_LOCATION_STALE","The assigned rider has not sent a recent location update; a current ETA is unavailable."
    elif status=="READY":
        code,description="AWAITING_PICKUP","A rider accepted the order but pickup has not been confirmed."
    else:
        code,description="IN_TRANSIT","Pickup is confirmed and the order is in transit. There is no verified specific cause of delay."
    return {"reason_code":code,"reason":description,"order":snap}

def ask(db,settings,actor,body):
    # Authorize before invoking any model; the model only selects a fixed, parameterless tool.
    with db.read() as conn:
        order_id=resolve_order(conn,actor,body)["id"]
    name,mode=select_tool(settings,body.question)
    with db.read() as conn:
        row=get_order(conn,order_id)
        authorize_order(row,actor)
        result=delay_tool(conn,row,settings) if name=="classify_order_delay" else tracking_tool(conn,row,settings)
    snap=result["order"] if name=="classify_order_delay" else result
    reason=result.get("reason") if name=="classify_order_delay" else None
    statuses={"PLACED":"Your order has been placed.","ACCEPTED":"The restaurant is preparing your order.",
        "READY":"Your order is ready for pickup.","PICKED_UP":"Your rider has picked up your order.",
        "DELIVERED":"Your order has been delivered.","CANCELLED":"Your order was cancelled."}
    answer=reason or statuses[snap["status"]]
    if not reason and snap["status"]=="READY":
        answer+=" A rider is assigned." if snap["rider_id"] else " It is awaiting rider assignment."
    if snap["eta_minutes"] is not None and snap["status"] not in ("DELIVERED","CANCELLED"):
        answer+=f" Estimated delivery in {max(1,round(snap['eta_minutes']))} minute(s)."
    elif snap["status"] not in ("DELIVERED","CANCELLED"):
        answer+=" A reliable live ETA is not available yet."
    return {"answer":answer,"order_id":snap["id"],"status":snap["status"],
            "eta_seconds":snap["eta_seconds"],"reason_code":result.get("reason_code"),
            "tool_calls":[{"name":name,"result":result}],"tool_selection":mode}
