import json
from dataclasses import asdict, replace
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from services.visual_chat import (
    MAX_CHAT_SCREENS, ChatPage, collect_history, export_chat, moved_down, recognize_page, scroll_view, settled_scroll,
    suggest_chat_area,
)
from services.visual_moments import (
    LikeAttempt, LikeCheckpoint, PostAppearance, button_centers, click_like, make_checkpoint,
    matches_checkpoint, moments_sidebar, post_time_range, run_batch, run_continuous, scan,
)
from sources.vision import Binding, Frame, TextLine
from sources.windows import ConnectionChanged
from storage import Archive, timestamp


class FixtureOCR:
    def lines(self, image, **_options):
        if image.height < 40:
            return [TextLine("赞" if image.width >= 100 else "评论", 0, 0, 20, 10)]
        if image.height < 100:
            return [TextLine("朋友圈", 240, 45, 280, 59)]
        offset = round(882 * .15)
        return [TextLine(name, x - offset, y, right - offset, y + 14) for name, x, right, y in (
            ("示例好友", 384, 452, 180), ("周末见", 384, 444, 207), ("5小时前", 384, 432, 293))]


def fixture():
    plain = Image.new("RGB", (882, 640), "#fafafa")
    draw = ImageDraw.Draw(plain)
    draw.rectangle((332, 172, 371, 212), fill="#3472a8")
    for x in [824, 832]:
        draw.ellipse((x - 2, 298, x + 2, 302), fill=(87, 107, 149))
    binding = Binding(5, (7, "example", "4.1.15.13"), (0, 0, 882, 640), 96)
    menu = plain.copy()
    ImageDraw.Draw(menu).rectangle((627, 285, 806, 315), fill="#505451")
    liked = menu.copy()
    ImageDraw.Draw(liked).ellipse((648, 294, 664, 308), fill="#e94f52")
    return [Frame(binding, image) for image in (plain, menu, liked)]


class SimulatedScreen:
    def __init__(self, frames):
        self.frames = frames
        self.index = 0
        self.clicks = []

    def capture(self, _binding):
        return self.frames[self.index]

    def wait_for_foreground(self, _binding, stopped):
        assert not stopped()

    def click(self, _binding, point, stopped, *, allow_menu_popup=False):
        assert not stopped()
        self.clicks.append((point, bool(allow_menu_popup)))
        self.index = min(self.index + 1, len(self.frames) - 1)


class ChatScreen:
    def __init__(self, frames):
        self.frames = frames
        self.index = 0
        self.scrolls = 0

    def capture(self, binding):
        assert binding == self.frames[self.index].binding
        return self.frames[self.index]

    def scroll_up(self, binding, point, stopped, *, notches=1):
        assert binding == self.frames[self.index].binding
        assert point == (430, 240)
        assert not stopped()
        self.scrolls += 1
        self.index = min(self.index + 1, len(self.frames) - 1)


