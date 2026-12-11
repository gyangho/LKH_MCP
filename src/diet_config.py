"""Operator-provisioned diet data location and end-user Access identity."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from diet_records import DietError, DietStore
from diet_permissions import protected_file


@dataclass(frozen=True)
class DietConfig:
    db_path: Path
    issuer: str
    audience: str
    subject: str = field(repr=False)
    jwks_file: Path
    signing_key: bytes = field(repr=False)

    @classmethod
    def from_env(cls):
        """Load configuration only after explicit opt-in. No DB creation on startup."""
        if os.environ.get("LKH_DIET_ENABLED") != "1":
            raise ValueError("Diet module is disabled")
        try:
            cfg_path = Path(os.environ["LKH_DIET_CONFIG"])
            if not cfg_path.is_absolute():
                raise ValueError
            cfg_path = protected_file(cfg_path, service=True, private=False)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            location = Path(cfg["database"])
            keys = Path(cfg["jwks_file"])
            secret = Path(cfg["signing_key_file"])
            if any(not p.is_absolute() for p in (location, keys, secret)):
                raise ValueError
            keys = protected_file(keys, service=True, private=False)
            secret = protected_file(secret, service=True)
            location = protected_file(location, service=True, must_exist=None)
            from settings_store import db_path
            forbidden = {db_path().resolve(), keys, secret, cfg_path.resolve()}
            if location.resolve() in forbidden or location.resolve().parent == db_path().resolve().parent:
                raise ValueError
            issuer = cfg["issuer"]
            u = urlsplit(issuer)
            if (u.scheme != "https" or not u.hostname or u.netloc != u.hostname
                    or u.path or u.query or u.fragment):
                raise ValueError
            if not all(isinstance(cfg[k], str) and cfg[k].strip() for k in ("audience","subject")):
                raise ValueError
            key = base64.b64decode(secret.read_bytes().strip(), validate=True)
            if len(key) < 32:
                raise ValueError
            return cls(location, issuer, cfg["audience"], cfg["subject"], keys, key)
        except (DietError, KeyError, ValueError, TypeError, OSError):
            raise ValueError("Diet configuration is incomplete or invalid") from None

    @property
    def owner(self):
        return hashlib.sha256(json.dumps([self.issuer, self.subject], separators=(",", ":")).encode()).hexdigest()

    def store(self):
        protected_file(self.db_path, service=True, must_exist=None)
        for suffix in ("-shm", "-wal", "-journal"):
            protected_file(Path(str(self.db_path) + suffix), service=True, must_exist=None)
        return DietStore(self.db_path, self.owner, self.signing_key)

    def verify(self, request):
        headers = request.headers.getlist("cf-access-jwt-assertion") if request is not None else []
        if len(headers) != 1 or len(headers[0]) > 16384:
            raise DietError("UNAUTHENTICATED")
        try:
            header = jwt.get_unverified_header(headers[0])
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
                raise DietError("UNAUTHENTICATED")
            trusted_keys = protected_file(self.jwks_file, service=True, private=False)
            document = json.loads(trusted_keys.read_text(encoding="utf-8"))
            keys = [k for k in document["keys"] if k.get("kid") == kid and k.get("kty") == "RSA"
                    and k.get("use","sig") == "sig" and k.get("alg","RS256") == "RS256"]
            if len(keys) != 1:
                raise DietError("UNAUTHENTICATED")
            public_key = jwt.PyJWK.from_dict(keys[0], algorithm="RS256").key
            if not isinstance(public_key, RSAPublicKey) or public_key.key_size < 2048:
                raise DietError("UNAUTHENTICATED")
            claims = jwt.decode(headers[0], public_key, algorithms=["RS256"], issuer=self.issuer,
                                audience=self.audience, options={"require":["iss","aud","exp","iat","sub"]})
        except (jwt.PyJWTError, ValueError, KeyError, TypeError, OSError, OverflowError):
            raise DietError("UNAUTHENTICATED") from None
        if (not secrets.compare_digest(claims["sub"].encode(), self.subject.encode())
                or claims.get("type") != "app" or not isinstance(claims.get("email"), str)
                or not claims["email"].strip() or "common_name" in claims):
            raise DietError("FORBIDDEN")
