import hashlib
import hmac
import time
from pydantic import ValidationError
from .errors import APIError
from .schemas import PaymentEvent
from .service import get_order, emit

def verify_signature(settings,raw,header):
    try:
        fields={}
        for part in header.split(","):
            k,v=part.strip().split("=",1)
            if k in fields:
                raise ValueError()
            fields[k]=v
        timestamp=int(fields["t"])
        supplied=fields["v1"]
        if len(supplied)!=64 or abs(time.time()-timestamp)>settings.webhook_tolerance:
            raise ValueError()
        expected=hmac.new(settings.webhook_secret.encode(),str(timestamp).encode()+b"."+raw,hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,supplied):
            raise ValueError()
    except (KeyError,ValueError,AttributeError,TypeError):
        raise APIError(401,"INVALID_SIGNATURE","Missing, invalid or expired webhook signature")

def handle_payment(db,settings,raw,header):
    verify_signature(settings,raw,header)
    try:
        event=PaymentEvent.model_validate_json(raw)
    except ValidationError as exc:
        raise APIError(422,"VALIDATION_ERROR","Invalid payment payload") from exc
    if event.type!="payment.succeeded":
        raise APIError(422,"UNSUPPORTED_EVENT","Unsupported payment event type")
    digest=hashlib.sha256(raw).hexdigest()
    with db.write() as conn:
        now=time.time()
        prior=conn.execute("SELECT * FROM payment_events WHERE id=?",(event.id,)).fetchone()
        if prior:
            if prior["body_hash"]!=digest:
                raise APIError(409,"REPLAY_CONFLICT","Event ID already used for a different payload")
            return {"received":True,"duplicate":True}
        row=get_order(conn,event.data.order_id)
        if int(event.data.amount*100)!=row["total_cents"]:
            raise APIError(409,"AMOUNT_MISMATCH","Payment amount does not match order total")
        if row["status"]=="CANCELLED":
            raise APIError(409,"ORDER_CANCELLED","Cannot pay a cancelled order")
        conn.execute("INSERT INTO payment_events VALUES (?,?,?,?)",(event.id,row["id"],digest,now))
        if not row["paid"]:
            conn.execute("UPDATE orders SET paid=1,updated_at=? WHERE id=?",(now,row["id"]))
            emit(conn,get_order(conn,row["id"]),"payment",settings,now)
        return {"received":True,"duplicate":bool(row["paid"])}
