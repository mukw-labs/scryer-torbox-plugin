"""Provider wire types. Unknown optional fields are ignored, never echoed to clients."""

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt


class Fault(Exception):
    def __init__(
        self, message, code="permanent", delay=0, *, ambiguous=False, capacity=False
    ):
        super().__init__(message)
        self.code, self.delay = code, delay
        self.ambiguous, self.capacity = ambiguous, capacity


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    directory: str = ""
    split_protocols: bool = True
    min_file_bytes: int = Field(0, ge=0)
    exclude_extensions: str = ""
    exclude_samples: bool = False
    discard_partials: bool = False
    local_jobs: int = Field(2, ge=1, le=32)
    local_files: int = Field(2, ge=1, le=32)
    local_speed: int = Field(0, ge=0)
    enable_torrents: bool = True
    enable_usenet: bool = True
    cached_only: bool = False
    queue_capacity: bool = True
    allow_zip: bool = False
    seed: Literal["default", "1", "2", "3"] = "default"
    post_processing: int = Field(-1, ge=-1, le=3)
    poll_seconds: int = Field(30, ge=15, le=3600)
    torrent_hour: int = Field(30, ge=1, le=18000)
    usenet_hour: int = Field(30, ge=1, le=60)
    torrent_slots: int = Field(0, ge=0)
    usenet_slots: int = Field(0, ge=0)
    combined_slots: int = Field(0, ge=0)
    pause_acquisition: bool = False
    async_create: bool = False
    remote_remove: bool = False
    remote_cleanup: bool = False


class Local(BaseModel):
    jobs: int = Field(2, ge=1, le=32)
    files: int = Field(2, ge=1, le=32)
    bandwidth: int = Field(0, ge=0)
    file_bandwidth: int = Field(0, ge=0)
    free_bytes: int = Field(10 * 1024**3, ge=0)
    retries: int = Field(5, ge=0, le=100)
    stall: int = Field(120, ge=1)
    resume: bool = True
    timeout: int = Field(30, ge=1, le=120)


class Envelope(BaseModel):
    success: StrictBool
    error: str | None = None
    data: Any = None


class Account(BaseModel):
    id: int | str
    plan: int
    premium_expires_at: datetime | None = None
    additional_concurrent_slots: int = Field(0, ge=0)

    @property
    def usenet(self):
        expiry = self.premium_expires_at
        return self.plan == 2 and (
            expiry is None
            or expiry.replace(tzinfo=expiry.tzinfo or UTC) > datetime.now(UTC)
        )


class File(BaseModel):
    id: StrictInt = Field(ge=0)
    size: StrictInt = Field(ge=0)
    name: str = Field(min_length=1)
    infected: bool | None = False


class Remote(BaseModel):
    id: StrictInt = Field(ge=0)
    name: str
    hash: str
    name_override: str | None = None
    download_state: str = ""
    progress: float = Field(0, ge=0, le=1)
    size: int = Field(0, ge=0)
    active: bool = False
    download_finished: bool = False
    download_present: bool = False
    files: list[File] | None = None
    alternative_hashes: list[str] | None = None


class CreateOptions(BaseModel):
    name: str
    add_only_if_cached: bool

    def multipart_fields(self):
        return {
            name: str(value).lower() if isinstance(value, bool) else str(value)
            for name, value in self.model_dump(exclude_none=True).items()
        }


class TorrentCreate(CreateOptions):
    allow_zip: bool
    seed: Literal["1", "2", "3"] | None = None


class UsenetCreate(CreateOptions):
    post_processing: int = Field(ge=-1, le=3)
    password: str | None = None


class Created(BaseModel):
    hash: str
    torrent_id: StrictInt | None = Field(None, ge=0)
    usenetdownload_id: StrictInt | None = Field(None, ge=0)
    queued_id: StrictInt | None = Field(None, ge=0)


class Link(BaseModel):
    file_id: StrictInt
    success: StrictBool
    url: str | None = None


class Command(BaseModel):
    operation: str
    request: dict = Field(default_factory=dict)


class Message(BaseModel):
    instance: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    settings: Settings
    command: Command
