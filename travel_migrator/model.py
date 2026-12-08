import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from secrets import randbits

TAIPEI = timezone(timedelta(hours=8))
START = datetime(2024, 3, 1, tzinfo=TAIPEI).astimezone(UTC)
PENDING = "待分類"
DRY = "dry"
TEST = "test"
LIVE = "live"


def local_date(value):
    return datetime.fromisoformat(value).astimezone(TAIPEI).isoformat(timespec="seconds")


def token():
    return randbits(63) or 1


@dataclass(frozen=True)
class Peer:
    id: int
    title: str
    broadcast: bool = False
    forum: bool = False
    public: bool = False
    participants: int | None = None


def validate_pair(source, target):
    if source.id == target.id:
        raise ValueError("來源與目的地必須是不同的聊天。")
    if not source.broadcast or source.public:
        raise ValueError("來源必須是私人廣播頻道。")
    if not target.forum or target.public:
        raise ValueError("目的地必須是私人 Topics 超級群組。")


@dataclass
class Message:
    id: int
    date: str
    text: str = ""
    links: list = field(default_factory=list)
    evidence: dict = field(default_factory=dict)
    media: dict = field(default_factory=dict)
    album: int | None = None
    reply: int | None = None
    protected: bool = False
    service: bool = False
    topic: int | None = None
    origin: tuple | None = None
    original_link: str = ""
    entities: list = field(default_factory=list)
    attributes: dict = field(default_factory=dict)

    def data(self):
        return asdict(self)


def fingerprint(msg):
    # Exclude mutable views and reactions, but bind the content, identity, album and topic.
    payload = (msg.id, msg.date, msg.text, msg.links, msg.entities, msg.media, msg.album,
               msg.topic, msg.origin, msg.protected, msg.service, msg.reply)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class RemovalPermit:
    operation: str
    pair: tuple
    old_topic: int
    new_topic: int
    old_name: str
    new_name: str
    # Entries are (old ID, old fingerprint, new ID, new fingerprint).
    entries: tuple
    confirmation: str


@dataclass(frozen=True)
class Classification:
    topic: str = PENDING
    country: str = ""
    city: str = ""
    kind: str = ""
    score: float = 0.0
    reasons: tuple = ()
    region: str = ""
    candidates: tuple = ()


class Flood(Exception):
    def __init__(self, seconds):
        self.seconds = seconds


class Rejected(Exception):
    """The server definitively rejected the entire operation."""


def compare(source, target, topic):
    checks = {}
    if target is None:
        return {"問題": ["找不到目的地訊息"], "附件": "未驗證", "無法保留": []}
    if source is None:
        return {"問題": ["找不到目前的來源訊息"], "附件": "未驗證", "無法保留": []}
    issues = []
    if source.text != target.text:
        issues.append("文字不同")
    if source.links != target.links or source.entities != target.entities:
        issues.append("連結或文字格式不同")
    if target.topic != topic:
        issues.append("目的地 Topic 不同")
    missing = []
    if not target.origin:
        missing.append("可識別的原始來源標頭")
    elif source.origin and tuple(source.origin) != tuple(target.origin):
        missing.append("原始轉傳標頭")
    if source.reply or source.attributes.get("跨聊天回覆"):
        missing.append("原始回覆關係")
    for key in ("views", "forwards", "replies", "reactions", "edit_date", "post_author", "pinned"):
        if source.attributes.get(key):
            missing.append(key)
    if source.date != target.date:
        missing.append("訊息顯示日期")
    if source.id != target.id:
        missing.append("原始訊息 ID")
    media_issues = []
    for key in ("kind", "mime", "name", "size", "id", "details"):
        expected = source.media.get(key)
        actual = target.media.get(key)
        if expected != actual and (expected is not None or key == "kind"):
            media_issues.append(key)
    if media_issues:
        issues.append("附件欄位不同：" + "、".join(media_issues))
    checks["附件"] = (
        "欄位不符" if media_issues else
        "無附件" if not source.media else
        "可取得欄位相符" if source.media.get("id") is not None or source.media.get("details")
        else "僅可核對媒體類型或已知欄位"
    )
    checks["問題"] = issues
    checks["無法保留"] = missing
    checks["來源媒體"] = source.media
    checks["目的媒體"] = target.media
    return checks
