import hashlib
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageStat

from sources.vision import Frame, compact
from sources.windows import ConnectionChanged
from storage import BEIJING, Record, show_time

TIMELINE_TIME = re.compile(
    r"^(刚刚|[0-9]+(?:分钟前|小时前|天前|秒前|分钟|小时)|"
    r"(?:昨天|前天)(?:\d{1,2}[:：]\d{2})?|"
    r"(?:\d{4}年)?\d{1,2}月\d{1,2}日|\d{4}[-/]\d{1,2}[-/]\d{1,2})"
)
STATUS = {"liked": "已点赞", "already": "已经点赞", "archived": "仅归档",
          "review": "未点击，待复核", "review_clicked": "已点击，结果待复核", "hidden": "未操作"}
MENU_OPEN_DELAYS = (.17,) * 4
LIKE_VERIFY_DELAYS = (*MENU_OPEN_DELAYS, .30, .45, .55)
MAX_MENU_RETRIES = 2
MAX_CONTINUOUS_LIKES = 150
MAX_STOP_SCROLLS = 8
MAX_UNREADABLE_SCROLLS = 8


@dataclass(frozen=True)
class MomentCard:
    key: str
    author: str
    display_time: str
    text: str
    menu: tuple
    crop: tuple
    identity_crop: tuple
    name_box: tuple = ()


@dataclass(frozen=True)
class LikeAttempt:
    state: str
    frame: Frame
    presses: int = 0
    relocated: MomentCard | None = None
    stop_reason: str = ""

    @property
    def pressed(self):
        return self.presses > 0

    @property
    def outcome_state(self):
        return "review_clicked" if self.state == "review" and self.pressed else self.state


@dataclass(frozen=True)
class LikeCheckpoint:
    key: str
    author: str
    text_signature: str
    thumbnail: str
    avatar: str = ""
    posted_after: int = 0
    posted_before: int = 0

    @classmethod
    def load(cls, value):
        if not isinstance(value, dict):
            return None
        try:
            point = cls(**value)
            if (not all(isinstance(item, str)
                        for item in (point.key, point.author, point.text_signature, point.thumbnail))
                    or not point.key or (point.thumbnail and len(bytes.fromhex(point.thumbnail)) != 64 * 48)
                    or not isinstance(point.avatar, str) or (point.avatar and len(bytes.fromhex(point.avatar)) != 12 * 12 * 3)
                    or not all(type(t) is int for t in (point.posted_after, point.posted_before))
                    or not 0 <= point.posted_after <= point.posted_before):
                return None
            return point
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class ContinuousLikes:
    outcomes: list
    reason: str
    presses: int
    archived: int
    archive_error: str = ""
    checkpoint: LikeCheckpoint | None = None
    skipped_authors: int = 0
    extra_presses: int = 0


@dataclass(frozen=True)
class PostAppearance:
    author: str
    display_time: str
    text: str
    image: Image.Image
    scale: float

    @classmethod
    def from_card(cls, frame, card):
        return cls(card.author, card.display_time, card.text, frame.image.crop(card.crop), frame.scale)


def near_time(text):
    text = compact(text)
    found = TIMELINE_TIME.match(text)
    if not found or re.match(r"^[!！,，。]", text[found.end():]):
        return ""
    return found[1]


def image_key(image, crop):
    region = image.crop(crop)
    return hashlib.sha256(f"{region.width}x{region.height}:".encode() + region.tobytes()).hexdigest()


def post_time_range(label, now):
    """Conservative publication bounds for a time label observed in this frame."""
    if label == "刚刚":
        return now - 120, now
    relative = re.fullmatch(r"(\d+)(秒|分钟|小时|天)前?", label)
    if relative:
        n = int(relative[1])
        unit = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}[relative[2]]
        if n * unit > now:
            return 0, 0
        return max(0, now - (n + 1) * unit - 60), min(now, now - max(0, n - 1) * unit + 60)
    today = datetime.fromtimestamp(now, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    if label.startswith(("昨天", "前天")):
        day = today - timedelta(days=1 if label.startswith("昨天") else 2)
    else:
        date = re.fullmatch(r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})日?", label)
        if not date:
            return 0, 0
        try:
            day = today.replace(year=int(date[1] or today.year), month=int(date[2]), day=int(date[3]))
            if day > today and not date[1]:
                day = day.replace(year=day.year - 1)
            if day > today:
                return 0, 0
        except ValueError:
            return 0, 0
    return int(day.timestamp()), int((day + timedelta(days=1)).timestamp())


