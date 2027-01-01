"""The tenant comes from a signed token and nowhere else: no header, path or body can name one."""

from dataclasses import dataclass

import jwt


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class Principal:
    subject: str
    tenant: str
    roles: frozenset[str]


def verify(token: str, public_key: str, issuer: str, audience: str) -> Principal:
    try:
        claims = jwt.decode(
            token, public_key, algorithms=["RS256"], issuer=issuer, audience=audience,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
    except jwt.PyJWTError as e:
        raise AuthError("invalid token") from e
    tenant, roles = claims.get("tenant"), claims.get("roles")
    if not isinstance(tenant, str) or not tenant or not isinstance(roles, list):
        raise AuthError("token lacks tenant or roles")
    return Principal(claims["sub"], tenant, frozenset(r for r in roles if isinstance(r, str)))
