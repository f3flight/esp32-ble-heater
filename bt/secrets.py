import os

VAR = "var"
SECRETS_FILE = f"{VAR}/ble_secrets.repr"


class SecretStore:
    """Persists BLE bonding keys to flash so pairing survives reboots."""

    def __init__(self) -> None:
        self.secrets: dict[int, dict[bytes, bytes]] = {}
        self.load()

    def load(self) -> None:
        try:
            with open(SECRETS_FILE, "r") as f:
                self.secrets = eval(f.read())
        except Exception:
            pass

    def save(self) -> None:
        try:
            os.mkdir(VAR)
        except OSError:
            pass
        with open(SECRETS_FILE, "w") as f:
            f.write(repr(self.secrets))

    def get_secret(self, sec_type: int, index: int, key: bytes | None) -> bytes | None:
        bucket: dict[bytes, bytes] = self.secrets.get(sec_type, {})
        if key is None:
            return next((v for i, v in enumerate(bucket.values()) if i == index), None)
        return bucket.get(key)

    def set_secret(self, sec_type: int, key: bytes, value: bytes | None) -> bool:
        if value is None:
            if self.secrets.get(sec_type, {}).pop(key, None) is None:
                return False
        else:
            self.secrets.setdefault(sec_type, {})[key] = value
        self.save()
        return True