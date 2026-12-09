class PeerError(Exception):
    def __init__(self, code: str, message: str, status: int = 409, *, temporary: bool = False):
        self.code = code
        self.message = message
        self.status = status
        self.temporary = temporary
        super().__init__(message)

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}
