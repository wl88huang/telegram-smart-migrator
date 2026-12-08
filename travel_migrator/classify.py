import math
import re
import unicodedata
from collections import defaultdict
from urllib.parse import parse_qs, unquote, urlsplit

from .geography import LOCALITIES, REGIONS
from .model import PENDING, Classification

COUNTRIES = {
    "TW": "台灣|臺灣|台湾|대만", "JP": "日本|일본", "KR": "韓國|韩国|韓国|한국|南韓|大韓民國",
    "TH": "泰國|泰国|タイ|태국", "VN": "越南|ベトナム|베트남", "SG": "新加坡|シンガポール|싱가포르",
    "MY": "馬來西亞|马来西亚", "PH": "菲律賓|菲律宾", "ID": "印尼|印度尼西亞",
    "HK": "香港|홍콩", "MO": "澳門|澳门", "CN": "中國|中国", "US": "美國|美国",
    "GB": "英國|英国|UK|United Kingdom", "FR": "法國|法国", "DE": "德國|德国",
    "IT": "義大利|意大利", "ES": "西班牙", "PT": "葡萄牙", "NL": "荷蘭|荷兰",
    "CH": "瑞士", "AT": "奧地利|奥地利", "CZ": "捷克", "IS": "冰島|冰岛", "GR": "希臘|希腊",
    "TR": "土耳其", "AU": "澳洲|澳大利亞", "NZ": "紐西蘭|新西兰", "CA": "加拿大",
}
CITIES = (
    ("JP", "東京", "Tokyo|東京|东京|도쿄"), ("JP", "大阪", "Osaka|大阪|오사카"),
    ("JP", "京都", "Kyoto|京都|교토"), ("JP", "福岡", "Fukuoka|福岡|福冈|후쿠오카"),
    ("JP", "札幌", "Sapporo|札幌|삿포로"), ("JP", "那霸", "Naha|那霸|那覇|나하"),
    ("JP", "名古屋", "Nagoya|名古屋|나고야"), ("JP", "橫濱", "Yokohama|橫濱|横浜"),
    ("JP", "神戶", "Kobe|神戶|神戸"), ("JP", "仙台", "Sendai|仙台"),
    ("KR", "首爾", "Seoul|首爾|首尔|ソウル|서울"), ("KR", "釜山", "Busan|Pusan|釜山|プサン|부산"),
    ("KR", "大邱", "Daegu|大邱|대구"), ("KR", "仁川", "Incheon|仁川|인천"),
    ("KR", "濟州", "Jeju City|濟州市|济州市|제주시"), ("KR", "慶州", "Gyeongju|慶州|경주"),
    ("TW", "台北", "Taipei|台北|臺北|타이베이"), ("TW", "新北", "New Taipei|新北"),
    ("TW", "高雄", "Kaohsiung|高雄"), ("TW", "台中", "Taichung|台中|臺中"),
    ("TW", "台南", "Tainan|台南|臺南"), ("TW", "花蓮", "Hualien|花蓮"), ("TW", "桃園", "Taoyuan|桃園"),
    ("TH", "曼谷", "Bangkok|曼谷|バンコク|방콕"), ("TH", "清邁", "Chiang Mai|清邁|清迈"),
    ("VN", "河內", "Hanoi|河內|河内"), ("VN", "胡志明市", "Ho Chi Minh City|胡志明市|西貢"),
    ("SG", "新加坡", "Singapore|新加坡"), ("MY", "吉隆坡", "Kuala Lumpur|吉隆坡"),
    ("HK", "香港", "Hong Kong|香港"), ("FR", "巴黎", "Paris|巴黎|パリ"),
    ("GB", "倫敦", "London|倫敦|伦敦|ロンドン"), ("IT", "羅馬", "Rome|Roma|羅馬"),
    ("US", "紐約", "New York City|紐約市|纽约市"), ("US", "洛杉磯", "Los Angeles|洛杉磯"),
    ("AU", "雪梨", "Sydney|雪梨|悉尼"),
)
KINDS = {
    "機票": "機票|航班|廉航|候補航班|airfare|flight|航空券|항공권",
    "住宿": "住宿|飯店|酒店|民宿|旅館|hotel|hostel|airbnb|ホテル|숙소|호텔",
    "信用卡": "信用卡|刷卡回饋|機場貴賓室|credit card|クレジットカード|신용카드",
    "交通": "交通|地鐵|捷運|新幹線|火車|租車|巴士|公車|鐵路|subway|rail pass|train|지하철|電車",
    "網卡": "網卡|漫遊|esim|sim card|pocket wifi|유심",
    "美食": "美食|餐廳|拉麵|咖啡廳|料理|餐館|restaurant|cafe|맛집|ラーメン",
    "景點": "景點|博物館|神社|公園|展望台|museum|attraction|관광|공원",
    "購物": "購物|退稅|百貨|商場|shopping|outlet|쇼핑",
    "其他旅遊資訊": "行程|入境|簽證|旅遊保險|換匯|旅遊攻略|itinerary|visa|travel insurance",
}
MAP_HOSTS = {
    "google.com", "www.google.com", "maps.google.com", "google.com.tw", "www.google.com.tw",
    "maps.app.goo.gl", "goo.gl", "map.naver.com", "naver.me", "www.naver.me",
}
SOCIAL_HOSTS = {
    "threads.net", "www.threads.net", "threads.com", "www.threads.com",
    "instagram.com", "www.instagram.com", "instagr.am",
    "facebook.com", "www.facebook.com", "m.facebook.com", "fb.com", "fb.me",
}
SHORT_HOSTS = {"maps.app.goo.gl", "goo.gl", "naver.me", "www.naver.me"}
URLS = re.compile(r'https?://[^\s<>"\u3000，。；！？、]+', re.IGNORECASE)
COORDS = re.compile(r"(?<![\d.])(-?\d{1,3}\.\d{3,})[, ]+(-?\d{1,3}\.\d{3,})(?![\d.])")
TAG = re.compile(r"[#＃]([^\s#＃，。！、,;!?]+)")
DIRECTION = re.compile(
    r"(?P<from>[^\n，。,;→➜]{1,50}?)(?:→|➜|飛往|飞往|前往|\s+to\s+)"
    r"(?P<to>[^\n，。,;→➜]{1,40})(?=$|[\n，。,;→➜])", re.IGNORECASE,
)
MENTION = re.compile(r"(?:出發地|出发地|轉機|转机|經停|经停|出発|乗り継ぎ|경유|layover|departure)", re.IGNORECASE)
WEIGHT = {"目的地": 10, "明確座標": 10, "Hashtag": 10, "地圖連結": 9, "訊息文字": 7,
          "預覽": 4, "PDF": 5, "文件": 5, "OCR": 4, "檔名": 3, "一般提及": 1}
