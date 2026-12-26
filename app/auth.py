import hashlib
import hmac
import secrets
import time
import jwt
from .errors import APIError

def issue_token(settings, actor_id, role):
    now = int(time.time())
    return jwt.encode({"sub":actor_id,"role":role,"iat":now,"exp":now+86400,
                       "iss":"tomato-live","aud":"tomato-api"}, settings.jwt_secret, algorithm="HS256")

def decode_token(settings, token):
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"],
                             issuer="tomato-live", audience="tomato-api",
                             options={"require":["sub","role","iat","exp"]})
        if payload["role"] not in {"customer","restaurant","rider","admin"}:
            raise ValueError()
        return payload
    except (jwt.PyJWTError, ValueError, TypeError):
        raise APIError(401,"UNAUTHENTICATED","Invalid or expired token")

def password_hash(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(),salt=salt,n=2**14,r=8,p=1)
    return salt.hex()+":"+digest.hex()

def verify_password(password, encoded):
    if not encoded:
        return False
    salt, digest = encoded.split(":")
    computed = hashlib.scrypt(password.encode(),salt=bytes.fromhex(salt),n=2**14,r=8,p=1)
    return hmac.compare_digest(computed.hex(),digest)
