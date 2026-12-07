"""Verify an upstream identity token; no trust in unsigned subject/role headers.

Platform owns interactive company sign-in and supplies its actual issuer/audience
and reviewed public JWKS mount. No IdP, password flow or signing key is bundled.
"""
import json
import time

import jwt

from rev.app_store import StoreError


class IdentityVerifier:
    def __init__(self, settings):
        self.settings = settings
        raw = settings.identity_jwks_path.read_bytes()
        if len(raw) > 64_000:
            raise ValueError("Identity public-key set exceeds its bound")
        document = json.loads(raw)
        if any(set(key) & {"d","p","q","dp","dq","qi","oth","k"} for key in document.get("keys", [])):
            raise ValueError("Identity mount must contain public keys only")
        keys = jwt.PyJWKSet.from_dict(document).keys
        if (not 1 <= len(keys) <= 10 or len({key.key_id for key in keys}) != len(keys)
                or any(not isinstance(key.key_id,str) or not key.key_id for key in keys)):
            raise ValueError("A bounded unique public-key set is required")
        self.keys = {key.key_id:key for key in keys
                     if key.key_type == "RSA" and key.public_key_use in (None,"sig") and key.algorithm_name == "RS256"
                     and key.key.key_size >= 2048}
        if not self.keys:
            raise ValueError("Reviewed RS256 signing keys are required")

    def subject(self, headers):
        value = headers.get(self.settings.identity_header, "")
        if self.settings.identity_header == "authorization":
            if not value.startswith("Bearer "):
                raise StoreError("authentication_required",401)
            value = value[7:]
        if not value or len(value) > 8192:
            raise StoreError("authentication_required",401)
        try:
            header = jwt.get_unverified_header(value)
            if header.get("alg") != "RS256" or header.get("crit") or header.get("kid") not in self.keys:
                raise ValueError("Unapproved token header")
            claims = jwt.decode(value,self.keys[header["kid"]].key,algorithms=["RS256"],
                issuer=self.settings.identity_issuer,audience=self.settings.identity_audience,
                options={"require":["exp","iat","iss","aud","sub"]},leeway=5)
            subject = claims["sub"]
            if not isinstance(subject,str) or subject not in self.settings.allowed_subjects:
                raise StoreError("identity_not_authorized",403)
            if (type(claims["exp"]) is not int or type(claims["iat"]) is not int
                    or not 0 < claims["exp"] - claims["iat"] <= 86400 or claims["iat"] > time.time()+5):
                raise ValueError("Invalid token lifetime")
            return subject
        except StoreError:
            raise
        except (jwt.PyJWTError, ValueError, TypeError, KeyError):
            raise StoreError("authentication_required",401) from None