LATIN = re.compile(r"[a-z0-9]", re.IGNORECASE)


def normal(value):
    return unicodedata.normalize("NFKC", value).casefold()


def urls(text):
    return [match.rstrip(".,;!?)］】") for match in URLS.findall(text)]


def matches(text, alias):
    if LATIN.search(alias):
        return re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", text)
    return alias in text


def link_provider(url):
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return ""
    if host in SOCIAL_HOSTS:
        if "instagram" in host or host == "instagr.am":
            return "Instagram"
        return "Threads" if "threads" in host else "Facebook"
    if host in MAP_HOSTS:
        return "NAVER Map" if "naver" in host else "Google Maps"
    return "一般網站" if host else ""


def map_evidence(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in MAP_HOSTS:
        return "", []
    query = parse_qs(parts.query)
    values = [v for k in ("q", "query", "destination", "address", "place") for v in query.get(k, [])]
    segments = [unquote(x).replace("+", " ") for x in parts.path.split("/") if x]
    if "place" in segments:
        index = segments.index("place") + 1
        values += [value for value in segments[index:index + 1] if not value.isdecimal()]
    elif "search" in segments:
        index = segments.index("search") + 1
        values += segments[index:index + 1]
    coords = []
    for source in values:
        coords.extend((float(lat), float(lon)) for lat, lon in COORDS.findall(source))
    # Google Maps place coordinates, when explicitly encoded by the platform.
    for lat, lon in re.findall(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", unquote(parts.path)):
        coords.append((float(lat), float(lon)))
    if parts.hostname == "map.naver.com":
        for value in query.get("c", []):
            components = value.split(",")
            if len(components) >= 2:
                try:
                    lon, lat = map(float, components[:2])
                    if 33 <= lat <= 39 and 124 <= lon <= 132:
                        coords.append((lat, lon))
                except ValueError:
                    continue
    for lat, lon in zip(query.get("lat", []), query.get("lng", [])):
        try:
            coords.append((float(lat), float(lon)))
        except ValueError:
            continue
    return " ".join(values), list(dict.fromkeys(coords))


class Classifier:
    def __init__(self, gazetteer=None):
        if gazetteer is None:
            import geonamescache
            gazetteer = geonamescache.GeonamesCache()
        self.countries = {code: row["name"] for code, row in gazetteer.get_countries().items()}
        self.countries.update({code: aliases.split("|")[0] for code, aliases in COUNTRIES.items()})
        self.curated = [
            (code, city, normal(alias))
            for code, city, aliases in (*CITIES, *LOCALITIES) for alias in aliases.split("|")
        ]
        names = defaultdict(set)
        self.coords = []
        by_alias = {alias: (code, city) for code, city, alias in self.curated}
        for row in gazetteer.get_cities().values():
            code = row["countrycode"]
            name = row["name"]
            translated = by_alias.get(normal(name), (code, name))
            place = (code, translated[1] if translated[0] == code else name)
            if row["population"] >= 150_000 and len(name) >= 5:
                names[normal(name)].add(place)
            if row["population"] >= 50_000:
                lat, lon = float(row["latitude"]), float(row["longitude"])
                self.coords.append((lat, lon, place))
        self.names = dict(names)
        self.curated_names = {alias for _, _, alias in self.curated}
        self.regions = [(place, normal(alias)) for place, (aliases, _) in REGIONS.items() for alias in aliases.split("|")]
        # English country names stay available even when the display name is Chinese.
        self.english_countries = {code: row["name"] for code, row in gazetteer.get_countries().items()}
        patterns = sorted(self.names, key=len, reverse=True)
        self.city_pattern = re.compile(
            r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, patterns)) + r")(?![a-z0-9])"
        ) if patterns else None
        self.country_aliases = [
            (code, normal(alias))
            for code, name in self.countries.items()
            for alias in (COUNTRIES.get(code, "") + "|" + name + "|" + self.english_countries.get(code, "")).split("|")
            if len(alias) >= 2 and alias not in {"IN", "US"}
        ]

    def nearby(self, lat, lon):
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return None
        latitude_scale = math.cos(math.radians(lat))
        distances = sorted(
            (math.hypot(clat - lat, ((clon - lon + 180) % 360 - 180) * latitude_scale) * 111, place)
            for clat, clon, place in self.coords if abs(clat - lat) < 0.23
        )
        if not distances or distances[0][0] > 12:
            return None
        distance, place = distances[0]
        margin = 0.75 if distance < 0.25 else 3
        if any(other != place and candidate - distance < margin for candidate, other in distances[1:]):
            return None
        return place

    def classify(self, messages, rules=None):
        rules = rules or {}
        evidence = []
        coordinates = []
        for message in messages:
            if message.protected or message.service:
                continue
            entry = message.evidence
            text = URLS.sub(" ", message.text)
            self.add_text(evidence, "訊息文字", text)
            for key in ("預覽", "OCR", "PDF", "文件", "檔名"):
                if entry.get(key):
                    self.add_text(evidence, key, entry[key])
            coordinates.extend(entry.get("座標", []))
            for link in dict.fromkeys([*message.links, *entry.get("展開網址", [])]):
                try:
                    place, coords = map_evidence(link)
                except ValueError:
                    continue
                if place:
                    self.add_text(evidence, "地圖連結", place)
                coordinates.extend(coords)
        places, countries, kinds = defaultdict(set), defaultdict(set), defaultdict(set)
        kind_rules = {**KINDS, **{name: data[0] for name, data in rules.items() if data[0]}}
        terms = {kind: tuple(t.strip() for t in re.split(r"[|,，\n]", normal(value)) if t.strip())
                 for kind, value in kind_rules.items()}
        for origin, value, mid in evidence:
            curated_hits = set()
            for code, city, alias in self.curated:
                if matches(value, alias):
                    curated_hits.add((code, city))
                    places[(code, city, "")].add((origin, alias, mid))
            for (code, region), alias in self.regions:
                if matches(value, alias):
                    places[(code, "", region)].add((origin, alias, mid))
            if self.city_pattern and not curated_hits and origin in {"Hashtag", "地圖連結", "目的地", "訊息文字"}:
                for match in self.city_pattern.finditer(value):
                    if match[0] not in self.curated_names:
                        for code, city in self.names[match[0]]:
                            places[(code, city, "")].add((origin, match[0], mid))
            for code, alias in self.country_aliases:
                if matches(value, alias):
                    countries[code].add((origin, alias, mid))
            for kind, aliases in terms.items():
                for term in aliases:
                    if origin != "一般提及" and matches(value, term):
                        kinds[kind].add((origin, term, mid))
        for lat, lon in coordinates:
            place = self.nearby(lat, lon)
            if place:
                places[(*place, "")].add(("明確座標", f"{lat:.4f}, {lon:.4f}", -1))
        return self.resolve(places, countries, kinds, rules)

    @staticmethod
    def add_text(evidence, origin, text):
        value = normal(text)
        mid = len(evidence)
        for tag in TAG.findall(value):
            evidence.append(("Hashtag" if origin in {"訊息文字", "PDF", "文件"} else origin, tag, mid))
        value = TAG.sub(" ", value)
        if origin == "訊息文字":
            for direction in DIRECTION.finditer(value):
                evidence.append(("一般提及", direction["from"], mid))
                for section in re.split(r"[（(]", direction["to"], 1)[:1]:
                    evidence.append(("目的地", section, mid))
                qualifier = re.split(r"[（(]", direction["to"], 1)[1:]
                if qualifier:
                    evidence.append(("一般提及", qualifier[0], mid))
            reduced = DIRECTION.sub(" ", value)
            for clause in re.split(r"[\n，。,;（）()]", reduced):
                role = "一般提及" if MENTION.search(clause) else origin
                evidence.append((role, clause, mid))
        elif value.strip():
            evidence.append((origin, value, mid))

    @staticmethod
    def strength(hits):
        sources = {where for where, _, _ in hits}
        if not sources:
            return 0
        independent = len(sources - {"一般提及"}) >= 2 or len(
            {entry for where, _, entry in hits if where == "OCR"}
        ) >= 2
        return max(WEIGHT[where] for where in sources) + (2 if independent else 0)

    def resolve(self, places, countries, kinds, rules):
        reasons = sorted({f"{where}：{alias}" for group in (places, countries, kinds)
                          for hits in group.values() for where, alias, _ in hits})
        names = {self.name(code, city, region) for code, city, region in places}
        if ("JP", "", "京阪") in places:
            names.update({"日本・京都", "日本・大阪"})
        candidates = tuple(sorted(names | {self.name(code) for code in countries}))
        active = {point: self.strength(hits) for point, hits in places.items()}
        for point, weight in list(active.items()):
            if weight <= 1:
                active.pop(point)
        # A named region corroborates a city inside it. A multi-city itinerary keeps the region.
        encompassing = [p for p in active if p[2] and any(
            q[1] in REGIONS[(p[0], p[2])][1] and q[0] == p[0] for q in active if q[1]
        )]
        trip = [p for p in encompassing if sum(
            q[1] in REGIONS[(p[0], p[2])][1] and q[0] == p[0] for q in active if q[1]
        ) > 1]
        if trip:
            preferred = next((p for p in trip if p[2] == "京阪"), trip[0])
            active = {q: w for q, w in active.items() if not (
                q != preferred and (q in encompassing or q[0] == preferred[0] and q[1] in REGIONS[(preferred[0], preferred[2])][1]))}
        else:
            for region in encompassing:
                member = next(q for q in active if q[1] in REGIONS[(region[0], region[2])][1] and q[0] == region[0])
                active[member] = max(active[member], active.pop(region))
        ordered = sorted(active, key=lambda p: (-active[p], p))
        winner = ordered[0] if ordered else None
        if winner and any(active[p] >= max(6, active[winner] - 2) or
                          (active[p] >= 7 and active[winner] >= 9 and p[0] != winner[0]) for p in ordered[1:]):
            return Classification(score=0.45, reasons=("地點證據互相矛盾", *reasons), candidates=candidates)
        country_weights = {code: self.strength(hits) for code, hits in countries.items()}
        if winner and any(code != winner[0] and weight >= 9 for code, weight in country_weights.items()):
            return Classification(score=0.45, reasons=("國家與地點證據互相矛盾", *reasons), candidates=candidates)
        if not winner:
            strong = [code for code, weight in country_weights.items() if weight >= 9]
            if len(strong) > 1:
                return Classification(score=0.45, reasons=("國家證據互相矛盾", *reasons), candidates=candidates)
            if strong:
                winner = (strong[0], "", "")
        code, city, region = winner or ("", "", "")
        country = self.countries.get(code, code)
        ordered_kinds = sorted(kinds, key=lambda name: (-self.strength(kinds[name]), name))
        kind = ordered_kinds[0] if ordered_kinds and (
            len(ordered_kinds) == 1 or self.strength(kinds[ordered_kinds[0]]) >= max(
                6, 2 + self.strength(kinds[ordered_kinds[1]])
            )
        ) else ""
        geo_score = active.get(winner, country_weights.get(code, 0))
        kind_score = self.strength(kinds.get(kind, set()))
        if winner in places and kind and any(
            origin == "預覽" for origin, _, _ in places[winner]
        ) and any(origin == "預覽" for origin, _, _ in kinds[kind]):
            geo_score = max(geo_score, 6)
        if len(kinds) > 1:
            reasons.insert(0, "有較弱的其他類型候選" if kind else "有多個資訊類型候選")
        fields = {"country": country, "city": city, "region": region, "kind": kind, "candidates": candidates}
        if not (geo_score >= 6 or not winner and kind_score >= 6):
            return Classification(score=0.55 if winner or kind else 0.0,
                                  reasons=tuple(reasons) or ("沒有足夠的可用證據",), **fields)
        topic = "｜".join(filter(None, (self.name(code, city, region), kind)))[:128]
        seen = set()
        while topic in rules and rules[topic][1] and topic not in seen:
            seen.add(topic)
            topic = rules[topic][1]
        score = 0.92 if geo_score >= 9 else 0.85
        return Classification(topic or PENDING, score=score, reasons=tuple(reasons), **fields)

    def name(self, code, city="", region=""):
        return "・".join(filter(None, (self.countries.get(code, code), city or region)))
