import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    app_dsn: str
    worker_dsn: str
    jwt_public_key: str
    jwt_issuer: str
    jwt_audience: str
    assessor: str
    model: str

    @classmethod
    def from_env(cls) -> "Settings":
        key_file = os.environ["COVERFORGE_JWT_PUBLIC_KEY_FILE"]
        with open(key_file) as f:
            key = f.read()
        return cls(
            app_dsn=os.environ["COVERFORGE_APP_DSN"],
            worker_dsn=os.environ["COVERFORGE_WORKER_DSN"],
            jwt_public_key=key,
            jwt_issuer=os.environ.get("COVERFORGE_JWT_ISSUER", "coverforge-dev"),
            jwt_audience=os.environ.get("COVERFORGE_JWT_AUDIENCE", "coverforge"),
            assessor=os.environ.get("COVERFORGE_ASSESSOR", "simulated"),
            model=os.environ.get("COVERFORGE_MODEL", "claude-opus-5-6"),
        )
