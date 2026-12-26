import unittest
from app.routing import plan_route
from app.limits import RateLimiter
from app.errors import APIError

class BonusTests(unittest.TestCase):
    def test_two_orders_one_optimized_route(self):
        orders=[
          {"id":"one","status":"READY","pickup_lat":28.6,"pickup_lng":77.2,"delivery_lat":28.62,"delivery_lng":77.2},
          {"id":"two","status":"READY","pickup_lat":28.6001,"pickup_lng":77.2,"delivery_lat":28.621,"delivery_lng":77.2}]
        plan=plan_route(28.5999,77.2,orders)
        stops=plan["stops"]
        self.assertEqual(len(stops),4)
        self.assertEqual([s["action"] for s in stops[:2]],["PICKUP","PICKUP"])
        for oid in ("one","two"):
            self.assertEqual([s["action"] for s in stops if s["order_id"]==oid],["PICKUP","DELIVER"])
        self.assertEqual([s["eta_seconds"] for s in stops],sorted(s["eta_seconds"] for s in stops))

    def test_rate_limit_blocks_burst(self):
        limiter=RateLimiter()
        limiter.allow("a","support",2)
        limiter.allow("a","support",2)
        with self.assertRaises(APIError) as exc:
            limiter.allow("a","support",2)
        self.assertEqual(exc.exception.status,429)
        limiter.allow("b","support",2)
