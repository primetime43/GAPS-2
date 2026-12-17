from dataclasses import dataclass, field


@dataclass(frozen=True)
class ItemServerConnection:
    base_url: str
    api_key: str = field(repr=False)
    user_id: str | None = None

    @property
    def items_url(self) -> str:
        if self.user_id:
            return f'{self.base_url}/Users/{self.user_id}/Items'
        return f'{self.base_url}/Items'
