import hashlib
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from PIL import Image, ImageChops

from services.reports import escape_md, write_output
from sources.vision import compact
from sources.windows import ConnectionChanged
from storage import show_time


MAX_CHAT_SCREENS = 160
SENDER = {"self": "我", "other": "对方", "unknown": "发送方未识别"}
DATE_LABEL = (r"(?:\d{4}年\d{1,2}月\d{1,2}[日号]|\d{1,2}月\d{1,2}[日号]|"
              r"(?:\d{4}[-/.])?\d{1,2}[-/.]\d{1,2}|(?:星期|周|礼拜)[一二三四五六日天]|今天|昨天|前天)")
CLOCK_LABEL = r"(?:凌晨|早上|上午|中午|下午|晚上)?(?:[01]?\d|2[0-3])[:：][0-5]\d(?::[0-5]\d)?"
TIME_LABEL = re.compile(rf"(?:{DATE_LABEL}(?:{CLOCK_LABEL})?|{CLOCK_LABEL})")
OCR_DATE_LABEL = re.compile(rf"(?:19|20)\d{{2}}[年月日号口./\d-]{{2,9}}{CLOCK_LABEL}")


@dataclass(frozen=True)
class ChatEntry:
    side: str
    text: str
    preceding_time: str = ""


@dataclass
class ChatPage:
    key: str
    captured_at: str
    source: str
    area: tuple
    text: str
    overlap_removed: int = 0
    entries: list[ChatEntry] = field(default_factory=list)
    edited_text: str | None = None

    @classmethod
    def load(cls, value):
        return cls(**{**value, "area": tuple(value["area"]),
                      "entries": [ChatEntry(**item) for item in value.get("entries", [])]})


@dataclass
class MessageBlock:
    side: str
    lines: list
    bubble: tuple | None

    @property
    def text(self):
        return "\n".join(line.text for line in self.lines)


def chat_crop(image, area):
    left, top, right, bottom = area
    if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height
            and right - left >= 40 and bottom - top >= 20):
        raise ValueError("请在截图上框选一块包含聊天文字的区域")
    return image.crop(area)


def picture_key(image):
    return hashlib.sha256(f"{image.width}x{image.height}".encode() + image.tobytes()).hexdigest()


