from decimal import Decimal
from typing import Any
from pydantic import BaseModel, Field, AliasChoices, model_validator, ConfigDict
from enum import Enum

class Status(str, Enum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"

class Coordinates(BaseModel):
    lat: float = Field(ge=-90, le=90, validation_alias=AliasChoices("lat","latitude"))
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng","lon","longitude"))

class ActorSeed(BaseModel):
    riders: int = Field(default=0, ge=0, le=1000)
    restaurants: int = Field(default=0, ge=0, le=1000)
    customers: int = Field(default=0, ge=0, le=1000)
    near: Coordinates
    rider_capacity: int = Field(default=2, ge=1, le=10)

class Item(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str | None = Field(default=None, max_length=200)
    item_id: str | None = None
    quantity: int = Field(default=1, ge=1, le=100, validation_alias=AliasChoices("quantity","qty"))
    price: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2,
                                 validation_alias=AliasChoices("price","unit_price","amount"))

class OrderCreate(BaseModel):
    model_config = ConfigDict(extra="allow")
    restaurant_id: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("restaurant_id","restaurantId"))
    items: list[Item] = Field(default_factory=list, max_length=100)
    total: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2,
        validation_alias=AliasChoices("total","amount","total_amount","totalAmount"))
    delivery_location: Coordinates | None = Field(default=None, validation_alias=AliasChoices(
        "delivery_location","dropoff_location","customer_location","deliveryLocation","dropoff"))
    pickup_location: Coordinates | None = Field(default=None, validation_alias=AliasChoices(
        "pickup_location","restaurant_location","pickupLocation","pickup"))
    customer_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_locations(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        for prefix, key in (("delivery","delivery_location"),("dropoff","delivery_location"),("customer","delivery_location"),("pickup","pickup_location"),("restaurant","pickup_location")):
            if data.get(key) is None and data.get(prefix+"_lat") is not None:
                data[key] = {"lat":data[prefix+"_lat"], "lng":data.get(prefix+"_lng",data.get(prefix+"_lon"))}
        if "delivery_location" not in data and isinstance(data.get("delivery_address"), dict):
            if "lat" in data["delivery_address"] or "latitude" in data["delivery_address"]:
                data["delivery_location"] = data["delivery_address"]
        return data

    @model_validator(mode="after")
    def total_required(self):
        if self.total is None:
            if not self.items or any(item.price is None for item in self.items):
                raise ValueError("Provide total or item prices")
            self.total = sum(item.price*item.quantity for item in self.items)
        if self.total <= 0 or self.total > Decimal("99999999.99"):
            raise ValueError("Invalid order total")
        return self

class StatusChange(BaseModel):
    status: Status
    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if isinstance(data, dict) and isinstance(data.get("status"), str):
            data = {**data, "status": data["status"].upper().replace("CANCELED","CANCELLED")}
        return data

class LocationPing(Coordinates):
    @model_validator(mode="before")
    @classmethod
    def unwrap(cls, data):
        if isinstance(data, dict) and isinstance(data.get("location"), dict):
            return data["location"]
        return data

class SupportAsk(BaseModel):
    question: str = Field(min_length=1, max_length=1000, validation_alias=AliasChoices("question","message","query"))
    order_id: str | None = Field(default=None, max_length=100, validation_alias=AliasChoices("order_id","orderId"))

class PaymentData(BaseModel):
    order_id: str = Field(min_length=1, max_length=100)
    amount: Decimal = Field(gt=0, max_digits=10, decimal_places=2)

class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: str = Field(min_length=1, max_length=100)
    data: PaymentData

class Registration(BaseModel):
    username: str = Field(min_length=3, max_length=100, pattern=r"^[A-Za-z0-9_.@+-]+$")
    password: str = Field(min_length=8, max_length=200)
    location: Coordinates

class Login(BaseModel):
    username: str = Field(min_length=3,max_length=100)
    password: str = Field(min_length=8,max_length=200)

class ActorCreate(Registration):
    role: str = Field(pattern=r"^(customer|restaurant|rider|admin)$")
    capacity: int = Field(default=2,ge=1,le=10)
