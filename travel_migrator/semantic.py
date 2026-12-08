import json

from .model import PENDING, Classification

PROFILES = {
    "機票": "機票 航班 機場買票 Flights airline 航空券 航班 예약 항공편",
    "住宿": "住宿 酒店 飯店 訂房 民宿 accommodation hotel ホテル 숙소",
    "信用卡": "信用卡旅遊優惠 刷卡回饋 機場貴賓室 credit card クレジットカード",
    "交通": "旅遊交通 鐵路 地鐵 租車 大眾運輸 transportation train 地下鉄 교통",
    "網卡": "手機網路 上網 eSIM SIM card roaming ポケットWiFi 유심",
    "美食": "旅遊美食 餐廳 市場料理 推薦吃什麼 food restaurant グルメ 맛집",
    "景點": "旅遊景點 博物館 公園 觀光 attractions sightseeing 観光 관광 명소",
    "購物": "旅遊購物 百貨 退稅 shopping outlet 買い物 쇼핑",
    "其他旅遊資訊": "旅行規劃 行程 簽證 旅遊保險 itinerary visa 旅程 여행 일정",
}


class LocalSemantic:
    """Opt-in type classification from a local model directory. Geolocation stays rules-only."""

    def __init__(self, model_path, device, loader=None):
        if not model_path.is_dir():
            raise ValueError("請指定已下載至本機的 Embedding 模型資料夾。")
        self.path, self.device = model_path, device
        self.loader = loader or self.load
        self.model = None
        self.profiles = None
        self.actual_device = None

    @staticmethod
    def load(path, device):
        modules = json.loads((path / "modules.json").read_text(encoding="utf-8"))
        allowed = {"sentence_transformers.models.Transformer", "sentence_transformers.models.Pooling",
                   "sentence_transformers.models.Normalize"}
        root = path.resolve()
        if not isinstance(modules, list) or not modules or any(
            module["type"] not in allowed or not (root / module["path"]).resolve().is_relative_to(root)
            for module in modules
        ):
            raise ValueError("模型使用未支援的模組，只接受本機 Transformer、Pooling 或 Normalize。")
        from sentence_transformers import SentenceTransformer
        return SentenceTransformer(
            str(path), device=device, local_files_only=True, trust_remote_code=False,
            model_kwargs={"use_safetensors": True},
        )

    def vectors(self, text):
        import torch
        preferred = "cuda" if self.device == "CUDA" and torch.cuda.is_available() else "cpu"
        device = self.actual_device or preferred

        def encode(current):
            if self.model is None:
                self.model = self.loader(self.path, current)
                self.profiles = self.model.encode(list(PROFILES.values()), normalize_embeddings=True)
                self.actual_device = current
            return self.model.encode([text], normalize_embeddings=True)[0] @ self.profiles.T

        try:
            return encode(device)
        except (RuntimeError, OSError):
            if device != "cuda":
                raise
            self.model = None
            return encode("cpu")

    def suggest(self, label, messages):
        if label.topic != PENDING or any(m.protected or m.service for m in messages):
            return label
        if any("矛盾" in reason or "多個資訊類型" in reason for reason in label.reasons):
            return label
        from .classify import URLS
        text = "\n".join(URLS.sub(" ", m.text + "\n" + (m.evidence.get("預覽") or "")) for m in messages)[:1800]
        if len(text.strip()) < 16:
            return label
        scores = sorted(zip(self.vectors(text), PROFILES), reverse=True)
        score, kind = scores[0]
        if score < 0.66 or score - scores[1][0] < 0.12:
            return label
        return Classification(kind, kind=kind, score=float(score), candidates=label.candidates,
                              reasons=(*label.reasons, f"本機語意模型類型建議（{self.actual_device}）"))