def button_centers(image, scale, *, region=None):
    width, height = image.size
    left = max(round(width * .75), width - round(190 * scale))
    right = width - round(22 * scale)
    top, bottom = round(96 * scale), height - round(17 * scale)
    if region:
        left, top, right, bottom = region
    previous = []
    pixels = image.load()
    for y in range(top, bottom):
        runs = []
        start = None
        for x in range(left, right + 1):
            rgb = pixels[x, y]
            red, green, blue = rgb
            dot = 55 < red < 169 and red - 7 <= green <= red + 40 and green - 7 <= blue < 198
            if dot:
                start = x if start is None else start
            elif start is not None:
                if 1 <= x - start <= round(6 * scale):
                    runs.append((start + x - 1) // 2)
                start = None
        for a, b in zip(runs, runs[1:]):
            if not round(5 * scale) <= b - a <= round(10 * scale):
                continue
            x = (a + b) // 2
            edge = round(12 * scale)
            if not all(min(image.getpixel(pos)) >= 222 for pos in ((x + edge, y),
                       (x, y - round(6 * scale)), (x, y + round(6 * scale)))):
                continue
            hit = next((row for row in reversed(previous)
                        if y - row[-1] <= round(4 * scale) and abs(x - row[0]) <= round(3 * scale)), None)
            if hit:
                hit[2] = y
            else:
                previous.append([x, y, y])
    return [(x, (first + last) // 2) for x, first, last in previous if last > first]


def avatar_present(image, line, anchor, scale):
    x, y = round(line.left), round(line.top)
    if abs(x - anchor) > round(17 * scale) or x < round(50 * scale) or y < round(86 * scale):
        return False
    left, right = x - round(46 * scale), x - round(15 * scale)
    avatar = image.crop((left, y - round(5 * scale), right, min(image.height, y + round(25 * scale))))
    above = image.crop((left, y - round(14 * scale), right, y - round(8 * scale)))

    def colored_pixels(region):
        pixels = region.resize((14, 14)).get_flattened_data()
        return sum(max(rgb) - min(rgb) > 16 or max(rgb) < 170 for rgb in pixels)

    if colored_pixels(above) >= 60:
        return False
    if colored_pixels(avatar) >= 38:
        return True
    # WeChat also renders a light gray placeholder avatar. Require the blue
    # author label and contrast with the empty strip immediately above it.
    name = image.crop((x, y, min(image.width, round(line.right)), max(y + 1, round(line.bottom))))
    blue = sum(b - r > 15 and b >= g and r < 160 for r, g, b in name.get_flattened_data())
    backdrop = ImageStat.Stat(above.convert("L")).median[0]
    shaded = sum(px < backdrop - 7 for px in avatar.convert("L").resize((14, 14)).get_flattened_data())
    return blue >= 4 and shaded >= 34


def moments_sidebar(frame, ocr):
    image, scale = frame.image, frame.scale
    left = round(45 * scale)
    right = min(round(440 * scale), round(image.width * .52))
    top, bottom = round(63 * scale), min(image.height, round(158 * scale))
    row_step = max(1, round(2 * scale))
    spans = {}
    for y in range(top, bottom, row_step):
        start = None
        for x in range(left, right + 1):
            red, green, blue = image.getpixel((x, y))
            selected = x < right and green >= 118 and green - red >= 52 and green - blue >= 29
            if selected:
                start = x if start is None else start
            elif start is not None:
                if round(47 * scale) <= start <= round(83 * scale) and x - start >= round(130 * scale):
                    spans.setdefault((start, x), []).append(y)
                start = None
    if spans:
        (start, end), rows = max(spans.items(), key=lambda row: len(row[1]))
        if len(rows) >= 5 and rows[-1] - rows[0] >= round(25 * scale):
            item = image.crop((start + round(34 * scale), rows[0], min(end, start + round(152 * scale)),
                               rows[-1] + 1))
            text = item.convert("L").point(lambda px: 0 if px >= 186 else 255)
            if any("朋友圈" in compact(line.text) for line in ocr.lines(text, enlarge=2.2)):
                return end
    # The pointer can cover the selected label. Verify the Discover heading,
    # first-row selection and the white Moments icon to its left.
    row = round(104 * scale)
    start = round(203 * scale)
    if row < image.height and start < right:
        def green(x):
            r, g, b = image.getpixel((x, row))
            return g >= 118 and g - r >= 52 and g - b >= 29
        if green(start):
            end = next((x for x in range(start, right) if not green(x)), None)
            if end is not None:
                nav = image.crop((round(68 * scale), round(35 * scale), end, round(177 * scale)))
                labels = {compact(line.text) for line in ocr.lines(nav, enlarge=1.6)}
                icon = image.crop(tuple(round(v * scale) for v in (76, 91, 98, 116))).convert("L")
                light = sum(icon.histogram()[222:])
                if "发现" in labels and light >= 16 * scale * scale:
                    return end
    return None


def scan(frame, ocr, *, menu_rows=None):
    image, scale = frame.image, frame.scale
    width, height = image.size
    feed_left = moments_sidebar(frame, ocr)
    if feed_left is None:
        header_box = (round(width * .15), 0, width - round(40 * scale), min(height, round(93 * scale)))
        if not any(compact(line.text) == "朋友圈" for line in ocr.lines(image.crop(header_box), enlarge=1.5)):
            raise ConnectionChanged("没有认出朋友圈页面。请确认微信「发现 → 朋友圈」已选中，并完整显示微信窗口。")
        feed_left = round(width * .15)
    text_feed = image.crop((feed_left, 0, width, height))
    lines = [type(line)(line.text, line.left + feed_left, line.top, line.right + feed_left, line.bottom)
             for line in ocr.lines(text_feed, enlarge=1.25)]
    centers = button_centers(image, scale)
    # On wide windows the feed may end well before the right window edge.
    # Search the timestamp row only, requiring one matching action button.
    for line in lines:
        if not near_time(line.text) or any(abs(y - line.center_y) <= 10 * scale for _, y in centers):
            continue
        y = round(line.center_y)
        left = max(feed_left, round(line.right + 35 * scale))
        right = width - round(14 * scale)
        top = max(round(96 * scale), y - round(10 * scale))
        bottom = min(height - round(17 * scale), y + round(10 * scale) + 1)
        matches = button_centers(image, scale, region=(left, top, right, bottom))
        if len(matches) == 1:
            centers.extend(matches)
    centers.sort(key=lambda point: point[1])
    candidates = []
    lower = round(95 * scale)
    for x, y in centers:
        aligned = [line for line in lines if feed_left + round(32 * scale) <= line.left < x - 100 * scale
                   and abs(line.center_y - y) <= 10 * scale and near_time(line.text)]
        if not aligned:
            # A whole-feed OCR pass often merges a small timestamp into nearby text.
            left = feed_left + round(30 * scale)
            top = max(0, y - round(14 * scale))
            if x - round(22 * scale) <= left:
                continue
            band = image.crop((left, top, x - round(22 * scale), y + round(15 * scale)))
            aligned = [replace(line, left=line.left + left, right=line.right + left,
                               top=line.top + top, bottom=line.bottom + top)
                       for line in ocr.lines(band, enlarge=2.4, grayscale=True)
                       if near_time(line.text) and abs(line.center_y + top - y) <= 10 * scale]
            if not aligned and min(image.getpixel((x, max(0, y - round(6 * scale))))) > 215:
                # Gray timestamps next to blue article credits lose strokes in whole-feed OCR.
                # A tight, sharpened row preserves the numeric prefix and the timestamp anchor.
                top = max(0, y - 14)
                band = image.crop((left, top, x - round(22 * scale), y + 15))
                sharpened = ImageOps.autocontrast(band.convert("L")).filter(ImageFilter.SHARPEN)
                aligned = [replace(line, left=line.left + left, right=line.right + left,
                                   top=line.top + top, bottom=line.bottom + top)
                           for line in ocr.lines(sharpened, enlarge=3)
                           if near_time(line.text) and abs(line.center_y + top - y) <= 10 * scale]
        if len(aligned) != 1:
            continue
        timestamp = aligned[0]
        if menu_rows is not None:
            menu_rows.append((x, y))
        # A verified footer bounds the next card even if this author was unreadable.
        start = lower
        if compact(timestamp.text) == near_time(timestamp.text):
            lower = y + round(11 * scale)
        authors = [line for line in lines if start < line.top < y - 18 * scale and len(line.text) <= 65
                   and avatar_present(image, line, timestamp.left, scale)]
        if not authors:
            left = max(feed_left, round(timestamp.left - 18 * scale))
            top = int(start)
            right = min(width, round(left + 330 * scale))
            bottom = round(y - 17 * scale)
            if bottom > top:
                local = ocr.lines(image.crop((left, top, right, bottom)), enlarge=1.8)
                for line in local:
                    line = replace(line, left=line.left + left, right=line.right + left,
                                   top=line.top + top, bottom=line.bottom + top)
                    if len(line.text) <= 65 and avatar_present(image, line, timestamp.left, scale):
                        authors.append(line)
        if len(authors) != 1:
            continue
        lower = y + round(11 * scale)
        author = authors[0]
        first = round(author.top)
        anchor = round(timestamp.left)
        card_left = max(feed_left, anchor - round(55 * scale))
        card_top = max(0, first - round(5 * scale))
        core_height = y - card_top - round(22 * scale)
        if core_height < round(22 * scale):
            continue
        body_lines = [line.text for line in lines if author.bottom < line.center_y < timestamp.top - 3
                      and line.left >= anchor - 6 * scale and line.right < width - 10 * scale]
        identity = card_left, card_top, min(x - round(8 * scale), width), card_top + core_height
        crop = card_left, card_top, min(width, x + round(17 * scale)), min(height, y + round(12 * scale))
        candidates.append(MomentCard(image_key(image, identity), author.text, near_time(timestamp.text),
                                     "\n".join(body_lines), (x, y), crop, identity,
                                     (round(author.left), first, round(author.right), round(author.bottom))))
    counts = Counter(card.key for card in candidates)
    return [card for card in candidates if counts[card.key] == 1]


def popup_bounds(frame, card):
    scale = frame.scale
    x, y = card.menu
    # Measure the dark menu itself. Its width and height vary with WeChat's
    # font size and the longer "取消" action. Probe away from the text baseline.
    gray = frame.image.crop((max(0, x - round(290 * scale)), max(0, y - round(36 * scale)),
                                          x, min(frame.image.height, y + round(37 * scale)))).convert("L")
    left = max(0, x - gray.width)
    top = max(0, y - round(36 * scale))
    rows = gray.tobytes()
    candidates = []
    for dy in (-10, 10, -15, 15, -20, 20, -7, 7, 0):
        row = y + round(dy * scale) - top
        if not 0 <= row < gray.height:
            continue
        strip = rows[row * gray.width:(row + 1) * gray.width]
        # A thin vertical divider can split an otherwise solid menu row.
        strip = re.sub(rb"(?<=[\x00-\x8b])[\x8c-\xff]{1,2}(?=[\x00-\x8b])",
                       lambda match: bytes(len(match[0])), strip)
        for run in re.finditer(rb"[\x00-\x8b]+", strip):
            width = run.end() - run.start()
            if 90 * scale <= width <= 276 * scale and gray.width - run.end() <= 40 * scale:
                candidates.append((width, run.start(), run.end(), row))
    if not candidates:
        return None
    _, start, end, row = max(candidates)
    column = start + max(2, round(4 * scale))
    first = last = row
    while first > 0 and rows[(first - 1) * gray.width + column] < 140:
        first -= 1
    while last + 1 < gray.height and rows[(last + 1) * gray.width + column] < 140:
        last += 1
    if not 18 * scale <= last - first + 1 <= 65 * scale:
        return None
    return left + start, top + first, left + end, top + last + 1


def normalized_glyph(mask):
    box = mask.getbbox()
    if box is None:
        return None
    return mask.crop(box).resize((32, 32), Image.Resampling.BILINEAR).point(lambda px: 255 if px >= 115 else 0)


@lru_cache(maxsize=1)
def like_glyphs():
    templates = []
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for filename in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf"):
        for size in (14, 17, 21):
            try:
                font = ImageFont.truetype(str(fonts / filename), size)
            except OSError:
                break
            mask = Image.new("L", (size * 2, size * 2))
            ImageDraw.Draw(mask).text((0, 0), "赞", font=font, fill=255)
            templates.append(normalized_glyph(mask.point(lambda px: 255 if px >= 112 else 0)))
    return templates


def has_like_glyph(part):
    # Recognize an isolated final glyph if Windows OCR omits a one-character label.
    mask = part.convert("L").point(lambda px: 255 if px >= 161 else 0)
    inset = max(1, round(mask.height * .10))
    mask = mask.crop((inset, inset, mask.width - inset, mask.height - inset))
    columns, _ = mask.getprojection()
    spans = list(re.finditer(rb"\x01+", bytes(columns)))
    spans = [span for span in spans if span.end() - span.start() >= 3]
    if not 1 <= len(spans) <= 2:
        return False
    span = spans[-1]
    glyph = mask.crop((span.start(), 0, span.end(), mask.height))
    box = glyph.getbbox()
    if not box or not .70 <= glyph.width / (box[3] - box[1]) <= 1.35:
        return False
    sample = normalized_glyph(glyph)
    for ref in like_glyphs():
        overlap = ImageChops.darker(ref, sample).histogram()[255]
        union = ImageChops.lighter(ref, sample).histogram()[255]
        if union and overlap / union >= .71:
            return True
    return False


@lru_cache(maxsize=2)
def menu_references(action):
    folder = Path(__file__).resolve().parents[1] / "assets"
    references = []
    for suffix in (("", "-125", "-small") if action == "like" else ("", "-125")):
        with Image.open(folder / f"menu-{action}{suffix}.png") as image:
            references.append(image.convert("L"))
    return references


def matches_action(part, action):
    # Compare both the icon and the entire label. Trim the rounded corners
    # and divider before measuring the bright foreground on the dark button.
    w, h = part.size
    mask = part.convert("L").crop((round(w*.08), round(h*.14), round(w*.96), round(h*.86)))
    mask = mask.point(lambda v: 255 if v > 155 else 0)
    box = mask.getbbox()
    if not box:
        return False
    sample = mask.crop(box)
    for ref in menu_references(action):
        aspect = (sample.width / sample.height) / (ref.width / ref.height)
        if not .82 <= aspect <= 1.18:
            continue
        scaled = sample.resize(ref.size, Image.Resampling.BILINEAR).point(lambda v: 255 if v >= 118 else 0)
        overlap = ImageChops.darker(ref, scaled).histogram()[255]
        union = ImageChops.lighter(ref, scaled).histogram()[255]
        if overlap >= .58 * union:
            return True
    return False


def menu_state(frame, card, ocr):
    scale = frame.scale
    bounds = popup_bounds(frame, card)
    if bounds is None:
        return "", None
    menu = frame.image.crop(bounds)
    split = round(menu.width * .56)
    first, second = menu.crop((0, 0, split, menu.height)), menu.crop((split, 0, menu.width, menu.height))
    def read_action(part, expected):
        text = "".join(compact(line.text) for line in ocr.lines(part, enlarge=2.8, grayscale=True))
        if any(word in text for word in expected):
            return text
        # Some Windows OCR versions read light menu labels better on white.
        inverted = ImageOps.invert(ImageOps.autocontrast(part.convert("L")))
        return "".join(compact(line.text) for line in ocr.lines(inverted, enlarge=3.2))

    comment = matches_action(second, "comment")
    texts = ["赞" if matches_action(first, "like") else read_action(first, ("赞", "取消")),
             "评论" if comment else read_action(second, ("评论",))]
    if "评论" not in texts[1]:
        return "", None
    red = sum(r > 140 and r - g > 65 and r - b > 45 for r, g, b in first.get_flattened_data())
    if "取消" in texts[0] or red >= max(10, round(13 * scale * scale)):
        return "already", None
    # OCR can include the outline heart as a symbol in the action label.
    label_is_like = re.fullmatch(r"[♡♥❤♧○〇\W_]*赞[\W_]*", texts[0])
    if red == 0 and (label_is_like or has_like_glyph(first)):
        return "ready", (bounds[0] + round(split * .55), (bounds[1] + bounds[3]) // 2)
    return "", None


def popup_open(frame, card):
    return popup_bounds(frame, card) is not None


def matches_under_menu(frame, card, original):
    if same_card(frame, card):
        return True
    menu = popup_bounds(frame, card)
    if not same_card(original, card):
        return False
    a, b, c, d = card.identity_crop
    regions = [(a, b, c, d)]
    if menu:
        mx, my, _, _ = menu
        pad = round(4 * frame.scale)
        if my <= b or mx <= a:
            return False
        regions = [(a, b, c, min(d, my - pad)), (a, b, min(c, mx - pad), d)]
    for box in regions:
        if box[2] <= box[0] or box[3] <= box[1]:
            return False
        before = original.image.crop(box)
        after = frame.image.crop(box)
        change = ImageChops.difference(before, after).getbbox()
        if change is None:
            continue
        # The Windows pointer highlight can be baked into a capture. Ignore
        # one small patch in an otherwise blank margin below the author.
        x1, y1, x2, y2 = change
        if y1 < 40 * frame.scale or max(x2-x1, y2-y1) > 135 * frame.scale:
            return False
        patches = (before.crop(change), after.crop(change))
        if any(all(lo >= 235 and hi-lo <= 3 for lo, hi in patch.getextrema()) for patch in patches):
            continue
        # A fading highlight can occur in both captures on this desktop.
        # Only accept a small change on two bright, predominantly empty patches.
        for patch in patches:
            gray = patch.convert("L")
            if ImageStat.Stat(gray).mean[0] < 228 or sum(gray.histogram()[:150]) > patch.width * patch.height * .04:
                return False
    return True


def same_card(frame, card):
    return image_key(frame.image, card.identity_crop) == card.key


def match_position(frame, original, candidate):
    if candidate.key == original.key:
        return candidate
    dx = candidate.menu[0] - original.menu[0]
    dy = candidate.menu[1] - original.menu[1]
    if abs(dx) > round(4 * frame.scale):
        return None
    a, b, c, d = original.identity_crop
    for adjust in (0, -1, 1, -2, 2):
        box = a + dx, b + dy + adjust, c + dx, d + dy + adjust
        if (0 <= box[0] and 0 <= box[1] and box[2] <= frame.image.width and box[3] <= frame.image.height
                and image_key(frame.image, box) == original.key):
            return replace(candidate, key=original.key, identity_crop=box)
    return None


def locate(frame, original, ocr):
    matches = [match for candidate in scan(frame, ocr) if (match := match_position(frame, original, candidate))]
    return matches[0] if len(matches) == 1 else None


def normalized_text(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold() if char.isalnum())


def author_identity(name):
    return normalized_text(name) or compact(name).casefold()


def similar_text(a, b):
    return a == b or (min(len(a), len(b)) >= 12 and SequenceMatcher(None, a, b, autojunk=False).ratio() >= .82)


def body_thumbnail(image, width, height, scale):
    if width < round(80 * scale) or height < round(24 * scale):
        return None
    right = image.width - round(13 * scale)
    bottom = image.height - round(38 * scale)
    body = image.crop((right - width, bottom - height, right, bottom))
    return body.convert("L").resize((64, 48), Image.Resampling.LANCZOS)


def nickname_image(frame, card):
    if not card.name_box:
        return None
    x, top, _, bottom = card.name_box
    pad = round(3 * frame.scale)
    # Read the rendered name across the row even when OCR dropped a suffix.
    strip = frame.image.crop((max(0, x-pad), max(0, top-pad), frame.image.width, bottom+pad))
    mask = Image.new("L", strip.size)
    mask.putdata([255 if blue-red >= 15 and blue >= green and red < 170 else 0
                  for red, green, blue in strip.get_flattened_data()])
    box = mask.getbbox()
    if not box or sum(mask.histogram()[1:]) < 12:
        return None
    glyphs = mask.crop(box)
    return glyphs.resize((max(1, round(glyphs.width * 18 / glyphs.height)), 18), Image.Resampling.BILINEAR)


def same_nickname_image(first, second):
    if first is None or second is None or abs(first.width - second.width) > max(2, first.width * .04):
        return False
    aligned = second.resize(first.size, Image.Resampling.BILINEAR)
    intersection = ImageStat.Stat(ImageChops.darker(first, aligned)).sum[0]
    union = ImageStat.Stat(ImageChops.lighter(first, aligned)).sum[0]
    return union > 0 and intersection / union >= .88


def similar_thumbnails(left, right):
    if left is None or right is None:
        return False
    difference = ImageChops.difference(left, right)
    if ImageStat.Stat(difference).mean[0] > 6:
        return False
    ink = ImageChops.darker(left, right).get_flattened_data()
    changes = [delta for pixel, delta in zip(ink, difference.get_flattened_data()) if pixel < 220]
    return len(changes) >= 24 and sum(changes) <= 10 * len(changes)


def same_appearance(first, second):
    if (author_identity(first.author) != author_identity(second.author)
            or first.display_time != second.display_time or first.scale != second.scale):
        return False
    if not similar_text(normalized_text(first.text), normalized_text(second.text)):
        return False
    scale = first.scale
    width = min(first.image.width, second.image.width) - round(67 * scale)
    height = min(first.image.height, second.image.height) - round(45 * scale)
    return similar_thumbnails(body_thumbnail(first.image, width, height, scale),
                              body_thumbnail(second.image, width, height, scale))


def appearance_thumbnail(appearance):
    image, scale = appearance.image, appearance.scale
    return body_thumbnail(image, image.width - round(67 * scale), image.height - round(45 * scale), scale)


def checkpoint_text_signature(text):
    text = normalized_text(text)[:256]
    parts = {text[index:index + 3] for index in range(len(text) - 2)} if len(text) >= 12 else {text}
    return " ".join(sorted(hashlib.sha256(part.encode()).hexdigest()[:16] for part in parts))


def checkpoint_text_matches(saved, candidate):
    if saved == candidate:
        return True
    a, b = set(saved.split()), set(candidate.split())
    return min(len(a), len(b)) >= 8 and len(a & b) / len(a | b) >= .58


def checkpoint_avatar(card, appearance):
    if not card.name_box:
        return None
    x = card.name_box[0] - card.crop[0]
    y = card.name_box[1] - card.crop[1]
    scale = appearance.scale
    box = (x - round(42 * scale), y, x - round(20 * scale), y + round(20 * scale))
    if box[0] < 0 or box[1] < 0 or box[3] > appearance.image.height:
        return None
    return appearance.image.crop(box).convert("RGB").resize((12, 12), Image.Resampling.BOX)


def make_checkpoint(card, appearance, observed_at=None):
    thumb = appearance_thumbnail(appearance)
    avatar = checkpoint_avatar(card, appearance)
    author = hashlib.sha256(author_identity(appearance.author).encode()).hexdigest()
    return LikeCheckpoint(card.key, author, checkpoint_text_signature(appearance.text),
                          thumb.tobytes().hex() if thumb else "", avatar.tobytes().hex() if avatar else "",
                          *post_time_range(card.display_time, int(time.time()) if observed_at is None else observed_at))


def matches_checkpoint(checkpoint, card, appearance):
    if checkpoint.key == card.key:
        return True
    author = hashlib.sha256(author_identity(appearance.author).encode()).hexdigest()
    same_text = checkpoint_text_matches(checkpoint.text_signature, checkpoint_text_signature(appearance.text))
    if not checkpoint.thumbnail or not same_text:
        return False
    if author != checkpoint.author:
        avatar = checkpoint_avatar(card, appearance)
        if not checkpoint.avatar or avatar is None or max(ImageStat.Stat(avatar).stddev) < 10:
            return False
        saved_avatar = Image.frombytes("RGB", (12, 12), bytes.fromhex(checkpoint.avatar))
        if max(ImageStat.Stat(ImageChops.difference(saved_avatar, avatar)).mean) > 8:
            return False
    saved = Image.frombytes("L", (64, 48), bytes.fromhex(checkpoint.thumbnail))
    return similar_thumbnails(saved, appearance_thumbnail(appearance))


def poll_menu(screen, frame, card, ocr, stopped, wait, *, original):
    for delay in MENU_OPEN_DELAYS:
        wait(delay)
        if stopped():
            break
        frame = screen.capture(frame.binding)
        if not matches_under_menu(frame, card, original):
            break
        state, point = menu_state(frame, card, ocr)
        if state:
            return state, point, frame
    return "", None, frame


def verify_like(screen, frame, card, ocr, stopped, wait, *, original):
    reopened = False
    ready_reads = 0
    try:
        for index, delay in enumerate(LIKE_VERIFY_DELAYS):
            wait(delay)
            if stopped():
                return LikeAttempt("review", frame, 1, card)
            frame = screen.capture(frame.binding)
            if not matches_under_menu(frame, card, original):
                ready_reads = 0
                if popup_open(frame, card) or (target := locate(frame, card, ocr)) is None:
                    continue
                card, original = target, frame
            state, _ = menu_state(frame, card, ocr)
            if state == "already":
                return LikeAttempt("liked", frame, 1, card)
            ready_reads = ready_reads + 1 if state == "ready" else 0
            checks = index + 1
            if reopened or checks == len(LIKE_VERIFY_DELAYS):
                continue
            if popup_open(frame, card):
                if checks != len(MENU_OPEN_DELAYS):
                    continue
                close_popup(screen, frame, card, stopped, wait)
                frame = screen.capture(frame.binding)
                if popup_open(frame, card) or not matches_under_menu(frame, card, original):
                    continue
            screen.click(frame.binding, card.menu, stopped)
            reopened = True
            ready_reads = 0
    except ConnectionChanged as error:
        return LikeAttempt("review", frame, presses=1, relocated=card, stop_reason=str(error))
    # Wait out the status refresh before treating a persistent "Like" as a dropped click.
    return LikeAttempt("ready" if ready_reads >= 2 else "review", frame, 1, card)


def attempt_like(screen, frame, card, ocr, stopped, wait, *, allow_press):
    initial = screen.capture(frame.binding)
    if not matches_under_menu(initial, card, frame):
        return LikeAttempt("review", initial)
    state, point = menu_state(initial, card, ocr)
    if not state:
        if not popup_open(initial, card):
            screen.click(frame.binding, card.menu, stopped)
        state, point, initial = poll_menu(screen, initial, card, ocr, stopped, wait, original=frame)
    if state == "already":
        return LikeAttempt("already", initial)
    if state != "ready" or not matches_under_menu(initial, card, frame):
        return LikeAttempt("review", initial)
    if not allow_press:
        return LikeAttempt("ready", initial)
    latest = screen.capture(frame.binding)
    target_menu = popup_bounds(initial, card)
    if not matches_under_menu(latest, card, frame):
        return LikeAttempt("review", latest)
    if popup_bounds(latest, card) != target_menu or image_key(latest.image, target_menu) != image_key(initial.image, target_menu):
        state, point = menu_state(latest, card, ocr)
        if state == "already":
            return LikeAttempt("already", latest)
        if state != "ready":
            return LikeAttempt("review", latest)
    screen.click(frame.binding, point, stopped, allow_menu_popup=popup_bounds(latest, card))
    return verify_like(screen, latest, card, ocr, stopped, wait, original=frame)


def retry_like(screen, frame, card, ocr, stopped, wait, *, allow_press):
    current = screen.capture(frame.binding)
    if not matches_under_menu(current, card, frame):
        if popup_open(current, card) or (target := locate(current, card, ocr)) is None:
            return LikeAttempt("review", current, relocated=card)
        card = target
    if popup_open(current, card):
        state, _ = menu_state(current, card, ocr)
        if state == "already":
            return LikeAttempt("already", current, relocated=card)
        close_popup(screen, current, card, stopped, wait)
        current = screen.capture(frame.binding)
        if popup_open(current, card) or not same_card(current, card):
            return LikeAttempt("review", current, relocated=card)
    if stopped():
        return LikeAttempt("review", current, relocated=card)
    result = attempt_like(screen, current, card, ocr, stopped, wait, allow_press=allow_press)
    return replace(result, relocated=result.relocated or card)


def click_like(screen, frame, card, ocr, stopped, wait=time.sleep, *, remaining=2):
    result = attempt_like(screen, frame, card, ocr, stopped, wait, allow_press=remaining > 0)
    for _ in range(MAX_MENU_RETRIES):
        if result.pressed or result.state != "review" or stopped():
            break
        wait(.40)
        if stopped():
            return result
        result = retry_like(screen, frame, result.relocated or card, ocr, stopped, wait, allow_press=remaining > 0)

    if not result.pressed or result.state != "ready":
        return result
    pending = replace(result, state="review")
    if result.presses >= remaining or stopped():
        return pending
    try:
        repeated = retry_like(screen, frame, result.relocated or card, ocr, stopped, wait, allow_press=True)
    except ConnectionChanged as error:
        return replace(pending, stop_reason=str(error))
    state = {"already": "liked", "ready": "review"}.get(repeated.state, repeated.state)
    return replace(repeated, state=state, presses=result.presses + repeated.presses)


def close_popup(screen, checked, card, stopped, wait):
    if stopped() or not popup_open(checked, card):
        return
    current = screen.capture(checked.binding)
    if (popup_open(current, card) and
            (same_card(current, card) or image_key(current.image, card.crop) == image_key(checked.image, card.crop))):
        screen.click(current.binding, card.menu, stopped)
        wait(.18)


def review_anchor(frame, card):
    x, top, _, bottom = card.name_box
    # Keep the avatar and start of the name, away from the post's media.
    box = (card.crop[0], top, x + round(55 * frame.scale), min(bottom, top + round(18 * frame.scale)))
    return replace(card, key=image_key(frame.image, box), identity_crop=box)


def visible_reviews(entries, reviewed, scale):
    visible, keys = [], set()
    tolerance = round(4 * scale)
    for anchor, previous_y in reviewed:
        for live, source, card in entries:
            shift = live.menu[1] - previous_y
            if (card.key not in keys and shift <= tolerance and
                    (abs(shift) <= tolerance or card.display_time == anchor.display_time) and
                    match_position(source, anchor, card)):
                visible.append((anchor, live.menu[1]))
                keys.add(card.key)
                break
    return visible, keys


def scroll_point(frame):
    return round(frame.image.width * .58), round(frame.image.height * .64)


def feed_sample(frame):
    width, height = frame.image.size
    top = round(100 * frame.scale)
    region = frame.image.crop((round(width * .48), top, round(width * .94), height - round(12 * frame.scale)))
    # Preserve vertical coordinates while making comparisons independent of OCR.
    return region.convert("L").resize((48, region.height), Image.Resampling.BOX)


def scroll_distance(before, after):
    width, height = before.size
    old, new = before.tobytes(), after.tobytes()
    votes = Counter()
    for y in range(16, height - 16, 12):
        strip = old[y * width:(y + 16) * width]
        if strip[:width] == strip[-width:]:
            continue
        offset = new.find(strip)
        if (offset < 0 or offset % width or offset >= y * width
                or new.find(strip, offset + 1) >= 0 or old.count(strip) != 1):
            continue
        votes[y - offset // width] += 1
    best = votes.most_common(2)
    return best[0][0] if best and best[0][1] >= 2 and (len(best) == 1 or best[0][1] > best[1][1]) else 0


def advance_feed(screen, frame, candidates, pixels_per_notch, stopped, wait, *, anchor=None, alternate=False):
    before = feed_sample(frame)
    # Keep the unseen card below the last processed menu in the next viewport.
    boundary = (candidates[-1].menu[1] - round(115 * frame.scale)
                if candidates else before.height * .25)
    target = min(before.height * .60, boundary)
    notches = max(1, min(8, int(target / pixels_per_notch)))
    anchor = candidates[-1] if candidates else anchor
    x, y = scroll_point(frame)
    if anchor is not None:
        gutter = anchor.crop[0] if alternate else anchor.menu[0] + round(10 * frame.scale)
        x = max(0, min(frame.image.width - round(17 * frame.scale), gutter))
    elif not alternate:
        x = round(frame.image.width * .90)
    screen.scroll_down(frame.binding, (x, y), stopped, notches=notches)
    previous = before
    settled = False
    for delay in (.14, .09, .12, .18, .23):
        wait(delay)
        if stopped():
            raise ConnectionChanged("已暂停")
        current = screen.capture(frame.binding)
        sample = feed_sample(current)
        changed = sample != before
        if changed and sample == previous:
            settled = True
            break
        previous = sample
    distance = scroll_distance(before, sample) if settled else 0
    if distance:
        # Require the entire overlapping feed strip to agree before carrying an author forward.
        overlap_height = before.height - distance
        old = before.crop((0, distance, before.width, before.height))
        new = sample.crop((0, 0, sample.width, overlap_height))
        if overlap_height < round(48 * frame.scale) or ImageStat.Stat(ImageChops.difference(old, new)).mean[0] > 3:
            distance = 0
    if distance:
        pixels_per_notch = max(1, distance / notches)
    elif changed and anchor is not None:
        # A playing ad can change the full frame while the avatar column stays still.
        left = anchor.crop[0]
        band = (left, round(100 * frame.scale), left + round(32 * frame.scale),
                frame.image.height - round(12 * frame.scale))
        avatars = frame.image.crop(band).convert("L")
        darkest, lightest = avatars.getextrema()
        if lightest - darkest >= 40:
            changed = avatars != current.image.crop(band).convert("L")
    return current, pixels_per_notch, changed, distance


def extend_history(previous, frame, distance):
    """Keep only rows that have scrolled above the readable feed viewport."""
    top = round(100 * frame.scale)
    if distance <= 0 or top + distance > frame.image.height:
        return None
    width = frame.image.width
    strip = frame.image.crop((0, top, width, top + distance))
    if previous is None:
        return strip
    # Bound memory for extremely long or unrecognizable feeds.
    keep = min(previous.height, max(0, min(4800, 12_000_000 // width) - distance))
    history = Image.new("RGB", (width, keep + distance))
    history.paste(previous.crop((0, previous.height - keep, width, previous.height)))
    history.paste(strip, (0, keep))
    return history


def scan_with_history(frame, ocr, history):
    rows = []
    visible = scan(frame, ocr, menu_rows=rows)
    entries = [(card, frame, card) for card in visible]
    first_author_top = min((card.crop[1] for card in visible), default=frame.image.height)
    missing = {point for point in rows if point[1] < first_author_top}
    if history is None or not missing:
        return entries
    # Reconstruct the scrolled feed but retain the current window header for page validation.
    width, height = frame.image.size
    top = round(100 * frame.scale)
    dy = history.height
    joined = Image.new("RGB", (width, height + dy))
    joined.paste(frame.image.crop((0, 0, width, top)))
    joined.paste(history, (0, top))
    joined.paste(frame.image.crop((0, top, width, height)), (0, top + dy))
    full = Frame(frame.binding, joined)
    for card in scan(full, ocr):
        x, y = card.menu
        menu = x, y - dy
        if menu not in missing or card.crop[1] >= top + dy:
            continue
        left = card.crop[0]
        right = x - round(290 * frame.scale)
        guard = left, top, right, menu[1] + round(8 * frame.scale)
        if right - left < round(110 * frame.scale) or guard[3] - top < round(24 * frame.scale):
            continue
        # Click against current-window pixels, archive and deduplicate the full post.
        crop = (card.crop[0], top, card.crop[2], card.crop[3] - dy)
        live = replace(card, key=image_key(frame.image, guard), menu=menu, identity_crop=guard, crop=crop)
        entries.append((live, full, card))
    return sorted(entries, key=lambda entry: entry[0].menu[1])


def save_screenshot(parent, image, card):
    folder = parent / "visual-moments"
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / (card.key + ".png")
    if destination.exists():
        return destination
    with NamedTemporaryFile(dir=folder, suffix=".png", delete=False) as output:
        temp = Path(output.name)
    try:
        image.crop(card.crop).save(temp, format="PNG")
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
    return destination


def archive_card(archive, account, frame, card, state):
    screenshot = save_screenshot(archive.path.parent, frame.image, card)
    now = int(datetime.now(BEIJING).timestamp())
    details = {"capture_time": show_time(now), "display_time": card.display_time,
               "like_state": STATUS[state], "capture_scope": "visual", "wechat_version": frame.binding.process[2],
               "resources": [{"kind": "image", "name": "动态截图", "path": str(screenshot), "status": "本地归档"}]}
    record = Record(account, "visual:" + card.author, card.author, card.author, "", now,
                    "text" if card.text else "image", card.text, "vision", card.key, details)
    return archive.ingest("moments", [record], update_visual=state in {"liked", "already", "review", "review_clicked"})


def run_batch(archive, account, screen, preview, selected, ocr, stopped, wait=time.sleep):
    binding = preview.binding
    for card in selected:
        archive_card(archive, account, preview, card, "archived")

    try:
        screen.wait_for_foreground(binding, stopped)
    except ConnectionChanged as error:
        return [(card.key, card.author, "hidden", f"截图已归档，{error}") for card in selected]

    note = "本次操作已暂停，截图已归档"
    outcomes = []
    for index, original in enumerate(selected):
        try:
            if stopped():
                break
            frame = screen.capture(binding)
            card = locate(frame, original, ocr)
            if card is None and index and original.menu[1] > round(frame.image.height * .65):
                for _ in range(2):
                    screen.scroll_down(binding, scroll_point(frame), stopped)
                    wait(.38)
                    frame = screen.capture(binding)
                    if (card := locate(frame, original, ocr)) is not None:
                        break
            if card is None:
                outcomes.append((original.key, original.author, "hidden", "截图已归档，画面中未找到同一条动态"))
                continue
            result = click_like(screen, frame, card, ocr, stopped, wait)
        except ConnectionChanged as error:
            note = f"截图已归档，{error}"
            break
        state = result.outcome_state
        archive_card(archive, account, preview, original, state)
        message = f"截图已归档，{result.stop_reason}" if result.stop_reason else "截图已归档"
        outcomes.append((original.key, original.author, state, message))
        if result.stop_reason:
            note = message
            break
        if index + 1 < len(selected):
            try:
                close_popup(screen, result.frame, result.relocated or card, stopped, wait)
            except ConnectionChanged as error:
                note = f"截图已归档，{error}"
                break
    outcomes.extend((card.key, card.author, "hidden", note) for card in selected[len(outcomes):])
    return outcomes


def find_stop_range(screen, frame, history, ocr, checkpoint, stopped, wait):
    """Discover posts above the saved boundary without sending any clicks."""
    allowed = {}
    first = None
    binding = frame.binding
    pixels_per_notch = 100 * frame.scale
    unchanged = 0
    for page in range(MAX_STOP_SCROLLS + 1):
        if stopped():
            raise ConnectionChanged("已暂停")
        entries = scan_with_history(frame, ocr, history)
        exact = any(card.key == checkpoint.key for _, _, card in entries)
        first_visible = False
        for _, source, card in entries:
            picture = PostAppearance.from_card(source, card)
            if card.key == checkpoint.key or (not exact and matches_checkpoint(checkpoint, card, picture)):
                if not allowed or first_visible:
                    return allowed, frame, history
                # Return to the first eligible card. Clicks stay disabled until it is visible.
                still = 0
                for _ in range(4 * (page + 1)):
                    if stopped():
                        raise ConnectionChanged("已暂停")
                    screen.scroll_up(binding, scroll_point(frame), stopped, notches=2)
                    wait(.25)
                    previous = frame
                    frame = screen.capture(binding)
                    if any(matches_checkpoint(first, item, PostAppearance.from_card(frame, item))
                           for item in scan(frame, ocr)):
                        return allowed, frame, None
                    still = still + 1 if feed_sample(previous) == feed_sample(frame) else 0
                    if still >= 2:
                        break
                raise ConnectionChanged("已找到上次停点，但未能返回本次起点，本次未点赞")
            if card.key not in allowed:
                allowed[card.key] = make_checkpoint(card, picture)
            if first is None:
                first = allowed[card.key]
            if matches_checkpoint(first, card, picture):
                first_visible = True
        if page == MAX_STOP_SCROLLS:
            break
        current, pixels_per_notch, moved, distance = advance_feed(
            screen, frame, [live for live, _, _ in entries], pixels_per_notch, stopped, wait,
            alternate=unchanged > 0)
        if moved:
            history = extend_history(history, frame, distance)
        unchanged = 0 if moved else unchanged + 1
        if unchanged >= 2:
            break
        frame = current
    raise ConnectionChanged("附近未找到上次点赞位置，已停止。请从朋友圈顶部开始")


def run_continuous(screen, ocr, limit, stopped, *, archive=None, account="", one_per_author=False,
                   stop_at=None, rebuild_stop=False, stop_on_already=False, wait=time.sleep):
    if not 1 <= limit <= MAX_CONTINUOUS_LIKES:
        raise ValueError(f"单次点赞上限应为 1 到 {MAX_CONTINUOUS_LIKES} 条")
    if rebuild_stop:
        stop_at = None
        limit = 1
    outcomes = []
    seen = set()
    recent = deque(maxlen=16)
    liked_authors = set()
    liked_name_images = []
    presses, archived, unchanged = 0, 0, 0
    skipped_authors = 0
    extra_presses = 0
    archive_error = ""
    reason = "已达到点赞上限"
    last_checkpoint = None
    clicked_posts = []
    reached_stop = False
    def save(frame, card, state):
        nonlocal archived, archive_error
        if archive is None:
            return
        try:
            archive_card(archive, account, frame, card, state)
            archived += 1
        except (OSError, sqlite3.Error) as error:
            archive_error = str(error) or type(error).__name__

    try:
        binding = screen.wait_for_foreground(None, stopped)
        next_frame = None
        history = None
        pixels_per_notch = None
        allowed = None
        unreadable = 0
        reviewed = []
        scroll_anchor = None
        moved = False
        while presses < limit:
            if stopped():
                reason = "已暂停"
                break
            frame = next_frame or screen.capture(binding)
            next_frame = None
            if pixels_per_notch is None:
                pixels_per_notch = 100 * frame.scale
            card = appearance = None
            observed_at = int(time.time())
            entries = scan_with_history(frame, ocr, history)
            candidates = [entry[0] for entry in entries]
            if candidates:
                scroll_anchor = candidates[-1]
            still_visible, reviewed_keys = visible_reviews(entries, reviewed, frame.scale)
            if moved:
                reviewed = still_visible
            moved = False
            unreadable = 0 if entries else unreadable + 1
            if unreadable > MAX_UNREADABLE_SCROLLS:
                reason = "连续下滑仍未读到完整动态。请拉高微信窗口，让昵称、时间和「··」同时可见"
                break
            exact_stop = stop_at is not None and any(candidate.key == stop_at.key for _, _, candidate in entries)
            for live, source, candidate in entries:
                picture = PostAppearance.from_card(source, candidate)
                if stop_at is not None and (candidate.key == stop_at.key or
                                            (not exact_stop and matches_checkpoint(stop_at, candidate, picture))):
                    if last_checkpoint is None and not stop_at.posted_before:
                        last_checkpoint = make_checkpoint(candidate, picture, observed_at)
                    reached_stop = True
                    break
                if candidate.key in seen or candidate.key in reviewed_keys:
                    continue
                if any(match_position(source, original, candidate) or same_appearance(old_picture, picture)
                       for original, old_picture in recent):
                    seen.add(candidate.key)
                    continue
                if stop_at is not None and allowed is None:
                    earliest, latest = post_time_range(candidate.display_time, observed_at)
                    if latest and stop_at.posted_after and latest < stop_at.posted_after:
                        raise ConnectionChanged("已到比上次停点更早的动态，已停止点赞")
                    if not (stop_at.posted_before and earliest > stop_at.posted_before):
                        allowed, next_frame, history = find_stop_range(screen, frame, history, ocr, stop_at, stopped, wait)
                        break
                if allowed is not None:
                    if candidate.key in allowed:
                        del allowed[candidate.key]
                    else:
                        matches = [key for key, mark in allowed.items() if matches_checkpoint(mark, candidate, picture)]
                        if not matches:
                            raise ConnectionChanged("画面与已核对的停点范围不一致，已停止继续点赞")
                        # Overlapping preview frames can hold multiple crops of this same post.
                        for key in matches:
                            del allowed[key]
                signature = nickname_image(source, candidate) if one_per_author else None
                author_at_limit = one_per_author and (author_identity(candidate.author) in liked_authors or
                                      any(same_nickname_image(old, signature) for old in liked_name_images))
                if author_at_limit:
                    liked_authors.add(author_identity(candidate.author))
                if author_at_limit and not stop_on_already:
                    seen.add(candidate.key)
                    recent.append((candidate, picture))
                    save(source, candidate, "archived")
                    skipped_authors += 1
                    continue
                card, appearance = candidate, picture
                break
            if reached_stop:
                reason = "已到上次点赞位置"
                break
            if next_frame is not None:
                continue
            if card is None:
                if rebuild_stop:
                    reason = "本屏没有完整动态，请让一条动态的昵称和操作菜单同时可见，再重建停点"
                    break
                next_frame, pixels_per_notch, moved, distance = advance_feed(
                    screen, frame, candidates, pixels_per_notch, stopped, wait,
                    anchor=scroll_anchor, alternate=unchanged > 0)
                if moved:
                    history = extend_history(history, frame, distance)
                if distance:
                    reviewed = [(anchor, y - distance) for anchor, y in reviewed]
                unchanged = 0 if moved else unchanged + 1
                if unchanged >= 2:
                    reason = "朋友圈画面没有继续向下移动"
                    break
                continue

            unchanged = 0
            if rebuild_stop and not post_time_range(card.display_time, observed_at)[1]:
                reason = "无法确认首条动态的发布时间，已保留原停点"
                break
            seen.add(card.key)
            recent.append((card, appearance))
            remaining = 1 if one_per_author else limit - presses
            result = click_like(screen, frame, live, ocr, stopped, wait, remaining=0 if author_at_limit else remaining)
            presses += result.presses
            extra_presses += max(0, result.presses - 1)
            if result.state == "ready" and author_at_limit:
                skipped_authors += 1
                save(source, card, "archived")
                close_popup(screen, result.frame, result.relocated or live, stopped, wait)
                continue
            if stop_on_already and result.state == "already" and any(
                    matches_checkpoint(mark, card, appearance) for mark in clicked_posts):
                close_popup(screen, result.frame, result.relocated or live, stopped, wait)
                continue
            if one_per_author and (result.pressed or result.state == "already"):
                if signature is not None:
                    liked_name_images.append(signature)
                liked_authors.add(author_identity(card.author))
            if result.state == "liked" or (rebuild_stop and result.state == "already"):
                last_checkpoint = make_checkpoint(card, appearance, observed_at)
            if stop_on_already and result.pressed:
                clicked_posts.append(last_checkpoint if result.state == "liked" else
                                     make_checkpoint(card, appearance, observed_at))
            state = result.outcome_state
            outcomes.append((card.author, state))
            save(source, card, state)
            if result.stop_reason:
                reason = result.stop_reason
                break
            if presses < limit or rebuild_stop:
                close_popup(screen, result.frame, result.relocated or live, stopped, wait)
            if stop_on_already and state == "already":
                reason = "遇到第一条原已赞动态，已停止"
                break
            if rebuild_stop:
                reason = "已用本屏首条完整动态重建停点" if last_checkpoint else "未能确认本条已赞，已保留原停点"
                break
            if state == "review":
                reviewed.append((review_anchor(source, card), live.menu[1]))
                # Finish the remaining cards already visible before scrolling past them.
                next_frame = frame
    except ConnectionChanged as error:
        reason = str(error)
    return ContinuousLikes(outcomes, reason, presses, archived, archive_error, last_checkpoint, skipped_authors, extra_presses)