def suggest_chat_area(image, scale):
    width, height = image.size
    gray = image.convert("L")
    pixels = gray.load()
    top = round(80 * scale)
    left = min(round(300 * scale), round(width * .44))
    step = max(3, round(5 * scale))
    rows = range(top + step * 2, min(height - step, max(top + step * 3, round(height * .78))),
                 max(7, round(11 * scale)))
    a = max(step, min(round(166 * scale), round(width * .30)))
    b = min(width - step, round(width * .72), width - round(205 * scale))
    scores = []
    for x in range(a, b):
        differences = [pixels[x + step, y] - pixels[x - step, y] for y in rows]
        votes = max(sum(delta >= 6 for delta in differences), sum(delta <= -6 for delta in differences))
        if votes >= len(rows) * .62:
            # Prefer continuous pane boundaries over edges inside avatars and messages.
            contrast = sum(min(abs(delta), 22) for delta in differences)
            scores.append((votes, contrast, x))
    if scores:
        best = max(scores, key=lambda item: (item[0], item[1], -abs(item[2] - left)))
        band = [x for votes, contrast, x in scores
                if abs(x - best[2]) <= 2 * step and votes == best[0] and contrast >= best[1] * .92]
        left = max(0, (min(band) + max(band)) // 2 - 1)

    columns = range(left + round((width - left) * .13), width - round((width - left) * .12), step)
    bottom = max(top + 20, height - round(140 * scale))
    near_edge = min(height - 3, height - round(65 * scale))
    search_start = max(top + round(65 * scale), min(round(height * .55), height - round(280 * scale)))
    for y in range(near_edge, search_start, -1):
        row = [pixels[x, y] for x in columns]
        color, votes = Counter(row).most_common(1)[0]
        if votes >= len(row) * .80 and sum(abs(pixels[x, y - 2] - color) >= 8
                                            for x in columns) >= len(row) * .72:
            bottom = y - 2
            break
    return left, top, width - max(2, round(4 * scale)), bottom


def chat_header(image, area, scale):
    available = image.width - area[0]
    return image.crop((area[0], round(25 * scale),
                       area[0] + min(round(available * .72), round(270 * scale)), round(74 * scale)))


def conversation_name(frame, area, ocr):
    header = chat_header(frame.image, area, frame.scale)
    lines = ocr.lines(header, enlarge=2.1)
    if not lines and area[0] >= 4:
        shifted = (max(0, area[0] - round(4 * frame.scale)), *area[1:])
        lines = ocr.lines(chat_header(frame.image, shifted, frame.scale), enlarge=2.25)
    return lines[0].text.strip() if lines else ""


def same_view(first, second):
    difference = ImageChops.difference(first.convert("L"), second.convert("L")).histogram()
    pixels = first.width * first.height
    return sum(difference[12:]) <= pixels * .006 and sum(difference[36:]) <= pixels * .0025


def title_ink(header):
    gray = header.convert("L")
    histogram = gray.histogram()
    background = max(range(256), key=histogram.__getitem__)
    return gray.point([255 if (background - color if background >= 128 else color - background) > 42
                       else 0 for color in range(256)])


def same_title_ink(reference, other):
    first, second = reference.histogram()[255], other.histogram()[255]
    if min(first, second) < 16:
        return False
    difference = ImageChops.difference(reference, other)
    return difference.histogram()[255] <= max(first, second) * .18


def bubble_run(pixels, background, width, line, y):
    def different(x):
        return max(abs(value - base) for value, base in zip(pixels[x, y], background)) >= 7

    middle = round((line.left + line.right) / 2)
    if not 0 <= middle < width:
        return None
    seed = next((x for x in (middle, middle - 2, middle + 2) if 0 <= x < width and different(x)), None)
    if seed is None:
        return None
    left = right = seed
    while left > 0 and any(different(x) for x in range(max(0, left - 3), left)):
        left -= 1
    while right + 1 < width and any(different(x) for x in range(right + 1, min(width, right + 4))):
        right += 1
    if left <= line.left + 3 and right >= line.right - 3 and right - left >= line.right - line.left + 8:
        return left, right
    return None


def read_time_line(image, line, ocr, scale):
    value = compact(line.text)
    if TIME_LABEL.fullmatch(value):
        return line
    if OCR_DATE_LABEL.fullmatch(value):
        padding = max(5, round(5 * scale))
        region = (max(0, round(line.left) - 2 * padding), max(0, round(line.top) - padding),
                  min(image.width, round(line.right) + 2 * padding),
                  min(image.height, round(line.bottom) + padding))
        refined = ocr.lines(image.crop(region), enlarge=2.7, grayscale=True)
        for candidate in refined:
            if TIME_LABEL.fullmatch(compact(candidate.text)):
                return replace(line, text=candidate.text)
        return line
    return None


def message_blocks(image, lines, scale, ocr, pane_edges=None):
    rgb = image.convert("RGB")
    pixels = rgb.load()
    width, height = rgb.size
    background = Counter(pixels[x, y] for y in range(3, height, 11)
                         for x in range(3, width, 13)).most_common(1)[0][0]
    pane_left, pane_right = pane_edges or (0, width)
    pane_width = pane_right - pane_left
    blocks = []
    for line in lines:
        center = (line.left + line.right) / 2
        close_to_middle = abs(center - (pane_left + pane_right) / 2) <= pane_width * .085
        y = min(height - 1, max(0, round(line.center_y)))
        bubble = bubble_run(pixels, background, width, line, y)
        green = False
        if bubble:
            samples = [pixels[x, y] for x in range(bubble[0] + 3, bubble[1] - 2, 4)]
            green = sum(g >= r + 16 and g >= b + 13 for r, g, b in samples) >= max(3, len(samples) / 3)
        if close_to_middle and not bubble:
            marker = read_time_line(rgb, line, ocr, scale)
            if marker is not None:
                blocks.append(MessageBlock("time", [marker], None))
                continue

        left, right = bubble or (line.left, line.right)
        bias = (left - pane_left) - (pane_right - right)
        min_bias = min(pane_width * (.07 if bubble else .19), (44 if bubble else 125) * scale)
        side = "unknown"
        if green or bias >= min_bias:
            side = "self"
        elif bias <= -min_bias:
            side = "other"
        previous = blocks[-1] if blocks else None
        if bubble and previous and previous.bubble and previous.side == side:
            last = previous.lines[-1]
            if (line.top - last.bottom <= 30 * scale
                    and max(abs(a - b) for a, b in zip(bubble, previous.bubble)) <= 8 * scale):
                x = min(width - 1, max(bubble[0], previous.bubble[0]) + max(3, round(5 * scale)))
                ys = range(max(0, round(last.bottom)), min(height, round(line.top) + 1))
                if all(max(abs(value - base) for value, base in zip(pixels[x, yy], background)) >= 7
                       for yy in ys):
                    previous.lines.append(line)
                    continue
        blocks.append(MessageBlock(side, [line], bubble))
    return blocks


def chat_page(key, captured_at, source, area, blocks, removed=0):
    entries = [ChatEntry(block.side, block.text) for block in blocks]
    return ChatPage(key, show_time(captured_at), source, area,
                    "\n".join(entry.text for entry in entries), removed, entries)


def apply_time_context(pages):
    context = ""
    for page in pages:
        for index, entry in enumerate(page.entries):
            if entry.side == "time":
                context = entry.text
            elif entry.preceding_time != context:
                page.entries[index] = replace(entry, preceding_time=context)


def read_messages(image, scale, ocr, pane_edges):
    enlarge = min(1.75, max(1, 2.2 / scale))
    return message_blocks(image, ocr.lines(image, enlarge=enlarge), scale, ocr, pane_edges)


def recognize_page(image, area, source, captured_at, ocr, scale=1, *, pane=None):
    crop = chat_crop(image, area)
    edges = (pane[0] - area[0], pane[2] - area[0]) if pane else None
    blocks = read_messages(crop, scale, ocr, edges)
    if not blocks:
        raise ValueError("所选区域内未识别到聊天文字")
    page = chat_page(picture_key(crop), captured_at, source, area, blocks)
    apply_time_context([page])
    return page


def unique_rows(image):
    width = min(192, image.width)
    gray = image.convert("L").resize((width, image.height), Image.Resampling.BOX).tobytes()
    rows = {}
    for y in range(image.height):
        pixels = gray[y * width:(y + 1) * width]
        if max(pixels) - min(pixels) > 20:
            rows[pixels] = y if pixels not in rows else -1
    return rows


def moved_down(previous, current):
    if previous.size != current.size:
        return 0

    def votes_for(before, after):
        old = unique_rows(before)
        return Counter(y - old[row] for row, y in unique_rows(after).items()
                       if y >= 0 and old.get(row, -1) >= 0)

    def supported(votes, threshold):
        best = votes.most_common(2)
        if not best:
            return 0
        (offset, count), *others = best
        if (2 <= offset <= current.height - 24 and count >= threshold
                and (not others or count >= 2 * others[0][1])):
            return offset
        return 0

    offset = supported(votes_for(previous, current), 10)
    if offset:
        return offset
    votes = Counter()
    for column in range(3):
        area = (current.width * column // 3, 0, current.width * (column + 1) // 3, current.height)
        votes.update(votes_for(previous.crop(area), current.crop(area)))
    return supported(votes, 15)


def line_aligned(old, new, offset):
    return abs(new.center_y - old.center_y - offset) <= 4 and abs(new.left - old.left) <= 7


def stationary_blocks(previous, current):
    matches = {compact(block.text) for block in current for old in previous
               if block.side == old.side and compact(block.text) == compact(old.text)
               and line_aligned(old.lines[0], block.lines[0], 0)}
    return len(matches) >= max(2, max(len(previous), len(current)) * .66)


def scroll_view(image, scale):
    margin = min(image.width // 5, max(5, round(13 * scale)))
    return image.crop((2, 2, image.width - margin, image.height - 2))


def motion_sample(image):
    return image.convert("L").resize((min(256, image.width), min(192, image.height)), Image.Resampling.BOX)


def settled_scroll(read, previous, scale, stopped, wait):
    reference = motion_sample(previous)
    last = reference
    changed = False
    current = None
    for attempt, delay in enumerate((.24, .18, .22, .42)):
        if stopped():
            raise ConnectionChanged("已暂停")
        wait(delay)
        current = read()
        view = scroll_view(current, scale)
        probe = motion_sample(view)
        changed = changed or not same_view(reference, probe)
        if changed and same_view(last, probe):
            break
        if changed and attempt == 0:
            offset = moved_down(previous, view)
            if round(min(33 * scale, view.height * .10)) <= offset <= view.height * .65:
                # A coherent partial wheel movement is already a usable overlap.
                return current, offset
        if changed and attempt == 1:
            break
        last = probe
    return current, 0


def text_offset(previous, current, height):
    before = Counter(compact(block.text) for block in previous)
    after = Counter(compact(block.text) for block in current)
    anchors = {(block.side, compact(block.text)): block.lines[0] for block in previous
               if before[compact(block.text)] == 1 and len(compact(block.text)) >= 4}
    offsets = []
    full_timestamps = set()
    for block in current:
        identity = compact(block.text)
        match = anchors.get((block.side, identity))
        new = block.lines[0]
        if match and after[identity] == 1 and abs(new.left - match.left) <= 7:
            offset = round(new.center_y - match.center_y)
            if 5 <= offset <= height - 24:
                offsets.append(offset)
                if block.side == "time" and TIME_LABEL.fullmatch(identity) and sum(c.isdecimal() for c in identity) >= 9:
                    full_timestamps.add(offset)
    for candidate, _ in Counter(offsets).most_common():
        if sum(abs(candidate - offset) <= 3 for offset in offsets) >= 2:
            return candidate
    return next(iter(full_timestamps)) if len(offsets) == 1 and len(full_timestamps) == 1 else 0


def merge_overlap(current, previous, offset, visual):
    kept, links, removed = [], [], 0
    for block in current:
        match = next(((combined, shift) for old, combined, shift in previous
                      if offset and (old.side == block.side or
                                     {old.side, block.side} <= {"self", "other", "unknown"}
                                     and "unknown" in {old.side, block.side})
                      and any(line_aligned(before, after, offset) and
                              (visual or compact(before.text) == compact(after.text))
                              for before in old.lines for after in block.lines)), None)
        if match is None:
            combined = replace(block, lines=list(block.lines))
            kept.append(combined)
            links.append((block, combined, 0))
            continue
        combined, shift = match
        removed += 1
        if combined.side == "unknown":
            combined.side = block.side
        shift -= offset
        for after in block.lines:
            candidate = replace(after, top=after.top + shift, bottom=after.bottom + shift)
            if not any(line_aligned(line, candidate, 0) for line in combined.lines):
                combined.lines.append(candidate)
        combined.lines.sort(key=lambda line: line.top)
        links.append((block, combined, shift))
    return kept, links, removed


def collect_history(screen, initial, area, ocr, limit, stopped, wait=time.sleep, clock=time.time, *, pane=None):
    if not 1 <= limit <= MAX_CHAT_SCREENS:
        raise ValueError(f"每次可读取 1 到 {MAX_CHAT_SCREENS} 屏")
    expected = initial.binding
    heading_area = pane or area
    edges = (pane[0] - area[0], pane[2] - area[0]) if pane else None
    header = chat_header(initial.image, heading_area, initial.scale)
    signature = picture_key(header)
    ink = title_ink(header)
    title = compact(conversation_name(initial, heading_area, ocr))
    if title == "朋友圈":
        raise ValueError("请先打开要采集的聊天会话")

    def read():
        nonlocal signature
        frame = screen.capture(expected)
        current_header = chat_header(frame.image, heading_area, initial.scale)
        current_signature = picture_key(current_header)
        if signature != current_signature:
            if not same_title_ink(ink, title_ink(current_header)) and (
                    not title or compact(conversation_name(frame, heading_area, ocr)) != title):
                raise ConnectionChanged("微信会话标题或窗口画面已变化")
            signature = current_signature
        return chat_crop(frame.image, area)

    start = chat_crop(initial.image, area)
    current = read()
    if (not title and ink.histogram()[255] < 16
            and picture_key(current) != picture_key(start) and not same_view(start, current)):
        raise ConnectionChanged("聊天位置已变化，请重新截图并框选聊天区域")
    left, top, right, bottom = area
    center = ((left + right) // 2, (top + bottom) // 2)
    batches = []
    previous = None
    known_offset = 0
    previous_links = []
    notches = 1
    seen = set()
    reason = "已达到屏数上限"
    for index in range(limit):
        if stopped():
            reason = "已暂停"
            break
        key = picture_key(current)
        if key in seen:
            reason = "聊天画面未继续向上移动"
            break
        seen.add(key)
        blocks = read_messages(current, initial.scale, ocr, edges)
        view = scroll_view(current, initial.scale)
        visual_offset = known_offset or (moved_down(previous, view) if previous is not None else 0)
        previous_blocks = [old for old, _, _ in previous_links]
        offset = visual_offset or text_offset(previous_blocks, blocks, current.height)
        if previous is not None and not offset and (
                same_view(previous, view) or stationary_blocks(previous_blocks, blocks)):
            reason = "聊天画面未继续向上移动"
            break
        kept, links, removed = merge_overlap(blocks, previous_links, offset, bool(visual_offset))
        if kept:
            batches.append((key, int(clock()), kept, removed))
        if known_offset:
            if known_offset < current.height * .23:
                notches = min(notches + 1, 2)
            else:
                notches = 1
        elif previous is not None:
            notches = min(4, max(1, int(current.height * .52 * notches / offset))) if offset else 1
        if index + 1 == limit:
            break
        previous, previous_links = view, links
        try:
            if stopped():
                reason = "已暂停"
                break
            screen.scroll_up(expected, center, stopped, notches=notches)
            current, known_offset = settled_scroll(read, previous, initial.scale, stopped, wait)
        except ConnectionChanged as error:
            reason = str(error)
            break
    pages = [chat_page(key, moment, "微信聊天自动翻页", area, kept, removed)
             for key, moment, kept, removed in reversed(batches)]
    apply_time_context(pages)
    return pages, reason


def preview_text(page):
    raw = "\n".join(entry.text for entry in page.entries)
    if page.edited_text is not None:
        return page.edited_text
    if page.text != raw:
        return page.text
    return "\n\n".join(f"[时间] {entry.text}" if entry.side == "time"
                        else f"[{SENDER[entry.side]}] {entry.text}" for entry in page.entries)


def export_chat(path, title, pages):
    if not title.strip() or not pages:
        raise ValueError("请填写会话名称并至少采集一页聊天")
    if not any(preview_text(page).strip() for page in pages):
        raise ValueError("聊天记录没有可导出的文字")
    suffix = Path(path).suffix.lower()
    if suffix == ".md":
        text = [f"# {escape_md(title)}", "", "来源：微信聊天截图 OCR。时间行保留界面显示的文字。"]
        for page in pages:
            raw = "\n".join(entry.text for entry in page.entries)
            text.append("")
            if page.edited_text is not None or page.text != raw:
                text.extend(f"> {escape_md(line)}" if line else ">" for line in preview_text(page).splitlines())
                continue
            for entry in page.entries:
                if entry.side == "time":
                    text.extend((f"**时间 · {escape_md(entry.text)}**", ""))
                else:
                    text.extend((f"**{SENDER[entry.side]}**", *(f"> {escape_md(line)}" for line in
                                 entry.text.splitlines()), ""))
        write_output(path, "\n".join(text) + "\n")
    elif suffix == ".txt":
        write_output(path, "\n\n".join([title, *(preview_text(page) for page in pages)]) + "\n")
    else:
        write_output(path, {"format": "wechat-visual-chat/1", "conversation": title,
                            "pages": [asdict(page) for page in pages]})