def chat_screens():
    area = (240, 110, 620, 370)
    before = Image.new("RGB", (380, 260), "white")
    drawing = ImageDraw.Draw(before)
    for y in range(20, 145):
        drawing.line((25 + y % 23, y, 50 + y + y // 7, y), fill="#274629")
    older = Image.new("RGB", before.size, "white")
    older.paste(before.crop((0, 0, 380, 180)), (0, 80))
    older.putpixel((0, 0), (200, 220, 240))
    canvas = Image.new("RGB", (640, 450), "white")
    binding = Binding(5, (7, "example", "4.1.15.13"), (0, 0, *canvas.size), 96)
    frames = []
    for crop in (before, older):
        image = canvas.copy()
        image.paste(crop, area[:2])
        frames.append(Frame(binding, image))
    return area, frames


class ChatOCR:
    def lines(self, image, **_options):
        if image.height != 260:
            return []
        if image.getpixel((0, 0)) != (255, 255, 255):
            return [TextLine("收到", 35, 20, 63, 32), TextLine("收到", 35, 100, 63, 112),
                    TextLine("晚点回", 35, 147, 77, 159)]
        return [TextLine("收到", 35, 20, 63, 32), TextLine("晚点回", 35, 67, 77, 79)]


class SidebarOCR:
    def lines(self, image, **_options):
        if image.mode == "L" and image.height < 72:
            return [TextLine("朋友圈", 5, 4, 62, 18)]
        if image.height < 100:
            return []
        return [TextLine(name, left - 300, y, right - 300, y + 14) for name, left, right, y in (
            ("示例好友", 384, 452, 180), ("分享链接", 384, 449, 207),
            ("刚刚更新的文章", 482, 620, 245), ("5小时前", 384, 432, 293))]


class MovingTimeline:
    def __init__(self, unclear=None, positions=None, max_scrolls=None):
        self.binding = Binding(5, (7, "test", "4.1.15.13"), (0, 0, 882, 640), 96)
        self.positions = list(positions) if positions is not None else [230, 375, 598]
        self.opened = None
        self.pressed = []
        self.scrolls = 0
        self.unclear = unclear
        self.max_scrolls = max_scrolls

    def wait_for_foreground(self, binding, stopped):
        assert binding in (None, self.binding) and not stopped()
        return self.binding

    def capture(self, binding):
        assert binding == self.binding
        image = Image.new("RGB", (882, 640), "#fafafa")
        draw = ImageDraw.Draw(image)
        for index, y in enumerate(self.positions):
            draw.rectangle((332, y - 120, 371, y - 80), fill=(22 + 35 * index, 114, 168))
            draw.rectangle((384, y - 82, 490 + index, y - 55), fill=(23, 80 + 30 * index, 150))
            for x in (824, 832):
                draw.ellipse((x - 2, y - 2, x + 2, y + 2), fill=(87, 107, 149))
        if self.opened is not None:
            y = self.positions[self.opened]
            draw.rectangle((627, y - 15, 806, y + 15), fill="#505451")
            if self.opened in self.pressed:
                draw.ellipse((648, y - 6, 664, y + 8), fill="#e94f52")
        return Frame(binding, image)

    def lines(self, image, **_options):
        if image.height < 40:
            if self.unclear is not None and self.opened == self.unclear:
                return []
            return [TextLine("赞" if image.width >= 100 else "评论", 0, 0, 20, 10)]
        if image.height < 100:
            return [TextLine("朋友圈", 240, 45, 280, 59)]
        lines = []
        x = 384 - round(882 * .15)
        for index, y in enumerate(self.positions):
            for text, top in [(f"朋友{index}", y - 114), (f"正文{index}", y - 80), ("5小时前", y - 7)]:
                if 80 < top < image.height - 8:
                    lines.append(TextLine(text, x, top, x + 65, top + 14))
        return lines

    def click(self, binding, point, stopped, *, allow_menu_popup=False):
        assert binding == self.binding and not stopped()
        index = self.positions.index(point[1])
        if not allow_menu_popup:
            self.opened = index if self.opened != index else None
            return
        assert self.opened == index and index not in self.pressed
        self.pressed.append(index)
        self.opened = None
        for item in range(index + 1, len(self.positions)):
            self.positions[item] += 45

    def scroll_down(self, binding, point, stopped, *, notches=1):
        assert binding == self.binding and not stopped()
        self.scrolls += 1
        if self.max_scrolls is None or self.scrolls <= self.max_scrolls:
            self.positions = [y - 120 * notches for y in self.positions]


class SmallScrollTimeline(MovingTimeline):
    def __init__(self):
        super().__init__(positions=[510, 820])
        self.up_scrolls = 0

    def scroll_down(self, binding, point, stopped, *, notches=1):
        assert binding == self.binding and not stopped()
        self.scrolls += 1
        self.positions = [y - 32 * notches for y in self.positions]

    def scroll_up(self, binding, point, stopped, *, notches=1):
        assert binding == self.binding and not stopped()
        self.up_scrolls += 1
        self.positions = [y + 32 * notches for y in self.positions]

    def capture(self, binding):
        frame = super().capture(binding)
        y = self.positions[0] - 70
        if self.scrolls and 0 <= y < frame.image.height:
            frame.image.putpixel((400, y), (30 + self.scrolls, 84, 155))
        return frame

    def lines(self, image, **options):
        lines = super().lines(image, **options)
        if self.scrolls and image.height >= 100:
            return [replace(line, top=line.top + 1, bottom=line.bottom + 1)
                    if line.text == "朋友0" else line for line in lines]
        return lines


class AnimatedAdTimeline(MovingTimeline):
    def __init__(self, can_scroll):
        super().__init__(positions=[490, 760], unclear=0)
        self.can_scroll = can_scroll
        self.captures = 0
        self.ad_opens = 0
        self.wheel_points = []

    def capture(self, binding):
        frame = super().capture(binding)
        self.captures += 1
        if self.ad_opens >= 3 and self.opened != 0:
            y = self.positions[0]
            color = (self.captures * 43 % 225, 70, 120)
            ImageDraw.Draw(frame.image).rectangle((430, y - 93, 710, y - 48), fill=color)
        return frame

    def lines(self, image, **options):
        lines = super().lines(image, **options)
        if self.ad_opens >= 3 and self.opened != 0:
            return [replace(line, text=f"广告画面{self.captures}") if line.text == "正文0" else line for line in lines]
        return lines

    def click(self, binding, point, stopped, *, allow_menu_popup=False):
        if point == (828, self.positions[0]) and self.opened != 0 and not allow_menu_popup:
            self.ad_opens += 1
        super().click(binding, point, stopped, allow_menu_popup=allow_menu_popup)

    def scroll_down(self, binding, point, stopped, *, notches=1):
        assert binding == self.binding and not stopped()
        self.scrolls += 1
        self.wheel_points.append(point)
        if self.can_scroll and self.scrolls > 1 and self.opened is None and not 380 <= point[0] <= 725:
            self.positions = [y - 32 * notches for y in self.positions]


class SameAuthorTimeline(MovingTimeline):
    def lines(self, image, **options):
        lines = super().lines(image, **options)
        if image.height >= 100:
            return [replace(line, text="同一作者") if line.text.startswith("朋友")
                    else replace(line, text="看看这张照片") if line.text.startswith("正文")
                    else line for line in lines]
        return lines


class VisualTest(TestCase):
    def test_create_and_open_empty_visual_account(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QPushButton
        from services.visual_moments import archive_card
        from ui.window import Window

        application = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            archive = Archive(root / "test.sqlite3")
            frame = fixture()[0]
            card = scan(frame, FixtureOCR())[0]
            archive_card(archive, "旧账号", frame, card, "archived")
            settings = QSettings(str(root / "settings.ini"), QSettings.Format.IniFormat)
            settings.setValue("visual_account", "旧版输入框名称")
            settings.sync()
            window = Window(archive, settings_dir=root, tray_enabled=False)
            page = window.visual_moments
            self.assertEqual(page.archive_account(), "旧版输入框名称")
            create = next(b for b in page.findChildren(QPushButton) if b.text() == "新增账号")
            with patch("ui.vision.QInputDialog.getText", return_value=(" 工作号 ", True)):
                create.click()
                create.click()
            self.assertEqual(page.archive_account(), "工作号")
            self.assertEqual(archive.accounts().count("工作号"), 1)
            page.open_archive()
            self.assertEqual(window.account, "工作号")
            self.assertEqual(window.moments.table.rowCount(), 0)
            window.settings.sync()
            reopened = Window(Archive(archive.path), settings_dir=root, tray_enabled=False)
            self.assertEqual(reopened.visual_moments.archive_account(), "工作号")
            archive_card(archive, reopened.visual_moments.archive_account(), frame, card, "archived")
            reopened.visual_moments.open_archive()
            self.assertEqual(reopened.moments.table.rowCount(), 1)
            reopened.visual_moments.account.setCurrentIndex(0)
            reopened.account_control.setCurrentIndex(reopened.account_control.findData("旧账号"))
            self.assertEqual(reopened.visual_moments.archive_account(), "旧账号")
            reopened.account_control.setCurrentIndex(0)
            self.assertEqual(reopened.visual_moments.archive_account(), "本机默认归档")

    def test_stop_at_first_existing_like_on_current_or_later_screen(self):
        for boundary in (0, 2):
            with self.subTest(boundary=boundary):
                feed = MovingTimeline(positions=[230, 410, 810, 1030])
                feed.pressed = [boundary]
                result = run_continuous(feed, feed, 8, lambda: False, stop_on_already=True, wait=lambda _: None)
                self.assertEqual(feed.pressed, [boundary, *range(boundary)])
                self.assertEqual(result.presses, boundary)
                self.assertEqual(result.outcomes[-1], (f"朋友{boundary}", "already"))
                self.assertIn("原已赞动态", result.reason)
                if not boundary:
                    self.assertEqual(feed.scrolls, 0)

    def test_author_quota_checks_menu_without_pressing_and_stops_at_existing_like(self):
        class RepeatAuthor(MovingTimeline):
            def lines(self, image, **opts):
                return [replace(row, text="同一好友") if row.text in {"朋友0", "朋友1", "朋友2"} else row
                        for row in super().lines(image, **opts)]
        feed = RepeatAuthor(positions=[230, 390, 550, 800])
        feed.pressed = [2]
        result = run_continuous(feed, feed, 4, lambda: False, one_per_author=True, stop_on_already=True,
                                wait=lambda _: None)
        self.assertEqual(feed.pressed, [2, 0])
        self.assertEqual(result.skipped_authors, 1)
        self.assertEqual(result.outcomes, [("同一好友", "liked"), ("同一好友", "already")])
        self.assertIn("原已赞动态", result.reason)

    def test_unreadable_first_menu_is_archived_and_continues_past_current_screen(self):
        feed = MovingTimeline(positions=[230, 680, 850], unclear=0)
        feed.pressed = [2]
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(feed, feed, 2, lambda: False, stop_on_already=True,
                                    archive=archive, account="sample", wait=lambda _: None)
            records = {row["actor"]: row for row in archive.query("moments")}
            self.assertEqual(records["朋友0"]["details"]["like_state"], "未点击，待复核")
        self.assertEqual(feed.pressed, [2, 1])
        self.assertEqual(result.presses, 1)
        self.assertEqual(result.outcomes, [("朋友0", "review"), ("朋友1", "liked"), ("朋友2", "already")])
        self.assertGreater(feed.scrolls, 0)
        self.assertIn("原已赞动态", result.reason)

    def test_animated_ad_retries_twice_then_scrolls_to_the_next_post(self):
        feed = AnimatedAdTimeline(can_scroll=True)
        result = run_continuous(feed, feed, 1, lambda: feed.captures >= 80, wait=lambda _: None)
        self.assertEqual(feed.ad_opens, 3)
        self.assertEqual(result.outcomes, [("朋友0", "review"), ("朋友1", "liked")])
        self.assertEqual(feed.pressed, [1])
        self.assertEqual(result.presses, 1)
        self.assertGreater(feed.wheel_points[0][0], 810)
        self.assertLess(feed.wheel_points[1][0], 380)

    def test_ad_animation_is_not_counted_as_scroll_progress(self):
        feed = AnimatedAdTimeline(can_scroll=False)
        result = run_continuous(feed, feed, 1, lambda: feed.captures >= 80, wait=lambda _: None)
        self.assertEqual(feed.ad_opens, 3)
        self.assertEqual(result.outcomes, [("朋友0", "review")])
        self.assertEqual(feed.pressed, [])
        self.assertEqual(feed.scrolls, 2)
        self.assertIn("没有继续向下移动", result.reason)

    def test_unconfirmed_click_continues_until_an_original_like(self):
        class UnreadableAfterClick(MovingTimeline):
            def lines(self, image, **options):
                if image.height < 40 and self.opened == 0 and 0 in self.pressed:
                    return []
                return super().lines(image, **options)

        feed = UnreadableAfterClick(positions=[220, 350, 475])
        feed.pressed = [2]
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(feed, feed, 4, lambda: False, stop_on_already=True,
                                    archive=archive, account="sample", wait=lambda _: None)
            records = {row["actor"]: row for row in archive.query("moments")}
            self.assertEqual(records["朋友0"]["details"]["like_state"], "已点击，结果待复核")
            self.assertEqual(result.checkpoint.key, records["朋友1"]["identity"])
        self.assertEqual(feed.pressed, [2, 0, 1])
        self.assertEqual(result.presses, 2)
        self.assertEqual(result.outcomes, [("朋友0", "review_clicked"), ("朋友1", "liked"), ("朋友2", "already")])
        self.assertIn("原已赞动态", result.reason)

    def test_losing_foreground_during_verification_keeps_the_click_and_stops(self):
        class InterruptedTimeline(MovingTimeline):
            def capture(self, binding):
                if self.pressed:
                    raise ConnectionChanged("微信失去前台焦点")
                return super().capture(binding)

        feed = InterruptedTimeline(positions=[230, 410])
        result = run_continuous(feed, feed, 2, lambda: False, stop_on_already=True, wait=lambda _: None)
        self.assertEqual(feed.pressed, [0])
        self.assertEqual(result.presses, 1)
        self.assertEqual(result.outcomes, [("朋友0", "review_clicked")])
        self.assertEqual(result.reason, "微信失去前台焦点")
        self.assertIsNone(result.checkpoint)

    def test_just_liked_post_with_changed_crop_and_time_is_not_a_boundary(self):
        from services.visual_moments import scan_with_history
        feed = MovingTimeline(positions=[230, 420])
        def rescan(frame, ocr, history):
            entries = scan_with_history(frame, ocr, history)
            return [(live, source, replace(card, key="shifted-crop", display_time="昨天")
                     if feed.pressed and card.author == "朋友0" else card) for live, source, card in entries]
        with patch("services.visual_moments.scan_with_history", side_effect=rescan), \
                patch("services.visual_moments.match_position", return_value=None):
            result = run_continuous(feed, feed, 2, lambda: False, stop_on_already=True, wait=lambda _: None)
        self.assertEqual(feed.pressed, [0, 1])
        self.assertEqual(result.outcomes, [("朋友0", "liked"), ("朋友1", "liked")])

    def test_rebuild_legacy_checkpoint_on_current_post_then_stop_on_next_run(self):
        legacy = LikeCheckpoint("old", "", "", "")
        for already in (False, True):
            with self.subTest(already=already):
                feed = MovingTimeline(positions=[230, 390])
                if already:
                    feed.pressed.append(0)
                result = run_continuous(feed, feed, 103, lambda: False, stop_at=legacy,
                                        rebuild_stop=True, one_per_author=True, wait=lambda _: None)
                self.assertEqual(feed.pressed, [0])
                self.assertEqual(feed.scrolls, 0)
                self.assertEqual(result.presses, int(not already))
                self.assertGreater(result.checkpoint.posted_before, 0)
                again = run_continuous(feed, feed, 103, lambda: False, stop_at=result.checkpoint,
                                       wait=lambda _: None)
                self.assertEqual(again.reason, "已到上次点赞位置")
                self.assertEqual(again.presses, 0)
                self.assertEqual(feed.scrolls, 0)

    def test_rebuild_without_card_or_confirmation_preserves_old_checkpoint(self):
        feed = MovingTimeline(positions=[])
        result = run_continuous(feed, feed, 5, lambda: False, rebuild_stop=True, wait=lambda _: None)
        self.assertIsNone(result.checkpoint)
        self.assertEqual(feed.scrolls, 0)
        feed = MovingTimeline(positions=[230, 390])
        with patch("services.visual_moments.click_like", return_value=LikeAttempt("review", feed.capture(feed.binding), 1)):
            result = run_continuous(feed, feed, 5, lambda: False, rebuild_stop=True, wait=lambda _: None)
        self.assertIsNone(result.checkpoint)
        self.assertEqual(len(result.outcomes), 1)
        self.assertEqual(feed.scrolls, 0)

    def test_article_timestamp_recovered_from_sharpened_row_then_liked(self):
        class Article(MovingTimeline):
            def lines(self, image, **options):
                if options.get("enlarge") == 3 and image.height == 29:
                    return [TextLine("8 小时前 公众号", 222, 7, 316, 21)]
                return [replace(line, text="8 刂公号") if line.text == "5小时前" else line
                        for line in super().lines(image, **options)]

        feed = Article(positions=[230])
        result = run_continuous(feed, feed, 1, lambda: False, wait=lambda _: None)
        self.assertEqual(result.presses, 1)
        self.assertEqual(feed.scrolls, 0)

    def test_newer_post_is_liked_before_first_scroll_and_older_is_untouched(self):
        class Feed(MovingTimeline):
            def lines(self, image, **options):
                return [replace(line, text="10分钟前" if line.top == self.positions[0] - 7 else "3天前")
                        if line.text == "5小时前" else line for line in super().lines(image, **options)]
        feed = Feed(positions=[230, 390])
        now = timestamp("2026-12-03 18:00:00")
        low, high = post_time_range("昨天", now)
        marker = LikeCheckpoint("unseen", "", "", "", posted_after=low, posted_before=high)
        with patch("services.visual_moments.time.time", return_value=now):
            result = run_continuous(feed, feed, 3, lambda: False, stop_at=marker, wait=lambda _: None)
        self.assertEqual(feed.pressed, [0])
        self.assertEqual(feed.scrolls, 0)
        self.assertIn("更早", result.reason)

    def test_scrolls_are_bounded_when_entire_feed_is_unreadable(self):
        feed = MovingTimeline()
        with patch("services.visual_moments.scan_with_history", return_value=[]), \
                patch("services.visual_moments.advance_feed", return_value=(
                    feed.capture(feed.binding), 100, True, 0)) as scroll:
            result = run_continuous(feed, feed, 2, lambda: False, wait=lambda _: None)
        self.assertLessEqual(scroll.call_count, 8)
        self.assertEqual(feed.pressed, [])
        self.assertIn("完整动态", result.reason)

    def test_three_cards_recover_middle_timestamp_with_local_ocr(self):
        class MissedMiddle(MovingTimeline):
            def lines(self, image, **options):
                if options.get("enlarge") == 2.4:
                    return [TextLine("5小时前", 384 - 162, 7, 432 - 162, 21)]
                rows = super().lines(image, **options)
                return [line for line in rows if line.text != "5小时前" or line.top != 383]

        screen = MissedMiddle(positions=[230, 390, 550])
        cards = scan(screen.capture(screen.binding), screen)
        self.assertEqual([c.author for c in cards], ["朋友0", "朋友1", "朋友2"])

    def test_like_and_archive_post_taller_than_two_viewports(self):
        class TallPost(MovingTimeline):
            def __init__(self):
                super().__init__(positions=[1490])
                self.content = Image.new("RGB", (882, 1570), "#fafafa")
                draw = ImageDraw.Draw(self.content)
                draw.rectangle((332, 172, 371, 212), fill="#3472a8")
                for y, color in [(180, "red"), (208, "green"), (1483, "blue")]:
                    draw.rectangle((384, y, 430, y+4), fill=color)
                for y in range(245, 1450, 9):
                    draw.line((420, y, 470 + (y % 175), y), fill=(15, y % 190, 121))
                for x in (824, 832):
                    draw.ellipse((x-2, 1488, x+2, 1492), fill=(87,107,149))

            def capture(self, binding):
                delta = 1490 - self.positions[0]
                image = Image.new("RGB", (882, 640), "#fafafa")
                image.paste(self.content.crop((0, 100+delta, 882, 640+delta)), (0, 100))
                if self.opened is not None:
                    y = self.positions[0]
                    draw = ImageDraw.Draw(image)
                    draw.rectangle((627, y-15, 806, y+15), fill="#505451")
                    if self.pressed:
                        draw.ellipse((648, y-6, 664, y+8), fill="#e94f52")
                return Frame(binding, image)

            def lines(self, image, **options):
                if image.height < 100 or image.width != 750:
                    return super().lines(image, **options) if image.height < 100 else []
                names = {(255,0,0): "长动态作者", (0,128,0): "长正文", (0,0,255): "5小时前"}
                rows = []
                for y in range(1, image.height):
                    color = image.getpixel((252, y))
                    if color in names and image.getpixel((252,y-1)) != color:
                        rows.append(TextLine(names[color], 252, y, 299, y+14))
                return rows

        screen = TallPost()
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(screen, screen, 1, lambda: False, archive=archive,
                                    account="test", wait=lambda _: None)
            self.assertEqual(result.outcomes, [("长动态作者", "liked")])
            path = archive.query("moments")[0]["details"]["resources"][0]["path"]
            with Image.open(path) as screenshot:
                self.assertGreater(screenshot.height, 1280)

    def test_blue_ellipsis_is_matched_to_complete_card(self):
        plain, menu, _ = fixture()
        self.assertEqual(button_centers(plain.image, plain.scale), [(828, 300)])
        complete = scan(plain, FixtureOCR())
        self.assertEqual(len(complete), 1)
        self.assertEqual(complete[0].display_time, "5小时前")
        self.assertEqual(complete[0].text, "周末见")
        self.assertEqual(scan(menu, FixtureOCR())[0].key, complete[0].key)

    def test_selected_sidebar_when_title_is_hidden_and_text_has_ellipsis(self):
        plain = fixture()[0]
        image = Image.new("RGB", (1280, 640), "#fafafa")
        image.paste(plain.image.crop((0, 0, 780, 640)))
        image.paste(plain.image.crop((780, 0, 882, 640)), (1178, 0))
        draw = ImageDraw.Draw(image)
        draw.rectangle((60, 80, 299, 128), fill="#11a563")
        for x in [1200, 1208]:
            draw.ellipse((x - 2, 250, x + 2, 254), fill=(87, 107, 149))
        frame = Frame(plain.binding, image)
        engine = SidebarOCR()
        self.assertEqual(moments_sidebar(frame, engine), 300)
        self.assertEqual(button_centers(image, frame.scale), [(1204, 252), (1226, 300)])
        cards = scan(frame, engine)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].menu, (1226, 300))
    def test_wide_window_with_inset_action_menu(self):
        plain = fixture()[0]
        image = Image.new("RGB", (1400, 700), "#fafafa")
        image.paste(plain.image)
        class WideOCR(FixtureOCR):
            def lines(self, image, **opts):
                lines = super().lines(image, **opts)
                delta = round(1400 * .15) - round(882 * .15)
                return [replace(line, left=line.left-delta, right=line.right-delta)
                        for line in lines] if image.height >= 100 else lines
        cards = scan(Frame(plain.binding, image), WideOCR())
        self.assertEqual([(c.author, c.menu) for c in cards], [("示例好友", (828, 300))])

    def test_author_limit_still_archives_skipped_posts(self):
        screen = SameAuthorTimeline(positions=[230, 390, 550], max_scrolls=0)
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(screen, screen, 2, lambda: False, one_per_author=True,
                                    archive=archive, account="本机默认归档", wait=lambda _: None)
            self.assertEqual(screen.pressed, [0])
            self.assertEqual(result.archived, 3)
            self.assertCountEqual([row["details"]["like_state"] for row in archive.query("moments")],
                                  ["已点赞", "仅归档", "仅归档"])

    def test_like_verifies_archives_and_skips_existing(self):
        frames = fixture()
        frame = frames[0]
        card = scan(frame, FixtureOCR())[0]
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            screen = SimulatedScreen(frames)
            target = [card]
            result = run_batch(archive, "sample", screen, frame, target, FixtureOCR(),
                               lambda: False, wait=lambda _: None)
            self.assertEqual(result[0][2], "liked")
            self.assertEqual([popup for _, popup in screen.clicks], [False, True])
            record = archive.query("moments")[0]
            self.assertEqual(record["details"]["like_state"], "已点赞")
            with Image.open(record["details"]["resources"][0]["path"]) as screenshot:
                self.assertEqual(screenshot.format, "PNG")
            result = run_batch(archive, "sample", screen, frame, target, FixtureOCR(),
                               lambda: False, wait=lambda _: None)
            self.assertEqual(result[0][2], "already")
            self.assertEqual(len(screen.clicks), 2)
            self.assertEqual(len(archive.query("moments")), 1)

    def test_batch_recovers_from_closed_popup_and_reflow(self):
        screen = MovingTimeline()
        preview = screen.capture(screen.binding)
        cards = scan(preview, screen)
        self.assertEqual(len(cards), 3)
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_batch(archive, "sample", screen, preview, cards, screen, lambda: False, wait=lambda _: None)
            self.assertEqual([row[2] for row in result], ["liked"] * 3)
            self.assertEqual(screen.pressed, [0, 1, 2])
            self.assertEqual(screen.scrolls, 1)
            self.assertEqual([row["details"]["like_state"] for row in archive.query("moments")], ["已点赞"] * 3)

    def test_batch_continues_after_an_ambiguous_menu_without_clicking_it(self):
        screen = MovingTimeline(unclear=1)
        preview = screen.capture(screen.binding)
        cards = scan(preview, screen)
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_batch(archive, "sample", screen, preview, cards, screen, lambda: False, wait=lambda _: None)
            self.assertEqual([row[2] for row in result], ["liked", "review", "liked"])
            self.assertEqual(screen.pressed, [0, 2])
            self.assertEqual(len(archive.query("moments")), 3)

    def test_archives_every_selection_when_foreground_times_out(self):
        screen = MovingTimeline()
        preview = screen.capture(screen.binding)
        cards = scan(preview, screen)

        def timeout(*_):
            raise ConnectionChanged("等待微信超时")

        screen.wait_for_foreground = timeout
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_batch(archive, "sample", screen, preview, cards, screen, lambda: False)
            self.assertEqual([row[2] for row in result], ["hidden"] * 3)
            self.assertEqual(screen.pressed, [])
            self.assertEqual(len(archive.query("moments")), 3)

    def test_tall_shifted_like_menu_with_icon_and_divider(self):
        plain = fixture()[0]
        card = scan(plain, FixtureOCR())[0]
        menu = Frame(plain.binding, plain.image.copy())
        draw = ImageDraw.Draw(menu.image)
        draw.rectangle((590, 272, 809, 326), fill="#505451")
        draw.line((699, 273, 699, 325), fill="#cccccc")
        liked = Frame(plain.binding, menu.image.copy())
        ImageDraw.Draw(liked.image).ellipse((619, 290, 635, 306), fill="#e94f52")

        class MenuOCR:
            def lines(self, image, **options):
                return [TextLine("♡ 赞" if image.width > 110 else "评论", 0, 0, 35, 15)]

        screen = SimulatedScreen([plain, menu, liked])
        attempt = click_like(screen, plain, card, MenuOCR(), lambda: False, wait=lambda _: None)
        self.assertEqual(attempt.state, "liked")
        self.assertEqual(len(screen.clicks), 2)
        point, inside_popup = screen.clicks[1]
        self.assertTrue(inside_popup and 590 < point[0] < 699 and 272 < point[1] < 326)

        moved = Frame(plain.binding, menu.image.copy())
        ImageDraw.Draw(moved.image).rectangle((350, 190, 370, 209), fill="red")
        screen = SimulatedScreen([plain, moved])
        attempt = click_like(screen, plain, card, MenuOCR(), lambda: False, wait=lambda _: None)
        self.assertEqual(attempt.state, "review")
        self.assertEqual(screen.clicks, [(card.menu, False)])

    def test_missing_single_glyph_ocr_with_rendered_menu(self):
        try:
            font = ImageFont.truetype("msyh.ttc", 17)
        except OSError:
            self.skipTest("Windows Chinese font unavailable")
        plain = fixture()[0]
        card = scan(plain, FixtureOCR())[0]
        frames = [plain]
        for action in ("♡ 赞", "取消"):
            frame = Frame(plain.binding, plain.image.copy())
            draw = ImageDraw.Draw(frame.image)
            draw.rounded_rectangle((590, 272, 809, 326), radius=5, fill="#505451")
            draw.text((611, 284), action, font=font, fill="white")
            draw.text((730, 284), "评论", font=font, fill="white")
            frames.append(frame)

        class MissingGlyphOCR:
            def lines(self, image, **options):
                return [TextLine("评论", 0, 0, 35, 15)] if image.width < 110 else []

        screen = SimulatedScreen(frames)
        result = click_like(screen, plain, card, MissingGlyphOCR(), lambda: False, wait=lambda _: None)
        self.assertTrue(result.pressed)
        self.assertEqual(sum(pressed for _, pressed in screen.clicks), 1)
        self.assertEqual(result.state, "review")  # OCR also omitted the verification label.

    def test_fading_pointer_in_blank_margin_preserves_card_identity(self):
        from services.visual_moments import matches_under_menu
        plain = fixture()[0]
        card = scan(plain, FixtureOCR())[0]
        a, b, c, d = card.identity_crop
        pos = (c-32, d-28, c-8, d-4)
        glow = Frame(plain.binding, plain.image.copy())
        ImageDraw.Draw(glow.image).ellipse(pos, fill="#d9effa")
        self.assertTrue(matches_under_menu(glow, card, plain))
        moved = Frame(plain.binding, plain.image.copy())
        ImageDraw.Draw(moved.image).rectangle((a+20,b+4,a+30,b+14), fill="red")
        self.assertFalse(matches_under_menu(moved, card, plain))

    def test_no_like_click_when_menu_has_no_reliable_state(self):
        plain = fixture()[0]
        card = scan(plain, FixtureOCR())[0]
        screen = SimulatedScreen([plain, plain])
        attempt = click_like(screen, plain, card, FixtureOCR(), lambda: False, wait=lambda _: None)
        self.assertEqual(attempt.state, "review")
        self.assertEqual(screen.clicks, [(card.menu, False)] * 3)

    def test_second_menu_retry_recovers_and_likes_once(self):
        plain, ready, liked = fixture()
        card = scan(plain, FixtureOCR())[0]
        screen = SimulatedScreen([plain, plain, plain, ready, liked])
        result = click_like(screen, plain, card, FixtureOCR(), lambda: False, wait=lambda _: None, remaining=1)
        self.assertEqual((result.state, result.presses), ("liked", 1))
        self.assertEqual([pressed for _, pressed in screen.clicks], [False, False, False, True])

    def test_dropped_click_is_retried_only_with_budget_and_a_fresh_menu(self):
        plain, ready, liked = fixture()
        card = scan(plain, FixtureOCR())[0]
        for remaining in (1, 2):
            screen = SimulatedScreen([plain, ready, ready, plain, ready, plain, ready, liked])
            result = click_like(screen, plain, card, FixtureOCR(), lambda: False,
                                wait=lambda _: None, remaining=remaining)
            self.assertEqual(result.state, "liked" if remaining == 2 else "review")
            self.assertEqual(result.presses, remaining)
            self.assertEqual(sum(pressed for _, pressed in screen.clicks), remaining)

    def test_delayed_like_is_confirmed_without_another_press(self):
        plain, ready, liked = fixture()
        card = scan(plain, FixtureOCR())[0]
        for closes_after_click, remaining in ((True, 2), (False, 1)):
            with self.subTest(closes_after_click=closes_after_click):
                frames = [plain, ready, plain, ready, liked]
                if not closes_after_click:
                    frames.insert(2, ready)
                screen = SimulatedScreen(frames)
                elapsed = 0.0

                def wait(delay):
                    nonlocal elapsed
                    if any(pressed for _, pressed in screen.clicks):
                        elapsed += delay
                        if elapsed >= 1.4 and screen.index == len(frames) - 2:
                            screen.index += 1

                result = click_like(screen, plain, card, FixtureOCR(), lambda: False, wait=wait, remaining=remaining)
                self.assertEqual((result.state, result.presses), ("liked", 1))
                expected = [False, True, False] if closes_after_click else [False, True, False, False]
                self.assertEqual([pressed for _, pressed in screen.clicks], expected)

    def test_continuous_likes_discover_cards_outside_the_first_screen(self):
        screen = MovingTimeline(positions=[230, 390, 700, 890])
        self.assertEqual(len(scan(screen.capture(screen.binding), screen)), 2)
        with patch("services.visual_moments.archive_card") as save:
            result = run_continuous(screen, screen, 4, lambda: False, wait=lambda _: None)
        self.assertEqual(result.presses, 4)
        self.assertEqual(screen.pressed, [0, 1, 2, 3])
        self.assertGreater(screen.scrolls, 0)
        self.assertEqual(result.outcomes, [(f"朋友{i}", "liked") for i in range(4)])
        save.assert_not_called()

    def test_continuous_skips_liked_and_archives_when_enabled(self):
        screen = MovingTimeline(positions=[230, 390], max_scrolls=0)
        screen.pressed = [0]
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(screen, screen, 3, lambda: False, archive=archive,
                                    account="sample", wait=lambda _: None)
            self.assertEqual(result.outcomes, [("朋友0", "already"), ("朋友1", "liked")])
            self.assertEqual(result.archived, 2)
            self.assertEqual(result.presses, 1)
            self.assertEqual(len(archive.query("moments")), 2)
            self.assertIn("没有继续", result.reason)

    def test_reappearing_post_with_crop_and_pixel_changes_is_processed_once(self):
        screen = SmallScrollTimeline()
        with TemporaryDirectory() as folder:
            archive = Archive(Path(folder) / "archive.sqlite3")
            result = run_continuous(screen, screen, 2, lambda: False, archive=archive,
                                    account="sample", wait=lambda _: None)
            self.assertLessEqual(screen.scrolls, 2)
            self.assertEqual(result.outcomes, [("朋友0", "liked"), ("朋友1", "liked")])
            self.assertEqual(screen.pressed, [0, 1])
            self.assertEqual(result.archived, 2)
            self.assertEqual(len(archive.query("moments")), 2)
            self.assertEqual(len(list((Path(folder) / "visual-moments").glob("*.png"))), 2)

    def test_small_wheel_steps_reach_offscreen_checkpoint_before_liking_it(self):
        screen = SmallScrollTimeline()
        screen.positions = [230, 550]
        frame = screen.capture(screen.binding)
        boundary = scan(frame, screen)[-1]
        self.assertEqual(boundary.author, "朋友1")
        marker = make_checkpoint(boundary, PostAppearance(boundary.author, boundary.display_time,
                                 boundary.text, frame.image.crop(boundary.crop), frame.scale))
        screen.positions = [510, 820]
        result = run_continuous(screen, screen, 3, lambda: False, stop_at=marker, wait=lambda _: None)
        self.assertEqual(result.reason, "已到上次点赞位置")
        self.assertEqual(screen.pressed, [0])
        self.assertGreater(screen.up_scrolls, 0)
        self.assertLessEqual(screen.scrolls, 2)

    def test_same_author_and_text_with_different_pictures_are_distinct(self):
        screen = SameAuthorTimeline(positions=[230, 390])
        result = run_continuous(screen, screen, 2, lambda: False, wait=lambda _: None)
        self.assertEqual(result.outcomes, [("同一作者", "liked")] * 2)
        self.assertEqual(screen.pressed, [0, 1])

    def test_one_per_author_counts_an_existing_like(self):
        screen = SameAuthorTimeline(positions=[230, 390, 550], max_scrolls=0)
        screen.pressed = [0]
        result = run_continuous(screen, screen, 3, lambda: False, one_per_author=True, wait=lambda _: None)
        self.assertEqual(result.outcomes, [("同一作者", "already")])
        self.assertEqual(screen.pressed, [0])
        self.assertEqual(result.presses, 0)
        self.assertEqual(result.skipped_authors, 2)

    def test_author_limit_matches_rendered_nickname_despite_ocr_drift(self):
        class Drift(MovingTimeline):
            def capture(self, binding):
                frame = super().capture(binding)
                draw = ImageDraw.Draw(frame.image)
                for index, y in enumerate(self.positions):
                    name = "Joe" if index < 2 else "Jane"
                    draw.text((384, y-114), name, fill=(70, 88, 130))
                return frame

        screen = Drift(positions=[230, 700, 890], max_scrolls=3)
        result = run_continuous(screen, screen, 2, lambda: False, one_per_author=True, wait=lambda _: None)
        self.assertEqual(screen.pressed, [0, 2])
        self.assertEqual(result.skipped_authors, 1)
        self.assertGreater(screen.scrolls, 0)

    def test_one_per_author_continues_with_another_author(self):
        class TwoAuthors(MovingTimeline):
            def lines(self, image, **options):
                return [replace(line, text="朋友甲") if line.text in {"朋友0", "朋友1"} else line
                        for line in super().lines(image, **options)]

        screen = TwoAuthors(positions=[230, 390, 550])
        result = run_continuous(screen, screen, 2, lambda: False, one_per_author=True, wait=lambda _: None)
        self.assertEqual(screen.pressed, [0, 2])
        self.assertEqual(result.skipped_authors, 1)

    def test_stop_at_the_previous_confirmed_like_before_tapping_it(self):
        screen = MovingTimeline(positions=[230, 390, 550])
        frame = screen.capture(screen.binding)
        first, boundary, _ = scan(frame, screen)
        marker = make_checkpoint(boundary, PostAppearance(boundary.author, boundary.display_time,
                                 boundary.text, frame.image.crop(boundary.crop), frame.scale))
        result = run_continuous(screen, screen, 3, lambda: False, stop_at=marker, wait=lambda _: None)
        self.assertEqual(result.reason, "已到上次点赞位置")
        self.assertEqual(screen.pressed, [0])
        self.assertEqual(result.checkpoint.key, first.key)
        self.assertNotEqual(result.checkpoint.key, marker.key)

    def test_missing_checkpoint_never_spends_even_one_like(self):
        original = MovingTimeline(positions=[230, 390, 550])
        marker = run_continuous(original, original, 3, lambda: False, wait=lambda _: None).checkpoint
        for missing in ("deleted", "below"):
            with self.subTest(missing=missing):
                class ChangedFeed(MovingTimeline):
                    def lines(self, image, **options):
                        lines = super().lines(image, **options)
                        if missing == "below":
                            return [replace(line, text="旧动态" + line.text) if line.text in {"朋友0", "朋友1"}
                                    else line for line in lines]
                        return lines

                # No third post from the original run is present on any page.
                feed = ChangedFeed(positions=[230, 590], max_scrolls=2)
                result = run_continuous(feed, feed, 1, lambda: False, stop_at=marker, wait=lambda _: None)
                self.assertEqual(feed.pressed, [])
                self.assertGreater(feed.scrolls, 0)
                self.assertIn("未找到上次点赞位置", result.reason)
                self.assertIsNone(result.checkpoint)

    def test_checkpoint_round_trip_from_settings_and_first_visible_boundary(self):
        from PySide6.QtCore import QSettings
        feed = MovingTimeline(positions=[230, 390, 550])
        marker = run_continuous(feed, feed, 1, lambda: False, wait=lambda _: None).checkpoint
        with TemporaryDirectory() as folder:
            path = str(Path(folder) / "settings.ini")
            settings = QSettings(path, QSettings.Format.IniFormat)
            settings.setValue("visual_like_checkpoints/test", asdict(marker))
            settings.sync()
            del settings
            loaded = LikeCheckpoint.load(QSettings(path, QSettings.Format.IniFormat).value("visual_like_checkpoints/test"))
            self.assertEqual(loaded, marker)
        self.assertEqual(LikeCheckpoint.load({k: v for k, v in asdict(marker).items() if k != "avatar"}).key, marker.key)
        for once in (False, True):
            with self.subTest(once=once):
                second = MovingTimeline(positions=[230, 390, 550])
                result = run_continuous(second, second, 3, lambda: False, one_per_author=once,
                                        stop_at=loaded, wait=lambda _: None)
                self.assertEqual(second.pressed, [])
                self.assertEqual(second.scrolls, 0)
                self.assertEqual(result.reason, "已到上次点赞位置")

    def test_unplanned_post_after_checkpoint_disappears_is_not_clicked(self):
        class ChangingFeed(MovingTimeline):
            def capture(self, binding):
                frame = super().capture(binding)
                if self.pressed:
                    y = self.positions[1]
                    ImageDraw.Draw(frame.image).rectangle((384, y-82, 530, y-55), fill="red")
                return frame

            def lines(self, image, **options):
                return [replace(line, text="changed") if self.pressed and line.text == "正文1" else line
                        for line in super().lines(image, **options)]

        feed = ChangingFeed(positions=[230, 390, 550])
        frame = feed.capture(feed.binding)
        boundary = scan(frame, feed)[1]
        marker = make_checkpoint(boundary, PostAppearance.from_card(frame, boundary))
        result = run_continuous(feed, feed, 3, lambda: False, stop_at=marker, wait=lambda _: None)
        self.assertEqual(feed.pressed, [0])
        self.assertIn("已停止", result.reason)

    def test_checkpoint_visual_match_works_after_relative_time_changes(self):
        screen = MovingTimeline()
        frame = screen.capture(screen.binding)
        first, second, _ = scan(frame, screen)
        picture = PostAppearance(first.author, first.display_time, first.text, frame.image.crop(first.crop), frame.scale)
        marker = make_checkpoint(first, picture)
        loaded = LikeCheckpoint.load(vars(marker))
        self.assertEqual(loaded, marker)
        self.assertTrue(matches_checkpoint(loaded, replace(first, key="new-crop"), replace(picture, display_time="昨天")))
        self.assertFalse(matches_checkpoint(loaded, second, replace(picture, author=second.author)))

    def test_checkpoint_uses_avatar_and_content_after_nickname_ocr_changes(self):
        feed = MovingTimeline()
        frame = feed.capture(feed.binding)
        card = scan(frame, feed)[0]
        x, y, _, _ = card.name_box
        ImageDraw.Draw(frame.image).rectangle((x-32, y, x-20, y+20), fill="yellow")
        picture = PostAppearance.from_card(frame, card)
        marker = make_checkpoint(card, picture)
        changed = replace(card, key="new-crop", author="other OCR spelling", display_time="昨天")
        self.assertTrue(matches_checkpoint(marker, changed, PostAppearance.from_card(frame, changed)))
        ImageDraw.Draw(frame.image).rectangle((x-42, y, x-20, y+20), fill="black")
        self.assertFalse(matches_checkpoint(marker, changed, PostAppearance.from_card(frame, changed)))

    def test_checkpoint_is_checked_even_when_the_author_already_got_a_like(self):
        screen = SameAuthorTimeline(positions=[230, 390, 550])
        frame = screen.capture(screen.binding)
        boundary = scan(frame, screen)[2]
        marker = make_checkpoint(boundary, PostAppearance(boundary.author, boundary.display_time,
                                 boundary.text, frame.image.crop(boundary.crop), frame.scale))
        result = run_continuous(screen, screen, 3, lambda: False, one_per_author=True,
                                stop_at=marker, wait=lambda _: None)
        self.assertEqual(screen.pressed, [0])
        self.assertEqual(result.skipped_authors, 1)
        self.assertEqual(result.reason, "已到上次点赞位置")

    def test_checkpoint_tolerates_ocr_drift_without_storing_the_post_text(self):
        screen = MovingTimeline()
        frame = screen.capture(screen.binding)
        card = scan(frame, screen)[0]
        text = "今天带了相机去看海顺路在码头买了一杯热咖啡"
        picture = PostAppearance(card.author, card.display_time, text, frame.image.crop(card.crop), frame.scale)
        marker = make_checkpoint(card, picture)
        self.assertNotIn(text, marker.text_signature)
        changed = replace(picture, text=text.replace("码头", "码图"), display_time="昨天")
        self.assertTrue(matches_checkpoint(marker, replace(card, key="resized"), changed))

    def test_uncertain_clicks_count_towards_limit_and_archive_failure_is_optional(self):
        screen = MovingTimeline()
        frame = screen.capture(screen.binding)
        with patch("services.visual_moments.click_like", return_value=LikeAttempt("review", frame, True)) as like:
            with patch("services.visual_moments.archive_card", side_effect=OSError()) as save:
                result = run_continuous(screen, screen, 2, lambda: False, archive=object(),
                                        account="sample", wait=lambda _: None)
        self.assertEqual(result.presses, 2)
        self.assertTrue(result.archive_error)
        self.assertEqual(like.call_count, 2)
        self.assertEqual(save.call_count, 2)

    def test_chat_screenshot_exports_edited_text(self):
        image = Image.new("RGB", (400, 200), "white")
        page = recognize_page(image, (5, 15, 350, 185), "截图文件", timestamp("2026-12-02 09:00"), FixtureOCR())
        page.text = "你好\n第二行"
        with TemporaryDirectory() as folder:
            json_path, md_path = (Path(folder) / file for file in ("chat.json", "chat.md"))
            export_chat(json_path, "测试会话", [page])
            export_chat(md_path, "测试会话", [page])
            self.assertEqual(json.loads(json_path.read_text(encoding="utf-8"))["pages"][0]["text"], page.text)
            self.assertIn("> 第二行", md_path.read_text(encoding="utf-8"))

    def test_auto_scroll_keeps_repeated_messages_at_distinct_positions(self):
        area, (recent, older) = chat_screens()
        self.assertEqual(moved_down(recent.image.crop(area), older.image.crop(area)), 80)
        screen = ChatScreen([recent, older])
        pages, reason = collect_history(screen, recent, area, ChatOCR(), 4, lambda: False,
                                        wait=lambda _: None, clock=lambda: 1)
        self.assertEqual([page.text for page in pages], ["收到", "收到\n晚点回"])
        self.assertEqual([page.overlap_removed for page in pages], [2, 0])
        self.assertEqual(screen.scrolls, 2)
        self.assertIn("未继续", reason)

    def test_auto_scroll_keeps_partial_result_after_chat_changes(self):
        area, (recent, older) = chat_screens()
        older.image.putpixel((240, 40), (0, 0, 0))
        screen = ChatScreen([recent, older])
        pages, reason = collect_history(screen, recent, area, ChatOCR(), 5, lambda: False,
                                        wait=lambda _: None, clock=lambda: 1)
        self.assertEqual(len(pages), 1)
        self.assertEqual(screen.scrolls, 1)
        self.assertIn("会话标题", reason)

    def test_auto_scroll_stops_when_only_graphics_change_at_the_top(self):
        area, (recent, _) = chat_screens()
        animation = Frame(recent.binding, recent.image.copy())
        ImageDraw.Draw(animation.image).rectangle((390, 210, 565, 264), fill="#dee0e2")
        screen = ChatScreen([recent, animation])
        lines = [TextLine("2025年5月22日 10:21", 120, 31, 260, 44),
                 TextLine("内容在原位", 35, 118, 105, 132)]
        with patch.object(ChatOCR, "lines", side_effect=lambda image, **_: lines if image.height == 260 else []):
            pages, reason = collect_history(screen, recent, area, ChatOCR(), 40, lambda: False,
                                            wait=lambda _: None, clock=lambda: 1)
        self.assertEqual(len(pages), 1)
        self.assertIn("未继续", reason)

    def test_auto_scroll_beyond_previous_thirty_screen_limit(self):
        area, (base, _) = chat_screens()
        sheet = Image.new("RGB", (380, 5200), "#f7f7f7")
        drawing = ImageDraw.Draw(sheet)
        random = Random(432)
        for y in range(sheet.height):
            drawing.line((25 + random.randrange(55), y, 105 + random.randrange(115), y), fill="#303030")
        frames = []
        starts = list(range(4400, -1, -110))
        for start in starts:
            frame = Frame(base.binding, Image.new("RGB", (640, 450), "white"))
            frame.image.paste(sheet.crop((0, start, 380, start + 260)), area[:2])
            frames.append(frame)
        screen = ChatScreen(frames)
        def lines(image, **_):
            if image.height != 260:
                return []
            start = starts[screen.index]
            return [TextLine(f"样例消息{y}", 35, y - start, 100, y - start + 11)
                    for y in range(20, 4670, 60) if 3 <= y - start <= 248]
        with patch.object(ChatOCR, "lines", side_effect=lines):
            pages, reason = collect_history(screen, frames[0], area, ChatOCR(), MAX_CHAT_SCREENS, lambda: False,
                                            wait=lambda _: None, clock=lambda: 1)
        texts = [entry.text for page in pages for entry in page.entries]
        self.assertGreater(len(pages), 30)
        self.assertEqual(len(texts), len(set(texts)))
        self.assertEqual(texts[0], "样例消息20")
        self.assertIn("未继续", reason)

    def test_chat_pane_matches_compact_tall_wide_and_high_dpi_windows(self):
        cases = [(620, 440, 233, 117, 1), (866, 640, 300, 144, 1.25),
                 (1200, 1050, 462, 160, 1.5), (1920, 1080, 490, 128, 2),
                 (1740, 1180, 268, 245, 1)]
        for index, (w, h, side, composer, scale) in enumerate(cases):
            with self.subTest(width=w, height=h, scale=scale):
                width, height, left, inset = [round(value * scale) for value in (w, h, side, composer)]
                bottom = height - inset
                background, sidebar, line = ("#202020", "#313131", "#535353") if index % 2 else (
                    "#fafafa", "#ebebeb", "#cdcdcd")
                frame = Image.new("RGB", (width, height), background)
                draw = ImageDraw.Draw(frame)
                draw.rectangle((0, 0, left - 1, height - 1), fill=sidebar)
                stroke = max(1, round(scale))
                draw.rectangle((left + 8, bottom, width - 8, bottom + stroke), fill=line)
                draw.rectangle((left + round(45 * scale), round(115 * scale),
                                left + round(170 * scale), round(161 * scale)), fill="#c4cec5")
                area = suggest_chat_area(frame, scale)
                self.assertLessEqual(abs(area[0] - left), 5 * scale)
                self.assertLessEqual(abs(area[1] - 80 * scale), 1)
                self.assertLessEqual(abs(area[3] - bottom), 4 * scale)

    def test_chat_time_stays_centered_after_asymmetric_manual_crop(self):
        image = Image.new("RGB", (1000, 320), "#fafafa")
        pane = (300, 80, 998, 280)
        area = (525, 80, 988, 280)
        lines = [TextLine("2025年5月22日 10:21", 69, 35, 179, 48)]
        with patch.object(ChatOCR, "lines", return_value=lines):
            page = recognize_page(image, area, "截图文件", 1, ChatOCR(), 2, pane=pane)
        self.assertEqual(page.entries[0].side, "time")

    def test_chat_scroll_uses_first_stable_frame_without_fixed_wait(self):
        area, (recent, older) = chat_screens()
        first, last = recent.image.crop(area), older.image.crop(area)
        before = scroll_view(first, 1)
        delays = []
        probes = iter((first, last, last))
        self.assertEqual(settled_scroll(lambda: next(probes), before, 1, lambda: False, delays.append), (last, 0))
        self.assertAlmostEqual(sum(delays), .42)
        delays.clear()
        self.assertEqual(settled_scroll(lambda: last, before, 1, lambda: False, delays.append), (last, 80))
        self.assertAlmostEqual(sum(delays), .24)

    def test_visual_chat_senders_time_and_multiline_bubble_survive_reopen_and_export(self):
        image = Image.new("RGB", (560, 260), "#f7f7f7")
        drawing = ImageDraw.Draw(image)
        drawing.rounded_rectangle((62, 71, 398, 133), 4, fill="#e8e8e8")
        drawing.rounded_rectangle((348, 156, 499, 192), 4, fill="#98ea76")
        drawing.rounded_rectangle((62, 208, 140, 244), 4, fill="#e8e8e8")
        lines = [
            TextLine("2025年5月22日 10:21", 208, 29, 352, 42),
            TextLine("这是一条比较长的消息，第一行", 75, 83, 364, 96),
            TextLine("第二行", 75, 104, 125, 116),
            TextLine("看到了", 363, 167, 408, 179),
            TextLine("10:22", 77, 219, 120, 231),
        ]
        with patch.object(ChatOCR, "lines", return_value=lines):
            page = recognize_page(image, (0, 0, 560, 260), "截图文件", 1, ChatOCR())
        self.assertEqual([entry.side for entry in page.entries], ["time", "other", "self", "other"])
        self.assertEqual(page.entries[1].text, "这是一条比较长的消息，第一行\n第二行")
        self.assertEqual(page.entries[-1].preceding_time, "2025年5月22日 10:21")
        self.assertEqual(page.entries[-1].text, "10:22")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            db = Archive(root / "archive.sqlite3")
            number = db.save_visual_chat(None, "双向会话", "测试会话", [asdict(page)])
            reopened = Archive(db.path)
            title, conversation, rows = reopened.visual_chat(number)
            self.assertEqual(reopened.visual_chats(), [(number, title)])
            self.assertEqual(conversation, "测试会话")
            restored = ChatPage.load(rows[0])
            self.assertEqual(restored, page)
            txt, md = root / "chat.txt", root / "chat.md"
            export_chat(txt, title, [restored])
            export_chat(md, title, [restored])
            self.assertIn("[我] 看到了", txt.read_text(encoding="utf-8"))
            self.assertIn("**时间 · 2025年5月22日 10:21**", md.read_text(encoding="utf-8"))
            self.assertIn("**对方**\n> 这是一条", md.read_text(encoding="utf-8"))

    def test_failed_autosave_keeps_edits_on_switch_and_retries(self):
        from types import SimpleNamespace
        from PySide6.QtWidgets import QApplication
        from ui.vision import VisualChatPage

        application = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as folder:
            db = Archive(Path(folder) / "chat.sqlite3")
            app = SimpleNamespace(archive=db, get=lambda work: work())
            widget = VisualChatPage(app)
            page = ChatPage("first", "2026-01-01", "截图文件", (0, 0, 100, 100), "原文")
            widget.add_batch(([page], "读取完成"), "测试会话")
            number = widget.saved_id
            widget.editor.setPlainText("校对后的文字")
            with patch.object(db, "save_visual_chat", return_value=None):
                self.assertFalse(widget.flush_edits())
                widget.select_saved(0)
                self.assertEqual(widget.saved.currentData(), number)
                self.assertEqual(widget.editor.toPlainText(), "校对后的文字")
            widget.select_saved(0)
            self.assertIsNone(widget.saved_id)
            widget.select_saved(widget.saved.findData(number))
            self.assertEqual(widget.editor.toPlainText(), "校对后的文字")
            self.assertFalse(widget.unsaved)
